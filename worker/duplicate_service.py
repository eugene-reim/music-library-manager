import json
import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np


@dataclass(frozen=True)
class DuplicateConfig:
    max_offset: int = 160
    coarse_step: int = 4
    min_length_ratio: float = 0.64
    coarse_similarity: float = 0.72
    min_overlap_ratio: float = 0.65
    min_overlap_frames: int = 100
    coverage_penalty: float = 0.075
    similar_audio_similarity: float = 0.80
    duplicate_similarity: float = 0.90
    duplicate_coverage: float = 0.95

    @classmethod
    def from_env(cls, environ=None):
        env = os.environ if environ is None else environ
        defaults = cls()

        def integer(name, default, minimum=1):
            raw = env.get(name)
            if raw is None or str(raw).strip() == "":
                return default
            try:
                value = int(str(raw).strip())
            except ValueError as error:
                raise ValueError(f"{name} must be an integer") from error
            if value < minimum:
                raise ValueError(f"{name} must be >= {minimum}")
            return value

        def ratio(name, default, maximum=1.0, minimum=0.0):
            raw = env.get(name)
            if raw is None or str(raw).strip() == "":
                return default
            try:
                value = float(str(raw).strip())
            except ValueError as error:
                raise ValueError(f"{name} must be a number") from error
            if not (minimum <= value <= maximum):
                raise ValueError(f"{name} must be between {minimum} and {maximum}")
            return value

        return cls(
            max_offset=integer("MUSIC_DUPLICATE_MAX_OFFSET", defaults.max_offset),
            coarse_step=integer("MUSIC_DUPLICATE_COARSE_STEP", defaults.coarse_step),
            min_length_ratio=ratio("MUSIC_DUPLICATE_MIN_LENGTH_RATIO", defaults.min_length_ratio),
            coarse_similarity=ratio("MUSIC_DUPLICATE_COARSE_SIMILARITY", defaults.coarse_similarity),
            min_overlap_ratio=ratio("MUSIC_DUPLICATE_MIN_OVERLAP_RATIO", defaults.min_overlap_ratio),
            min_overlap_frames=integer("MUSIC_DUPLICATE_MIN_OVERLAP_FRAMES", defaults.min_overlap_frames),
            coverage_penalty=ratio("MUSIC_DUPLICATE_COVERAGE_PENALTY", defaults.coverage_penalty),
            similar_audio_similarity=ratio(
                "MUSIC_DUPLICATE_SIMILAR_AUDIO_SIMILARITY",
                defaults.similar_audio_similarity,
            ),
            duplicate_similarity=ratio("MUSIC_DUPLICATE_SIMILARITY", defaults.duplicate_similarity),
            duplicate_coverage=ratio("MUSIC_DUPLICATE_COVERAGE", defaults.duplicate_coverage),
        )


def compare_fingerprints(left, right, config=None, max_offset=None, coarse_step=None):
    config = config or DuplicateConfig()
    if max_offset is None:
        max_offset = config.max_offset
    if coarse_step is None:
        coarse_step = config.coarse_step
    if max_offset < 1 or coarse_step < 1:
        raise ValueError("max_offset and coarse_step must be positive")
    if len(left) == 0 or len(right) == 0:
        return None
    if min(len(left), len(right)) / max(len(left), len(right)) < config.min_length_ratio:
        return None
    best = None
    for offset in range(-max_offset, max_offset + 1):
        start = max(0, -offset)
        end = min(len(left), len(right) - offset)
        length = end - start
        if length < max(config.min_overlap_frames, config.min_overlap_ratio * min(len(left), len(right))):
            continue
        similarity = 1.0 - float(
            np.bitwise_count(left[start:end:5] ^ right[start + offset:end + offset:5]).mean()
        ) / 32.0
        candidate = (similarity, -abs(offset))
        if best is None or candidate > best[0]:
            best = (candidate, offset)
    if best is None or best[0][0] < config.coarse_similarity:
        return None
    coarse_offset = best[1]
    final = None
    for offset in range(coarse_offset - coarse_step, coarse_offset + coarse_step + 1):
        start = max(0, -offset)
        end = min(len(left), len(right) - offset)
        length = end - start
        if length < max(config.min_overlap_frames, config.min_overlap_ratio * min(len(left), len(right))):
            continue
        similarity = 1.0 - float(
            np.bitwise_count(left[start:end] ^ right[start + offset:end + offset]).mean()
        ) / 32.0
        coverage = length / max(len(left), len(right))
        score = similarity - config.coverage_penalty * (1.0 - coverage)
        if final is None or score > final[0]:
            final = (score, similarity, coverage, offset, length)
    if final is None:
        return None
    return {
        "score": final[0],
        "similarity": final[1],
        "coverage": final[2],
        "offset_frames": final[3],
        "overlap_frames": final[4],
    }


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm_title(value):
    text = unicodedata.normalize("NFKC", value or "").casefold().replace("ё", "е")
    text = text.replace("\u2013", "-").replace("\u2014", "-")
    return " ".join(re.findall(r"[^\W_]+", text, flags=re.UNICODE))


def _row_value(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _parse_flags(value):
    if isinstance(value, list):
        return sorted(set(value))
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return sorted(set(parsed)) if isinstance(parsed, list) else []


def _matched_file_details(row):
    return {
        "file_id": _row_value(row, "id", _row_value(row, "file_id")),
        "recording_id": _row_value(row, "recording_id"),
        "path": _row_value(row, "path"),
        "title": _row_value(row, "title"),
        "version_key": _row_value(row, "version_key"),
        "version_type": _row_value(row, "version_type"),
        "version_flags": _parse_flags(_row_value(row, "version_flags")),
        "duration": _row_value(row, "duration"),
        "sha256": _row_value(row, "sha256"),
        "quality_label": _row_value(row, "quality_label"),
        "status": _row_value(row, "status", "active"),
    }


def _thresholds(config):
    return {
        "max_offset": config.max_offset,
        "coarse_step": config.coarse_step,
        "similar_audio_similarity": config.similar_audio_similarity,
        "duplicate_similarity": config.duplicate_similarity,
        "duplicate_coverage": config.duplicate_coverage,
    }


def find_exact_duplicate(db, sha256):
    row = db.conn.execute(
        """SELECT f.id, f.recording_id, f.path, f.sha256, f.status, f.quality_label,
                  f.duration, r.title, r.version_key, r.version_type, r.version_flags
           FROM files f LEFT JOIN recordings r ON r.id=f.recording_id
           WHERE f.sha256=?
           ORDER BY CASE f.status WHEN 'active' THEN 0 ELSE 1 END, f.id
           LIMIT 1""",
        (sha256,),
    ).fetchone()
    return _matched_file_details(row) if row else None


def exact_duplicate_result(db, sha256, incoming, checked_at=None):
    matched = find_exact_duplicate(db, sha256)
    if matched is None:
        return None
    return {
        "decision": "duplicate_exact",
        "reason": "same_sha256",
        "checked_at": checked_at or _utc_now(),
        "incoming": incoming,
        "matched_file": matched,
        "similarity": None,
        "coverage": None,
        "offset_frames": None,
        "overlap_frames": None,
        "score": None,
        "same_version": bool(
            incoming.get("version_key") and incoming.get("version_key") == matched.get("version_key")
        ),
    }


def _no_match_result(incoming, config, checked_at):
    return {
        "decision": "no_match",
        "reason": "no_candidate",
        "checked_at": checked_at,
        "incoming": incoming,
        "matched_file": None,
        "similarity": None,
        "coverage": None,
        "offset_frames": None,
        "overlap_frames": None,
        "score": None,
        "same_version": None,
        "thresholds": _thresholds(config),
    }


def evaluate_duplicate(db, fingerprint_array, version_key, title, incoming, config=None, checked_at=None):
    config = config or DuplicateConfig.from_env()
    checked_at = checked_at or _utc_now()
    keys = (
        "id",
        "path",
        "version_key",
        "title",
        "recording_id",
        "version_type",
        "version_flags",
        "duration",
        "sha256",
        "quality_label",
    )
    best = None
    for existing in db.active_fingerprints():
        comparison = compare_fingerprints(fingerprint_array, existing["array"], config=config)
        if comparison and (best is None or comparison["score"] > best["score"]):
            best = {**comparison, **{key: existing[key] for key in keys}}
    if best is None:
        return _no_match_result(incoming, config, checked_at)
    eligible = best["similarity"] >= config.similar_audio_similarity and (
        _norm_title(title) == _norm_title(best["title"])
        or version_key == best["version_key"]
        or best["similarity"] >= config.duplicate_similarity
    )
    if not eligible:
        return _no_match_result(incoming, config, checked_at)
    same_version = best["version_key"] == version_key
    high_similarity = (
        best["similarity"] >= config.duplicate_similarity
        and best["coverage"] >= config.duplicate_coverage
    )
    if high_similarity and same_version:
        decision, reason = "duplicate_acoustic", "same_version_duplicate"
    elif high_similarity:
        decision, reason = "review_similar_version", "similar_different_version"
    else:
        decision, reason = "review_possible_duplicate", "possible_duplicate"
    return {
        "decision": decision,
        "reason": reason,
        "checked_at": checked_at,
        "incoming": incoming,
        "matched_file": _matched_file_details(best),
        "similarity": best["similarity"],
        "coverage": best["coverage"],
        "offset_frames": best["offset_frames"],
        "overlap_frames": best["overlap_frames"],
        "score": best["score"],
        "same_version": same_version,
        "thresholds": _thresholds(config),
    }


def record_duplicate_result(db, result, source="import"):
    from duplicate_store import record_duplicate_check, update_duplicate_check

    if source == "recompute":
        incoming = result.get("incoming") or {}
        matched = result.get("matched_file") or {}
        existing = db.conn.execute(
            "SELECT id FROM duplicate_checks "
            "WHERE source='recompute' AND decision=? AND incoming_sha256=? "
            "AND incoming_path=? AND matched_file_id=? ORDER BY id LIMIT 1",
            (
                result["decision"],
                incoming.get("sha256"),
                incoming.get("source_path") or incoming.get("path"),
                matched.get("file_id"),
            ),
        ).fetchone()
        if existing is not None:
            check_id = existing[0]
            result["check_id"] = check_id
            update_duplicate_check(db, check_id, result, source=source)
            return check_id
    check_id = record_duplicate_check(db, result, source=source)
    result["check_id"] = check_id
    update_duplicate_check(db, check_id, result, source=source)
    return check_id


def _incoming_for_existing(row):
    return {
        "file_id": row["id"],
        "recording_id": row["recording_id"],
        "title": row["title"],
        "artist": None,
        "album": None,
        "base_title": None,
        "version_type": row["version_type"],
        "version_flags": _parse_flags(row.get("version_flags")),
        "version_key": row["version_key"],
        "duration": row["duration"],
        "sha256": row["sha256"],
        "source_path": row["path"],
    }


def recompute_duplicates(db, config=None, checked_at=None):
    config = config or DuplicateConfig.from_env()
    checked_at = checked_at or _utc_now()
    active = db.active_fingerprints()
    keys = (
        "id",
        "path",
        "version_key",
        "title",
        "recording_id",
        "version_type",
        "version_flags",
        "duration",
        "sha256",
        "quality_label",
    )
    results = []
    for index, row in enumerate(active):
        best = None
        for earlier in active[:index]:
            comparison = compare_fingerprints(row["array"], earlier["array"], config=config)
            if comparison and (best is None or comparison["score"] > best["score"]):
                best = {**comparison, **{key: earlier[key] for key in keys}}
        if best is None:
            continue
        eligible = best["similarity"] >= config.similar_audio_similarity and (
            _norm_title(row["title"]) == _norm_title(best["title"])
            or row["version_key"] == best["version_key"]
            or best["similarity"] >= config.duplicate_similarity
        )
        if not eligible:
            continue
        same_version = best["version_key"] == row["version_key"]
        high_similarity = (
            best["similarity"] >= config.duplicate_similarity
            and best["coverage"] >= config.duplicate_coverage
        )
        if high_similarity and same_version:
            decision, reason = "duplicate_acoustic", "same_version_duplicate"
        elif high_similarity:
            decision, reason = "review_similar_version", "similar_different_version"
        else:
            decision, reason = "review_possible_duplicate", "possible_duplicate"
        result = {
            "decision": decision,
            "reason": reason,
            "checked_at": checked_at,
            "incoming": _incoming_for_existing(row),
            "matched_file": _matched_file_details(best),
            "similarity": best["similarity"],
            "coverage": best["coverage"],
            "offset_frames": best["offset_frames"],
            "overlap_frames": best["overlap_frames"],
            "score": best["score"],
            "same_version": same_version,
            "thresholds": _thresholds(config),
        }
        record_duplicate_result(db, result, source="recompute")
        results.append(result)
    return results
