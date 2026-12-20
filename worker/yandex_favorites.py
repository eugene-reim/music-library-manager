import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from uuid import uuid4

from catalog_core import CatalogDB, now_iso
from yandex_music_client import (
    Token,
    Track,
    UrllibTransport,
    YandexAuthError,
    YandexMusicClient,
    YandexMusicError,
    YandexProtocolError,
    YandexRateLimitError,
    YandexUnavailableError,
    load_token,
)


class FavoritesSyncError(Exception):
    pass


class FavoritesSyncInProgress(FavoritesSyncError):
    pass


class FavoritesRunLost(FavoritesSyncError):
    pass


CONNECTION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
TRIGGER_TYPES = {"manual", "scheduled"}
DEFAULT_STALE_SECONDS = 1800
DEFAULT_INTERVAL_SECONDS = 3600


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _stale_seconds_from_env() -> int:
    return _env_positive_int("YANDEX_FAVORITES_RUN_STALE_SECONDS", DEFAULT_STALE_SECONDS)


def _interval_seconds_from_env() -> int:
    return _env_positive_int("YANDEX_FAVORITES_SYNC_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS)


def _connection_id_from_env() -> str:
    value = os.environ.get("YANDEX_FAVORITES_CONNECTION_ID")
    return value.strip() if isinstance(value, str) and value.strip() else "default"


def _validate_connection_id(connection_id: str) -> str:
    if not isinstance(connection_id, str):
        raise ValueError("invalid connection_id")
    value = connection_id.strip()
    if not CONNECTION_ID_PATTERN.fullmatch(value):
        raise ValueError("invalid connection_id")
    return value


def _validate_trigger_type(trigger_type: str) -> str:
    if trigger_type not in TRIGGER_TYPES:
        raise ValueError("invalid trigger_type")
    return trigger_type


def _parse_iso_epoch(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _metadata_for_track(track: Track) -> Dict[str, Any]:
    artists = [str(name) for name in (track.artists or ()) if str(name).strip()]
    duration_ms = int(track.duration_ms) if isinstance(track.duration_ms, int) and not isinstance(track.duration_ms, bool) else None
    return {
        "title": str(track.title or ""),
        "artists": artists,
        "album": track.album if track.album is not None else None,
        "duration_ms": duration_ms,
        "album_id": track.album_id if track.album_id is not None else None,
        "isrc": track.isrc if track.isrc else None,
        "available": bool(track.available),
    }


def _metadata_hash(metadata: Dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(metadata).encode("utf-8")).hexdigest()


def normalize_favorites(tracks: Sequence[Track]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen = set()
    for track in tracks:
        track_id = str(track.track_id or "").strip()
        if not track_id or track_id in seen:
            continue
        seen.add(track_id)
        metadata = _metadata_for_track(track)
        items.append({
            "track_id": track_id,
            "position": len(items),
            "metadata": metadata,
            "metadata_hash": _metadata_hash(metadata),
        })
    return items


def snapshot_hash(items: Sequence[Dict[str, Any]]) -> str:
    payload = [
        {
            "track_id": item["track_id"],
            "position": item["position"],
            "metadata_hash": item["metadata_hash"],
        }
        for item in items
    ]
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _summary(track_id: str, metadata: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "track_id": track_id,
        "title": metadata.get("title", ""),
        "artists": list(metadata.get("artists") or []),
        "album": metadata.get("album"),
        "album_id": metadata.get("album_id"),
        "duration_ms": metadata.get("duration_ms"),
        "available": bool(metadata.get("available", True)),
        "isrc": metadata.get("isrc"),
    }


def _metadata_from_row(row: sqlite3.Row) -> Dict[str, Any]:
    try:
        artists = json.loads(row["artists_json"] or "[]")
    except (TypeError, ValueError):
        artists = []
    return {
        "title": row["title"] or "",
        "artists": [str(name) for name in artists] if isinstance(artists, list) else [],
        "album": row["album"],
        "duration_ms": row["duration_ms"],
        "album_id": row["album_id"],
        "isrc": row["isrc"],
        "available": bool(row["available"]),
    }


def _summary_from_row(row: sqlite3.Row) -> Dict[str, Any]:
    return _summary(row["track_id"], _metadata_from_row(row))


def _error_code(error: Exception) -> str:
    if isinstance(error, YandexAuthError):
        return "auth_error"
    if isinstance(error, YandexRateLimitError):
        return "rate_limited"
    if isinstance(error, YandexUnavailableError):
        return "upstream_unavailable"
    if isinstance(error, YandexProtocolError):
        return "protocol_error"
    return "fetch_failed"


ERROR_SUMMARIES = {
    "auth_error": "Yandex Music authorization failed during favorites refresh.",
    "rate_limited": "Yandex Music rate limit reached during favorites refresh.",
    "upstream_unavailable": "Yandex Music service is temporarily unavailable during favorites refresh.",
    "protocol_error": "Yandex Music returned an invalid favorites response.",
    "fetch_failed": "Favorites refresh failed.",
    "snapshot_write_failed": "Favorites snapshot could not be stored.",
    "interrupted": "Favorites refresh was interrupted before completion.",
}


def _safe_fetch_error(error: Exception, code: str) -> Exception:
    summary = ERROR_SUMMARIES.get(code, ERROR_SUMMARIES["fetch_failed"])
    if isinstance(error, YandexRateLimitError):
        return YandexRateLimitError(summary, retry_after=getattr(error, "retry_after", None))
    if isinstance(error, YandexUnavailableError):
        return YandexUnavailableError(summary, retry_after=getattr(error, "retry_after", None))
    try:
        return type(error)(summary)
    except Exception:
        return RuntimeError(summary)


def _begin_immediate(db: Any) -> None:
    if db.conn.in_transaction:
        db.conn.commit()
    db.conn.execute("BEGIN IMMEDIATE")


def _mark_run_failed(db: Any, run_id: str, error_code: str, now: str) -> None:
    summary = ERROR_SUMMARIES.get(error_code, ERROR_SUMMARIES["fetch_failed"])
    try:
        _begin_immediate(db)
        db.conn.execute(
            "UPDATE sync_run SET status='failed', finished_at=?, heartbeat_at=?, error_code=?, "
            "error_summary=? WHERE id=? AND status='running'",
            (now, now, error_code, summary, run_id),
        )
        db.conn.commit()
    except sqlite3.Error:
        db.conn.rollback()


def _active_favorites_rows(conn: sqlite3.Connection, run_id: str) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sync_item WHERE run_id=? AND status<>'removed_from_favorites' "
        "ORDER BY COALESCE(position, 0), id",
        (run_id,),
    ).fetchall()


def _first_seen_history(conn: sqlite3.Connection, connection_id: str) -> Dict[str, str]:
    rows = conn.execute(
        "SELECT track_id, MIN(first_seen_at) AS first_seen_at FROM sync_item "
        "WHERE connection_id=? AND playlist_uuid IS NULL AND first_seen_at IS NOT NULL "
        "GROUP BY track_id",
        (connection_id,),
    ).fetchall()
    return {str(row["track_id"]): str(row["first_seen_at"]) for row in rows}


def _removed_favorites_ids(conn: sqlite3.Connection, connection_id: str) -> set:
    rows = conn.execute(
        "SELECT DISTINCT track_id FROM sync_item "
        "WHERE connection_id=? AND playlist_uuid IS NULL AND status='removed_from_favorites'",
        (connection_id,),
    ).fetchall()
    return {str(row["track_id"]) for row in rows}


def _insert_favorite_item(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    connection_id: str,
    track_id: str,
    status: str,
    metadata: Dict[str, Any],
    metadata_hash: str,
    position: Optional[int],
    recording_id: Optional[int],
    file_id: Optional[int],
    first_seen_at: Optional[str],
    last_seen_at: Optional[str],
    removed_at: Optional[str],
    stamp: str,
    match_confidence: Optional[str] = None,
    match_reason_code: Optional[str] = None,
    match_evidence_json: str = "{}",
    matched_at: Optional[str] = None,
    match_invalidated_at: Optional[str] = None,
) -> None:
    conn.execute(
        """INSERT INTO sync_item(
               run_id, connection_id, playlist_uuid, track_id, recording_id, file_id,
               status, title, artists_json, album, duration_ms, album_id, isrc,
               position, available, first_seen_at, last_seen_at, removed_at,
               metadata_hash, created_at, updated_at, match_confidence,
               match_reason_code, match_evidence_json, matched_at, match_invalidated_at
           ) VALUES(
               :run_id, :connection_id, NULL, :track_id, :recording_id, :file_id,
               :status, :title, :artists_json, :album, :duration_ms, :album_id, :isrc,
               :position, :available, :first_seen_at, :last_seen_at, :removed_at,
               :metadata_hash, :created_at, :updated_at, :match_confidence,
               :match_reason_code, :match_evidence_json, :matched_at, :match_invalidated_at
           )""",
        {
            "run_id": run_id,
            "connection_id": connection_id,
            "track_id": track_id,
            "recording_id": recording_id,
            "file_id": file_id,
            "status": status,
            "title": metadata.get("title", ""),
            "artists_json": _canonical_json(list(metadata.get("artists") or [])),
            "album": metadata.get("album"),
            "duration_ms": metadata.get("duration_ms"),
            "album_id": metadata.get("album_id"),
            "isrc": metadata.get("isrc"),
            "position": position,
            "available": 1 if metadata.get("available") else 0,
            "first_seen_at": first_seen_at,
            "last_seen_at": last_seen_at,
            "removed_at": removed_at,
            "metadata_hash": metadata_hash,
            "created_at": stamp,
            "updated_at": stamp,
            "match_confidence": match_confidence,
            "match_reason_code": match_reason_code,
            "match_evidence_json": match_evidence_json,
            "matched_at": matched_at,
            "match_invalidated_at": match_invalidated_at,
        },
    )


def latest_favorites_run(
    db: Any,
    connection_id: str = "default",
    *,
    status: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    connection_id = _validate_connection_id(connection_id)
    query = "SELECT * FROM sync_run WHERE connection_id=? AND playlist_uuid IS NULL"
    params: List[Any] = [connection_id]
    if status is not None:
        query += " AND status=?"
        params.append(status)
    query += " ORDER BY finished_at DESC, id DESC LIMIT 1"
    row = db.conn.execute(query, params).fetchone()
    if row is None:
        return None
    item = dict(row)
    try:
        item["diff"] = json.loads(item.get("diff_json") or "{}")
    except (TypeError, ValueError):
        item["diff"] = {}
    return item


def favorites_due(
    db: Any,
    *,
    connection_id: str = "default",
    interval_seconds: int,
    now_epoch: Optional[float] = None,
) -> bool:
    connection_id = _validate_connection_id(connection_id)
    if isinstance(interval_seconds, bool) or int(interval_seconds) <= 0:
        raise ValueError("interval_seconds must be positive")
    now_value = time.time() if now_epoch is None else float(now_epoch)
    row = db.conn.execute(
        "SELECT finished_at, started_at FROM sync_run "
        "WHERE connection_id=? AND playlist_uuid IS NULL "
        "AND status IN ('succeeded', 'failed', 'cancelled') "
        "ORDER BY COALESCE(finished_at, started_at) DESC, id DESC LIMIT 1",
        (connection_id,),
    ).fetchone()
    if row is None:
        return True
    timestamp = _parse_iso_epoch(row["finished_at"] or row["started_at"])
    if timestamp is None:
        return True
    return now_value - timestamp >= int(interval_seconds)


def refresh_run_heartbeat(db: Any, run_id: str, *, now: Optional[str] = None) -> bool:
    stamp = now or now_iso()
    try:
        _begin_immediate(db)
        cursor = db.conn.execute(
            "UPDATE sync_run SET heartbeat_at=? WHERE id=? AND status='running'",
            (stamp, run_id),
        )
        db.conn.commit()
        return cursor.rowcount == 1
    except sqlite3.Error:
        db.conn.rollback()
        raise


def recover_stale_favorites_runs(
    db: Any,
    *,
    now: Optional[str] = None,
    stale_seconds: Optional[int] = None,
    connection_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    stamp = now or now_iso()
    threshold = _stale_seconds_from_env() if stale_seconds is None else int(stale_seconds)
    if threshold < 0:
        raise ValueError("stale_seconds must not be negative")
    now_epoch = _parse_iso_epoch(stamp)
    if now_epoch is None:
        raise ValueError("invalid now timestamp")
    connection = _validate_connection_id(connection_id) if connection_id is not None else None
    results: List[Dict[str, Any]] = []
    try:
        _begin_immediate(db)
        query = "SELECT * FROM sync_run WHERE playlist_uuid IS NULL AND status='running'"
        params: List[Any] = []
        if connection is not None:
            query += " AND connection_id=?"
            params.append(connection)
        rows = db.conn.execute(query, params).fetchall()
        summary = ERROR_SUMMARIES["interrupted"]
        for row in rows:
            last_epoch = _parse_iso_epoch(row["heartbeat_at"] or row["started_at"])
            if last_epoch is not None and now_epoch - last_epoch < threshold:
                continue
            cursor = db.conn.execute(
                "UPDATE sync_run SET status='failed', finished_at=?, heartbeat_at=?, "
                "error_code='interrupted', error_summary=? WHERE id=? AND status='running'",
                (stamp, stamp, summary, row["id"]),
            )
            if cursor.rowcount == 1:
                results.append({
                    "run_id": row["id"],
                    "connection_id": row["connection_id"],
                    "status": "failed",
                    "error_code": "interrupted",
                    "error_summary": summary,
                })
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return results


def refresh_favorites(
    db: Any,
    client: Any,
    *,
    connection_id: str = "default",
    trigger_type: str = "manual",
    now: Optional[str] = None,
    stale_seconds: Optional[int] = None,
    clock: Optional[Callable[[], float]] = None,
) -> Dict[str, Any]:
    connection_id = _validate_connection_id(connection_id)
    trigger_type = _validate_trigger_type(trigger_type)
    started_stamp = _timestamp(now, clock)
    recover_stale_favorites_runs(
        db,
        now=started_stamp,
        stale_seconds=stale_seconds,
        connection_id=connection_id,
    )
    run_id = f"sync_{uuid4().hex}"
    try:
        _begin_immediate(db)
        active = db.conn.execute(
            "SELECT id FROM sync_run WHERE connection_id=? AND playlist_uuid IS NULL "
            "AND status='running' LIMIT 1",
            (connection_id,),
        ).fetchone()
        if active is not None:
            db.conn.rollback()
            raise FavoritesSyncInProgress("favorites refresh already in progress")
        db.conn.execute(
            "INSERT INTO sync_run(id, connection_id, playlist_uuid, status, started_at, "
            "heartbeat_at, created_at, trigger_type, diff_json) "
            "VALUES(?, ?, NULL, 'running', ?, ?, ?, ?, '{}')",
            (run_id, connection_id, started_stamp, started_stamp, started_stamp, trigger_type),
        )
        db.conn.commit()
    except FavoritesSyncInProgress:
        raise
    except sqlite3.IntegrityError as error:
        db.conn.rollback()
        raise FavoritesSyncInProgress("favorites refresh already in progress") from error
    except Exception:
        db.conn.rollback()
        raise

    if not refresh_run_heartbeat(db, run_id, now=started_stamp):
        raise FavoritesRunLost("favorites run is no longer running")
    try:
        tracks = client.fetch_favorite_tracks()
    except Exception as error:
        failed_stamp = _timestamp(now, clock)
        code = _error_code(error)
        _mark_run_failed(db, run_id, code, failed_stamp)
        raise _safe_fetch_error(error, code) from None
    current_stamp = _timestamp(now, clock)
    if not refresh_run_heartbeat(db, run_id, now=current_stamp):
        raise FavoritesRunLost("favorites run is no longer running")

    try:
        _begin_immediate(db)
        cursor = db.conn.execute(
            "UPDATE sync_run SET heartbeat_at=? WHERE id=? AND status='running'",
            (current_stamp, run_id),
        )
        if cursor.rowcount != 1:
            raise FavoritesRunLost("favorites run is no longer running")
        previous_run = db.conn.execute(
            "SELECT id FROM sync_run WHERE connection_id=? AND playlist_uuid IS NULL "
            "AND status='succeeded' AND id<>? ORDER BY finished_at DESC, id DESC LIMIT 1",
            (connection_id, run_id),
        ).fetchone()
        previous_rows = (
            _active_favorites_rows(db.conn, previous_run["id"])
            if previous_run is not None
            else []
        )
        previous_by_id = {str(row["track_id"]): row for row in previous_rows}
        first_seen_history = _first_seen_history(db.conn, connection_id)
        removed_history = _removed_favorites_ids(db.conn, connection_id)
        items = normalize_favorites(tracks)
        current_ids = {item["track_id"] for item in items}
        added_entries: List[Dict[str, Any]] = []
        removed_entries: List[Dict[str, Any]] = []
        re_added: List[str] = []
        renamed: List[Dict[str, Any]] = []
        active_statuses: List[str] = []

        for item in items:
            track_id = item["track_id"]
            metadata = item["metadata"]
            metadata_hash = item["metadata_hash"]
            previous_row = previous_by_id.get(track_id)
            match_confidence = None
            match_reason_code = None
            match_evidence_json = "{}"
            matched_at = None
            match_invalidated_at = None
            if previous_row is None:
                status = "missing"
                recording_id = None
                file_id = None
                first_seen_at = first_seen_history.get(track_id) or current_stamp
                added_entries.append(_summary(track_id, metadata))
                if track_id in removed_history:
                    re_added.append(track_id)
            else:
                status = str(previous_row["status"])
                recording_id = previous_row["recording_id"]
                file_id = previous_row["file_id"]
                match_confidence = previous_row["match_confidence"]
                match_reason_code = previous_row["match_reason_code"]
                match_evidence_json = previous_row["match_evidence_json"] or "{}"
                matched_at = previous_row["matched_at"]
                match_invalidated_at = previous_row["match_invalidated_at"]
                first_seen_at = (
                    previous_row["first_seen_at"]
                    or first_seen_history.get(track_id)
                    or current_stamp
                )
                previous_hash = previous_row["metadata_hash"] or _metadata_hash(
                    _metadata_from_row(previous_row)
                )
                if previous_hash != metadata_hash:
                    renamed.append({
                        "track_id": track_id,
                        "before": _summary_from_row(previous_row),
                        "after": _summary(track_id, metadata),
                    })
            active_statuses.append(status)
            _insert_favorite_item(
                db.conn,
                run_id=run_id,
                connection_id=connection_id,
                track_id=track_id,
                status=status,
                metadata=metadata,
                metadata_hash=metadata_hash,
                position=item["position"],
                recording_id=recording_id,
                file_id=file_id,
                first_seen_at=first_seen_at,
                last_seen_at=current_stamp,
                removed_at=None,
                stamp=current_stamp,
                match_confidence=match_confidence,
                match_reason_code=match_reason_code,
                match_evidence_json=match_evidence_json,
                matched_at=matched_at,
                match_invalidated_at=match_invalidated_at,
            )

        for previous_row in previous_rows:
            track_id = str(previous_row["track_id"])
            if track_id in current_ids:
                continue
            metadata = _metadata_from_row(previous_row)
            metadata_hash = previous_row["metadata_hash"] or _metadata_hash(metadata)
            removed_entries.append(_summary(track_id, metadata))
            _insert_favorite_item(
                db.conn,
                run_id=run_id,
                connection_id=connection_id,
                track_id=track_id,
                status="removed_from_favorites",
                metadata=metadata,
                metadata_hash=metadata_hash,
                position=previous_row["position"],
                recording_id=previous_row["recording_id"],
                file_id=previous_row["file_id"],
                first_seen_at=previous_row["first_seen_at"],
                last_seen_at=previous_row["last_seen_at"],
                removed_at=current_stamp,
                stamp=current_stamp,
                match_confidence=previous_row["match_confidence"],
                match_reason_code=previous_row["match_reason_code"],
                match_evidence_json=previous_row["match_evidence_json"] or "{}",
                matched_at=previous_row["matched_at"],
                match_invalidated_at=previous_row["match_invalidated_at"],
            )

        counts = {
            "added": len(added_entries),
            "removed": len(removed_entries),
            "re_added": len(re_added),
            "renamed": len(renamed),
            "active": len(items),
            "matched": sum(1 for status in active_statuses if status == "present"),
            "missing": sum(1 for status in active_statuses if status == "missing"),
            "uncertain": sum(1 for status in active_statuses if status == "uncertain_match"),
        }
        snapshot_value = snapshot_hash(items)
        report = {
            "run_id": run_id,
            "connection_id": connection_id,
            "trigger_type": trigger_type,
            "status": "succeeded",
            "snapshot_hash": snapshot_value,
            "counts": counts,
            "added": added_entries,
            "removed": removed_entries,
            "re_added": re_added,
            "renamed": renamed,
        }
        cursor = db.conn.execute(
            "UPDATE sync_run SET status='succeeded', finished_at=?, heartbeat_at=?, "
            "added_count=?, removed_count=?, moved_count=0, matched_count=?, "
            "missing_count=?, uncertain_count=?, error_code=NULL, error_summary=NULL, "
            "snapshot_hash=?, diff_json=? WHERE id=? AND status='running'",
            (
                current_stamp,
                current_stamp,
                counts["added"],
                counts["removed"],
                counts["matched"],
                counts["missing"],
                counts["uncertain"],
                snapshot_value,
                _canonical_json(report),
                run_id,
            ),
        )
        if cursor.rowcount != 1:
            raise FavoritesRunLost("favorites run is no longer running")
        db.conn.commit()
        return report
    except FavoritesRunLost:
        db.conn.rollback()
        raise
    except Exception:
        db.conn.rollback()
        _mark_run_failed(db, run_id, "snapshot_write_failed", current_stamp)
        raise


def _iso_from_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(timespec="seconds")


def _timestamp(now: Optional[str], clock: Optional[Callable[[], float]]) -> str:
    if now:
        return now
    if clock is not None:
        return _iso_from_epoch(clock())
    return now_iso()


def _resolve_loop_interval(value: Optional[int]) -> int:
    if value is None:
        return _interval_seconds_from_env()
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("interval_seconds must be a positive integer")
    return value


def _favorites_wait_seconds(
    db: Any,
    *,
    connection_id: str,
    interval_seconds: int,
    now_epoch: float,
) -> float:
    row = db.conn.execute(
        "SELECT finished_at, started_at FROM sync_run "
        "WHERE connection_id=? AND playlist_uuid IS NULL "
        "AND status IN ('succeeded', 'failed', 'cancelled') "
        "ORDER BY COALESCE(finished_at, started_at) DESC, id DESC LIMIT 1",
        (connection_id,),
    ).fetchone()
    if row is None:
        return 0.0
    timestamp = _parse_iso_epoch(row["finished_at"] or row["started_at"])
    if timestamp is None:
        return 0.0
    remaining = float(interval_seconds) - (float(now_epoch) - timestamp)
    return max(0.0, min(float(interval_seconds), remaining))


def _safe_error_info(error: Exception) -> tuple:
    if isinstance(error, FavoritesSyncInProgress):
        return "sync_in_progress", "favorites refresh already in progress"
    if isinstance(error, FavoritesRunLost):
        return "run_lost", "favorites run is no longer running"
    if isinstance(error, FavoritesSyncError):
        return "favorites_sync_failed", "favorites refresh failed"
    if isinstance(error, YandexAuthError):
        return "auth_error", "Yandex Music authorization failed."
    if isinstance(error, YandexRateLimitError):
        return "rate_limited", "Yandex Music rate limit exceeded."
    if isinstance(error, YandexUnavailableError):
        return "upstream_unavailable", "Yandex Music service is temporarily unavailable."
    if isinstance(error, YandexProtocolError):
        return "protocol_error", "Yandex Music returned an invalid response."
    if isinstance(error, YandexMusicError):
        return "fetch_failed", "Yandex Music request failed."
    if isinstance(error, ValueError):
        return "invalid_argument", str(error) or "invalid argument or configuration"
    if isinstance(error, sqlite3.Error):
        return "database_error", "database operation failed."
    if isinstance(error, OSError):
        return "file_error", "file operation failed."
    return "error", "operation failed."


def _format_safe_error(error: Exception) -> str:
    code, message = _safe_error_info(error)
    return f"error: {code}: {message}"


def _log_safe_error(error: Exception) -> None:
    print(_format_safe_error(error), file=sys.stderr)


def run_favorites_loop(
    db: Any,
    client: Any,
    *,
    connection_id: str = "default",
    interval_seconds: Optional[int] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    should_stop: Optional[Callable[[], bool]] = None,
) -> int:
    connection_id = _validate_connection_id(connection_id)
    interval = _resolve_loop_interval(interval_seconds)
    while True:
        if should_stop is not None and should_stop():
            return 0
        now_epoch = float(clock())
        if favorites_due(
            db,
            connection_id=connection_id,
            interval_seconds=interval,
            now_epoch=now_epoch,
        ):
            try:
                refresh_favorites(
                    db,
                    client,
                    connection_id=connection_id,
                    trigger_type="scheduled",
                    clock=clock,
                )
            except Exception as error:
                _log_safe_error(error)
            wait_seconds = float(interval)
        else:
            wait_seconds = _favorites_wait_seconds(
                db,
                connection_id=connection_id,
                interval_seconds=interval,
                now_epoch=now_epoch,
            )
        if should_stop is not None and should_stop():
            return 0
        if wait_seconds > 0:
            sleep(wait_seconds)


def _parse_cli_interval(value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    try:
        interval = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("interval must be a positive integer") from None
    if interval <= 0:
        raise ValueError("interval must be a positive integer")
    return interval


def _database_path(args: argparse.Namespace) -> Path:
    if args.database_file:
        return Path(args.database_file)
    env_file = os.environ.get("MUSIC_DATABASE_FILE")
    if env_file:
        return Path(env_file)
    directory = args.database_dir or os.environ.get("MUSIC_DATABASE_DIR", "/music/database")
    return Path(directory) / "catalog.sqlite3"


def _add_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--token-file", default=None)
    parser.add_argument("--connection-id", default=None)
    parser.add_argument("--database-dir", default=None)
    parser.add_argument("--database-file", default=None)
    parser.add_argument("--interval", default=None)


def main(
    argv: Optional[List[str]] = None,
    *,
    transport: Optional[UrllibTransport] = None,
    client_factory: Optional[Callable[[Token], Any]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    should_stop: Optional[Callable[[], bool]] = None,
) -> int:
    parser = argparse.ArgumentParser(description="Manage Yandex Music favorites snapshots")
    subparsers = parser.add_subparsers(dest="command", required=True)
    refresh_parser = subparsers.add_parser(
        "refresh",
        help="Run one manual favorites refresh",
    )
    _add_cli_args(refresh_parser)
    run_parser = subparsers.add_parser(
        "run",
        help="Run scheduled favorites refresh loop",
    )
    _add_cli_args(run_parser)
    args = parser.parse_args(argv)

    connection_id = (
        args.connection_id
        if args.connection_id is not None
        else _connection_id_from_env()
    )
    try:
        connection_id = _validate_connection_id(connection_id)
        interval = _parse_cli_interval(args.interval) if args.command == "run" else None
    except ValueError as error:
        print(_format_safe_error(error), file=sys.stderr)
        return 2

    try:
        token = load_token(args.token_file)
        if client_factory is not None:
            client = client_factory(token)
        else:
            client = YandexMusicClient(transport or UrllibTransport(), token, sleep=sleep)
        db = CatalogDB(_database_path(args))
        try:
            if args.command == "refresh":
                try:
                    report = refresh_favorites(
                        db,
                        client,
                        connection_id=connection_id,
                        trigger_type="manual",
                    )
                except Exception as error:
                    print(_format_safe_error(error), file=sys.stderr)
                    return 1
                print(json.dumps(report, ensure_ascii=False))
                return 0
            try:
                return run_favorites_loop(
                    db,
                    client,
                    connection_id=connection_id,
                    interval_seconds=interval,
                    sleep=sleep,
                    clock=clock,
                    should_stop=should_stop,
                )
            except KeyboardInterrupt:
                return 0
        finally:
            db.close()
    except (FavoritesSyncError, YandexMusicError) as error:
        print(_format_safe_error(error), file=sys.stderr)
        return 1 if args.command == "refresh" else 2
    except ValueError as error:
        print(_format_safe_error(error), file=sys.stderr)
        return 2
    except (sqlite3.Error, OSError, LookupError) as error:
        print(_format_safe_error(error), file=sys.stderr)
        return 2
    except Exception as error:
        print(_format_safe_error(error), file=sys.stderr)
        return 1 if args.command == "refresh" else 2


if __name__ == "__main__":
    sys.exit(main())
