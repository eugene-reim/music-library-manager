import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

from catalog_core import CatalogDB, classify_version, norm_text, now_iso
from yandex_music_client import (
    PlaylistSnapshot,
    Token,
    UrllibTransport,
    YandexAuthError,
    YandexMusicClient,
    YandexMusicError,
    YandexOAuthClient,
    YandexProtocolError,
    YandexRateLimitError,
    YandexRestrictedError,
    YandexUnavailableError,
    load_token_file,
    save_token_file,
)


def _json_list(value: Optional[str]) -> List[str]:
    try:
        data = json.loads(value or "[]")
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data]


def _metadata_for_track(track: Any) -> Dict[str, Any]:
    return {
        "title": str(track.title or ""),
        "artists": [str(name) for name in (track.artists or []) if str(name).strip()],
        "album": track.album if track.album is not None else None,
        "duration_ms": track.duration_ms,
        "available": bool(track.available),
        "album_id": track.album_id,
        "isrc": track.isrc,
    }


def _metadata_hash(metadata: Dict[str, Any]) -> str:
    canonical = json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_snapshot(snapshot: PlaylistSnapshot) -> List[Dict[str, Any]]:
    seen = set()
    items: List[Dict[str, Any]] = []
    for track in snapshot.tracks:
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


def _snapshot_hash(items: Iterable[Dict[str, Any]]) -> str:
    payload = [
        {
            "track_id": item["track_id"],
            "position": item["position"],
            "metadata_hash": item["metadata_hash"],
        }
        for item in items
    ]
    canonical = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return dict(row)


def register_playlist(
    db: Any,
    playlist_uuid: str,
    *,
    poll_interval_seconds: int = 3600,
    title: Optional[str] = None,
    enabled: bool = True,
) -> Dict[str, Any]:
    playlist_uuid = str(playlist_uuid or "").strip()
    if not playlist_uuid:
        raise ValueError("playlist_uuid is required")
    interval = int(poll_interval_seconds)
    if interval <= 0:
        raise ValueError("poll_interval_seconds must be positive")
    stamp = now_iso()
    with db.conn:
        existing = db.conn.execute(
            "SELECT id FROM yandex_playlists WHERE playlist_uuid=?",
            (playlist_uuid,),
        ).fetchone()
        if existing:
            db.conn.execute(
                """UPDATE yandex_playlists
                   SET poll_interval_seconds=?,
                       title=COALESCE(?, title),
                       enabled=?,
                       updated_at=?
                   WHERE id=?""",
                (interval, title, 1 if enabled else 0, stamp, existing["id"]),
            )
            playlist_id = existing["id"]
        else:
            cursor = db.conn.execute(
                """INSERT INTO yandex_playlists(
                       playlist_uuid, title, enabled, poll_interval_seconds, status,
                       created_at, updated_at
                   ) VALUES(?, ?, ?, ?, 'active', ?, ?)""",
                (playlist_uuid, title, 1 if enabled else 0, interval, stamp, stamp),
            )
            playlist_id = cursor.lastrowid
    row = db.conn.execute("SELECT * FROM yandex_playlists WHERE id=?", (playlist_id,)).fetchone()
    return _row_to_dict(row)


def list_playlists(db: Any, *, enabled_only: bool = False) -> List[Dict[str, Any]]:
    query = "SELECT * FROM yandex_playlists"
    if enabled_only:
        query += " WHERE enabled=1"
    query += " ORDER BY id"
    return [_row_to_dict(row) for row in db.conn.execute(query).fetchall()]


def _start_run(db: Any, playlist_id: int, stamp: str) -> Optional[int]:
    try:
        with db.conn:
            cursor = db.conn.execute(
                """INSERT INTO yandex_playlist_runs(
                       playlist_id, status, started_at, heartbeat_at
                   ) VALUES(?, 'running', ?, ?)""",
                (playlist_id, stamp, stamp),
            )
            return cursor.lastrowid
    except sqlite3.IntegrityError:
        return None


def _touch_run(db: Any, run_id: int, stamp: str) -> None:
    with db.conn:
        db.conn.execute(
            """UPDATE yandex_playlist_runs SET heartbeat_at=?
               WHERE id=? AND status='running'""",
            (stamp, run_id),
        )


def _finish_run(
    db: Any,
    run_id: int,
    status: str,
    stamp: str,
    *,
    added_count: int = 0,
    removed_count: int = 0,
    moved_count: int = 0,
    error_code: Optional[str] = None,
    error_summary: Optional[str] = None,
    snapshot_hash: Optional[str] = None,
) -> bool:
    with db.conn:
        cursor = db.conn.execute(
            """UPDATE yandex_playlist_runs
               SET status=?, finished_at=?, added_count=?, removed_count=?, moved_count=?,
                   error_code=?, error_summary=?, snapshot_hash=?
               WHERE id=? AND status='running'""",
            (
                status,
                stamp,
                added_count,
                removed_count,
                moved_count,
                error_code,
                error_summary,
                snapshot_hash,
                run_id,
            ),
        )
        return cursor.rowcount == 1


def _record_playlist_error(
    db: Any,
    playlist_id: int,
    stamp: str,
    *,
    status: Optional[str] = None,
    error_code: str,
    error_summary: str,
) -> None:
    with db.conn:
        if status is None:
            db.conn.execute(
                """UPDATE yandex_playlists
                   SET last_checked_at=?, last_error_code=?, last_error_summary=?, updated_at=?
                   WHERE id=?""",
                (stamp, error_code, error_summary, stamp, playlist_id),
            )
        else:
            db.conn.execute(
                """UPDATE yandex_playlists
                   SET status=?, last_checked_at=?, last_error_code=?, last_error_summary=?, updated_at=?
                   WHERE id=?""",
                (status, stamp, error_code, error_summary, stamp, playlist_id),
            )


def _before_metadata(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "title": row["title"] or "",
        "artists": _json_list(row["artists_json"]),
        "album": row["album"],
        "duration_ms": row["duration_ms"],
        "available": bool(row["available"]),
        "album_id": row["album_id"],
        "isrc": row["isrc"] if "isrc" in row.keys() else None,
    }


def apply_snapshot(
    db: Any,
    playlist_id: int,
    run_id: int,
    snapshot: PlaylistSnapshot,
    stamp: Optional[str] = None,
) -> Dict[str, Any]:
    stamp = stamp or now_iso()
    items = _normalize_snapshot(snapshot)
    new_map = {item["track_id"]: item for item in items}
    snapshot_hash = _snapshot_hash(items)
    added = 0
    removed = 0
    moved = 0
    metadata_changed = 0
    events: List[Tuple[str, str]] = []

    with db.conn:
        old_rows = db.conn.execute(
            """SELECT track_id, position, metadata_hash, title, artists_json, album,
                      duration_ms, album_id, isrc, available
               FROM yandex_playlist_items
               WHERE playlist_id=? AND present=1
               ORDER BY position, track_id""",
            (playlist_id,),
        ).fetchall()
        old_map = {row["track_id"]: row for row in old_rows}

        for item in items:
            track_id = item["track_id"]
            position = item["position"]
            metadata = item["metadata"]
            metadata_hash = item["metadata_hash"]
            old = old_map.get(track_id)
            if old is None:
                existing = db.conn.execute(
                    "SELECT first_seen_at FROM yandex_playlist_items WHERE playlist_id=? AND track_id=?",
                    (playlist_id, track_id),
                ).fetchone()
                first_seen = existing["first_seen_at"] if existing else stamp
                db.conn.execute(
                    """INSERT INTO yandex_playlist_items(
                           playlist_id, track_id, position, title, artists_json, album, duration_ms,
                           album_id, isrc, available, present, first_seen_at, last_seen_at, removed_at,
                           metadata_hash
                       ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, NULL, ?)
                       ON CONFLICT(playlist_id, track_id) DO UPDATE SET
                           position=excluded.position,
                           title=excluded.title,
                           artists_json=excluded.artists_json,
                           album=excluded.album,
                           duration_ms=excluded.duration_ms,
                           album_id=excluded.album_id,
                           isrc=excluded.isrc,
                           available=excluded.available,
                           present=1,
                           last_seen_at=excluded.last_seen_at,
                           removed_at=NULL,
                           metadata_hash=excluded.metadata_hash""",
                    (
                        playlist_id,
                        track_id,
                        position,
                        metadata["title"],
                        json.dumps(metadata["artists"], ensure_ascii=False),
                        metadata["album"],
                        metadata["duration_ms"],
                        metadata["album_id"],
                        metadata["isrc"],
                        1 if metadata["available"] else 0,
                        first_seen,
                        stamp,
                        metadata_hash,
                    ),
                )
                db.conn.execute(
                    """INSERT INTO yandex_playlist_changes(
                           playlist_id, run_id, track_id, change_type, old_position, new_position,
                           details_json, created_at
                       ) VALUES(?, ?, ?, 'added', NULL, ?, ?, ?)""",
                    (
                        playlist_id,
                        run_id,
                        track_id,
                        position,
                        json.dumps(metadata, ensure_ascii=False),
                        stamp,
                    ),
                )
                db.conn.execute(
                    """INSERT OR IGNORE INTO yandex_playlist_acquisitions(
                           playlist_id, track_id, status, created_at, updated_at
                       ) VALUES(?, ?, 'pending', ?, ?)""",
                    (playlist_id, track_id, stamp, stamp),
                )
                added += 1
                events.append(("added", track_id))
                continue

            old_position = int(old["position"])
            before = _before_metadata(old)
            db.conn.execute(
                """UPDATE yandex_playlist_items
                   SET position=?, title=?, artists_json=?, album=?, duration_ms=?, album_id=?,
                       isrc=?, available=?, present=1, last_seen_at=?, removed_at=NULL, metadata_hash=?
                   WHERE playlist_id=? AND track_id=?""",
                (
                    position,
                    metadata["title"],
                    json.dumps(metadata["artists"], ensure_ascii=False),
                    metadata["album"],
                    metadata["duration_ms"],
                    metadata["album_id"],
                    metadata["isrc"],
                    1 if metadata["available"] else 0,
                    stamp,
                    metadata_hash,
                    playlist_id,
                    track_id,
                ),
            )
            if old_position != position:
                db.conn.execute(
                    """INSERT INTO yandex_playlist_changes(
                           playlist_id, run_id, track_id, change_type, old_position, new_position,
                           details_json, created_at
                       ) VALUES(?, ?, ?, 'moved', ?, ?, '{}', ?)""",
                    (playlist_id, run_id, track_id, old_position, position, stamp),
                )
                moved += 1
                events.append(("moved", track_id))
            if old["metadata_hash"] != metadata_hash:
                details = json.dumps({"before": before, "after": metadata}, ensure_ascii=False)
                db.conn.execute(
                    """INSERT INTO yandex_playlist_changes(
                           playlist_id, run_id, track_id, change_type, old_position, new_position,
                           details_json, created_at
                       ) VALUES(?, ?, ?, 'metadata_changed', ?, ?, ?, ?)""",
                    (playlist_id, run_id, track_id, old_position, position, details, stamp),
                )
                metadata_changed += 1
                events.append(("metadata_changed", track_id))

        for old in old_rows:
            track_id = old["track_id"]
            if track_id in new_map:
                continue
            old_position = int(old["position"])
            db.conn.execute(
                """UPDATE yandex_playlist_items
                   SET present=0, removed_at=?
                   WHERE playlist_id=? AND track_id=?""",
                (stamp, playlist_id, track_id),
            )
            db.conn.execute(
                """INSERT INTO yandex_playlist_changes(
                       playlist_id, run_id, track_id, change_type, old_position, new_position,
                       details_json, created_at
                   ) VALUES(?, ?, ?, 'removed', ?, NULL, ?, ?)""",
                (
                    playlist_id,
                    run_id,
                    track_id,
                    old_position,
                    json.dumps(_before_metadata(old), ensure_ascii=False),
                    stamp,
                ),
            )
            removed += 1
            events.append(("removed", track_id))

        db.conn.execute(
            """UPDATE yandex_playlists
               SET title=COALESCE(?, title),
                   last_snapshot_hash=?,
                   last_success_at=?,
                   updated_at=?,
                   status='active',
                   last_error_code=NULL,
                   last_error_summary=NULL
               WHERE id=?""",
            (snapshot.title, snapshot_hash, stamp, stamp, playlist_id),
        )

    return {
        "added_count": added,
        "removed_count": removed,
        "moved_count": moved,
        "metadata_changed_count": metadata_changed,
        "snapshot_hash": snapshot_hash,
        "events": events,
    }


def _catalog_match(db: Any, metadata: Dict[str, Any]) -> str:
    title = metadata.get("title") or ""
    artists = [name for name in metadata.get("artists") or [] if norm_text(name)]
    if not norm_text(title) or not artists:
        return "review"
    target_version = classify_version(title)
    target_title = norm_text(title)
    target_base = norm_text(target_version["base_title"])
    target_type = target_version["version_type"]
    target_flags = list(target_version["flags"])
    target_artists = {norm_text(name) for name in artists}
    duration_ms = metadata.get("duration_ms")

    rows = db.conn.execute(
        """SELECT f.id, f.recording_id, f.duration AS file_duration, r.title
           FROM files f JOIN recordings r ON r.id=f.recording_id
           WHERE f.status='active'
           ORDER BY f.id"""
    ).fetchall()
    artist_rows = db.conn.execute(
        """SELECT DISTINCT ra.recording_id, a.name
           FROM recording_artists ra
           JOIN artists a ON a.id=ra.artist_id
           JOIN files f ON f.recording_id=ra.recording_id
           WHERE f.status='active'"""
    ).fetchall()
    artists_by_recording: Dict[int, set] = {}
    for row in artist_rows:
        key = norm_text(row["name"])
        if key:
            artists_by_recording.setdefault(row["recording_id"], set()).add(key)

    candidates = []
    for row in rows:
        local_title = row["title"] or ""
        local_version = classify_version(local_title)
        titles_match = norm_text(local_title) == target_title or (
            norm_text(local_version["base_title"]) == target_base
            and local_version["version_type"] == target_type
            and list(local_version["flags"]) == target_flags
        )
        if not titles_match:
            continue
        if artists_by_recording.get(row["recording_id"], set()) != target_artists:
            continue
        candidates.append(row)

    if not candidates:
        return "missing"
    if len(candidates) > 1:
        return "review"
    candidate = candidates[0]
    file_duration = candidate["file_duration"]
    if duration_ms is None or file_duration is None:
        return "review"
    try:
        delta_ms = abs(float(file_duration) * 1000.0 - float(duration_ms))
    except (TypeError, ValueError):
        return "review"
    return "exists" if delta_ms <= 2000.0 else "missing"


def _sanitize_component(value: Any, fallback: str) -> str:
    text = str(value or "")
    text = "".join(ch for ch in text if ch >= " " and ch not in '/\\:*?"<>|')
    text = " ".join(text.split()).strip(" .")
    return (text or fallback)[:120]


MAX_FILENAME_BYTES = 255


def _truncate_utf8(value: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    data = value.encode("utf-8")
    if len(data) <= max_bytes:
        return value
    clipped = data[:max_bytes]
    while clipped:
        try:
            return clipped.decode("utf-8")
        except UnicodeDecodeError:
            clipped = clipped[:-1]
    return ""


def _write_inbox_file(
    inbox_dir: Path,
    metadata: Dict[str, Any],
    track_id: str,
    payload: Any,
) -> str:
    inbox_dir = Path(inbox_dir)
    inbox_dir.mkdir(parents=True, exist_ok=True)
    extension = str(payload.extension or "").lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", extension):
        extension = ".bin"
    artists = metadata.get("artists") or []
    artist = _sanitize_component(artists[0] if artists else "Unknown Artist", "Unknown Artist")
    title = _sanitize_component(metadata.get("title") or "Unknown Title", "Unknown Title")
    numeric_id = _truncate_utf8(_sanitize_component(str(track_id).split(":", 1)[0], "track"), 24)
    suffix_budget = 24
    extension_bytes = len(extension.encode("utf-8"))
    max_base_bytes = max(1, MAX_FILENAME_BYTES - extension_bytes - suffix_budget)
    track_suffix = f" [ym{numeric_id}]" if numeric_id else ""
    suffix_bytes = len(track_suffix.encode("utf-8"))
    head_budget = max(0, max_base_bytes - suffix_bytes)
    head = _truncate_utf8(f"{artist} - {title}", head_budget).strip(" .")
    if not head:
        head = "ym"
    base = _truncate_utf8(f"{head}{track_suffix}".strip(" ."), max_base_bytes) or f"ym{numeric_id}"

    fd, temp_name = tempfile.mkstemp(prefix=".yandex-", suffix=".part", dir=inbox_dir)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload.data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o644)
        index = 1
        while True:
            suffix = "" if index == 1 else f"-{index}"
            candidate = inbox_dir / f"{base}{suffix}{extension}"
            if os.path.lexists(candidate):
                if candidate.is_file() and not candidate.is_symlink():
                    try:
                        if candidate.read_bytes() == payload.data:
                            return candidate.relative_to(inbox_dir).as_posix()
                    except OSError:
                        pass
                index += 1
                continue
            try:
                os.link(temp_name, candidate)
                return candidate.relative_to(inbox_dir).as_posix()
            except FileExistsError:
                try:
                    if (
                        candidate.is_file()
                        and not candidate.is_symlink()
                        and candidate.read_bytes() == payload.data
                    ):
                        return candidate.relative_to(inbox_dir).as_posix()
                except OSError:
                    pass
                index += 1
                continue
            except OSError:
                try:
                    with open(candidate, "xb") as handle:
                        handle.write(payload.data)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.chmod(candidate, 0o644)
                    return candidate.relative_to(inbox_dir).as_posix()
                except FileExistsError:
                    index += 1
                    continue
                except Exception:
                    try:
                        os.unlink(candidate)
                    except OSError:
                        pass
                    raise
    finally:
        try:
            os.unlink(temp_name)
        except OSError:
            pass


def process_acquisitions(
    db: Any,
    playlist_id: int,
    client: Any,
    inbox_dir: Union[str, Path],
    *,
    stamp: Optional[str] = None,
    max_attempts: int = 3,
    on_progress: Optional[Callable[[], None]] = None,
) -> Dict[str, int]:
    stamp = stamp or now_iso()
    max_attempts = max(1, int(max_attempts))
    rows = db.conn.execute(
        """SELECT a.id, a.track_id, a.attempts, a.status,
                  i.title, i.artists_json, i.album, i.duration_ms, i.album_id, i.available
           FROM yandex_playlist_acquisitions a
           JOIN yandex_playlist_items i
             ON i.playlist_id=a.playlist_id AND i.track_id=a.track_id
           WHERE a.playlist_id=? AND a.status='pending' AND i.present=1
           ORDER BY i.position, a.id""",
        (playlist_id,),
    ).fetchall()
    counts = {
        "downloaded": 0,
        "exists": 0,
        "review": 0,
        "restricted": 0,
        "pending": 0,
        "failed": 0,
    }

    for row in rows:
        if on_progress is not None:
            on_progress()
        metadata = {
            "title": row["title"] or "",
            "artists": _json_list(row["artists_json"]),
            "album": row["album"],
            "duration_ms": row["duration_ms"],
            "album_id": row["album_id"],
            "available": bool(row["available"]),
        }
        if not metadata["available"]:
            with db.conn:
                db.conn.execute(
                    """UPDATE yandex_playlist_acquisitions
                       SET status='restricted', last_error_code='unavailable',
                           last_error_summary=?, updated_at=?
                       WHERE id=? AND status='pending'""",
                    ("track is not available for download", stamp, row["id"]),
                )
            counts["restricted"] += 1
            continue
        match = _catalog_match(db, metadata)
        if match == "exists":
            with db.conn:
                db.conn.execute(
                    """UPDATE yandex_playlist_acquisitions
                       SET status='exists', last_error_code=NULL, last_error_summary=NULL, updated_at=?
                       WHERE id=? AND status='pending'""",
                    (stamp, row["id"]),
                )
            counts["exists"] += 1
            continue
        if match == "review":
            with db.conn:
                db.conn.execute(
                    """UPDATE yandex_playlist_acquisitions
                       SET status='review', last_error_code='local_catalog_match_review',
                           last_error_summary=?, updated_at=?
                       WHERE id=? AND status='pending'""",
                    ("local catalog match requires manual review", stamp, row["id"]),
                )
            counts["review"] += 1
            continue

        attempts = int(row["attempts"] or 0) + 1
        try:
            payload = client.download_track(row["track_id"])
        except YandexAuthError:
            with db.conn:
                db.conn.execute(
                    "UPDATE yandex_playlist_acquisitions SET attempts=?, updated_at=? WHERE id=?",
                    (attempts, stamp, row["id"]),
                )
            raise
        except YandexRestrictedError:
            with db.conn:
                db.conn.execute(
                    """UPDATE yandex_playlist_acquisitions
                       SET status='restricted', attempts=?, last_error_code='restricted',
                           last_error_summary=?, updated_at=?
                       WHERE id=?""",
                    (attempts, "no permitted non-preview download option", stamp, row["id"]),
                )
            counts["restricted"] += 1
            continue
        except YandexRateLimitError:
            with db.conn:
                db.conn.execute(
                    """UPDATE yandex_playlist_acquisitions
                       SET status='pending', attempts=?, last_error_code='rate_limited',
                           last_error_summary=?, updated_at=?
                       WHERE id=?""",
                    (int(row["attempts"] or 0), "Yandex Music rate limit exceeded", stamp, row["id"]),
                )
            counts["pending"] += 1
            break
        except YandexUnavailableError:
            new_status = "failed" if attempts >= max_attempts else "pending"
            with db.conn:
                db.conn.execute(
                    """UPDATE yandex_playlist_acquisitions
                       SET status=?, attempts=?, last_error_code='transient_failure',
                           last_error_summary=?, updated_at=?
                       WHERE id=?""",
                    (new_status, attempts, "Yandex Music temporarily unavailable", stamp, row["id"]),
                )
            counts[new_status] += 1
            break
        except YandexMusicError:
            new_status = "failed" if attempts >= max_attempts else "pending"
            with db.conn:
                db.conn.execute(
                    """UPDATE yandex_playlist_acquisitions
                       SET status=?, attempts=?, last_error_code='download_failed',
                           last_error_summary=?, updated_at=?
                       WHERE id=?""",
                    (new_status, attempts, "download failed", stamp, row["id"]),
                )
            counts[new_status] += 1
            continue

        relative_path = _write_inbox_file(inbox_dir, metadata, row["track_id"], payload)
        digest = hashlib.sha256(payload.data).hexdigest()
        with db.conn:
            db.conn.execute(
                """UPDATE yandex_playlist_acquisitions
                   SET status='downloaded', source_url=?, quality_label=?, sha256=?,
                       inbox_path=?, attempts=?, last_error_code=NULL, last_error_summary=NULL,
                       updated_at=?
                   WHERE id=?""",
                (
                    payload.source_url,
                    payload.quality_label,
                    digest,
                    relative_path,
                    attempts,
                    stamp,
                    row["id"],
                ),
            )
        counts["downloaded"] += 1
    return counts


def _recover_stale_runs(
    db: Any,
    playlist_id: int,
    stamp: str,
    stale_run_seconds: float,
) -> None:
    try:
        now_epoch = _parse_timestamp_epoch(stamp)
    except Exception:
        return
    if now_epoch is None:
        return
    rows = db.conn.execute(
        """SELECT id, started_at, heartbeat_at FROM yandex_playlist_runs
           WHERE playlist_id=? AND status='running'""",
        (playlist_id,),
    ).fetchall()
    for row in rows:
        activity = row["heartbeat_at"] or row["started_at"]
        started = _parse_timestamp_epoch(activity)
        if started is None or now_epoch - started >= float(stale_run_seconds):
            with db.conn:
                db.conn.execute(
                    """UPDATE yandex_playlist_runs
                       SET status='failed', finished_at=?, error_code='stale_run',
                           error_summary=?
                       WHERE id=? AND status='running'
                         AND COALESCE(heartbeat_at, started_at)=?""",
                    (stamp, "previous run did not finish", row["id"], activity),
                )


def _fail_running_run(db: Any, run_id: int, stamp: str, error_code: str, summary: str) -> None:
    with db.conn:
        db.conn.execute(
            """UPDATE yandex_playlist_runs
               SET status='failed', finished_at=?, error_code=?, error_summary=?
               WHERE id=? AND status='running'""",
            (stamp, error_code, summary, run_id),
        )


def poll_playlist(
    db: Any,
    playlist_uuid: str,
    client: Any,
    inbox_dir: Union[str, Path],
    *,
    now: Optional[str] = None,
    force: bool = False,
    max_attempts: int = 3,
    stale_run_seconds: float = 3600,
    time_fn: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    time_fn = time_fn or now_iso
    stamp = now or time_fn()
    row = db.conn.execute(
        "SELECT * FROM yandex_playlists WHERE playlist_uuid=?",
        (str(playlist_uuid),),
    ).fetchone()
    if row is None:
        raise LookupError("playlist is not registered")
    playlist_id = int(row["id"])
    if row["status"] == "requires_reauth" and not force:
        return {
            "status": "requires_reauth",
            "skipped": True,
            "playlist_uuid": str(playlist_uuid),
        }

    _recover_stale_runs(db, playlist_id, stamp, stale_run_seconds)
    run_id = _start_run(db, playlist_id, stamp)
    if run_id is None:
        return {"status": "already_running", "playlist_uuid": str(playlist_uuid)}

    try:
        try:
            snapshot = client.fetch_playlist(str(playlist_uuid))
        except YandexAuthError:
            _finish_run(
                db, run_id, "failed", stamp,
                error_code="requires_reauth",
                error_summary="Yandex authorization required",
            )
            _record_playlist_error(
                db, playlist_id, stamp,
                status="requires_reauth",
                error_code="requires_reauth",
                error_summary="Yandex authorization required",
            )
            return {
                "status": "requires_reauth",
                "run_id": run_id,
                "error_code": "requires_reauth",
                "playlist_uuid": str(playlist_uuid),
            }
        except YandexRateLimitError:
            _finish_run(
                db, run_id, "failed", stamp,
                error_code="rate_limited",
                error_summary="Yandex Music rate limit exceeded",
            )
            _record_playlist_error(
                db, playlist_id, stamp,
                error_code="rate_limited",
                error_summary="Yandex Music rate limit exceeded",
            )
            return {
                "status": "failed",
                "run_id": run_id,
                "error_code": "rate_limited",
                "playlist_uuid": str(playlist_uuid),
            }
        except YandexUnavailableError:
            _finish_run(
                db, run_id, "failed", stamp,
                error_code="unavailable",
                error_summary="Yandex Music temporarily unavailable",
            )
            _record_playlist_error(
                db, playlist_id, stamp,
                error_code="unavailable",
                error_summary="Yandex Music temporarily unavailable",
            )
            return {
                "status": "failed",
                "run_id": run_id,
                "error_code": "unavailable",
                "playlist_uuid": str(playlist_uuid),
            }
        except YandexProtocolError:
            _finish_run(
                db, run_id, "failed", stamp,
                error_code="protocol_error",
                error_summary="Yandex Music response format error",
            )
            _record_playlist_error(
                db, playlist_id, stamp,
                error_code="protocol_error",
                error_summary="Yandex Music response format error",
            )
            return {
                "status": "failed",
                "run_id": run_id,
                "error_code": "protocol_error",
                "playlist_uuid": str(playlist_uuid),
            }
        except YandexMusicError:
            _finish_run(
                db, run_id, "failed", stamp,
                error_code="api_error",
                error_summary="Yandex Music request failed",
            )
            _record_playlist_error(
                db, playlist_id, stamp,
                error_code="api_error",
                error_summary="Yandex Music request failed",
            )
            return {
                "status": "failed",
                "run_id": run_id,
                "error_code": "api_error",
                "playlist_uuid": str(playlist_uuid),
            }

        stats = apply_snapshot(db, playlist_id, run_id, snapshot, stamp)
        _touch_run(db, run_id, time_fn())
        try:
            acquisition_counts = process_acquisitions(
                db,
                playlist_id,
                client,
                inbox_dir,
                stamp=stamp,
                max_attempts=max_attempts,
                on_progress=lambda: _touch_run(db, run_id, time_fn()),
            )
        except YandexAuthError:
            _finish_run(
                db, run_id, "failed", stamp,
                added_count=stats["added_count"],
                removed_count=stats["removed_count"],
                moved_count=stats["moved_count"],
                error_code="requires_reauth",
                error_summary="Yandex authorization required",
                snapshot_hash=stats["snapshot_hash"],
            )
            _record_playlist_error(
                db, playlist_id, stamp,
                status="requires_reauth",
                error_code="requires_reauth",
                error_summary="Yandex authorization required",
            )
            return {
                "status": "requires_reauth",
                "run_id": run_id,
                "error_code": "requires_reauth",
                "playlist_uuid": str(playlist_uuid),
            }

        finished = _finish_run(
            db,
            run_id,
            "succeeded",
            stamp,
            added_count=stats["added_count"],
            removed_count=stats["removed_count"],
            moved_count=stats["moved_count"],
            snapshot_hash=stats["snapshot_hash"],
        )
        if not finished:
            return {
                "status": "failed",
                "run_id": run_id,
                "error_code": "run_superseded",
                "playlist_uuid": str(playlist_uuid),
            }
        with db.conn:
            db.conn.execute(
                """UPDATE yandex_playlists
                   SET last_checked_at=?, updated_at=?
                   WHERE id=?""",
                (stamp, stamp, playlist_id),
            )
        return {
            "status": "succeeded",
            "run_id": run_id,
            "playlist_uuid": str(playlist_uuid),
            "added_count": stats["added_count"],
            "removed_count": stats["removed_count"],
            "moved_count": stats["moved_count"],
            "metadata_changed_count": stats["metadata_changed_count"],
            "snapshot_hash": stats["snapshot_hash"],
            "acquisitions": acquisition_counts,
        }
    except Exception:
        _fail_running_run(
            db,
            run_id,
            stamp,
            "internal_error",
            "internal error while processing playlist",
        )
        _record_playlist_error(
            db,
            playlist_id,
            stamp,
            error_code="internal_error",
            error_summary="internal error while processing playlist",
        )
        return {
            "status": "failed",
            "run_id": run_id,
            "error_code": "internal_error",
            "playlist_uuid": str(playlist_uuid),
        }


def _parse_timestamp_epoch(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def due_playlists(db: Any, now_epoch: float, *, force: bool = False) -> List[Dict[str, Any]]:
    due = []
    for row in list_playlists(db, enabled_only=True):
        if row["status"] == "requires_reauth" and not force:
            continue
        interval = int(row.get("poll_interval_seconds") or 3600)
        last_checked = _parse_timestamp_epoch(row.get("last_checked_at"))
        if last_checked is None or now_epoch - last_checked >= interval:
            due.append(row)
    return due


def run_loop(
    db: Any,
    client: Any,
    inbox_dir: Union[str, Path],
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    should_stop: Optional[Callable[[], bool]] = None,
    force: bool = False,
) -> int:
    forced_once = set()
    if force:
        for row in list_playlists(db, enabled_only=True):
            if row["status"] == "requires_reauth":
                forced_once.add(row["playlist_uuid"])
    while True:
        if should_stop is not None and should_stop():
            return 0
        due = due_playlists(db, clock(), force=False)
        due_uuids = {row["playlist_uuid"] for row in due}
        if forced_once:
            for row in list_playlists(db, enabled_only=True):
                if row["playlist_uuid"] in forced_once and row["playlist_uuid"] not in due_uuids:
                    due.append(row)
                    due_uuids.add(row["playlist_uuid"])
        for row in due:
            playlist_uuid = row["playlist_uuid"]
            poll_playlist(
                db,
                playlist_uuid,
                client,
                inbox_dir,
                force=playlist_uuid in forced_once,
            )
            forced_once.discard(playlist_uuid)
            if should_stop is not None and should_stop():
                return 0
        intervals = [
            int(row.get("poll_interval_seconds") or 3600)
            for row in list_playlists(db, enabled_only=True)
        ]
        wait_seconds = max(1, min(intervals) if intervals else 60)
        sleep(wait_seconds)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None


def _database_path(args: argparse.Namespace) -> Path:
    if getattr(args, "db", None):
        return Path(args.db)
    env_file = os.environ.get("MUSIC_DATABASE_FILE")
    if env_file:
        return Path(env_file)
    return Path(os.environ.get("MUSIC_DATABASE_DIR", "/music/database")) / "catalog.sqlite3"


def _playlist_uuid(args: argparse.Namespace) -> str:
    value = getattr(args, "playlist_uuid", None) or os.environ.get("YANDEX_PLAYLIST_UUID") or ""
    return value.strip()


def _add_common_db_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", default=None, help="Path to catalog.sqlite3")
    parser.add_argument(
        "--inbox",
        default=os.environ.get("MUSIC_INBOX", "/music/inbox"),
        help="Directory where completed downloads are placed",
    )


def main(
    argv: Optional[List[str]] = None,
    *,
    transport: Optional[UrllibTransport] = None,
    client_factory: Optional[Callable[[Token], Any]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    should_stop: Optional[Callable[[], bool]] = None,
) -> int:
    parser = argparse.ArgumentParser(description="Monitor Yandex Music playlist and acquire new tracks")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init-auth", help="Run OAuth Device Flow and save token file")
    init_parser.add_argument("--token-file", default=os.environ.get("YANDEX_MUSIC_TOKEN_FILE"))
    init_parser.add_argument("--client-id", default=os.environ.get("YANDEX_OAUTH_CLIENT_ID"))
    init_parser.add_argument("--device-id", default=None)
    init_parser.add_argument("--device-name", default="MusicLibraryManager")

    register_parser = subparsers.add_parser("register", help="Register or update a monitored playlist")
    _add_common_db_args(register_parser)
    register_parser.add_argument("--playlist-uuid", default=None)
    register_parser.add_argument("--poll-interval", type=int, default=None)
    register_parser.add_argument("--title", default=None)
    register_parser.add_argument("--disabled", action="store_true")

    once_parser = subparsers.add_parser("once", help="Poll a playlist once and process acquisitions")
    _add_common_db_args(once_parser)
    once_parser.add_argument("--playlist-uuid", default=None)
    once_parser.add_argument("--token-file", default=os.environ.get("YANDEX_MUSIC_TOKEN_FILE"))
    once_parser.add_argument("--poll-interval", type=int, default=None)
    once_parser.add_argument("--force", action="store_true")
    once_parser.add_argument("--max-attempts", type=int, default=3)

    run_parser = subparsers.add_parser("run", help="Poll all enabled playlists on their intervals")
    _add_common_db_args(run_parser)
    run_parser.add_argument("--token-file", default=os.environ.get("YANDEX_MUSIC_TOKEN_FILE"))
    run_parser.add_argument("--force", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "init-auth":
            if not args.token_file or not args.client_id:
                print("error: --token-file and --client-id are required", file=sys.stderr)
                return 2
            http_transport = transport or UrllibTransport()
            oauth = YandexOAuthClient(
                http_transport,
                args.client_id,
                os.environ.get("YANDEX_OAUTH_CLIENT_SECRET"),
                device_id=args.device_id,
                device_name=args.device_name,
                sleep=sleep,
                clock=clock,
            )

            def on_code(code: Any) -> None:
                print(f"Open {code.verification_url} and enter code: {code.user_code}")

            token = oauth.device_auth(on_code)
            save_token_file(args.token_file, token)
            print(f"Yandex Music token saved to {args.token_file}")
            return 0

        if args.command == "register":
            playlist_uuid = _playlist_uuid(args)
            if not playlist_uuid:
                print("error: --playlist-uuid is required", file=sys.stderr)
                return 2
            poll_interval = (
                args.poll_interval
                if args.poll_interval is not None
                else _env_int("YANDEX_POLL_INTERVAL_SECONDS", 3600)
            )
            db = CatalogDB(_database_path(args))
            try:
                row = register_playlist(
                    db,
                    playlist_uuid,
                    poll_interval_seconds=poll_interval,
                    title=args.title,
                    enabled=not args.disabled,
                )
            finally:
                db.close()
            print(json.dumps(row, ensure_ascii=False))
            return 0

        if args.command == "once":
            playlist_uuid = _playlist_uuid(args)
            if not playlist_uuid or not args.token_file:
                print("error: --playlist-uuid and --token-file are required", file=sys.stderr)
                return 2
            poll_interval = (
                args.poll_interval
                if args.poll_interval is not None
                else _env_int("YANDEX_POLL_INTERVAL_SECONDS", 3600)
            )
            token = load_token_file(args.token_file)
            if client_factory is not None:
                client = client_factory(token)
            else:
                client = YandexMusicClient(transport or UrllibTransport(), token, sleep=sleep)
            db = CatalogDB(_database_path(args))
            try:
                existing = db.conn.execute(
                    "SELECT id FROM yandex_playlists WHERE playlist_uuid=?",
                    (playlist_uuid,),
                ).fetchone()
                if existing is None:
                    register_playlist(db, playlist_uuid, poll_interval_seconds=poll_interval)
                result = poll_playlist(
                    db,
                    playlist_uuid,
                    client,
                    Path(args.inbox),
                    force=args.force,
                    max_attempts=args.max_attempts,
                )
            finally:
                db.close()
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result.get("status") == "succeeded" else 1

        if args.command == "run":
            if not args.token_file:
                print("error: --token-file is required", file=sys.stderr)
                return 2
            token = load_token_file(args.token_file)
            if client_factory is not None:
                client = client_factory(token)
            else:
                client = YandexMusicClient(transport or UrllibTransport(), token, sleep=sleep)
            db = CatalogDB(_database_path(args))
            try:
                return run_loop(
                    db,
                    client,
                    Path(args.inbox),
                    sleep=sleep,
                    should_stop=should_stop,
                    force=args.force,
                )
            finally:
                db.close()
    except (YandexMusicError, OSError, ValueError, LookupError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
