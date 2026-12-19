#!/usr/bin/env python3
import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from catalog_core import (
    CatalogDB,
    classify_version,
    fingerprint_from_raw,
    make_version_key,
    norm_text,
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
from job_runtime import RetryableJobError, parse_retry_after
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


def ready_files():
    global _seen
    if not INBOX.exists():
        return []
    now = time.monotonic()
    current = {}
    ready = []
    for path in audio_files(INBOX):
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


def remove_empty_inbox_dirs():
    if not INBOX.exists():
        return
    for directory in sorted((path for path in INBOX.rglob("*") if path.is_dir()), key=lambda path: len(path.parts), reverse=True):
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


def _incoming_version_candidate(title, artist, album, version, version_key, duration, sha256, path):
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
        "source_path": path.relative_to(INBOX).as_posix() if path.is_relative_to(INBOX) else path.name,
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


def unique_quarantine_path(source, reason):
    destination_dir = QUARANTINE / reason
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


def quarantine_file(path, reason, db, sha256=None, title=None, artist=None, album=None, details=None, add_review=True, move_intent=None):
    destination = unique_quarantine_path(path, reason)
    original = str(path)
    relative = path.relative_to(INBOX).as_posix() if path.is_relative_to(INBOX) else path.name
    if move_intent is not None:
        move_intent(path, destination, reason, {"outcome": reason})
    safe_move(path, destination)
    report = {
        "reason": reason,
        "original_path": original,
        "quarantined_path": str(destination),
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
        review_id = db.add_review(relative, str(destination), sha256, title, artist, album, reason, details or {})
    db.add_history(relative, str(destination), sha256, reason, review_id=review_id, note=json.dumps(details or {}, ensure_ascii=False)[:2000])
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


def process_file(path, db, duplicate_config=None, move_intent=None):
    try:
        audio = validate_audio(path)
    except Exception as error:
        review_id = quarantine_file(path, "decode_failed", db, details={"error": str(error)}, move_intent=move_intent)
        return _outcome("decode_failed", review_id=review_id)
    tags = audio["tags"]
    parsed = extract_metadata(path, tags)
    title = parsed.get("title")
    artist = parsed.get("artist_display")
    album = parsed.get("album")
    if not title or not artist:
        review_id = quarantine_file(path, "missing_metadata", db, title=title, artist=artist, album=album, details={"tags_present": sorted(tags.keys())}, move_intent=move_intent)
        return _outcome("missing_metadata", review_id=review_id)
    try:
        digest = sha256_file(path)
    except Exception as error:
        review_id = quarantine_file(path, "read_failed", db, title=title, artist=artist, album=album, details={"error": str(error)}, move_intent=move_intent)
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
    )
    duplicate_result = exact_duplicate_result(db, digest, incoming_candidate)
    if duplicate_result:
        record_duplicate_result(db, duplicate_result, source="import")
        duplicate = duplicate_result["matched_file"]
        review_id = quarantine_file(path, "duplicate_exact", db, sha256=digest, title=title, artist=artist, album=album,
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
        review_id = quarantine_file(path, "fingerprint_failed", db, sha256=digest, title=title, artist=artist, album=album, details={"error": str(error)}, move_intent=move_intent)
        return _outcome("fingerprint_failed", review_id=review_id)
    new_array = fingerprint_from_raw(raw_fp)
    incoming_candidate = _incoming_version_candidate(
        title, artist, album, version, version_key, audio["duration"], digest, path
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
            review_id = quarantine_file(path, "duplicate_acoustic", db, sha256=digest, title=title, artist=artist, album=album, details=details, add_review=False, move_intent=move_intent)
        elif decision == "review_similar_version":
            review_id = quarantine_file(path, "review_similar_version", db, sha256=digest, title=title, artist=artist, album=album, details=details, move_intent=move_intent)
        else:
            review_id = quarantine_file(path, "review_possible_duplicate", db, sha256=digest, title=title, artist=artist, album=album, details=details, move_intent=move_intent)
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
            review_id = quarantine_file(path, "metadata_review", db, sha256=digest, title=title, artist=artist, album=album,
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
        review_id = quarantine_file(path, "review_version_collision", db, sha256=digest, title=meta["title"], artist=meta["artist_display"], album=meta.get("album"),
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
                                        ),
                                        "existing_file": collision["path"],
                                        "existing_title": collision["title"],
                                        "metadata_decision": decision,
                                    }, move_intent=move_intent)
        return _outcome("review_version_collision", review_id=review_id)
    try:
        final_path = import_to_library(path, meta, LIBRARY, before_move=move_intent)
    except Exception as error:
        if override:
            db.set_review_status(override["review_id"], "failed", "reprocess import failed")
        details = {
            "error": f"{type(error).__name__}: {error}",
            "metadata_decision": decision,
        }
        if path.exists():
            review_id = quarantine_file(path, "import_failed", db, sha256=digest, title=meta["title"], artist=meta["artist_display"], album=meta.get("album"), details=details, move_intent=move_intent)
            return _outcome("import_failed", review_id=review_id)
        db.add_history(path.name, None, digest, "import_failed_after_move", note=json.dumps(details, ensure_ascii=False)[:2000])
        log(f"ERROR import failed after source move: {details}")
        return _outcome("import_failed_after_move")
    relative_library_path = final_path.relative_to(LIBRARY).as_posix()
    file_info = {
        "path": relative_library_path,
        "source_path": path.relative_to(INBOX).as_posix(),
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
    db.add_history(path.relative_to(INBOX).as_posix(), None, digest, outcome, recording_id=ids["recording_id"], file_id=ids["file_id"], note=json.dumps({"library_path": relative_library_path, "mb_recording_id": meta.get("mb_recording_id"), "confidence": confidence, "metadata_decision": decision}, ensure_ascii=False))
    log(f"IMPORTED {relative_library_path} as {meta['artist_display']} - {meta['title']} [{version['version_type']}]")
    return _outcome(
        outcome,
        review_id=override.get("review_id") if override else None,
        recording_id=ids["recording_id"],
        file_id=ids["file_id"],
        library_path=relative_library_path,
    )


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
        db.close()
        return 0
    log(f"started: inbox={INBOX} library={LIBRARY} quarantine={QUARANTINE} database={db.path} mb={MB_ENABLED} poll={POLL_SECONDS}s settle={SETTLE_SECONDS}s")
    while True:
        try:
            for path in ready_files():
                if path.exists():
                    try:
                        process_file(path, db, duplicate_config)
                    except Exception as error:
                        log(f"ERROR processing {path}: {type(error).__name__}: {error}")
                        if path.exists():
                            quarantine_file(path, "internal_error", db, details={"error": f"{type(error).__name__}: {error}"})
                    _seen.pop(str(path), None)
            remove_empty_inbox_dirs()
        except Exception as error:
            log(f"ERROR main loop: {type(error).__name__}: {error}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
