import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from catalog_core import CatalogDB, classify_version, fingerprint_from_raw, norm_text, now_iso
from duplicate_service import DuplicateConfig, compare_fingerprints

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


def _compare_reference_fingerprint(
    reference: Any,
    candidate: Any,
    config: DuplicateConfig,
) -> Optional[Dict[str, Any]]:
    if not reference or not candidate:
        return None
    try:
        left = fingerprint_from_raw(reference)
        right = fingerprint_from_raw(candidate)
        if left.size == 0 or right.size == 0:
            return None
        return compare_fingerprints(left, right, config=config)
    except (TypeError, ValueError, OverflowError):
        return None


def _candidate_summaries(
    entries: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]],
    *,
    selected_id: Optional[int] = None,
    rejected_reason: Optional[str] = None,
) -> List[Dict[str, Any]]:
    summaries: List[Dict[str, Any]] = []
    seen = set()
    for candidate, relation in entries:
        recording_id = candidate["recording_id"]
        if recording_id in seen:
            continue
        seen.add(recording_id)
        selected = recording_id == selected_id
        reason = None if selected else (rejected_reason or "not_selected")
        summaries.append(
            _candidate_safe_summary(
                candidate,
                relation,
                selected=selected,
                rejected_reason=reason,
            )
        )
    return summaries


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


def _candidate_pool_hash(
    candidates: Sequence[Dict[str, Any]],
    config: DuplicateConfig,
) -> str:
    records = []
    for candidate in candidates:
        raw_fingerprint = candidate.get("fingerprint") or b""
        records.append({
            "recording_id": candidate["recording_id"],
            "file_id": candidate["file_id"],
            "title": candidate["title"],
            "base_title": candidate["base_title"],
            "version_type": candidate["version_type"],
            "version_flags": list(candidate["version_flags"]),
            "artists": list(candidate["artists"]),
            "duration_ms": candidate["duration_ms"],
            "isrc": candidate["isrc"],
            "fingerprint_sha256": hashlib.sha256(bytes(raw_fingerprint)).hexdigest(),
            "fingerprint_algorithm": candidate["fingerprint_algorithm"],
        })
    records.sort(key=lambda item: (item["recording_id"], item["file_id"]))
    payload = {
        "candidates": records,
        "config": {
            "max_offset": config.max_offset,
            "coarse_step": config.coarse_step,
            "min_length_ratio": config.min_length_ratio,
            "coarse_similarity": config.coarse_similarity,
            "min_overlap_ratio": config.min_overlap_ratio,
            "min_overlap_frames": config.min_overlap_frames,
            "coverage_penalty": config.coverage_penalty,
            "similar_audio_similarity": config.similar_audio_similarity,
            "duplicate_similarity": config.duplicate_similarity,
            "duplicate_coverage": config.duplicate_coverage,
        },
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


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
    *,
    state: Optional[Dict[str, Any]] = None,
    config: Optional[DuplicateConfig] = None,
) -> Tuple[str, str, str, Optional[Dict[str, Any]], Dict[str, Any], int]:
    config = config or DuplicateConfig()
    reference = state.get("reference_fingerprint") if state is not None else None
    if reference is not None and len(reference) == 0:
        reference = None
    reference_algorithm = (
        state.get("fingerprint_algorithm") if state is not None else None
    )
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
    insufficient_metadata = not norm_text(title) or not target_artists_norm

    near: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    available_candidates: List[Dict[str, Any]] = []
    relations: Dict[int, Dict[str, Any]] = {}
    invalidated_skipped = 0
    for candidate in candidates:
        if candidate["recording_id"] in invalidated_recordings:
            invalidated_skipped += 1
            continue
        relation = _candidate_relation(target, candidate)
        available_candidates.append(candidate)
        relations[candidate["recording_id"]] = relation
        if _candidate_is_near(target, candidate, relation):
            near.append((candidate, relation))

    fingerprint_comparisons: Dict[int, Dict[str, Any]] = {}
    best_fingerprint = None
    if reference is not None:
        for candidate in available_candidates:
            comparison = _compare_reference_fingerprint(
                reference,
                candidate["fingerprint"],
                config,
            )
            if comparison is None:
                continue
            fingerprint_comparisons[candidate["recording_id"]] = comparison
            if best_fingerprint is None or comparison["score"] > best_fingerprint["score"]:
                best_fingerprint = comparison
        evidence_base["signals"]["fingerprint"] = {
            "available": True,
            "similarity": best_fingerprint["similarity"] if best_fingerprint else None,
            "coverage": best_fingerprint["coverage"] if best_fingerprint else None,
            "offset_frames": best_fingerprint["offset_frames"] if best_fingerprint else None,
            "algorithm": reference_algorithm,
        }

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

    state_recording_id = None
    if state is not None:
        stable_id = state.get("stable_recording_id")
        if stable_id is None:
            stable_id = state.get("recording_id")
        if stable_id is not None:
            state_recording_id = int(stable_id)
    if state_recording_id is not None and state_recording_id not in invalidated_recordings:
        linked = next(
            (
                candidate
                for candidate in available_candidates
                if candidate["recording_id"] == state_recording_id
            ),
            None,
        )
        if linked is not None:
            linked_relation = relations[state_recording_id]
            linked_fp_bad = False
            if reference is not None:
                linked_cmp = fingerprint_comparisons.get(state_recording_id)
                linked_fp_bad = (
                    linked_cmp is None
                    or linked_cmp["similarity"] < config.duplicate_similarity
                    or linked_cmp["coverage"] < config.duplicate_coverage
                )
            entries = list(near)
            if not any(
                candidate["recording_id"] == state_recording_id
                for candidate, _relation in entries
            ):
                entries.append((linked, linked_relation))
            if linked_relation["version_fields_match"] and not linked_fp_bad:
                evidence = {
                    **evidence_base,
                    "signals": {
                        **evidence_base["signals"],
                        "yandex_id": True,
                        "isrc": {
                            "target": target["isrc"],
                            "matched": bool(linked_relation["isrc_exact"]),
                            "conflict": bool(linked_relation["isrc_conflict"]),
                        },
                        "metadata": {
                            "title_match": bool(linked_relation["title_match"]),
                            "base_title_match": bool(linked_relation["base_title_match"]),
                            "artist_match": bool(linked_relation["artist_match"]),
                            "artist_overlap": bool(linked_relation["artist_overlap"]),
                            "version_compatible": True,
                        },
                        "duration_delta_ms": linked_relation["duration_delta"],
                    },
                    "candidates": _candidate_summaries(
                        entries,
                        selected_id=state_recording_id,
                    ),
                    "selected": {
                        "recording_id": linked["recording_id"],
                        "file_id": linked["file_id"],
                    },
                    "review_reason": None,
                }
                return (
                    "present",
                    "high",
                    "yandex_id_match",
                    linked,
                    evidence,
                    invalidated_skipped,
                )
            reason = "linked_candidate_conflict"
            evidence = {
                **evidence_base,
                "signals": {
                    **evidence_base["signals"],
                    "yandex_id": True,
                    "isrc": {
                        "target": target["isrc"],
                        "matched": bool(linked_relation["isrc_exact"]),
                        "conflict": bool(linked_relation["isrc_conflict"]),
                    },
                    "metadata": {
                        "title_match": bool(linked_relation["title_match"]),
                        "base_title_match": bool(linked_relation["base_title_match"]),
                        "artist_match": bool(linked_relation["artist_match"]),
                        "artist_overlap": bool(linked_relation["artist_overlap"]),
                        "version_compatible": bool(linked_relation["version_fields_match"]),
                    },
                    "duration_delta_ms": linked_relation["duration_delta"],
                },
                "candidates": _candidate_summaries(
                    entries,
                    rejected_reason=reason,
                ),
                "selected": None,
                "review_reason": reason,
            }
            return (
                "uncertain_match",
                UNCERTAIN_LOW,
                reason,
                None,
                evidence,
                invalidated_skipped,
            )

    fp_strong: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    fp_conflicts: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    if reference is not None:
        for candidate in available_candidates:
            comparison = fingerprint_comparisons.get(candidate["recording_id"])
            if comparison is None:
                continue
            if (
                comparison["similarity"] < config.duplicate_similarity
                or comparison["coverage"] < config.duplicate_coverage
            ):
                continue
            relation = relations[candidate["recording_id"]]
            if relation["version_fields_match"]:
                fp_strong.append((candidate, relation))
            else:
                fp_conflicts.append((candidate, relation))
    for candidate, relation in fp_strong:
        recording_id = candidate["recording_id"]
        strong[recording_id] = (candidate, relation, "fingerprint_match")
        if not any(
            near_candidate["recording_id"] == recording_id
            for near_candidate, _near_relation in near
        ):
            near.append((candidate, relation))

    if fp_conflicts:
        conflict_relation = fp_conflicts[0][1]
        if not strong:
            reason = "version_conflict"
        else:
            reason = "conflicting_signals"
        entries = list(near)
        for candidate, relation in fp_conflicts:
            if not any(
                near_candidate["recording_id"] == candidate["recording_id"]
                for near_candidate, _near_relation in entries
            ):
                entries.append((candidate, relation))
        evidence = {
            **evidence_base,
            "signals": {
                **evidence_base["signals"],
                "isrc": {
                    "target": target["isrc"],
                    "matched": any(rel["isrc_exact"] for _, rel in entries),
                    "conflict": any(rel["isrc_conflict"] for _, rel in entries),
                },
                "metadata": {
                    "title_match": bool(conflict_relation["title_match"]),
                    "base_title_match": bool(conflict_relation["base_title_match"]),
                    "artist_match": bool(conflict_relation["artist_match"]),
                    "artist_overlap": bool(conflict_relation["artist_overlap"]),
                    "version_compatible": bool(conflict_relation["version_fields_match"]),
                },
                "duration_delta_ms": conflict_relation["duration_delta"],
            },
            "candidates": _candidate_summaries(entries, rejected_reason=reason),
            "selected": None,
            "review_reason": reason,
        }
        return (
            "uncertain_match",
            UNCERTAIN_LOW,
            reason,
            None,
            evidence,
            invalidated_skipped,
        )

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
        reason = (
            "manual_match_invalidated"
            if invalidated_skipped
            else "no_local_candidate"
        )
        evidence = {**evidence_base, "review_reason": None}
        return "missing", CONFIDENCE_NONE, reason, None, evidence, invalidated_skipped

    reason = (
        "insufficient_metadata"
        if insufficient_metadata
        else _uncertain_reason(near, target)
    )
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
    candidate_pool_hash: Optional[str] = None,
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
        reference_fingerprint = selected.get("fingerprint") if selected is not None else None
        fingerprint_algorithm = (
            selected.get("fingerprint_algorithm") if selected is not None else None
        )
        stable_recording_id = recording_id
        stable_file_id = file_id
        db.conn.execute(
            "INSERT INTO yandex_track_matches(connection_id, track_id, status, recording_id, "
            "file_id, stable_recording_id, stable_file_id, match_confidence, match_reason_code, "
            "match_evidence_json, metadata_hash, candidate_pool_hash, reference_fingerprint, "
            "fingerprint_algorithm, last_run_id, revision, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
            (
                connection_id,
                str(item["track_id"]),
                status,
                recording_id,
                file_id,
                stable_recording_id,
                stable_file_id,
                confidence,
                reason_code,
                evidence_json,
                item["metadata_hash"],
                candidate_pool_hash,
                reference_fingerprint,
                fingerprint_algorithm,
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
    reference_fingerprint = (
        selected.get("fingerprint")
        if selected is not None
        else existing["reference_fingerprint"]
    )
    fingerprint_algorithm = (
        selected.get("fingerprint_algorithm")
        if selected is not None
        else existing["fingerprint_algorithm"]
    )
    stable_recording_id = (
        recording_id
        if selected is not None
        else existing["stable_recording_id"]
    )
    stable_file_id = (
        file_id if selected is not None else existing["stable_file_id"]
    )
    db.conn.execute(
        "UPDATE yandex_track_matches SET status=?, recording_id=?, file_id=?, "
        "stable_recording_id=?, stable_file_id=?, match_confidence=?, match_reason_code=?, "
        "match_evidence_json=?, metadata_hash=?, candidate_pool_hash=?, "
        "reference_fingerprint=?, fingerprint_algorithm=?, last_run_id=?, revision=?, "
        "updated_at=? WHERE id=?",
        (
            status,
            recording_id,
            file_id,
            stable_recording_id,
            stable_file_id,
            confidence,
            reason_code,
            evidence_json,
            item["metadata_hash"],
            candidate_pool_hash if candidate_pool_hash is not None else existing["candidate_pool_hash"],
            reference_fingerprint,
            fingerprint_algorithm,
            run_id,
            revision,
            stamp,
            existing["id"],
        ),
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


def _state_for_track(
    db: Any,
    connection_id: str,
    track_id: str,
) -> Optional[Dict[str, Any]]:
    row = db.conn.execute(
        "SELECT * FROM yandex_track_matches WHERE connection_id=? AND track_id=?",
        (connection_id, str(track_id)),
    ).fetchone()
    return dict(row) if row is not None else None


REVIEW_KIND = "yandex_match"
REVIEW_REASON = "yandex_match_review"
REVIEW_NOTE_CONFIDENT = "matching outcome no longer requires review"
REVIEW_NOTE_REMOVED = "favorite is no longer active"


def _review_details(
    connection_id: str,
    item: Dict[str, Any],
    reason: str,
    confidence: str,
    evidence: Dict[str, Any],
) -> str:
    return _canonical_json({
        "review_kind": REVIEW_KIND,
        "connection_id": connection_id,
        "track_id": str(item["track_id"]),
        "sync_item_id": int(item["id"]),
        "reason_code": reason,
        "match_confidence": confidence,
        "evidence": evidence,
    })


def _upsert_yandex_review(
    db: Any,
    *,
    connection_id: str,
    item: Dict[str, Any],
    reason: str,
    confidence: str,
    evidence: Dict[str, Any],
    stamp: str,
) -> str:
    details_json = _review_details(connection_id, item, reason, confidence, evidence)
    artists = _artists_from_item(item)
    artist = ", ".join(artists)
    title = item["title"]
    album = item["album"]
    existing = db.conn.execute(
        "SELECT * FROM review_queue WHERE review_kind=? AND connection_id=? AND track_id=? "
        "AND status IN ('pending', 'queued') ORDER BY id DESC LIMIT 1",
        (REVIEW_KIND, connection_id, str(item["track_id"])),
    ).fetchone()
    if existing is None:
        db.conn.execute(
            "INSERT INTO review_queue(review_kind, sync_item_id, connection_id, track_id, "
            "reason, details_json, status, revision, title, artist, album, created_at) "
            "VALUES(?,?,?,?,?,?,'pending',1,?,?,?,?)",
            (
                REVIEW_KIND,
                int(item["id"]),
                connection_id,
                str(item["track_id"]),
                REVIEW_REASON,
                details_json,
                title,
                artist,
                album,
                stamp,
            ),
        )
        return "created"
    if (
        existing["sync_item_id"] == int(item["id"])
        and existing["title"] == title
        and existing["artist"] == artist
        and existing["album"] == album
        and existing["details_json"] == details_json
    ):
        return "unchanged"
    db.conn.execute(
        "UPDATE review_queue SET sync_item_id=?, title=?, artist=?, album=?, details_json=?, "
        "revision=? WHERE id=? AND status IN ('pending', 'queued')",
        (
            int(item["id"]),
            title,
            artist,
            album,
            details_json,
            int(existing["revision"] or 1) + 1,
            existing["id"],
        ),
    )
    return "updated"


def _resolve_yandex_reviews(
    db: Any,
    *,
    connection_id: str,
    track_id: str,
    stamp: str,
    note: str,
) -> int:
    rows = db.conn.execute(
        "SELECT id, revision FROM review_queue WHERE review_kind=? AND connection_id=? "
        "AND track_id=? AND status='pending' ORDER BY id",
        (REVIEW_KIND, connection_id, str(track_id)),
    ).fetchall()
    resolved = 0
    for row in rows:
        cursor = db.conn.execute(
            "UPDATE review_queue SET status='resolved', resolved_at=?, resolution_note=?, "
            "revision=? WHERE id=? AND status='pending'",
            (stamp, note, int(row["revision"] or 1) + 1, row["id"]),
        )
        if cursor.rowcount == 1:
            resolved += 1
    return resolved


def _state_matches_item_input(state: Dict[str, Any], item: Dict[str, Any]) -> bool:
    evidence = _parse_json(state.get("match_evidence_json"), {})
    if not isinstance(evidence, dict):
        return False
    track = evidence.get("track")
    if not isinstance(track, dict):
        return False
    current_duration = item["duration_ms"]
    if isinstance(current_duration, bool) or not isinstance(current_duration, (int, float)):
        current_duration = None
    else:
        current_duration = int(current_duration)
    expected = {
        "track_id": str(item["track_id"]),
        "title": str(item["title"] or ""),
        "artists": _artists_from_item(item),
        "album": item["album"],
        "album_id": item["album_id"],
        "duration_ms": current_duration,
        "isrc": _normalize_isrc(item["isrc"]),
        "available": bool(item["available"]),
    }
    return all(track.get(key) == value for key, value in expected.items())


def _latest_invalidation_stamp(
    db: Any,
    connection_id: str,
    track_id: str,
) -> Optional[str]:
    row = db.conn.execute(
        "SELECT MAX(created_at) AS stamp FROM yandex_match_invalidations "
        "WHERE connection_id=? AND track_id=?",
        (connection_id, str(track_id)),
    ).fetchone()
    return str(row["stamp"]) if row is not None and row["stamp"] else None


def _reconcile_removed_track(
    db: Any,
    *,
    run_id: str,
    connection_id: str,
    item: Dict[str, Any],
    existing: Optional[Dict[str, Any]],
    stamp: str,
) -> int:
    try:
        _begin_immediate(db)
        if existing is None:
            db.conn.execute(
                "INSERT INTO yandex_track_matches(connection_id, track_id, status, recording_id, "
                "file_id, match_confidence, match_reason_code, match_evidence_json, metadata_hash, "
                "last_run_id, revision, created_at, updated_at) "
                "VALUES(?,?,'removed',?,?,?,?,?,?,?,1,?,?)",
                (
                    connection_id,
                    str(item["track_id"]),
                    item["recording_id"],
                    item["file_id"],
                    item["match_confidence"],
                    item["match_reason_code"],
                    item["match_evidence_json"] or "{}",
                    item["metadata_hash"],
                    run_id,
                    stamp,
                    stamp,
                ),
            )
        else:
            changed = existing["status"] != "removed"
            revision = int(existing["revision"] or 1) + (1 if changed else 0)
            db.conn.execute(
                "UPDATE yandex_track_matches SET status='removed', last_run_id=?, "
                "revision=?, updated_at=? WHERE id=?",
                (run_id, revision, stamp, existing["id"]),
            )
        resolved = _resolve_yandex_reviews(
            db,
            connection_id=connection_id,
            track_id=str(item["track_id"]),
            stamp=stamp,
            note=REVIEW_NOTE_REMOVED,
        )
        db.conn.commit()
        return resolved
    except Exception:
        db.conn.rollback()
        raise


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
    config = DuplicateConfig.from_env()
    pool_hash = _candidate_pool_hash(candidates, config)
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
        state = _state_for_track(db, connection_id, str(item["track_id"]))
        if item["status"] == "removed_from_favorites":
            result["reviews_resolved"] += _reconcile_removed_track(
                db,
                run_id=selected_run_id,
                connection_id=connection_id,
                item=item,
                existing=state,
                stamp=stamp,
            )
            continue
        if item["status"] == "source_unavailable":
            continue
        if (
            state is not None
            and str(state.get("last_run_id") or "") == selected_run_id
            and str(state.get("status") or "") == str(item["status"])
            and item["status"] in ("present", "missing", "uncertain_match")
            and state.get("candidate_pool_hash") == pool_hash
            and _state_matches_item_input(state, item)
        ):
            result["processed"] += 1
            if item["status"] == "present":
                result["present"] += 1
            elif item["status"] == "missing":
                result["missing"] += 1
            else:
                result["uncertain"] += 1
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
            state=state,
            config=config,
        )
        result["processed"] += 1
        result["invalidated_skipped"] += skipped
        evidence_json = _canonical_json(evidence)
        recording_id = selected["recording_id"] if selected is not None else None
        file_id = selected["file_id"] if selected is not None else None
        matched_at = stamp if status == "present" else None
        invalidated_at = (
            item["match_invalidated_at"] or _latest_invalidation_stamp(
                db,
                connection_id,
                str(item["track_id"]),
            )
            if reason == "manual_match_invalidated"
            else None
        )
        review_change = None
        resolved_reviews = 0
        try:
            _begin_immediate(db)
            db.conn.execute(
                "UPDATE sync_item SET status=?, recording_id=?, file_id=?, match_confidence=?, "
                "match_reason_code=?, match_evidence_json=?, matched_at=?, "
                "match_invalidated_at=?, updated_at=? WHERE id=? AND run_id=?",
                (
                    status,
                    recording_id,
                    file_id,
                    confidence,
                    reason,
                    evidence_json,
                    matched_at,
                    invalidated_at,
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
                candidate_pool_hash=pool_hash,
            )
            if status == "uncertain_match":
                review_change = _upsert_yandex_review(
                    db,
                    connection_id=connection_id,
                    item=item,
                    reason=reason,
                    confidence=confidence,
                    evidence=evidence,
                    stamp=stamp,
                )
            else:
                resolved_reviews = _resolve_yandex_reviews(
                    db,
                    connection_id=connection_id,
                    track_id=str(item["track_id"]),
                    stamp=stamp,
                    note=REVIEW_NOTE_CONFIDENT,
                )
            db.conn.commit()
        except Exception:
            db.conn.rollback()
            raise
        if review_change == "created":
            result["reviews_created"] += 1
        elif review_change == "updated":
            result["reviews_updated"] += 1
        result["reviews_resolved"] += resolved_reviews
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


def _latest_succeeded_run_id(db: Any, connection_id: str) -> str:
    row = db.conn.execute(
        "SELECT id FROM sync_run WHERE connection_id=? AND playlist_uuid IS NULL "
        "AND status='succeeded' ORDER BY finished_at DESC, id DESC LIMIT 1",
        (connection_id,),
    ).fetchone()
    if row is None:
        raise ValueError("no succeeded favorites run")
    return str(row["id"])


def _invalidation_target_item(
    db: Any,
    *,
    connection_id: str,
    latest_run_id: str,
    sync_item_id: Optional[int],
    track_id: Optional[str],
) -> Dict[str, Any]:
    if sync_item_id is not None:
        if isinstance(sync_item_id, bool) or not isinstance(sync_item_id, int) or sync_item_id <= 0:
            raise ValueError("invalid sync_item_id")
        row = db.conn.execute(
            "SELECT * FROM sync_item WHERE id=?",
            (sync_item_id,),
        ).fetchone()
        if (
            row is None
            or str(row["run_id"] or "") != latest_run_id
            or row["connection_id"] != connection_id
            or row["playlist_uuid"] is not None
        ):
            raise ValueError("no favorite target found")
    else:
        if not isinstance(track_id, str) or not track_id.strip():
            raise ValueError("no favorite target found")
        row = db.conn.execute(
            "SELECT * FROM sync_item WHERE run_id=? AND connection_id=? AND track_id=? "
            "AND playlist_uuid IS NULL ORDER BY id DESC LIMIT 1",
            (latest_run_id, connection_id, track_id.strip()),
        ).fetchone()
        if row is None:
            raise ValueError("no favorite target found")
    item = dict(row)
    if item["status"] == "removed_from_favorites":
        raise ValueError("target favorite is removed")
    return item


def _invalidation_candidate(
    db: Any,
    item: Dict[str, Any],
    state: Optional[Dict[str, Any]],
    recording_id: Optional[int],
) -> Tuple[int, Optional[int]]:
    if recording_id is None:
        candidate = item["recording_id"]
        if candidate is None and state is not None:
            candidate = state["recording_id"] or state["stable_recording_id"]
        if candidate is None:
            raise ValueError("no match candidate to invalidate")
    else:
        if isinstance(recording_id, bool) or not isinstance(recording_id, int) or recording_id <= 0:
            raise ValueError("invalid recording_id")
        candidate = recording_id
    recording_id = int(candidate)
    exists = db.conn.execute(
        "SELECT id FROM recordings WHERE id=?",
        (recording_id,),
    ).fetchone()
    if exists is None:
        raise ValueError("invalid recording_id")
    file_id = None
    if item["recording_id"] == recording_id and item["file_id"] is not None:
        file_id = int(item["file_id"])
    elif (
        state is not None
        and state["recording_id"] == recording_id
        and state["file_id"] is not None
    ):
        file_id = int(state["file_id"])
    elif (
        state is not None
        and state["stable_recording_id"] == recording_id
        and state["stable_file_id"] is not None
    ):
        file_id = int(state["stable_file_id"])
    else:
        row = db.conn.execute(
            "SELECT id FROM files WHERE recording_id=? "
            "ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, id DESC LIMIT 1",
            (recording_id,),
        ).fetchone()
        if row is not None:
            file_id = int(row["id"])
    return recording_id, file_id


def _write_invalidation(
    db: Any,
    *,
    connection_id: str,
    track_id: str,
    recording_id: int,
    file_id: Optional[int],
    note: Optional[str],
    stamp: str,
) -> bool:
    note_value = str(note).strip() if note is not None else None
    if note_value == "":
        note_value = None
    existing = db.conn.execute(
        "SELECT * FROM yandex_match_invalidations WHERE connection_id=? AND track_id=? "
        "AND recording_id=?",
        (connection_id, track_id, recording_id),
    ).fetchone()
    if existing is None:
        db.conn.execute(
            "INSERT INTO yandex_match_invalidations(connection_id, track_id, recording_id, "
            "file_id, note, created_at) VALUES(?,?,?,?,?,?)",
            (connection_id, track_id, recording_id, file_id, note_value, stamp),
        )
        return True
    changed_file = file_id if file_id is not None else existing["file_id"]
    if changed_file != existing["file_id"] or note_value != existing["note"]:
        db.conn.execute(
            "UPDATE yandex_match_invalidations SET file_id=?, note=? WHERE id=?",
            (changed_file, note_value, existing["id"]),
        )
    return False


def invalidate_favorite_match(
    db: Any,
    *,
    connection_id: str = "default",
    track_id: Optional[str] = None,
    sync_item_id: Optional[int] = None,
    recording_id: Optional[int] = None,
    note: Optional[str] = None,
    now: Optional[str] = None,
) -> Dict[str, Any]:
    connection_id = _validate_connection_id(connection_id)
    latest_run_id = _latest_succeeded_run_id(db, connection_id)
    item = _invalidation_target_item(
        db,
        connection_id=connection_id,
        latest_run_id=latest_run_id,
        sync_item_id=sync_item_id,
        track_id=track_id,
    )
    state = _state_for_track(db, connection_id, str(item["track_id"]))
    rejected_recording_id, rejected_file_id = _invalidation_candidate(
        db,
        item,
        state,
        recording_id,
    )
    stamp = now or now_iso()
    candidates = _load_local_candidates(db)
    config = DuplicateConfig.from_env()
    pool_hash = _candidate_pool_hash(candidates, config)
    try:
        _begin_immediate(db)
        created = _write_invalidation(
            db,
            connection_id=connection_id,
            track_id=str(item["track_id"]),
            recording_id=rejected_recording_id,
            file_id=rejected_file_id,
            note=note,
            stamp=stamp,
        )
        eval_state = dict(state) if state is not None else None
        if state is not None:
            outcome_matches = state["recording_id"] == rejected_recording_id
            stable_matches = state["stable_recording_id"] == rejected_recording_id
            outcome_file_matches = (
                rejected_file_id is not None and state["file_id"] == rejected_file_id
            )
            stable_file_matches = (
                rejected_file_id is not None
                and state["stable_file_id"] == rejected_file_id
            )
            source_matches = (
                outcome_matches
                or stable_matches
                or outcome_file_matches
                or stable_file_matches
            )
            if source_matches:
                clear_stable = stable_matches or stable_file_matches
                db.conn.execute(
                    "UPDATE yandex_track_matches SET reference_fingerprint=NULL, "
                    "fingerprint_algorithm=NULL, "
                    "stable_recording_id=CASE WHEN ? THEN NULL ELSE stable_recording_id END, "
                    "stable_file_id=CASE WHEN ? THEN NULL ELSE stable_file_id END WHERE id=?",
                    (1 if clear_stable else 0, 1 if clear_stable else 0, state["id"]),
                )
                eval_state["reference_fingerprint"] = None
                eval_state["fingerprint_algorithm"] = None
                if outcome_matches:
                    eval_state["recording_id"] = None
                if outcome_file_matches:
                    eval_state["file_id"] = None
                if clear_stable:
                    eval_state["stable_recording_id"] = None
                    eval_state["stable_file_id"] = None
        invalidated_recordings = {
            int(row["recording_id"])
            for row in db.conn.execute(
                "SELECT recording_id FROM yandex_match_invalidations "
                "WHERE connection_id=? AND track_id=?",
                (connection_id, str(item["track_id"])),
            ).fetchall()
        }
        status, confidence, reason, selected, evidence, _skipped = _evaluate_item(
            item,
            candidates,
            invalidated_recordings,
            state=eval_state,
            config=config,
        )
        if status == "missing":
            reason = "manual_match_invalidated"
            confidence = CONFIDENCE_NONE
            evidence["review_reason"] = None
        evidence_json = _canonical_json(evidence)
        selected_recording = selected["recording_id"] if selected is not None else None
        selected_file = selected["file_id"] if selected is not None else None
        db.conn.execute(
            "UPDATE sync_item SET status=?, recording_id=?, file_id=?, match_confidence=?, "
            "match_reason_code=?, match_evidence_json=?, matched_at=?, match_invalidated_at=?, "
            "updated_at=? WHERE id=? AND run_id=?",
            (
                status,
                selected_recording,
                selected_file,
                confidence,
                reason,
                evidence_json,
                stamp if status == "present" else None,
                stamp,
                stamp,
                item["id"],
                latest_run_id,
            ),
        )
        _upsert_track_state(
            db,
            run_id=latest_run_id,
            connection_id=connection_id,
            item=item,
            status=status,
            confidence=confidence,
            reason_code=reason,
            evidence_json=evidence_json,
            selected=selected,
            stamp=stamp,
            candidate_pool_hash=pool_hash,
        )
        if status == "uncertain_match":
            _upsert_yandex_review(
                db,
                connection_id=connection_id,
                item=item,
                reason=reason,
                confidence=confidence,
                evidence=evidence,
                stamp=stamp,
            )
        else:
            _resolve_yandex_reviews(
                db,
                connection_id=connection_id,
                track_id=str(item["track_id"]),
                stamp=stamp,
                note=REVIEW_NOTE_CONFIDENT,
            )
        _refresh_run_counts(db, latest_run_id)
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return {
        "connection_id": connection_id,
        "track_id": str(item["track_id"]),
        "sync_item_id": int(item["id"]),
        "rejected_recording_id": rejected_recording_id,
        "rejected_file_id": rejected_file_id,
        "created_invalidation": created,
        "status": status,
        "match_reason_code": reason,
    }


def _connection_id_from_env() -> str:
    value = os.environ.get("YANDEX_FAVORITES_CONNECTION_ID")
    return value.strip() if isinstance(value, str) and value.strip() else "default"


def _database_path(args: argparse.Namespace) -> Path:
    if args.database_file:
        return Path(args.database_file)
    env_file = os.environ.get("MUSIC_DATABASE_FILE")
    if env_file:
        return Path(env_file)
    directory = args.database_dir or os.environ.get("MUSIC_DATABASE_DIR", "/music/database")
    return Path(directory) / "catalog.sqlite3"


SAFE_CLI_VALUE_ERRORS = {
    "invalid connection_id",
    "no succeeded favorites run",
    "run is not the latest succeeded favorites run",
    "invalid sync_item_id",
    "no favorite target found",
    "target favorite is removed",
    "no match candidate to invalidate",
    "invalid recording_id",
    "invalid arguments",
}


def _safe_cli_message(error: Exception) -> str:
    if isinstance(error, ValueError):
        message = str(error)
        if message in SAFE_CLI_VALUE_ERRORS:
            return message
        return "invalid argument or configuration"
    if isinstance(error, sqlite3.Error):
        return "database operation failed"
    if isinstance(error, OSError):
        return "operation failed"
    return "operation failed"


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("invalid arguments")


def _add_match_cli_args(parser: argparse.ArgumentParser, *, invalidate: bool) -> None:
    parser.add_argument("--connection-id", default=None)
    parser.add_argument("--database-dir", default=None)
    parser.add_argument("--database-file", default=None)
    if invalidate:
        parser.add_argument("--track-id", default=None)
        parser.add_argument("--sync-item-id", type=int, default=None)
        parser.add_argument("--recording-id", type=int, default=None)
        parser.add_argument("--note", default=None)


def main(argv: Optional[List[str]] = None) -> int:
    parser = _SafeArgumentParser(description="Match and review Yandex Music favorites")
    subparsers = parser.add_subparsers(dest="command", required=True)
    match_parser = subparsers.add_parser("match")
    _add_match_cli_args(match_parser, invalidate=False)
    invalidate_parser = subparsers.add_parser("invalidate")
    _add_match_cli_args(invalidate_parser, invalidate=True)
    db = None
    try:
        args = parser.parse_args(argv)
        connection_id = (
            args.connection_id
            if args.connection_id is not None
            else _connection_id_from_env()
        )
        db = CatalogDB(_database_path(args))
        if args.command == "match":
            result = match_favorites(db, connection_id=connection_id)
        else:
            result = invalidate_favorite_match(
                db,
                connection_id=connection_id,
                track_id=args.track_id,
                sync_item_id=args.sync_item_id,
                recording_id=args.recording_id,
                note=args.note,
            )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except ValueError as error:
        print(f"error: {_safe_cli_message(error)}", file=sys.stderr)
        return 2
    except Exception as error:
        print(f"error: {_safe_cli_message(error)}", file=sys.stderr)
        return 1
    finally:
        if db is not None:
            db.close()


if __name__ == "__main__":
    sys.exit(main())
