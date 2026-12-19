#!/usr/bin/env python3
import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from catalog_core import (
    CatalogDB,
    classify_version,
    fingerprint_from_raw,
    make_version_key,
    norm_text,
    now_iso,
    quality_info,
    sha256_file,
    split_artists,
)
from duplicate_service import (
    DuplicateConfig,
    evaluate_duplicate,
    exact_duplicate_result,
    recompute_duplicates,
    record_duplicate_result,
)
from file_ops import safe_move
from job_runtime import (
    HeartbeatThread,
    RetryableJobError,
    TerminalJobError,
    calculate_retry_delay,
    claim_next_job,
    enqueue_ingest_job,
    fail_job,
    finish_job_success,
    heartbeat_seconds_from_env,
    ingest_snapshot_identity,
    lease_seconds_from_env,
    load_job,
    mark_worker_stopped,
    parse_retry_after,
    policy_for,
    promote_due_jobs,
    record_move_intent,
    recover_expired_jobs,
    refresh_worker,
    register_worker,
    requeue_job_immediately,
    worker_id_from_env,
)
from library_import import import_to_library
from metadata_pipeline import (
    evaluate_musicbrainz_candidates,
    extract_metadata,
    manual_override_decision,
    validate_audio,
)
from quality_service import scan_quality_upgrades

INBOX = Path(os.environ.get("MUSIC_INBOX", "/music/inbox"))
LIBRARY = Path(os.environ.get("MUSIC_LIBRARY", "/music/library"))
QUARANTINE = Path(os.environ.get("MUSIC_QUARANTINE", "/music/quarantine"))
DATABASE_DIR = Path(os.environ.get("MUSIC_DATABASE_DIR", "/music/database"))
CONFIG_DIR = Path(os.environ.get("MUSIC_CONFIG_DIR", "/config"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "10"))
SETTLE_SECONDS = int(os.environ.get("SETTLE_SECONDS", "5"))
MB_ENABLED = os.environ.get("MUSICBRAINZ_ENABLED", "1") not in {"0", "false", "no"}
MB_USER_AGENT = os.environ.get("MUSICBRAINZ_USER_AGENT", "eugene-music-library-catalog/0.2 (homelab)")
AUDIO_EXTENSIONS = {".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".aiff", ".aif"}
PARTIAL_SUFFIXES = (".part", ".crdownload", ".tmp", ".download")

_seen = {}
_last_mb_request = 0.0


class MusicBrainzUnavailable(Exception):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.message = str(message)
        self.retry_after = retry_after


def log(message):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} {message}", flush=True)


def run(command, timeout=1800):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, 124, "", "timeout")


def is_audio(path, root=INBOX):
    try:
        relative = path.relative_to(root)
    except ValueError:
        relative = Path(path.name)
    if path.name.startswith(".") or any(part.startswith(".") for part in relative.parts):
        return False
    if path.name.lower().endswith(PARTIAL_SUFFIXES):
        return False
    return path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS


def audio_files(root):
    if not root.exists():
        return []
    return sorted(path for path in root.rglob("*") if is_audio(path, root))


def ready_files(root=None):
    global _seen
    root = Path(root) if root is not None else INBOX
    if not root.exists():
        return []
    now = time.monotonic()
    current = {}
    ready = []
    for path in audio_files(root):
        stat = path.stat()
        key = str(path)
        snapshot = (stat.st_size, stat.st_mtime_ns)
        current[key] = snapshot
        previous = _seen.get(key)
        if previous and previous[0] == snapshot:
            if now - previous[1] >= SETTLE_SECONDS:
                ready.append(path)
        else:
            _seen[key] = (snapshot, now)
    _seen = {key: value for key, value in _seen.items() if key in current}
    return ready


def remove_empty_inbox_dirs(root=None):
    root = Path(root) if root is not None else INBOX
    if not root.exists():
        return
    for directory in sorted((path for path in root.rglob("*") if path.is_dir()), key=lambda path: len(path.parts), reverse=True):
        try:
            if directory.name.startswith("."):
                continue
            directory.rmdir()
        except OSError:
            pass


def _parse_version_flags(value):
    if isinstance(value, list):
        return sorted(set(value))
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return sorted(set(parsed)) if isinstance(parsed, list) else []


def _existing_version_candidate(row):
    return {
        "file_id": row["id"],
        "recording_id": row["recording_id"],
        "path": row["path"],
        "title": row["title"],
        "version_key": row["version_key"],
        "version_type": row["version_type"],
        "version_flags": _parse_version_flags(row["version_flags"]),
        "duration": row["duration"],
        "sha256": row["sha256"],
        "quality_label": row["quality_label"],
    }


def _incoming_version_candidate(title, artist, album, version, version_key, duration, sha256, path, *, inbox_root=None):
    inbox = Path(inbox_root) if inbox_root is not None else INBOX
    return {
        "title": title,
        "artist": artist,
        "album": album,
        "base_title": version.get("base_title"),
        "version_type": version.get("version_type"),
        "version_flags": sorted(set(version.get("flags") or [])),
        "version_key": version_key,
        "duration": duration,
        "sha256": sha256,
        "source_path": path.relative_to(inbox).as_posix() if path.is_relative_to(inbox) else path.name,
    }


def fingerprint_audio(path):
    result = run(["fpcalc", "-raw", "-json", str(path)], timeout=300)
    if result.returncode != 0:
        raise RuntimeError(f"fpcalc failed: {result.stderr.strip()[:300]}")
    try:
        values = json.loads(result.stdout)["fingerprint"]
    except Exception as error:
        raise RuntimeError(f"fpcalc returned invalid JSON: {error}") from error
    if len(values) < 25:
        raise RuntimeError("fpcalc fingerprint is too short")
    return b"".join(int(value).to_bytes(4, "little", signed=False) for value in values)


def unique_quarantine_path(source, reason, *, quarantine_root=None):
    quarantine = Path(quarantine_root) if quarantine_root is not None else QUARANTINE
    destination_dir = quarantine / reason
    destination_dir.mkdir(parents=True, exist_ok=True)
    candidate = destination_dir / source.name
    if not candidate.exists():
        return candidate
    stamp = time.strftime("%Y%m%d-%H%M%S")
    index = 1
    candidate = destination_dir / f"{source.stem}.{stamp}{source.suffix}"
    while candidate.exists():
        candidate = destination_dir / f"{source.stem}.{stamp}-{index}{source.suffix}"
        index += 1
    return candidate


def quarantine_file(
    path,
    reason,
    db,
    sha256=None,
    title=None,
    artist=None,
    album=None,
    details=None,
    add_review=True,
    move_intent=None,
    *,
    inbox_root=None,
    quarantine_root=None,
):
    inbox = Path(inbox_root) if inbox_root is not None else INBOX
    quarantine = Path(quarantine_root) if quarantine_root is not None else QUARANTINE
    destination = unique_quarantine_path(path, reason, quarantine_root=quarantine)
    relative = path.relative_to(inbox).as_posix() if path.is_relative_to(inbox) else path.name
    logical_inbox = f"inbox/{relative}"
    logical_quarantine = _logical_path_for_file(destination, quarantine, "quarantine")
    if move_intent is not None:
        move_intent(path, destination, reason, {"outcome": reason})
    safe_move(path, destination)
    report = {
        "reason": reason,
        "original_path": logical_inbox,
        "quarantined_path": logical_quarantine,
        "sha256": sha256,
        "title": title,
        "artist": artist,
        "album": album,
        "details": details or {},
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    destination.with_name(destination.name + ".reason.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    review_id = None
    if add_review:
        review_id = db.add_review(logical_inbox, str(destination), sha256, title, artist, album, reason, details or {})
    db.add_history(logical_inbox, logical_quarantine, sha256, reason, review_id=review_id, note=json.dumps(details or {}, ensure_ascii=False)[:2000])
    log(f"QUARANTINE {relative} -> {destination}: {reason}")
    return review_id


def musicbrainz_lookup(title, artist, duration):
    global _last_mb_request
    if not MB_ENABLED:
        raise MusicBrainzUnavailable("disabled")
    query_parts = [f'recording:"{title.replace(chr(34), " ")}"']
    if artist:
        query_parts.append(f'artist:"{artist.replace(chr(34), " ")}"')
    params = urllib.parse.urlencode({"query": " AND ".join(query_parts), "fmt": "json", "limit": 10})
    request = urllib.request.Request(
        "https://musicbrainz.org/ws/2/recording/?" + params,
        headers={"User-Agent": MB_USER_AGENT, "Accept": "application/json"},
    )
    wait = 1.1 - (time.monotonic() - _last_mb_request)
    if wait > 0:
        time.sleep(wait)
    _last_mb_request = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.loads(response.read().decode("utf-8"))
        return data.get("recordings", [])
    except urllib.error.HTTPError as error:
        if error.code in (429, 500, 502, 503, 504):
            headers = getattr(error, "headers", None)
            retry_after = parse_retry_after(headers.get("Retry-After") if headers is not None else None)
            raise MusicBrainzUnavailable(f"MusicBrainz HTTP {error.code}.", retry_after=retry_after) from error
        if error.code == 400:
            return []
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise MusicBrainzUnavailable(f"MusicBrainz request failed: {type(error).__name__}.") from error


def mb_artist_display(recording):
    parts = []
    for credit in recording.get("artist-credit") or []:
        name = credit.get("name") or (credit.get("artist") or {}).get("name") or ""
        parts.append(name + (credit.get("joinphrase") or ""))
    return "".join(parts).strip()


def mb_artists(recording):
    artists = []
    featured_next = False
    for credit in recording.get("artist-credit") or []:
        name = credit.get("name") or (credit.get("artist") or {}).get("name") or ""
        if not name:
            continue
        role = "featured" if featured_next else "primary"
        artists.append({"name": name, "role": role, "musicbrainz_id": (credit.get("artist") or {}).get("id")})
        join = (credit.get("joinphrase") or "").casefold()
        featured_next = featured_next or "feat" in join or re.search(r"\bft\.?\b", join) is not None
    return artists


def mb_release_track(release, recording_title, duration):
    best = None
    for medium in release.get("media") or []:
        disc = medium.get("position") or 1
        for track in medium.get("track") or []:
            title_match = norm_text(track.get("title")) == norm_text(recording_title)
            length = track.get("length")
            duration_ok = not length or abs(float(length) / 1000.0 - float(duration)) <= 3.0
            if title_match and duration_ok:
                number = track.get("number")
                number = int(number) if str(number).isdigit() else None
                candidate = (0 if number else 1, int(disc), number or 1)
                if best is None or candidate < best[0]:
                    best = (candidate, number or 1, int(disc))
    return (best[1], best[2]) if best else (1, 1)


def build_meta_from_mb(base_title, input_title, duration, selected):
    recording = selected["recording"]
    release = selected.get("release")
    display = mb_artist_display(recording) or ""
    meta = {
        "title": recording.get("title") or input_title,
        "base_title": base_title,
        "artist_display": display,
        "artists": mb_artists(recording),
        "albumartist": None,
        "album": None,
        "release_date": None,
        "release_type": None,
        "compilation": False,
        "mb_recording_id": recording.get("id"),
        "mb_release_id": None,
        "mb_releasegroupid": None,
        "isrc": next((value for value in recording.get("isrcs") or [] if value), None),
        "track": None,
        "disc": None,
    }
    if release:
        group = release.get("release-group") or {}
        secondary = [str(value).casefold() for value in group.get("secondary-types") or []]
        release_credit = []
        for credit in release.get("artist-credit") or []:
            release_credit.append((credit.get("name") or (credit.get("artist") or {}).get("name") or "") + (credit.get("joinphrase") or ""))
        track, disc = mb_release_track(release, meta["title"], duration)
        meta.update({
            "album": release.get("title"),
            "albumartist": "".join(release_credit).strip() or display,
            "release_date": release.get("date"),
            "release_type": group.get("primary-type"),
            "compilation": "compilation" in secondary,
            "mb_release_id": release.get("id"),
            "mb_releasegroupid": group.get("id"),
            "track": track,
            "disc": disc,
        })
    return meta


def seed_library(db):
    for path in audio_files(LIBRARY):
        relative = path.relative_to(LIBRARY).as_posix()
        exists = db.conn.execute("SELECT 1 FROM files WHERE path=?", (relative,)).fetchone()
        if exists:
            continue
        try:
            metadata = validate_audio(path)
            tags = metadata["tags"]
            parsed = extract_metadata(path, tags)
            if not parsed.get("artist_display") or not parsed.get("title"):
                log(f"SEED SKIPPED {relative}: missing artist or title")
                continue
            version = classify_version(parsed["title"])
            raw_fp = fingerprint_audio(path)
            quality = quality_info(metadata["stream"])
            digest = sha256_file(path)
            existing = db.conn.execute("SELECT id, path FROM files WHERE sha256=?", (digest,)).fetchone()
            if existing:
                stored_path = existing["path"]
                if isinstance(stored_path, (bytes, bytearray)):
                    stored_path = bytes(stored_path).decode("utf-8")
                previous_path = LIBRARY / stored_path
                if stored_path != relative and not previous_path.exists():
                    db.conn.execute("UPDATE files SET path=? WHERE id=?", (relative, existing["id"]))
                    db.conn.commit()
                    log(f"RECONCILED {stored_path} -> {relative}")
                else:
                    log(f"SEED SKIPPED {relative}: sha256 already tracked at {stored_path}")
                continue
            artists = [{"name": name, "role": "primary", "musicbrainz_id": None} for name in split_artists(parsed["artist_display"])]
            if not artists:
                artists = [{"name": parsed["artist_display"], "role": "primary", "musicbrainz_id": None}]
            meta = {
                "title": parsed["title"],
                "base_title": version["base_title"],
                "artist_display": parsed["artist_display"],
                "artists": artists,
                "albumartist": parsed.get("albumartist") or parsed["artist_display"],
                "album": parsed.get("album"),
                "release_date": parsed.get("date"),
                "release_type": None,
                "compilation": False,
                "mb_recording_id": None,
                "mb_release_id": None,
                "mb_releasegroupid": None,
                "isrc": None,
                "track": parsed.get("track"),
                "disc": parsed.get("disc"),
            }
            file_info = {
                "path": relative,
                "source_path": relative,
                "sha256": digest,
                "fingerprint": raw_fp,
                "codec": quality["codec"],
                "bitrate": quality["bitrate"],
                "sample_rate": quality["sample_rate"],
                "bit_depth": quality["bit_depth"],
                "duration": metadata["duration"],
                "quality_rank": quality["quality_rank"],
                "lossless": quality["lossless"],
                "quality_label": quality["quality_label"],
                "source_type": "existing_library",
                "source_url": None,
            }
            ids = db.register_existing_file(meta, version, file_info)
            log(f"SEEDED {relative} as recording={ids.get('recording_id')} file={ids.get('file_id')}")
        except Exception as error:
            log(f"SEED ERROR {relative}: {type(error).__name__}: {error}")


def _outcome(code, *, review_id=None, recording_id=None, file_id=None, library_path=None):
    result = {"outcome": code}
    if review_id is not None:
        result["review_id"] = review_id
    if recording_id is not None:
        result["recording_id"] = recording_id
    if file_id is not None:
        result["file_id"] = file_id
    if library_path is not None:
        result["library_path"] = library_path
    return result


def process_file(path, db, duplicate_config=None, move_intent=None, *, inbox_root=None, library_root=None, quarantine_root=None):
    inbox = Path(inbox_root) if inbox_root is not None else INBOX
    library = Path(library_root) if library_root is not None else LIBRARY
    quarantine = Path(quarantine_root) if quarantine_root is not None else QUARANTINE
    explicit_roots = inbox != INBOX or quarantine != QUARANTINE

    def _quarantine(*args, **kwargs):
        if explicit_roots:
            kwargs.setdefault("inbox_root", inbox)
            kwargs.setdefault("quarantine_root", quarantine)
        return quarantine_file(*args, **kwargs)

    try:
        audio = validate_audio(path)
    except Exception as error:
        review_id = _quarantine(path, "decode_failed", db, details={"error": str(error)}, move_intent=move_intent)
        return _outcome("decode_failed", review_id=review_id)
    tags = audio["tags"]
    parsed = extract_metadata(path, tags)
    title = parsed.get("title")
    artist = parsed.get("artist_display")
    album = parsed.get("album")
    if not title or not artist:
        review_id = _quarantine(path, "missing_metadata", db, title=title, artist=artist, album=album, details={"tags_present": sorted(tags.keys())}, move_intent=move_intent)
        return _outcome("missing_metadata", review_id=review_id)
    try:
        digest = sha256_file(path)
    except Exception as error:
        review_id = _quarantine(path, "read_failed", db, title=title, artist=artist, album=album, details={"error": str(error)}, move_intent=move_intent)
        return _outcome("read_failed", review_id=review_id)
    incoming_version = classify_version(title)
    incoming_candidate = _incoming_version_candidate(
        title,
        artist,
        album,
        incoming_version,
        make_version_key(artist, incoming_version),
        audio["duration"],
        digest,
        path,
        inbox_root=inbox,
    )
    duplicate_result = exact_duplicate_result(db, digest, incoming_candidate)
    if duplicate_result:
        record_duplicate_result(db, duplicate_result, source="import")
        duplicate = duplicate_result["matched_file"]
        review_id = _quarantine(path, "duplicate_exact", db, sha256=digest, title=title, artist=artist, album=album,
                                    details={
                                        "existing_file": duplicate["path"],
                                        "existing_file_id": duplicate["file_id"],
                                        "duplicate_check": duplicate_result,
                                    }, add_review=False, move_intent=move_intent)
        return _outcome(
            "duplicate_exact",
            review_id=review_id,
            file_id=duplicate.get("file_id"),
            recording_id=duplicate.get("recording_id"),
        )
    override = db.get_override(digest)
    original_version = classify_version(parsed.get("title") or "")
    if override:
        om = override["metadata"]
        title = str(om.get("title") or title).strip()
        artist = str(om.get("artist") or om.get("artist_display") or artist).strip()
        album = om.get("album")
        version = classify_version(title)
        if om.get("version_type"):
            version["version_type"] = om["version_type"]
        if om.get("version_flags") is not None:
            version["flags"] = sorted(set(om.get("version_flags") or []))
        if om.get("base_title"):
            version["base_title"] = om["base_title"]
    else:
        version = classify_version(title)
    version_key = make_version_key(artist, version)
    try:
        raw_fp = fingerprint_audio(path)
        quality = quality_info(audio["stream"])
    except Exception as error:
        review_id = _quarantine(path, "fingerprint_failed", db, sha256=digest, title=title, artist=artist, album=album, details={"error": str(error)}, move_intent=move_intent)
        return _outcome("fingerprint_failed", review_id=review_id)
    new_array = fingerprint_from_raw(raw_fp)
    incoming_candidate = _incoming_version_candidate(
        title, artist, album, version, version_key, audio["duration"], digest, path,
        inbox_root=inbox,
    )
    duplicate_result = evaluate_duplicate(
        db,
        new_array,
        version_key,
        title,
        incoming_candidate,
        config=duplicate_config or DuplicateConfig.from_env(),
    )
    if duplicate_result["decision"] != "no_match":
        record_duplicate_result(db, duplicate_result, source="import")
        matched = duplicate_result["matched_file"]
        existing_candidate = {
            "file_id": matched.get("file_id"),
            "recording_id": matched.get("recording_id"),
            "path": matched.get("path"),
            "title": matched.get("title"),
            "version_key": matched.get("version_key"),
            "version_type": matched.get("version_type"),
            "version_flags": matched.get("version_flags") or [],
            "duration": matched.get("duration"),
            "sha256": matched.get("sha256"),
            "quality_label": matched.get("quality_label"),
        }
        details = {
            "match": {
                **existing_candidate,
                "similarity": duplicate_result["similarity"],
                "coverage": duplicate_result["coverage"],
                "offset_frames": duplicate_result["offset_frames"],
                "overlap_frames": duplicate_result["overlap_frames"],
                "score": duplicate_result["score"],
            },
            "version_key": version_key,
            "existing": existing_candidate,
            "incoming": incoming_candidate,
            "duplicate_check": duplicate_result,
        }
        if override:
            db.set_review_status(override["review_id"], "failed", "reprocess stopped by duplicate check")
        decision = duplicate_result["decision"]
        if decision == "duplicate_acoustic":
            review_id = _quarantine(path, "duplicate_acoustic", db, sha256=digest, title=title, artist=artist, album=album, details=details, add_review=False, move_intent=move_intent)
        elif decision == "review_similar_version":
            review_id = _quarantine(path, "review_similar_version", db, sha256=digest, title=title, artist=artist, album=album, details=details, move_intent=move_intent)
        else:
            review_id = _quarantine(path, "review_possible_duplicate", db, sha256=digest, title=title, artist=artist, album=album, details=details, move_intent=move_intent)
        return _outcome(
            decision,
            review_id=review_id,
            file_id=matched.get("file_id"),
            recording_id=matched.get("recording_id"),
        )
    if override:
        confidence = "manual_review"
        om = override["metadata"]
        artists = [{"name": name, "role": "primary", "musicbrainz_id": None} for name in split_artists(artist)]
        if not artists:
            artists = [{"name": artist, "role": "primary", "musicbrainz_id": None}]
        meta = {
            "title": title,
            "base_title": version["base_title"],
            "artist_display": artist,
            "artists": artists,
            "albumartist": om.get("albumartist") or (artist if album else None),
            "album": album,
            "release_date": om.get("date") or om.get("release_date"),
            "release_type": None,
            "compilation": False,
            "mb_recording_id": None,
            "mb_release_id": None,
            "mb_releasegroupid": None,
            "isrc": None,
            "track": om.get("track"),
            "disc": om.get("disc"),
        }
        decision = manual_override_decision(
            parsed,
            original_version,
            audio["duration"],
            om,
        )
    else:
        try:
            search_artist = (split_artists(artist) or [artist])[0]
            recordings = musicbrainz_lookup(title, search_artist, audio["duration"])
        except MusicBrainzUnavailable as error:
            log(f"RETRY {path.name}: MusicBrainz unavailable")
            raise RetryableJobError(
                "upstream_unavailable",
                "MusicBrainz temporarily unavailable.",
                retry_after=error.retry_after,
            ) from error
        evaluation = evaluate_musicbrainz_candidates(parsed, version, audio["duration"], recordings)
        decision = evaluation["decision"]
        if not evaluation["recording"]:
            review_id = _quarantine(path, "metadata_review", db, sha256=digest, title=title, artist=artist, album=album,
                                        details={
                                            "version": version,
                                            "musicbrainz_results": len(recordings),
                                            "duration": audio["duration"],
                                            "metadata_decision": decision,
                                        }, move_intent=move_intent)
            return _outcome("metadata_review", review_id=review_id)
        meta = build_meta_from_mb(
            version["base_title"],
            title,
            audio["duration"],
            {"recording": evaluation["recording"], "release": evaluation["release"]},
        )
        version = classify_version(meta["title"])
        confidence = decision["confidence"]
    final_version_key = make_version_key(meta, version)
    collision = db.active_version_key_exists(final_version_key)
    if collision:
        if override:
            db.set_review_status(override["review_id"], "failed", "reprocess stopped: version collision")
        review_id = _quarantine(path, "review_version_collision", db, sha256=digest, title=meta["title"], artist=meta["artist_display"], album=meta.get("album"),
                                    details={
                                        "version_key": final_version_key,
                                        "existing": _existing_version_candidate(collision),
                                        "incoming": _incoming_version_candidate(
                                            meta["title"],
                                            meta["artist_display"],
                                            meta.get("album"),
                                            version,
                                            final_version_key,
                                            audio["duration"],
                                            digest,
                                            path,
                                            inbox_root=inbox,
                                        ),
                                        "existing_file": collision["path"],
                                        "existing_title": collision["title"],
                                        "metadata_decision": decision,
                                    }, move_intent=move_intent)
        return _outcome("review_version_collision", review_id=review_id)
    try:
        final_path = import_to_library(path, meta, library, before_move=move_intent)
    except Exception as error:
        if override:
            db.set_review_status(override["review_id"], "failed", "reprocess import failed")
        details = {
            "error": f"{type(error).__name__}: {error}",
            "metadata_decision": decision,
        }
        if path.exists():
            review_id = _quarantine(path, "import_failed", db, sha256=digest, title=meta["title"], artist=meta["artist_display"], album=meta.get("album"), details=details, move_intent=move_intent)
            return _outcome("import_failed", review_id=review_id)
        relative_inbox = path.relative_to(inbox).as_posix() if path.is_relative_to(inbox) else path.name
        db.add_history(f"inbox/{relative_inbox}", None, digest, "import_failed_after_move", note=json.dumps(details, ensure_ascii=False)[:2000])
        log(f"ERROR import failed after source move: {details}")
        return _outcome("import_failed_after_move")
    relative_library_path = final_path.relative_to(library).as_posix()
    file_info = {
        "path": relative_library_path,
        "source_path": path.relative_to(inbox).as_posix() if path.is_relative_to(inbox) else path.name,
        "sha256": sha256_file(final_path),
        "fingerprint": raw_fp,
        "codec": quality["codec"],
        "bitrate": quality["bitrate"],
        "sample_rate": quality["sample_rate"],
        "bit_depth": quality["bit_depth"],
        "duration": audio["duration"],
        "quality_rank": quality["quality_rank"],
        "lossless": quality["lossless"],
        "quality_label": quality["quality_label"],
        "source_type": confidence,
        "source_url": f"https://musicbrainz.org/recording/{meta['mb_recording_id']}" if meta.get("mb_recording_id") else None,
    }
    ids = db.record_import(meta, version, file_info, confidence=confidence)
    if override:
        db.mark_override_applied(digest, ids["file_id"])
        db.set_review_status(override["review_id"], "resolved", f"imported manually as {relative_library_path}")
    outcome = "imported_manual" if override else "imported"
    relative_inbox = path.relative_to(inbox).as_posix() if path.is_relative_to(inbox) else path.name
    db.add_history(f"inbox/{relative_inbox}", None, digest, outcome, recording_id=ids["recording_id"], file_id=ids["file_id"], note=json.dumps({"library_path": relative_library_path, "mb_recording_id": meta.get("mb_recording_id"), "confidence": confidence, "metadata_decision": decision}, ensure_ascii=False))
    log(f"IMPORTED {relative_library_path} as {meta['artist_display']} - {meta['title']} [{version['version_type']}]")
    return _outcome(
        outcome,
        review_id=override.get("review_id") if override else None,
        recording_id=ids["recording_id"],
        file_id=ids["file_id"],
        library_path=relative_library_path,
    )


_LOGICAL_ROOT_PREFIXES = ("inbox", "library", "quarantine")
INGEST_HISTORY_OUTCOMES = frozenset({
    "imported",
    "imported_manual",
    "duplicate_exact",
    "duplicate_acoustic",
    "metadata_review",
    "decode_failed",
    "missing_metadata",
    "read_failed",
    "fingerprint_failed",
    "import_failed",
    "import_failed_after_move",
    "review_similar_version",
    "review_possible_duplicate",
    "review_version_collision",
})


def _normalize_logical_path(value, *, allowed=_LOGICAL_ROOT_PREFIXES):
    if value is None:
        raise ValueError("logical path is required")
    raw = str(value).strip().replace("\\", "/")
    if (
        not raw
        or "\x00" in raw
        or raw.startswith("/")
        or re.match(r"^[A-Za-z]:", raw)
    ):
        raise ValueError("logical path must be relative")
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("logical path must not contain traversal segments")
    if parts[0] not in allowed or len(parts) < 2:
        raise ValueError("logical path must include a known root prefix")
    return "/".join(parts)


def _logical_inbox_path(value):
    raw = str(value or "").strip().replace("\\", "/")
    if (
        not raw
        or "\x00" in raw
        or raw.startswith("/")
        or re.match(r"^[A-Za-z]:", raw)
    ):
        raise ValueError("inbox path must be a relative logical path")
    if raw in _LOGICAL_ROOT_PREFIXES:
        raise ValueError("inbox path must name a file inside inbox")
    if raw.startswith(("library/", "quarantine/")):
        raise ValueError("inbox path must stay inside inbox")
    if raw.startswith("inbox/"):
        return _normalize_logical_path(raw, allowed=("inbox",))
    return _normalize_logical_path("inbox/" + raw, allowed=("inbox",))


def _logical_path_for_file(path, root, prefix):
    root_resolved = Path(root).resolve(strict=False)
    try:
        relative = Path(path).resolve(strict=False).relative_to(root_resolved)
    except ValueError as error:
        raise ValueError("path is outside the configured root") from error
    relative_text = relative.as_posix()
    if relative_text in ("", "."):
        raise ValueError("path must name a file inside the configured root")
    return _normalize_logical_path(f"{prefix}/{relative_text}", allowed=(prefix,))


def _resolve_logical_path(value, *, inbox_root, library_root, quarantine_root):
    logical = _normalize_logical_path(value)
    prefix, _, relative = logical.partition("/")
    roots = {
        "inbox": inbox_root,
        "library": library_root,
        "quarantine": quarantine_root,
    }
    root = Path(roots[prefix]).resolve(strict=False)
    candidate = Path(roots[prefix]) / relative
    if not candidate.resolve(strict=False).is_relative_to(root):
        raise ValueError("logical path escapes the configured root")
    return candidate


def _logical_move_destination(destination, *, library_root, quarantine_root):
    try:
        return _logical_path_for_file(destination, library_root, "library")
    except ValueError:
        return _logical_path_for_file(destination, quarantine_root, "quarantine")


def _logical_library_path(value, *, library_root=None):
    library = Path(library_root) if library_root is not None else LIBRARY
    text = str(value or "").replace("\\", "/").strip()
    if not text:
        raise ValueError("library path is required")
    if text.startswith("library/"):
        return _normalize_logical_path(text, allowed=("library",))
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        try:
            return _logical_path_for_file(text, library, "library")
        except ValueError as error:
            raise ValueError("library path is unsafe") from error
    return _normalize_logical_path("library/" + text, allowed=("library",))


def _current_time(now):
    return now if now is not None else now_iso()


def _parse_timestamp(value):
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _timestamp_at_or_after(value, floor):
    if not floor:
        return True
    moment = _parse_timestamp(value)
    floor_moment = _parse_timestamp(floor)
    if moment is None or floor_moment is None:
        return str(value or "") >= str(floor)
    return moment >= floor_moment


def _timestamp_due(value, current):
    if not value:
        return True
    moment = _parse_timestamp(value)
    current_moment = _parse_timestamp(current)
    if moment is None or current_moment is None:
        return str(value) <= str(current)
    return moment <= current_moment


def _history_inbox_matches(value, logical_inbox):
    if value is None:
        return False
    try:
        logical = _logical_inbox_path(logical_inbox)
    except ValueError:
        return False
    relative = logical[len("inbox/"):]
    text = str(value).strip().replace("\\", "/")
    if not text:
        return False
    if text.startswith("./"):
        text = text[2:]
    if text in {logical, relative}:
        return True
    cleaned = text.lstrip("/")
    if cleaned in {logical, relative}:
        return True
    return cleaned.endswith("/" + logical)


def _find_ingest_completion(db, job, logical_inbox):
    floor = job.get("created_at")
    placeholders = ",".join("?" for _ in INGEST_HISTORY_OUTCOMES)
    history_rows = db.conn.execute(
        f"SELECT * FROM import_history WHERE outcome IN ({placeholders}) ORDER BY id DESC",
        tuple(sorted(INGEST_HISTORY_OUTCOMES)),
    ).fetchall()
    for row in history_rows:
        if not _history_inbox_matches(row["inbox_path"], logical_inbox):
            continue
        if not _timestamp_at_or_after(row["created_at"], floor):
            continue
        return {
            "source": "history",
            "id": row["id"],
            "outcome": row["outcome"],
            "review_id": row["review_id"],
            "recording_id": row["recording_id"],
            "file_id": row["file_id"],
        }
    review_rows = db.conn.execute(
        "SELECT * FROM review_queue ORDER BY id DESC"
    ).fetchall()
    for row in review_rows:
        if row["reason"] == "internal_error":
            continue
        if not _history_inbox_matches(row["inbox_path"], logical_inbox):
            continue
        if not _timestamp_at_or_after(row["created_at"], floor):
            continue
        return {
            "source": "review",
            "id": row["id"],
            "outcome": row["reason"],
            "review_id": row["id"],
            "recording_id": None,
            "file_id": None,
        }
    return None


def _find_ingest_internal_error(db, job, logical_inbox):
    floor = job.get("created_at")
    history_rows = db.conn.execute(
        "SELECT * FROM import_history WHERE outcome='internal_error' ORDER BY id DESC"
    ).fetchall()
    for row in history_rows:
        if not _history_inbox_matches(row["inbox_path"], logical_inbox):
            continue
        if not _timestamp_at_or_after(row["created_at"], floor):
            continue
        return {"source": "history", "id": row["id"]}
    review_rows = db.conn.execute(
        "SELECT * FROM review_queue WHERE reason='internal_error' ORDER BY id DESC"
    ).fetchall()
    for row in review_rows:
        if not _history_inbox_matches(row["inbox_path"], logical_inbox):
            continue
        if not _timestamp_at_or_after(row["created_at"], floor):
            continue
        return {"source": "review", "id": row["id"]}
    return None


def _outcome_result(db, outcome, logical_inbox, *, library_root=None):
    result = {
        "outcome": str(outcome.get("outcome") or "unknown"),
        "inbox_path": logical_inbox,
    }
    for key in ("review_id", "recording_id", "file_id"):
        value = outcome.get(key)
        if value is not None:
            result[key] = value
    library_path = outcome.get("library_path")
    if (
        not library_path
        and outcome.get("outcome") in {"imported", "imported_manual"}
        and outcome.get("file_id") is not None
    ):
        row = db.conn.execute(
            "SELECT path FROM files WHERE id=?", (outcome["file_id"],)
        ).fetchone()
        if row is not None:
            library_path = row["path"]
    if library_path:
        result["library_path"] = _logical_library_path(
            library_path, library_root=library_root
        )
    return result


def _completion_result(db, completion, logical_inbox, *, library_root=None):
    outcome = {
        "outcome": completion.get("outcome"),
        "review_id": completion.get("review_id"),
        "recording_id": completion.get("recording_id"),
        "file_id": completion.get("file_id"),
    }
    return _outcome_result(db, outcome, logical_inbox, library_root=library_root)


def _begin_immediate(db):
    if db.conn.in_transaction:
        db.conn.commit()
    db.conn.execute("BEGIN IMMEDIATE")


def _finish_ingest_success(db, job_id, worker_id, result_payload, *, now):
    stamp = _current_time(now)
    try:
        _begin_immediate(db)
        outcome = finish_job_success(
            db,
            job_id,
            worker_id,
            result_payload,
            now=stamp,
            audit={
                "action": "ingest.process.succeeded",
                "safe_details": result_payload,
            },
        )
        if outcome.get("status") == "succeeded":
            db.conn.commit()
        else:
            db.conn.rollback()
        return outcome
    except Exception:
        db.conn.rollback()
        raise


def _finish_failed_retryable_success(db, job, result_payload, *, now):
    stamp = _current_time(now)
    worker_id = job.get("worker_id") or "worker"
    result_json = json.dumps(result_payload, ensure_ascii=False)
    try:
        _begin_immediate(db)
        cursor = db.conn.execute(
            "UPDATE jobs SET status='succeeded', result_json=?, finished_at=?, "
            "updated_at=?, lease_until=NULL, next_run_at=NULL, error_code=NULL, "
            "error_summary=NULL WHERE id=? AND status='failed_retryable'",
            (result_json, stamp, stamp, job["id"]),
        )
        if cursor.rowcount != 1:
            db.conn.rollback()
            return {
                "job_id": job["id"],
                "status": "rejected",
                "current_status": job["status"],
                "error_code": "job_not_owned",
                "result": {},
            }
        attempt = db.conn.execute(
            "SELECT id FROM job_attempts WHERE job_id=? ORDER BY id DESC LIMIT 1",
            (job["id"],),
        ).fetchone()
        if attempt is not None:
            db.conn.execute(
                "UPDATE job_attempts SET status='succeeded', error_code=NULL, "
                "error_summary=NULL, finished_at=?, lease_until=NULL WHERE id=?",
                (stamp, attempt["id"]),
            )
        db.conn.execute(
            "INSERT INTO job_events(job_id, event, from_status, to_status, "
            "details_json, created_at) VALUES(?, 'completed', 'failed_retryable', "
            "'succeeded', ?, ?)",
            (job["id"], result_json, stamp),
        )
        db.conn.execute(
            "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, "
            "entity_type, entity_id, request_id, job_id, outcome, safe_details_json) "
            "VALUES(?, 'worker', ?, 'ingest.process.succeeded', ?, ?, NULL, ?, "
            "'succeeded', ?)",
            (
                stamp,
                worker_id,
                job.get("entity_type") or job["type"],
                job.get("entity_id"),
                job["id"],
                result_json,
            ),
        )
        db.conn.execute(
            "UPDATE worker_heartbeats SET last_success_job_id=?, "
            "last_success_job_type=?, last_success_at=?, updated_at=? WHERE worker_id=?",
            (job["id"], job["type"], stamp, stamp, worker_id),
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return {"job_id": job["id"], "status": "succeeded", "result": result_payload}


def _finish_reconciled_success(db, job, result_payload, *, now):
    worker_id = job.get("worker_id") or "worker"
    if job["status"] == "running":
        return _finish_ingest_success(
            db, job["id"], worker_id, result_payload, now=now
        )
    if job["status"] == "failed_retryable":
        return _finish_failed_retryable_success(
            db, job, result_payload, now=now
        )
    return {
        "job_id": job["id"],
        "status": "rejected",
        "current_status": job["status"],
        "error_code": "job_not_owned",
        "result": {},
    }


def _fail_failed_retryable_terminal(db, job, code, summary, *, now, clear_result=False):
    stamp = _current_time(now)
    worker_id = job.get("worker_id") or "worker"
    details = {"error_code": code, "error_summary": summary}
    result_fragment = ", result_json=NULL" if clear_result else ""
    try:
        _begin_immediate(db)
        cursor = db.conn.execute(
            "UPDATE jobs SET status='failed_terminal', error_code=?, "
            f"error_summary=?, next_run_at=NULL, finished_at=?, lease_until=NULL, "
            f"updated_at=?{result_fragment} WHERE id=? AND status='failed_retryable'",
            (code, summary, stamp, stamp, job["id"]),
        )
        if cursor.rowcount != 1:
            db.conn.rollback()
            return {
                "job_id": job["id"],
                "status": "rejected",
                "current_status": job["status"],
                "error_code": code,
                "error_summary": summary,
            }
        attempt = db.conn.execute(
            "SELECT id FROM job_attempts WHERE job_id=? ORDER BY id DESC LIMIT 1",
            (job["id"],),
        ).fetchone()
        if attempt is not None:
            db.conn.execute(
                "UPDATE job_attempts SET status='failed_terminal', error_code=?, "
                "error_summary=?, finished_at=?, lease_until=NULL WHERE id=?",
                (code, summary, stamp, attempt["id"]),
            )
        db.conn.execute(
            "INSERT INTO job_events(job_id, event, from_status, to_status, "
            "details_json, created_at) VALUES(?, 'failed', 'failed_retryable', "
            "'failed_terminal', ?, ?)",
            (job["id"], json.dumps(details, ensure_ascii=False), stamp),
        )
        db.conn.execute(
            "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, "
            "entity_type, entity_id, request_id, job_id, outcome, safe_details_json) "
            "VALUES(?, 'worker', ?, 'ingest.process.failed', ?, ?, NULL, ?, "
            "'failed', ?)",
            (
                stamp,
                worker_id,
                job.get("entity_type") or job["type"],
                job.get("entity_id"),
                job["id"],
                json.dumps(details, ensure_ascii=False),
            ),
        )
        db.conn.execute(
            "UPDATE worker_heartbeats SET last_error_code=?, last_error_summary=?, "
            "updated_at=? WHERE worker_id=?",
            (code, summary, stamp, worker_id),
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    return {
        "job_id": job["id"],
        "status": "failed_terminal",
        "error_code": code,
        "error_summary": summary,
    }


def _fail_ingest_job(
    db,
    job_id,
    worker_id,
    code,
    summary,
    *,
    retryable,
    retry_after=None,
    logical_inbox=None,
    clear_result=False,
    now=None,
):
    audit = {"safe_details": {"inbox_path": logical_inbox}} if logical_inbox else None
    return fail_job(
        db,
        job_id,
        worker_id,
        code,
        summary,
        retryable=retryable,
        retry_after=retry_after,
        now=_current_time(now),
        audit=audit,
        clear_result=clear_result,
    )


def enqueue_ready_files(db, paths, inbox_root, *, now=None):
    created = []
    root = Path(inbox_root)
    for path in paths or ():
        candidate = Path(path)
        if not candidate.is_file():
            continue
        try:
            logical = _logical_path_for_file(candidate, root, "inbox")
        except ValueError:
            log("SKIPPED ready file outside the configured inbox")
            continue
        try:
            stat = candidate.stat()
        except OSError:
            continue
        job_id = enqueue_ingest_job(
            db,
            inbox_path=logical,
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            source="watcher",
            now=now,
        )
        if job_id is not None:
            created.append(job_id)
    return created


def process_ingest_job(
    db,
    job_id,
    worker_id,
    *,
    inbox_root=None,
    library_root=None,
    quarantine_root=None,
    duplicate_config=None,
    now=None,
):
    inbox = Path(inbox_root) if inbox_root is not None else INBOX
    library = Path(library_root) if library_root is not None else LIBRARY
    quarantine = Path(quarantine_root) if quarantine_root is not None else QUARANTINE
    explicit_roots = (
        inbox != INBOX or library != LIBRARY or quarantine != QUARANTINE
    )
    process_roots = (
        {
            "inbox_root": inbox,
            "library_root": library,
            "quarantine_root": quarantine,
        }
        if explicit_roots
        else {}
    )
    job = load_job(db, job_id)
    if job is None:
        raise ValueError(f"job not found: {job_id}")
    if job["type"] != "ingest.process":
        return _fail_ingest_job(
            db,
            job_id,
            worker_id,
            "invalid_job_payload",
            "Job is not an ingest job.",
            retryable=False,
            now=now,
        )
    if job["status"] != "running" or job.get("worker_id") != worker_id:
        return fail_job(
            db,
            job_id,
            worker_id,
            "job_not_claimed",
            "Job must be claimed by this worker before processing.",
            retryable=False,
            now=_current_time(now),
        )
    payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
    try:
        logical_inbox = _logical_inbox_path(payload.get("inbox_path"))
    except ValueError:
        return _fail_ingest_job(
            db,
            job_id,
            worker_id,
            "invalid_job_payload",
            "Job payload has an invalid inbox path.",
            retryable=False,
            now=now,
        )
    try:
        source = _resolve_logical_path(
            logical_inbox,
            inbox_root=inbox,
            library_root=library,
            quarantine_root=quarantine,
        )
    except ValueError:
        return _fail_ingest_job(
            db,
            job_id,
            worker_id,
            "invalid_job_payload",
            "Job payload inbox path is outside the inbox root.",
            retryable=False,
            logical_inbox=logical_inbox,
            now=now,
        )
    intent = job.get("result") if isinstance(job.get("result"), dict) else {}
    has_move_intent = intent.get("step") == "moving"
    if has_move_intent or not source.is_file():
        completion = _find_ingest_completion(db, job, logical_inbox)
        if completion is not None:
            result_payload = _completion_result(
                db, completion, logical_inbox, library_root=library
            )
            return _finish_ingest_success(
                db, job_id, worker_id, result_payload, now=now
            )
        if _find_ingest_internal_error(db, job, logical_inbox) is not None:
            return _fail_ingest_job(
                db,
                job_id,
                worker_id,
                "internal_error",
                "Ingest handler failed unexpectedly.",
                retryable=False,
                logical_inbox=logical_inbox,
                clear_result=True,
                now=now,
            )
    if not source.is_file():
        if has_move_intent:
            return _defer_ingest_reconciliation(
                db,
                job_id,
                worker_id,
                "file_missing",
                "Inbox source file is missing; move reconciliation pending.",
                logical_inbox=logical_inbox,
                now=now,
            )
        return _fail_ingest_job(
            db,
            job_id,
            worker_id,
            "file_missing",
            "Inbox source file is missing.",
            retryable=False,
            logical_inbox=logical_inbox,
            now=now,
        )
    try:
        expected_size = (
            int(payload["size"]) if payload.get("size") is not None else None
        )
        expected_mtime = (
            int(payload["mtime_ns"]) if payload.get("mtime_ns") is not None else None
        )
    except (TypeError, ValueError):
        return _fail_ingest_job(
            db,
            job_id,
            worker_id,
            "invalid_job_payload",
            "Job payload snapshot fields are invalid.",
            retryable=False,
            logical_inbox=logical_inbox,
            now=now,
        )
    if expected_size is not None or expected_mtime is not None:
        stat = source.stat()
        if (
            expected_size is not None
            and stat.st_size != expected_size
        ) or (
            expected_mtime is not None
            and stat.st_mtime_ns != expected_mtime
        ):
            return _fail_ingest_job(
                db,
                job_id,
                worker_id,
                "source_changed",
                "Source file changed after the job was created.",
                retryable=False,
                logical_inbox=logical_inbox,
                now=now,
            )

    def move_intent(source_path, destination, kind, metadata):
        logical_source = _logical_path_for_file(source_path, inbox, "inbox")
        if logical_source != logical_inbox:
            raise RuntimeError("move source does not match job inbox path")
        logical_destination = _logical_move_destination(
            destination,
            library_root=library,
            quarantine_root=quarantine,
        )
        move_kind = "library" if logical_destination.startswith("library/") else "quarantine"
        intent_record = {
            "step": "moving",
            "source": logical_source,
            "inbox_path": logical_source,
            "destination": logical_destination,
            "kind": move_kind,
        }
        meta = metadata if isinstance(metadata, dict) else {}
        if move_kind == "quarantine":
            intent_record["reason"] = str(kind)
            intent_record["outcome"] = str(meta.get("outcome") or kind)
        else:
            intent_record["outcome"] = str(meta.get("outcome") or "imported")
        record_move_intent(
            db, job_id, worker_id, intent_record, now=_current_time(now)
        )

    try:
        outcome = process_file(
            source,
            db,
            duplicate_config,
            move_intent=move_intent,
            **process_roots,
        )
    except RetryableJobError as error:
        return _fail_ingest_job(
            db,
            job_id,
            worker_id,
            error.code,
            error.summary,
            retryable=True,
            retry_after=error.retry_after,
            logical_inbox=logical_inbox,
            now=now,
        )
    except TerminalJobError as error:
        return _fail_ingest_job(
            db,
            job_id,
            worker_id,
            error.code,
            error.summary,
            retryable=False,
            logical_inbox=logical_inbox,
            now=now,
        )
    except Exception as error:
        log(f"ERROR ingest job {job_id}: {type(error).__name__}")
        quarantine_succeeded = False
        try:
            if source.exists():
                quarantine_file(
                    source,
                    "internal_error",
                    db,
                    details={"error_type": type(error).__name__},
                    move_intent=move_intent,
                    **(
                        {
                            "inbox_root": inbox,
                            "quarantine_root": quarantine,
                        }
                        if explicit_roots
                        else {}
                    ),
                )
                quarantine_succeeded = True
        except Exception as quarantine_error:
            log(
                f"ERROR ingest quarantine {job_id}: "
                f"{type(quarantine_error).__name__}"
            )
        if quarantine_succeeded:
            return _fail_ingest_job(
                db,
                job_id,
                worker_id,
                "internal_error",
                "Ingest handler failed unexpectedly.",
                retryable=False,
                logical_inbox=logical_inbox,
                clear_result=True,
                now=now,
            )
        current_job = load_job(db, job_id)
        current_intent = (
            current_job.get("result")
            if current_job is not None and isinstance(current_job.get("result"), dict)
            else {}
        )
        if current_intent.get("step") == "moving" or not source.exists():
            return _defer_ingest_reconciliation(
                db,
                job_id,
                worker_id,
                "internal_error",
                "Ingest handler failed; move reconciliation pending.",
                logical_inbox=logical_inbox,
                now=now,
            )
        return _fail_ingest_job(
            db,
            job_id,
            worker_id,
            "internal_error",
            "Ingest handler failed unexpectedly.",
            retryable=False,
            logical_inbox=logical_inbox,
            clear_result=True,
            now=now,
        )
    result_payload = _outcome_result(
        db, outcome, logical_inbox, library_root=library
    )
    return _finish_ingest_success(
        db, job_id, worker_id, result_payload, now=now
    )


def _review_references_destination(db, destination, quarantine_root):
    destination_resolved = Path(destination).resolve(strict=False)
    try:
        logical = _logical_path_for_file(destination, quarantine_root, "quarantine")
    except ValueError:
        logical = None
    rows = db.conn.execute("SELECT quarantined_path FROM review_queue").fetchall()
    for row in rows:
        value = row["quarantined_path"]
        if not value:
            continue
        text = str(value).strip()
        if not text:
            continue
        candidate = Path(text)
        if candidate.is_absolute():
            if candidate.resolve(strict=False) == destination_resolved:
                return True
            continue
        normalized = text.replace("\\", "/")
        if normalized == logical:
            return True
        if normalized.startswith("quarantine/"):
            relative = normalized[len("quarantine/"):]
            candidate_path = Path(quarantine_root) / relative
            if candidate_path.resolve(strict=False) == destination_resolved:
                return True
        elif (Path(quarantine_root) / normalized).resolve(strict=False) == destination_resolved:
            return True
    return False


def _remove_empty_parent_dirs(start, root):
    root_resolved = Path(root).resolve(strict=False)
    current = Path(start)
    while True:
        try:
            current_resolved = current.resolve(strict=False)
        except OSError:
            break
        if current_resolved == root_resolved:
            break
        if not current_resolved.is_relative_to(root_resolved):
            break
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def _reconcile_due(job, current):
    if job["status"] == "running":
        lease = job.get("lease_until")
        if not lease:
            return True
        return _timestamp_due(lease, current)
    return _timestamp_due(job.get("next_run_at"), current)


def _requeue_reconciled(db, job, code, summary, now):
    worker_id = job.get("worker_id") or "worker"
    result = requeue_job_immediately(
        db, job["id"], worker_id, code, summary, now=now
    )
    return result


def _refresh_queued_snapshot(db, job_id, logical_source, source, now):
    payload = None
    try:
        payload = json.loads(
            db.conn.execute(
                "SELECT payload_json FROM jobs WHERE id=?", (job_id,)
            ).fetchone()["payload_json"]
            or "{}"
        )
    except (TypeError, ValueError):
        payload = None
    if not isinstance(payload, dict):
        return
    if "size" not in payload or "mtime_ns" not in payload:
        return
    try:
        stat = Path(source).stat()
    except OSError:
        return
    payload["size"] = stat.st_size
    payload["mtime_ns"] = stat.st_mtime_ns
    entity_id = ingest_snapshot_identity(
        logical_source, stat.st_size, stat.st_mtime_ns
    )
    try:
        _begin_immediate(db)
        db.conn.execute(
            "UPDATE jobs SET payload_json=?, entity_id=?, updated_at=? "
            "WHERE id=? AND status='queued'",
            (
                json.dumps(payload, ensure_ascii=False),
                entity_id,
                now,
                job_id,
            ),
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise


def _fail_reconciled_terminal(
    db, job, code, summary, *, now, logical_inbox=None, clear_result=False
):
    worker_id = job.get("worker_id") or "worker"
    if job["status"] == "running":
        audit = (
            {"safe_details": {"inbox_path": logical_inbox}}
            if logical_inbox
            else None
        )
        return fail_job(
            db,
            job["id"],
            worker_id,
            code,
            summary,
            retryable=False,
            now=now,
            audit=audit,
            clear_result=clear_result,
        )
    return _fail_failed_retryable_terminal(
        db, job, code, summary, now=now, clear_result=clear_result
    )


def _add_seconds(base, seconds):
    moment = _parse_timestamp(base) or datetime.fromisoformat(str(base))
    return (moment + timedelta(seconds=int(seconds))).isoformat(timespec="seconds")


def _ingest_max_attempts(job, policy):
    value = job.get("max_attempts")
    if value is None:
        return policy.max_attempts
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return policy.max_attempts
    return parsed if parsed > 0 else policy.max_attempts


def _record_reconcile_retry(
    db, job, code, summary, *, now, next_run_at, logical_inbox=None
):
    stamp = _current_time(now)
    code_text = str(code)
    summary_text = str(summary)
    worker_id = job.get("worker_id") or "worker"
    from_status = job["status"]
    if from_status not in ("running", "failed_retryable"):
        return {
            "job_id": job["id"],
            "status": "rejected",
            "current_status": job.get("status"),
            "error_code": code_text,
            "error_summary": summary_text,
        }
    policy = policy_for(job["type"])
    max_attempts = _ingest_max_attempts(job, policy)
    previous_attempt_count = int(job.get("attempt_count") or 0)
    if from_status == "failed_retryable":
        attempt_count = previous_attempt_count + 1
    else:
        attempt_count = previous_attempt_count
    will_retry = attempt_count < max_attempts
    target_status = "failed_retryable" if will_retry else "failed_terminal"
    event_name = "retry_scheduled" if will_retry else "failed"
    details = {
        "error_code": code_text,
        "error_summary": summary_text,
        "attempt_count": attempt_count,
        "max_attempts": max_attempts,
    }
    if will_retry:
        details["next_run_at"] = next_run_at
        details["retryable"] = True
    if logical_inbox:
        details["inbox_path"] = logical_inbox
    try:
        _begin_immediate(db)
        if from_status == "failed_retryable":
            if will_retry:
                cursor = db.conn.execute(
                    "UPDATE jobs SET status='failed_retryable', attempt_count=?, "
                    "error_code=?, error_summary=?, next_run_at=?, finished_at=NULL, "
                    "lease_until=NULL, updated_at=? "
                    "WHERE id=? AND status='failed_retryable' AND attempt_count=?",
                    (
                        attempt_count,
                        code_text,
                        summary_text,
                        next_run_at,
                        stamp,
                        job["id"],
                        previous_attempt_count,
                    ),
                )
            else:
                cursor = db.conn.execute(
                    "UPDATE jobs SET status='failed_terminal', attempt_count=?, "
                    "error_code=?, error_summary=?, next_run_at=NULL, finished_at=?, "
                    "lease_until=NULL, updated_at=? "
                    "WHERE id=? AND status='failed_retryable' AND attempt_count=?",
                    (
                        attempt_count,
                        code_text,
                        summary_text,
                        stamp,
                        stamp,
                        job["id"],
                        previous_attempt_count,
                    ),
                )
        else:
            if will_retry:
                cursor = db.conn.execute(
                    "UPDATE jobs SET status='failed_retryable', error_code=?, "
                    "error_summary=?, next_run_at=?, finished_at=NULL, lease_until=NULL, "
                    "updated_at=? WHERE id=? AND status='running'",
                    (code_text, summary_text, next_run_at, stamp, job["id"]),
                )
            else:
                cursor = db.conn.execute(
                    "UPDATE jobs SET status='failed_terminal', error_code=?, "
                    "error_summary=?, next_run_at=NULL, finished_at=?, lease_until=NULL, "
                    "updated_at=? WHERE id=? AND status='running'",
                    (code_text, summary_text, stamp, stamp, job["id"]),
                )
        if cursor.rowcount != 1:
            current = db.conn.execute(
                "SELECT status FROM jobs WHERE id=?", (job["id"],)
            ).fetchone()
            db.conn.rollback()
            return {
                "job_id": job["id"],
                "status": "rejected",
                "current_status": current["status"] if current is not None else None,
                "error_code": code_text,
                "error_summary": summary_text,
            }
        if from_status == "running":
            db.conn.execute(
                "UPDATE job_attempts SET status=?, error_code=?, error_summary=?, "
                "finished_at=?, lease_until=NULL "
                "WHERE job_id=? AND status='running'",
                (target_status, code_text, summary_text, stamp, job["id"]),
            )
        else:
            db.conn.execute(
                "INSERT INTO job_attempts(job_id, attempt_number, worker_id, status, "
                "error_code, error_summary, started_at, finished_at, lease_until) "
                "VALUES(?,?,?,?,?,?,?,?,NULL)",
                (
                    job["id"],
                    attempt_count,
                    worker_id,
                    target_status,
                    code_text,
                    summary_text,
                    stamp,
                    stamp,
                ),
            )
        db.conn.execute(
            "INSERT INTO job_events(job_id, event, from_status, to_status, "
            "details_json, created_at) VALUES(?, ?, ?, ?, ?, ?)",
            (
                job["id"],
                event_name,
                from_status,
                target_status,
                json.dumps(details, ensure_ascii=False),
                stamp,
            ),
        )
        db.conn.execute(
            "INSERT INTO audit_events(occurred_at, actor_type, actor_id, action, "
            "entity_type, entity_id, request_id, job_id, outcome, safe_details_json) "
            "VALUES(?, 'worker', ?, ?, ?, ?, NULL, ?, 'failed', ?)",
            (
                stamp,
                worker_id,
                f"{job['type']}.failed",
                job.get("entity_type") or job["type"],
                job.get("entity_id"),
                job["id"],
                json.dumps(details, ensure_ascii=False),
            ),
        )
        db.conn.execute(
            "UPDATE worker_heartbeats SET last_error_code=?, last_error_summary=?, "
            "updated_at=? WHERE worker_id=?",
            (code_text, summary_text, stamp, worker_id),
        )
        db.conn.commit()
    except Exception:
        db.conn.rollback()
        raise
    response = {
        "job_id": job["id"],
        "status": target_status,
        "error_code": code_text,
        "error_summary": summary_text,
    }
    if will_retry:
        response["next_run_at"] = next_run_at
    return response


def _fail_reconciled_retryable(db, job, code, summary, *, now, logical_inbox=None):
    if job.get("status") not in ("running", "failed_retryable"):
        return {
            "job_id": job["id"],
            "status": job.get("status"),
            "error_code": code,
            "error_summary": summary,
        }
    current = _current_time(now)
    policy = policy_for(job["type"])
    attempt_count = int(job.get("attempt_count") or 0)
    if job["status"] == "failed_retryable":
        attempt_count += 1
    delay = calculate_retry_delay(attempt_count, policy)
    next_run_at = _add_seconds(current, delay)
    return _record_reconcile_retry(
        db,
        job,
        code,
        summary,
        now=current,
        next_run_at=next_run_at,
        logical_inbox=logical_inbox,
    )


def _defer_ingest_reconciliation(
    db, job_id, worker_id, code, summary, *, logical_inbox=None, now=None
):
    job = load_job(db, job_id)
    if job is None:
        return {
            "job_id": job_id,
            "status": "rejected",
            "current_status": None,
            "error_code": code,
            "error_summary": summary,
        }
    if job["status"] != "running" or job.get("worker_id") != worker_id:
        return {
            "job_id": job_id,
            "status": "rejected",
            "current_status": job["status"],
            "error_code": code,
            "error_summary": summary,
        }
    current = _current_time(now)
    return _record_reconcile_retry(
        db,
        job,
        code,
        summary,
        now=current,
        next_run_at=current,
        logical_inbox=logical_inbox,
    )


def _catalog_import_completion(db, logical_source, logical_destination, *, library_root):
    if not logical_destination.startswith("library/"):
        return None
    relative = logical_destination[len("library/"):]
    row = db.conn.execute(
        "SELECT * FROM files WHERE path=? AND status='active' ORDER BY id DESC LIMIT 1",
        (relative,),
    ).fetchone()
    if row is None:
        return None
    outcome = "imported_manual" if row["source_type"] == "manual_review" else "imported"
    db.add_history(
        logical_source,
        None,
        row["sha256"],
        outcome,
        recording_id=row["recording_id"],
        file_id=row["id"],
        note=json.dumps(
            {"library_path": relative, "reconciled_from_catalog": True},
            ensure_ascii=False,
        )[:2000],
    )
    return _outcome_result(
        db,
        {
            "outcome": outcome,
            "recording_id": row["recording_id"],
            "file_id": row["id"],
            "library_path": relative,
        },
        logical_source,
        library_root=library_root,
    )


def reconcile_ingest_moves(
    db,
    *,
    inbox_root,
    library_root,
    quarantine_root,
    now=None,
    only_due=False,
):
    current = _current_time(now)
    results = []
    rows = db.conn.execute(
        "SELECT * FROM jobs WHERE type='ingest.process' "
        "AND status IN ('running', 'failed_retryable') "
        "ORDER BY created_at, id"
    ).fetchall()
    for row in rows:
        job = dict(row)
        try:
            intent = json.loads(job.get("result_json") or "{}")
        except (TypeError, ValueError):
            intent = {}
        if not isinstance(intent, dict) or intent.get("step") != "moving":
            continue
        if only_due and not _reconcile_due(job, current):
            continue
        try:
            payload = json.loads(job.get("payload_json") or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        source_value = (
            intent.get("source")
            or intent.get("inbox_path")
            or payload.get("inbox_path")
        )
        destination_value = intent.get("destination")
        try:
            logical_source = _logical_inbox_path(source_value)
            logical_destination = _normalize_logical_path(destination_value)
            if not logical_destination.startswith(("library/", "quarantine/")):
                raise ValueError("destination must be in library or quarantine")
            source = _resolve_logical_path(
                logical_source,
                inbox_root=inbox_root,
                library_root=library_root,
                quarantine_root=quarantine_root,
            )
            destination = _resolve_logical_path(
                logical_destination,
                inbox_root=inbox_root,
                library_root=library_root,
                quarantine_root=quarantine_root,
            )
        except ValueError:
            result = _fail_reconciled_terminal(
                db,
                job,
                "reconcile_required",
                "Ingest move intent is invalid and requires operator reconciliation.",
                now=current,
            )
            result["action"] = "reconcile_required"
            results.append(result)
            continue
        completion = _find_ingest_completion(db, job, logical_source)
        if completion is not None:
            result_payload = _completion_result(
                db, completion, logical_source, library_root=library_root
            )
            result = _finish_reconciled_success(
                db, job, result_payload, now=current
            )
            result["action"] = "reconciled_success"
            results.append(result)
            continue
        if _find_ingest_internal_error(db, job, logical_source) is not None:
            result = _fail_reconciled_terminal(
                db,
                job,
                "internal_error",
                "Ingest handler failed unexpectedly.",
                now=current,
                logical_inbox=logical_source,
                clear_result=True,
            )
            result["action"] = "failed_terminal"
            results.append(result)
            continue
        source_exists = source.exists()
        destination_exists = destination.exists()
        if source_exists and destination_exists:
            result = _fail_reconciled_terminal(
                db,
                job,
                "reconcile_required",
                "Both source and destination exist for an ingest move intent.",
                now=current,
                logical_inbox=logical_source,
            )
            result["action"] = "reconcile_required"
            results.append(result)
            continue
        if not source_exists and not destination_exists:
            result = _fail_reconciled_terminal(
                db,
                job,
                "reconcile_required",
                "Neither source nor destination exists for an ingest move intent.",
                now=current,
                logical_inbox=logical_source,
            )
            result["action"] = "reconcile_required"
            results.append(result)
            continue
        if source_exists and not destination_exists:
            result = _requeue_reconciled(
                db,
                job,
                "move_not_started",
                "Ingest move had not started; job requeued.",
                current,
            )
            if result.get("status") == "queued":
                _refresh_queued_snapshot(
                    db, job["id"], logical_source, source, current
                )
            result["action"] = "rolled_back"
            results.append(result)
            continue
        if logical_destination.startswith("library/"):
            catalog_payload = _catalog_import_completion(
                db,
                logical_source,
                logical_destination,
                library_root=library_root,
            )
            if catalog_payload is not None:
                result = _finish_reconciled_success(
                    db, job, catalog_payload, now=current
                )
                result["action"] = "reconciled_success"
                results.append(result)
                continue
        reason_file = None
        try:
            if logical_destination.startswith("quarantine/"):
                candidate = destination.with_name(
                    destination.name + ".reason.json"
                )
                if candidate.exists() and not _review_references_destination(
                    db, destination, quarantine_root
                ):
                    reason_file = candidate
            safe_move(destination, source)
            if reason_file is not None:
                try:
                    reason_file.unlink()
                except OSError as error:
                    log(
                        f"WARN could not remove quarantined reason file "
                        f"{job['id']}: {type(error).__name__}"
                    )
            cleanup_root = (
                library_root
                if logical_destination.startswith("library/")
                else quarantine_root
            )
            _remove_empty_parent_dirs(destination.parent, cleanup_root)
        except Exception as error:
            log(f"ERROR rollback ingest move {job['id']}: {type(error).__name__}")
            result = _fail_reconciled_retryable(
                db,
                job,
                "move_failed",
                "Could not roll back ingest move to inbox.",
                now=current,
                logical_inbox=logical_source,
            )
            result["action"] = "rollback_failed"
            results.append(result)
            continue
        result = _requeue_reconciled(
            db,
            job,
            "move_rolled_back",
            "Ingest move was rolled back to inbox for retry.",
            current,
        )
        if result.get("status") == "queued":
            _refresh_queued_snapshot(db, job["id"], logical_source, source, current)
        result["action"] = "rolled_back"
        results.append(result)
    return results


def recover_worker_state(
    db,
    *,
    worker_id,
    inbox_root=None,
    library_root=None,
    quarantine_root=None,
    now=None,
):
    inbox = Path(inbox_root) if inbox_root is not None else INBOX
    library = Path(library_root) if library_root is not None else LIBRARY
    quarantine = Path(quarantine_root) if quarantine_root is not None else QUARANTINE
    current = _current_time(now)
    recovered_jobs = recover_expired_jobs(db, now=current, startup=True)
    from review_worker import reconcile_review_jobs

    review_reconciled = reconcile_review_jobs(
        db,
        inbox_dir=inbox,
        quarantine_dir=quarantine,
        now=current,
        only_due=False,
    )
    ingest_reconciled = reconcile_ingest_moves(
        db,
        inbox_root=inbox,
        library_root=library,
        quarantine_root=quarantine,
        now=current,
        only_due=False,
    )
    return {
        "worker_id": worker_id,
        "recovered_jobs": recovered_jobs,
        "review_reconciled": review_reconciled,
        "ingest_reconciled": ingest_reconciled,
    }


def run_worker_iteration(
    db,
    *,
    worker_id,
    inbox_root=None,
    library_root=None,
    quarantine_root=None,
    ready_paths=None,
    now=None,
    max_jobs=20,
    heartbeat=None,
):
    inbox = Path(inbox_root) if inbox_root is not None else INBOX
    library = Path(library_root) if library_root is not None else LIBRARY
    quarantine = Path(quarantine_root) if quarantine_root is not None else QUARANTINE
    stamp = _current_time(now)
    if heartbeat is not None and hasattr(heartbeat, "set_current_job"):
        heartbeat.set_current_job(None, None)
    refresh_worker(db, worker_id, status="idle", now=stamp)
    from review_worker import reconcile_review_jobs

    review_reconciled = reconcile_review_jobs(
        db,
        inbox_dir=inbox,
        quarantine_dir=quarantine,
        now=stamp,
        only_due=True,
    )
    ingest_reconciled = reconcile_ingest_moves(
        db,
        inbox_root=inbox,
        library_root=library,
        quarantine_root=quarantine,
        now=stamp,
        only_due=True,
    )
    promoted = promote_due_jobs(db, now=stamp)
    recovered = recover_expired_jobs(db, now=stamp, startup=False)
    if ready_paths is None:
        if inbox == INBOX:
            paths = ready_files()
        else:
            paths = ready_files(inbox)
    else:
        paths = ready_paths
    enqueued = enqueue_ready_files(db, paths, inbox, now=stamp)
    processed = []
    for _ in range(max(0, int(max_jobs))):
        claim_time = _current_time(now)
        job = claim_next_job(
            db,
            worker_id,
            job_types=("review.apply", "ingest.process"),
            now=claim_time,
        )
        if job is None:
            break
        if heartbeat is not None and hasattr(heartbeat, "set_current_job"):
            heartbeat.set_current_job(job["id"], job["type"])
        refresh_worker(
            db,
            worker_id,
            status="running",
            current_job_id=job["id"],
            current_job_type=job["type"],
            lease_seconds=lease_seconds_from_env(),
            now=claim_time,
        )
        try:
            if job["type"] == "ingest.process":
                result = process_ingest_job(
                    db,
                    job["id"],
                    worker_id,
                    inbox_root=inbox,
                    library_root=library,
                    quarantine_root=quarantine,
                    now=now,
                )
            elif job["type"] == "review.apply":
                from review_worker import process_review_job

                result = process_review_job(
                    db,
                    job["id"],
                    worker_id=worker_id,
                    inbox_dir=inbox,
                    quarantine_dir=quarantine,
                    now=claim_time,
                )
            else:
                result = fail_job(
                    db,
                    job["id"],
                    worker_id,
                    "unsupported_job_type",
                    "Unsupported job type.",
                    retryable=False,
                    now=claim_time,
                )
        except Exception as error:
            log(f"ERROR job {job['id']}: {type(error).__name__}")
            result = {
                "job_id": job["id"],
                "status": "error",
                "error_type": type(error).__name__,
            }
        finally:
            if heartbeat is not None and hasattr(heartbeat, "set_current_job"):
                heartbeat.set_current_job(None, None)
        try:
            refresh_worker(
                db,
                worker_id,
                status="idle",
                now=now if now is not None else now_iso(),
            )
        except Exception as error:
            log(f"ERROR heartbeat refresh {worker_id}: {type(error).__name__}")
        processed.append(result)
    remove_empty_inbox_dirs(inbox)
    return {
        "worker_id": worker_id,
        "promoted": promoted,
        "review_reconciled": review_reconciled,
        "ingest_reconciled": ingest_reconciled,
        "recovered": recovered,
        "enqueued": enqueued,
        "processed": processed,
    }


def run_worker_loop(
    db,
    *,
    worker_id,
    inbox_root=None,
    library_root=None,
    quarantine_root=None,
    stop_event,
    heartbeat=None,
    now_fn=None,
):
    inbox = Path(inbox_root) if inbox_root is not None else INBOX
    library = Path(library_root) if library_root is not None else LIBRARY
    quarantine = Path(quarantine_root) if quarantine_root is not None else QUARANTINE
    last_stamp = None
    try:
        while not stop_event.is_set():
            stamp = now_fn() if now_fn is not None else None
            last_stamp = stamp or last_stamp
            try:
                if heartbeat is not None and hasattr(heartbeat, "set_current_job"):
                    heartbeat.set_current_job(None, None)
                refresh_worker(
                    db,
                    worker_id,
                    status="idle",
                    now=stamp if stamp is not None else now_iso(),
                )
            except Exception as error:
                log(f"ERROR heartbeat refresh {worker_id}: {type(error).__name__}")
            try:
                run_worker_iteration(
                    db,
                    worker_id=worker_id,
                    inbox_root=inbox,
                    library_root=library,
                    quarantine_root=quarantine,
                    now=stamp,
                    heartbeat=heartbeat,
                )
            except Exception as error:
                log(f"ERROR worker iteration: {type(error).__name__}")
            if stop_event.is_set():
                break
            deadline = time.monotonic() + max(0.0, float(POLL_SECONDS))
            while not stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                stop_event.wait(min(0.5, remaining))
    finally:
        if heartbeat is not None:
            try:
                if hasattr(heartbeat, "set_current_job"):
                    heartbeat.set_current_job(None, None)
                if hasattr(heartbeat, "stop"):
                    heartbeat.stop()
            except Exception:
                pass
        try:
            mark_worker_stopped(
                db,
                worker_id,
                now=last_stamp if last_stamp is not None else None,
            )
        except Exception as error:
            log(f"ERROR marking worker stopped {worker_id}: {type(error).__name__}")


def list_review(db):
    rows = db.conn.execute("SELECT id, reason, title, artist, album, quarantined_path, created_at FROM review_queue WHERE status='pending' ORDER BY id").fetchall()
    for row in rows:
        print(json.dumps(dict(row), ensure_ascii=False))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed-only", action="store_true")
    parser.add_argument("--list-review", action="store_true")
    parser.add_argument("--recompute-duplicates", action="store_true")
    parser.add_argument("--scan-quality", action="store_true")
    args = parser.parse_args(argv)
    try:
        duplicate_config = DuplicateConfig.from_env()
    except ValueError as error:
        print(f"error: invalid duplicate configuration: {error}", file=sys.stderr)
        return 2
    for directory in (INBOX, LIBRARY, QUARANTINE, DATABASE_DIR, CONFIG_DIR):
        directory.mkdir(parents=True, exist_ok=True)
    db = CatalogDB(DATABASE_DIR / "catalog.sqlite3")
    if args.list_review:
        list_review(db)
        db.close()
        return 0
    if args.recompute_duplicates:
        lock = (CONFIG_DIR / "catalog-worker.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another catalog worker is already running")
            db.close()
            return 1
        try:
            results = recompute_duplicates(db, config=duplicate_config)
        finally:
            lock.close()
        print(json.dumps(results, ensure_ascii=False, indent=2))
        db.close()
        return 0
    if args.scan_quality:
        lock = (CONFIG_DIR / "catalog-worker.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another catalog worker is already running")
            db.close()
            return 1
        try:
            result = scan_quality_upgrades(db, commit=False)
            db.conn.commit()
        finally:
            lock.close()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        db.close()
        return 0
    lock = (CONFIG_DIR / "catalog-worker.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another catalog worker is already running")
        db.close()
        return 1
    seed_library(db)
    if args.seed_only:
        log(f"seed complete: {json.dumps(db.counts(), ensure_ascii=False)}")
        lock.close()
        db.close()
        return 0
    log(f"started: inbox={INBOX} library={LIBRARY} quarantine={QUARANTINE} database={db.path} mb={MB_ENABLED} poll={POLL_SECONDS}s settle={SETTLE_SECONDS}s")
    worker_id = worker_id_from_env()
    heartbeat = None
    stop_event = threading.Event()

    def request_stop(signum, frame):
        stop_event.set()

    try:
        register_worker(db, worker_id)
        heartbeat = HeartbeatThread(
            str(db.path),
            worker_id,
            interval_seconds=heartbeat_seconds_from_env(),
            lease_seconds=lease_seconds_from_env(),
        )
        heartbeat.start()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, request_stop)
            except (ValueError, OSError):
                pass
        recover_worker_state(
            db,
            worker_id=worker_id,
            inbox_root=INBOX,
            library_root=LIBRARY,
            quarantine_root=QUARANTINE,
        )
        run_worker_loop(
            db,
            worker_id=worker_id,
            inbox_root=INBOX,
            library_root=LIBRARY,
            quarantine_root=QUARANTINE,
            stop_event=stop_event,
            heartbeat=heartbeat,
        )
    finally:
        if heartbeat is not None:
            heartbeat.set_current_job(None, None)
            heartbeat.stop()
        mark_worker_stopped(db, worker_id)
        lock.close()
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
