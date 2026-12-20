import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from catalog_core import classify_version, norm_text, now_iso

CONNECTION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
DURATION_TOLERANCE_MS = 2000
UNCERTAIN_LOW = "low"
CONFIDENCE_NONE = "none"


def _validate_connection_id(connection_id: str) -> str:
    if not isinstance(connection_id, str):
        raise ValueError("invalid connection_id")
    value = connection_id.strip()
    if not CONNECTION_ID_PATTERN.fullmatch(value):
        raise ValueError("invalid connection_id")
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _normalize_isrc(value: Any) -> Optional[str]:
    if value is None:
        return None
    normalized = re.sub(r"[^A-Z0-9]", "", str(value).upper())
    return normalized or None


def _parse_json(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        parsed = json.loads(value or "")
    except (TypeError, ValueError):
        return default
    return parsed


def _artists_from_item(row: Any) -> List[str]:
    artists = _parse_json(row["artists_json"], [])
    if not isinstance(artists, list):
        return []
    return [str(name).strip() for name in artists if str(name).strip()]


def _artists_from_flags(value: Any) -> List[str]:
    parsed = _parse_json(value, [])
    if not isinstance(parsed, list):
        return []
    return sorted({str(item) for item in parsed if str(item)})


def _native_artists(artists: Sequence[str]) -> set[str]:
    return {norm_text(name) for name in artists if norm_text(name)}


def _duration_ms_from_seconds(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(round(float(value) * 1000.0))
    except (TypeError, ValueError):
        return None


def _begin_immediate(db: Any) -> None:
    if db.conn.in_transaction:
        db.conn.commit()
    db.conn.execute("BEGIN IMMEDIATE")


def _load_local_candidates(db: Any) -> List[Dict[str, Any]]:
    rows = db.conn.execute(
        "SELECT f.id AS file_id, f.recording_id, f.duration AS file_duration, "
        "f.fingerprint, f.fingerprint_algorithm, r.title, r.base_title, "
        "r.version_type, r.version_flags, r.version_key, r.isrc "
        "FROM files f JOIN recordings r ON r.id=f.recording_id "
        "WHERE f.status='active' ORDER BY f.recording_id, f.id"
    ).fetchall()
    artist_rows = db.conn.execute(
        "SELECT ra.recording_id, a.name FROM recording_artists ra "
        "JOIN artists a ON a.id=ra.artist_id "
        "JOIN files f ON f.recording_id=ra.recording_id "
        "WHERE f.status='active' ORDER BY ra.recording_id, ra.position, a.id"
    ).fetchall()
    artists_by_recording: Dict[int, List[str]] = {}
    for row in artist_rows:
        artists_by_recording.setdefault(int(row["recording_id"]), []).append(str(row["name"]))
    candidates: List[Dict[str, Any]] = []
    for row in rows:
        recording_id = int(row["recording_id"])
        artists = artists_by_recording.get(recording_id, [])
        candidates.append({
            "recording_id": recording_id,
            "file_id": int(row["file_id"]),
            "title": str(row["title"] or ""),
            "base_title": str(row["base_title"] or ""),
            "version_type": str(row["version_type"] or "original"),
            "version_flags": _artists_from_flags(row["version_flags"]),
            "version_key": row["version_key"],
            "artists": artists,
            "artists_norm": _native_artists(artists),
            "duration_ms": _duration_ms_from_seconds(row["file_duration"]),
            "isrc": _normalize_isrc(row["isrc"]),
            "fingerprint": row["fingerprint"],
            "fingerprint_algorithm": row["fingerprint_algorithm"],
        })
    return candidates


def _load_invalidations(db: Any, connection_id: str) -> set[Tuple[str, int]]:
    rows = db.conn.execute(
        "SELECT track_id, recording_id FROM yandex_match_invalidations "
        "WHERE connection_id=?",
        (connection_id,),
    ).fetchall()
    return {(str(row["track_id"]), int(row["recording_id"])) for row in rows}


def _candidate_relation(
    target: Dict[str, Any],
    candidate: Dict[str, Any],
) -> Dict[str, Any]:
    target_title_norm = norm_text(target["title"])
    target_base_norm = norm_text(target["base_title"])
    candidate_title_norm = norm_text(candidate["title"])
    candidate_base_norm = norm_text(candidate["base_title"])
    title_match = bool(target_title_norm) and target_title_norm == candidate_title_norm
    base_title_match = bool(target_title_norm or target_base_norm) and (
        target_title_norm == candidate_base_norm
        or target_base_norm == candidate_title_norm
        or target_base_norm == candidate_base_norm
    )
    version_fields_match = (
        target["version_type"] == candidate["version_type"]
        and target["version_flags"] == candidate["version_flags"]
    )
    target_artists = target["artists_norm"]
    candidate_artists = candidate["artists_norm"]
    artist_match = bool(target_artists) and target_artists == candidate_artists
    artist_overlap = (
        not target_artists
        or not candidate_artists
        or bool(target_artists & candidate_artists)
    )
    near_title = (
        title_match
        or base_title_match
        or (
            norm_text(target["title"]) == candidate_base_norm
            or target_base_norm == candidate_title_norm
        )
    )
    duration_delta = None
    if target["duration_ms"] is not None and candidate["duration_ms"] is not None:
        duration_delta = abs(int(target["duration_ms"]) - int(candidate["duration_ms"]))
    isrc_exact = bool(target["isrc"] and candidate["isrc"] and target["isrc"] == candidate["isrc"])
    isrc_conflict = bool(
        target["isrc"] and candidate["isrc"] and target["isrc"] != candidate["isrc"]
    )
    return {
        "title_match": title_match,
        "base_title_match": base_title_match,
        "near_title": near_title,
        "version_fields_match": version_fields_match,
        "artist_match": artist_match,
        "artist_overlap": artist_overlap,
        "duration_delta": duration_delta,
        "isrc_exact": isrc_exact,
        "isrc_conflict": isrc_conflict,
    }


def _candidate_is_near(target: Dict[str, Any], candidate: Dict[str, Any], relation: Dict[str, Any]) -> bool:
    if relation["isrc_exact"]:
        return True
    return bool(
        relation["near_title"]
        and relation["artist_overlap"]
    )


def _candidate_safe_summary(
    candidate: Dict[str, Any],
    relation: Optional[Dict[str, Any]],
    *,
    selected: bool = False,
    rejected_reason: Optional[str] = None,
) -> Dict[str, Any]:
    summary = {
        "recording_id": candidate["recording_id"],
        "file_id": candidate["file_id"],
        "title": candidate["title"],
        "artists": list(candidate["artists"]),
        "base_title": candidate["base_title"],
        "version_type": candidate["version_type"],
        "version_flags": list(candidate["version_flags"]),
        "duration_ms": candidate["duration_ms"],
        "isrc": candidate["isrc"],
        "selected": bool(selected),
        "blocked_by_invalidation": False,
    }
    if relation is not None:
        summary["duration_delta_ms"] = relation["duration_delta"]
        summary["version_compatible"] = bool(relation["version_fields_match"])
        summary["artist_match"] = bool(relation["artist_match"])
        summary["isrc_match"] = bool(relation["isrc_exact"])
    else:
        summary["duration_delta_ms"] = None
        summary["version_compatible"] = None
        summary["artist_match"] = None
        summary["isrc_match"] = None
    if rejected_reason:
        summary["reason_code"] = rejected_reason
    return summary


def _evaluate_item(
    item: Dict[str, Any],
    candidates: Sequence[Dict[str, Any]],
    invalidated_recordings: set[int],
) -> Tuple[str, str, str, Optional[Dict[str, Any]], Dict[str, Any], int]:
    title = str(item["title"] or "")
    raw_artists = _artists_from_item(item)
    target_artists_norm = _native_artists(raw_artists)
    target_isrc = _normalize_isrc(item["isrc"])
    target_duration = item["duration_ms"]
    if isinstance(target_duration, bool) or not isinstance(target_duration, (int, float)):
        target_duration = None
    else:
        target_duration = int(target_duration)
    target_version = classify_version(title)
    target = {
        "track_id": str(item["track_id"]),
        "title": title,
        "artists": raw_artists,
        "artists_norm": target_artists_norm,
        "base_title": target_version["base_title"],
        "version_type": target_version["version_type"],
        "version_flags": sorted(target_version["flags"]),
        "duration_ms": target_duration,
        "isrc": target_isrc,
        "metadata_hash": item["metadata_hash"],
        "album": item["album"],
        "album_id": item["album_id"],
        "available": bool(item["available"]),
    }
    evidence_base = {
        "track": {
            "track_id": target["track_id"],
            "metadata_hash": target["metadata_hash"],
            "title": target["title"],
            "artists": list(target["artists"]),
            "album": target["album"],
            "album_id": target["album_id"],
            "duration_ms": target["duration_ms"],
            "isrc": target["isrc"],
            "available": target["available"],
            "base_title": target["base_title"],
            "version_type": target["version_type"],
            "version_flags": list(target["version_flags"]),
        },
        "signals": {
            "yandex_id": False,
            "isrc": {"target": target["isrc"], "matched": False, "conflict": False},
            "metadata": {
                "title_match": False,
                "base_title_match": False,
                "artist_match": False,
                "artist_overlap": False,
                "version_compatible": False,
            },
            "duration_delta_ms": None,
            "fingerprint": {
                "available": False,
                "similarity": None,
                "coverage": None,
                "offset_frames": None,
                "algorithm": None,
            },
        },
        "candidates": [],
        "selected": None,
        "review_reason": None,
    }
    if not norm_text(title) or not target_artists_norm:
        reason = "insufficient_metadata"
        evidence = dict(evidence_base)
        evidence["review_reason"] = reason
        return "uncertain_match", UNCERTAIN_LOW, reason, None, evidence, 0

    near: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    invalidated_skipped = 0
    for candidate in candidates:
        if candidate["recording_id"] in invalidated_recordings:
            invalidated_skipped += 1
            continue
        relation = _candidate_relation(target, candidate)
        if not _candidate_is_near(target, candidate, relation):
            continue
        near.append((candidate, relation))

    strong: Dict[int, Tuple[Dict[str, Any], Dict[str, Any], str]] = {}
    for candidate, relation in near:
        version_ok = bool(relation["version_fields_match"])
        duration_delta = relation["duration_delta"]
        duration_ok = duration_delta is not None and duration_delta <= DURATION_TOLERANCE_MS
        isrc_compatible = (
            relation["isrc_exact"]
            and version_ok
            and (duration_delta is None or duration_delta <= DURATION_TOLERANCE_MS)
        )
        metadata_compatible = (
            relation["base_title_match"]
            and version_ok
            and relation["artist_match"]
            and duration_ok
            and not relation["isrc_conflict"]
        )
        method = None
        if isrc_compatible:
            method = "isrc_exact"
        elif metadata_compatible:
            method = "metadata_exact"
        if method:
            strong[candidate["recording_id"]] = (candidate, relation, method)

    summary_candidates: List[Dict[str, Any]] = []
    if len(strong) == 1:
        candidate, relation, method = next(iter(strong.values()))
        for near_candidate, near_relation in near:
            summary_candidates.append(
                _candidate_safe_summary(
                    near_candidate,
                    near_relation,
                    selected=near_candidate["recording_id"] == candidate["recording_id"],
                    rejected_reason=None if near_candidate["recording_id"] == candidate["recording_id"] else "not_selected",
                )
            )
        evidence = {
            **evidence_base,
            "signals": {
                **evidence_base["signals"],
                "isrc": {
                    "target": target["isrc"],
                    "matched": bool(relation["isrc_exact"]),
                    "conflict": bool(relation["isrc_conflict"]),
                },
                "metadata": {
                    "title_match": bool(relation["title_match"]),
                    "base_title_match": bool(relation["base_title_match"]),
                    "artist_match": bool(relation["artist_match"]),
                    "artist_overlap": bool(relation["artist_overlap"]),
                    "version_compatible": bool(relation["version_fields_match"]),
                },
                "duration_delta_ms": relation["duration_delta"],
            },
            "candidates": summary_candidates,
            "selected": {
                "recording_id": candidate["recording_id"],
                "file_id": candidate["file_id"],
            },
            "review_reason": None,
        }
        return "present", "high", method, candidate, evidence, invalidated_skipped

    if len(strong) > 1:
        methods = {value[2] for value in strong.values()}
        reason = "conflicting_signals" if len(methods) > 1 else "ambiguous_candidates"
        for candidate, relation in near:
            summary_candidates.append(
                _candidate_safe_summary(
                    candidate,
                    relation,
                    selected=False,
                    rejected_reason=reason,
                )
            )
        best_relation = near[0][1] if near else None
        evidence = {
            **evidence_base,
            "signals": {
                **evidence_base["signals"],
                "isrc": {
                    "target": target["isrc"],
                    "matched": any(rel["isrc_exact"] for _, rel in near),
                    "conflict": any(rel["isrc_conflict"] for _, rel in near),
                },
                "metadata": {
                    "title_match": bool(best_relation and best_relation["title_match"]),
                    "base_title_match": bool(best_relation and best_relation["base_title_match"]),
                    "artist_match": bool(best_relation and best_relation["artist_match"]),
                    "artist_overlap": bool(best_relation and best_relation["artist_overlap"]),
                    "version_compatible": bool(best_relation and best_relation["version_fields_match"]),
                },
                "duration_delta_ms": best_relation["duration_delta"] if best_relation else None,
            },
            "candidates": summary_candidates,
            "selected": None,
            "review_reason": reason,
        }
        return "uncertain_match", UNCERTAIN_LOW, reason, None, evidence, invalidated_skipped

    if not near:
        reason = "no_local_candidate"
        evidence = {**evidence_base, "review_reason": None}
        return "missing", CONFIDENCE_NONE, reason, None, evidence, invalidated_skipped

    reason = _uncertain_reason(near, target)
    for candidate, relation in near:
        summary_candidates.append(
            _candidate_safe_summary(
                candidate,
                relation,
                selected=False,
                rejected_reason=reason,
            )
        )
    first_relation = near[0][1]
    evidence = {
        **evidence_base,
        "signals": {
            **evidence_base["signals"],
            "isrc": {
                "target": target["isrc"],
                "matched": any(rel["isrc_exact"] for _, rel in near),
                "conflict": any(rel["isrc_conflict"] for _, rel in near),
            },
            "metadata": {
                "title_match": bool(first_relation["title_match"]),
                "base_title_match": bool(first_relation["base_title_match"]),
                "artist_match": bool(first_relation["artist_match"]),
                "artist_overlap": bool(first_relation["artist_overlap"]),
                "version_compatible": bool(first_relation["version_fields_match"]),
            },
            "duration_delta_ms": first_relation["duration_delta"],
        },
        "candidates": summary_candidates,
        "selected": None,
        "review_reason": reason,
    }
    return "uncertain_match", UNCERTAIN_LOW, reason, None, evidence, invalidated_skipped


def _uncertain_reason(
    near: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]],
    target: Dict[str, Any],
) -> str:
    if any(
        relation["base_title_match"] and not relation["version_fields_match"]
        for _, relation in near
    ):
        return "version_conflict"
    if target["duration_ms"] is None:
        return "duration_unavailable"
    if any(
        relation["base_title_match"]
        and relation["version_fields_match"]
        and relation["artist_match"]
        and relation["duration_delta"] is not None
        and relation["duration_delta"] > DURATION_TOLERANCE_MS
        for _, relation in near
    ):
        return "duration_mismatch"
    if any(
        relation["isrc_conflict"]
        and relation["base_title_match"]
        and relation["version_fields_match"]
        for _, relation in near
    ):
        return "isrc_conflict"
    if len(near) > 1:
        return "ambiguous_candidates"
    return "conflicting_signals"


def _upsert_track_state(
    db: Any,
    *,
    run_id: str,
    connection_id: str,
    item: Dict[str, Any],
    status: str,
    confidence: str,
    reason_code: str,
    evidence_json: str,
    selected: Optional[Dict[str, Any]],
    stamp: str,
) -> None:
    existing = db.conn.execute(
        "SELECT * FROM yandex_track_matches WHERE connection_id=? AND track_id=?",
        (connection_id, str(item["track_id"])),
    ).fetchone()
    recording_id = selected["recording_id"] if selected is not None else None
    file_id = selected["file_id"] if selected is not None else None
    values = (
        status,
        recording_id,
        file_id,
        confidence,
        reason_code,
        evidence_json,
        item["metadata_hash"],
    )
    if existing is None:
        db.conn.execute(
            "INSERT INTO yandex_track_matches(connection_id, track_id, status, recording_id, "
            "file_id, match_confidence, match_reason_code, match_evidence_json, metadata_hash, "
            "last_run_id, revision, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?)",
            (
                connection_id,
                str(item["track_id"]),
                *values,
                run_id,
                stamp,
                stamp,
            ),
        )
        return
    existing_values = (
        existing["status"],
        existing["recording_id"],
        existing["file_id"],
        existing["match_confidence"],
        existing["match_reason_code"],
        existing["match_evidence_json"],
        existing["metadata_hash"],
    )
    changed = existing_values != values
    revision = int(existing["revision"] or 1) + (1 if changed else 0)
    db.conn.execute(
        "UPDATE yandex_track_matches SET status=?, recording_id=?, file_id=?, "
        "match_confidence=?, match_reason_code=?, match_evidence_json=?, metadata_hash=?, "
        "last_run_id=?, revision=?, updated_at=? WHERE id=?",
        (*values, run_id, revision, stamp, existing["id"]),
    )


def _refresh_run_counts(db: Any, run_id: str) -> None:
    counts_rows = db.conn.execute(
        "SELECT status, COUNT(*) AS total FROM sync_item WHERE run_id=? AND status IN "
        "('present', 'missing', 'uncertain_match') GROUP BY status",
        (run_id,),
    ).fetchall()
    status_counts = {str(row["status"]): int(row["total"]) for row in counts_rows}
    matched = status_counts.get("present", 0)
    missing = status_counts.get("missing", 0)
    uncertain = status_counts.get("uncertain_match", 0)
    active = int(db.conn.execute(
        "SELECT COUNT(*) FROM sync_item WHERE run_id=? AND status<>'removed_from_favorites'",
        (run_id,),
    ).fetchone()[0])
    row = db.conn.execute("SELECT diff_json FROM sync_run WHERE id=?", (run_id,)).fetchone()
    diff = _parse_json(row["diff_json"], {}) if row is not None else {}
    if not isinstance(diff, dict):
        diff = {}
    diff_counts = diff.get("counts")
    if not isinstance(diff_counts, dict):
        diff_counts = {}
    diff_counts["active"] = active
    diff_counts["matched"] = matched
    diff_counts["missing"] = missing
    diff_counts["uncertain"] = uncertain
    diff["counts"] = diff_counts
    db.conn.execute(
        "UPDATE sync_run SET matched_count=?, missing_count=?, uncertain_count=?, diff_json=? "
        "WHERE id=?",
        (matched, missing, uncertain, _canonical_json(diff), run_id),
    )


def match_favorites(
    db: Any,
    *,
    connection_id: str = "default",
    run_id: Optional[str] = None,
    now: Optional[str] = None,
) -> Dict[str, Any]:
    connection_id = _validate_connection_id(connection_id)
    latest = db.conn.execute(
        "SELECT id FROM sync_run WHERE connection_id=? AND playlist_uuid IS NULL "
        "AND status='succeeded' ORDER BY finished_at DESC, id DESC LIMIT 1",
        (connection_id,),
    ).fetchone()
    if latest is None:
        raise ValueError("no succeeded favorites run")
    if run_id is not None and run_id != latest["id"]:
        raise ValueError("run is not the latest succeeded favorites run")
    selected_run_id = str(latest["id"])
    stamp = now or now_iso()
    candidates = _load_local_candidates(db)
    invalidations = _load_invalidations(db, connection_id)
    items = db.conn.execute(
        "SELECT * FROM sync_item WHERE run_id=? ORDER BY COALESCE(position, 0), id",
        (selected_run_id,),
    ).fetchall()
    result = {
        "run_id": selected_run_id,
        "connection_id": connection_id,
        "processed": 0,
        "present": 0,
        "missing": 0,
        "uncertain": 0,
        "reviews_created": 0,
        "reviews_updated": 0,
        "reviews_resolved": 0,
        "invalidated_skipped": 0,
    }
    for raw_item in items:
        item = dict(raw_item)
        if item["status"] in ("removed_from_favorites", "source_unavailable"):
            continue
        invalidated_recordings = {
            recording_id
            for track_id, recording_id in invalidations
            if track_id == str(item["track_id"])
        }
        status, confidence, reason, selected, evidence, skipped = _evaluate_item(
            item,
            candidates,
            invalidated_recordings,
        )
        result["processed"] += 1
        result["invalidated_skipped"] += skipped
        evidence_json = _canonical_json(evidence)
        recording_id = selected["recording_id"] if selected is not None else None
        file_id = selected["file_id"] if selected is not None else None
        matched_at = stamp if status == "present" else None
        try:
            _begin_immediate(db)
            db.conn.execute(
                "UPDATE sync_item SET status=?, recording_id=?, file_id=?, match_confidence=?, "
                "match_reason_code=?, match_evidence_json=?, matched_at=?, "
                "match_invalidated_at=NULL, updated_at=? WHERE id=? AND run_id=?",
                (
                    status,
                    recording_id,
                    file_id,
                    confidence,
                    reason,
                    evidence_json,
                    matched_at,
                    stamp,
                    item["id"],
                    selected_run_id,
                ),
            )
            _upsert_track_state(
                db,
                run_id=selected_run_id,
                connection_id=connection_id,
                item=item,
                status=status,
                confidence=confidence,
                reason_code=reason,
                evidence_json=evidence_json,
                selected=selected,
                stamp=stamp,
            )
            db.conn.commit()
        except Exception:
            db.conn.rollback()
            raise
        if status == "present":
            result["present"] += 1
        elif status == "missing":
            result["missing"] += 1
        elif status == "uncertain_match":
            result["uncertain"] += 1
    try:
        _begin_immediate(db)
        _refresh_run_counts(db, selected_run_id)
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return result
