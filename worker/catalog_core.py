import hashlib
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone

import numpy as np
from duplicate_service import compare_fingerprints  # noqa: F401

SCHEMA_VERSION = 8
LOSSLESS_CODECS = {"flac", "alac", "wavpack", "ape", "aiff", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_s16be", "pcm_s24be"}
VERSION_CONTEXT_WORDS = (
    r"(?:version|mix|edit|edition|recording|session|concert|cut|play|audio|"
    r"исполнение|версия|микс|редакция|запись|концерт)"
)
VERSION_PRIORITY = [
    "slowed",
    "sped_up",
    "remix",
    "acoustic",
    "instrumental",
    "live",
    "radio_edit",
    "extended",
    "remaster",
    "cover",
    "bass_boosted",
    "8d",
    "other",
]


def _direct_marker(term):
    return rf"(?<!\w)(?:{term})(?!\w)"


def _contextual_marker(term):
    return (
        rf"[\(\[][^)\]]*(?<!\w)(?:{term})(?!\w)[^)\]]*[\)\]]"
        rf"|\s[-\u2013\u2014]\s*(?:\d{{4}}\s+)?(?:{term})(?:\s+\d{{4}})?\b"
        rf"|(?:^|\s)(?:{term})(?:\s*[- ]\s*|\s+){VERSION_CONTEXT_WORDS}\b"
        rf"|(?:^|\s){VERSION_CONTEXT_WORDS}(?:\s*[- ]\s*|\s+)(?:{term})\b"
        rf"|(?:^|\s)(?:{term})\s+\d{{4}}\s*$"
    )


def _segment_marker(term):
    return (
        rf"^(?:\d{{4}}\s+)?(?:{term})"
        rf"(?:(?:\s*[- ]\s*|\s+){VERSION_CONTEXT_WORDS})?"
        rf"(?:\s+\d{{4}})?$"
    )


VERSION_TERMS = [
    ("slowed", r"slowed(?:\s+down)?|замедленн\w*|замедлено|слоудаун", "direct"),
    ("sped_up", r"sped[- ]?up|speed(?:ed)?[- ]?up|nightcore|ускоренн\w*|ускорено|спид[- ]?ап|найткор", "direct"),
    ("remix", r"remix|rmx|bootleg|mashup|flip|rework|рем[ие]кс\w*|бутлег|мэшап", "direct"),
    (
        "acoustic",
        r"acoustic|unplugged|акустик\w*|акустическ\w*|анплагд",
        "context",
    ),
    (
        "instrumental",
        r"instrumental|karaoke|минусовк\w*|инструментал\w*|караоке",
        "context",
    ),
    (
        "live",
        r"live(?:\s+(?:at|from|in|version|recording|session|concert)\b[^)\]]*)?|"
        r"концертн\w*|живое\s+исполнение|живь[её]м|концерт",
        "context",
    ),
    ("radio_edit", r"radio\s+edit|радио[- ]?(?:версия|редакция)", "direct"),
    ("extended", r"extended|расширенн\w*|удлин[её]нн\w*", "context"),
    ("remaster", r"remaster\w*|ремастер\w*|ремастеринг", "context"),
    ("cover", r"cover|кавер", "context"),
    ("bass_boosted", r"bass\s+boosted|бас\s*буст(?:ед)?", "direct"),
    ("8d", r"8d", "direct"),
]

VERSION_PATTERNS = [
    (name, _direct_marker(term) if mode == "direct" else _contextual_marker(term))
    for name, term, mode in VERSION_TERMS
]
VERSION_SEGMENT_PATTERNS = [
    (name, _direct_marker(term) if mode == "direct" else _segment_marker(term))
    for name, term, mode in VERSION_TERMS
]
VERSION_SUFFIX_PATTERNS = []
for _name, _term, _mode in VERSION_TERMS:
    if _mode == "direct":
        VERSION_SUFFIX_PATTERNS.append(rf"\s*(?<!\w)(?:{_term})(?!\w)(?:\s+\d{{4}})?\s*$")
    else:
        VERSION_SUFFIX_PATTERNS.append(
            rf"\s+(?:{_term})(?:\s*[- ]\s*|\s+){VERSION_CONTEXT_WORDS}\b\s*$"
        )
        VERSION_SUFFIX_PATTERNS.append(
            rf"\s+{VERSION_CONTEXT_WORDS}(?:\s*[- ]\s*|\s+)(?:{_term})\b\s*$"
        )
        VERSION_SUFFIX_PATTERNS.append(rf"\s+(?:{_term})\s+\d{{4}}\s*$")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm_text(value):
    text = unicodedata.normalize("NFKC", value or "").casefold().replace("ё", "е")
    text = text.replace("\u2013", "-").replace("\u2014", "-")
    return " ".join(re.findall(r"[^\W_]+", text, flags=re.UNICODE))


def split_artists(value):
    if not value:
        return []
    parts = re.split(
        r"\s*(?:,|;|/|\s+&\s+|\s+and\s+|\s+x\s+|\bfeat\.?(?=\s|$)|\bft\.?(?=\s|$)|\bwith\b)\s*",
        value,
        flags=re.IGNORECASE,
    )
    result = []
    seen = set()
    for part in parts:
        cleaned = " ".join(part.split()).strip(" -_,")
        key = norm_text(cleaned)
        if key and key not in seen:
            seen.add(key)
            result.append(cleaned)
    return result


def artist_set(value):
    return {norm_text(name) for name in split_artists(value) if norm_text(name)}


def artists_match(input_artist, mb_names):
    input_tokens = artist_set(input_artist)
    mb_tokens = {norm_text(name) for name in mb_names if norm_text(name)}
    if not input_tokens or not mb_tokens:
        return False
    return input_tokens.issubset(mb_tokens) or mb_tokens.issubset(input_tokens)


def primary_artist_name(artist_or_metadata):
    if isinstance(artist_or_metadata, dict):
        artists = artist_or_metadata.get("artists")
        if artists:
            for role in ("primary", "featured"):
                for artist in artists:
                    if not isinstance(artist, dict) or artist.get("role") != role:
                        continue
                    name = str(artist.get("name") or "").strip()
                    if name:
                        return name
            for artist in artists:
                if isinstance(artist, dict):
                    name = str(artist.get("name") or "").strip()
                    if name:
                        return name
        display = str(artist_or_metadata.get("artist_display") or "")
    else:
        display = str(artist_or_metadata or "")
    parts = split_artists(display)
    return parts[0] if parts else display.strip()


def make_version_key(artist_or_metadata, version):
    primary = primary_artist_name(artist_or_metadata)
    flags = sorted(set(version.get("flags") or []))
    return (
        f"{norm_text(version.get('base_title'))}|{norm_text(primary)}|"
        f"{version.get('version_type') or 'original'}|{','.join(flags)}"
    )


def _marker_present(text, standalone=False):
    lowered = (text or "").casefold()
    patterns = VERSION_SEGMENT_PATTERNS if standalone else VERSION_PATTERNS
    return any(re.search(pattern, lowered, flags=re.IGNORECASE) for _, pattern in patterns)


def _strip_markers(text):
    result = text
    for _ in range(4):
        updated = re.sub(
            r"\s*[\(\[\{][^)\]\}]*[\)\]\}]",
            lambda match: "" if _marker_present(match.group(0)) else match.group(0),
            result,
        )
        parts = re.split(r"(\s+[-\u2013\u2014]\s+)", updated)
        while len(parts) >= 3 and _marker_present(parts[-1], standalone=True):
            parts = parts[:-2]
        updated = "".join(parts).strip()
        for pattern in VERSION_SUFFIX_PATTERNS:
            updated = re.sub(pattern, "", updated, flags=re.IGNORECASE).strip()
        if updated == result:
            break
        result = updated
    result = re.sub(r"\s{2,}", " ", result).strip(" -._")
    return result or text.strip()


def classify_version(title):
    original = (title or "").strip()
    flags = []
    for name, pattern in VERSION_PATTERNS:
        if re.search(pattern, original, flags=re.IGNORECASE):
            flags.append(name)
    version_type = "original"
    for candidate in VERSION_PRIORITY:
        if candidate in flags:
            version_type = candidate
            break
    return {
        "base_title": _strip_markers(original),
        "version_type": version_type,
        "flags": sorted(set(flags)),
    }


def quality_info(stream):
    codec = str(stream.get("codec_name") or "").lower()
    bit_depth = stream.get("bits_per_raw_sample") or stream.get("bits_per_sample")
    try:
        bit_depth = int(bit_depth) if bit_depth not in (None, "", "0") else None
    except (TypeError, ValueError):
        bit_depth = None
    bitrate = stream.get("bit_rate")
    try:
        bitrate = int(bitrate) if bitrate not in (None, "") else None
    except (TypeError, ValueError):
        bitrate = None
    sample_rate = stream.get("sample_rate")
    try:
        sample_rate = int(sample_rate) if sample_rate not in (None, "") else None
    except (TypeError, ValueError):
        sample_rate = None
    lossless = codec in LOSSLESS_CODECS or codec.startswith("pcm_")
    if lossless and (bit_depth or 0) >= 24:
        rank, label = 1, "lossless_24"
    elif lossless:
        rank, label = 2, "lossless_16_or_unknown"
    elif bitrate and bitrate >= 300000:
        rank, label = 3, "lossy_320"
    else:
        rank, label = 4, "lossy_lower"
    return {
        "codec": codec,
        "bitrate": bitrate,
        "sample_rate": sample_rate,
        "bit_depth": bit_depth,
        "lossless": lossless,
        "quality_rank": rank,
        "quality_label": label,
    }


def fingerprint_from_raw(raw):
    return np.frombuffer(raw, dtype="<u4")


def release_allowed(release):
    group = release.get("release-group") or {}
    secondary = [str(value).casefold() for value in group.get("secondary-types") or []]
    if "compilation" in secondary or "live" in secondary:
        return False
    return str(group.get("primary-type") or "").casefold() in {"single", "ep", "album"}


def release_sort_key(release):
    group = release.get("release-group") or {}
    primary = str(group.get("primary-type") or "").casefold()
    secondary = [str(value).casefold() for value in group.get("secondary-types") or []]
    type_rank = {"single": 0, "ep": 1, "album": 2}.get(primary, 9)
    soundtrack_rank = 1 if "soundtrack" in secondary else 0
    date = release.get("date") or "9999"
    return (soundtrack_rank, type_rank, date)


def strip_title_qualifiers(text):
    stripped = re.sub(r"\s*[\(\[\{][^)\]\}]*[\)\]\}]", " ", text or "")
    return " ".join(stripped.split()).strip(" -")


def album_matches(local_album, release_title):
    left = norm_text(local_album)
    right = norm_text(release_title)
    if not left or not right:
        return False
    return left == right or right.startswith(left + " ") or left.startswith(right + " ")


def select_musicbrainz_candidate(recordings, title, artist, duration, album=None):
    normalized_title = norm_text(title)
    normalized_artist = norm_text(artist)
    matches = []
    for recording in recordings or []:
        rec_title = recording.get("title") or ""
        releases = [release for release in recording.get("releases") or [] if release_allowed(release) and release.get("id") and release.get("title")]
        exact_title = norm_text(rec_title) == normalized_title
        qualifier_title = (
            not exact_title
            and norm_text(strip_title_qualifiers(rec_title)) == norm_text(strip_title_qualifiers(title))
        )
        matching_album_releases = [release for release in releases if album_matches(album, release.get("title"))]
        if not (exact_title or (qualifier_title and matching_album_releases)):
            continue
        credit_names = []
        for credit in recording.get("artist-credit") or []:
            name = credit.get("name") or (credit.get("artist") or {}).get("name")
            if name:
                credit_names.append(name)
        if normalized_artist:
            if not (artists_match(artist, credit_names) or norm_text(" ".join(credit_names)) == normalized_artist):
                continue
        length_ms = recording.get("length")
        if length_ms:
            delta = abs(float(length_ms) / 1000.0 - float(duration))
            if delta > max(3.0, float(duration) * 0.02):
                continue
        matches.append((recording, releases, matching_album_releases))
    unique = {}
    for recording, releases, matching_album_releases in matches:
        unique[recording.get("id") or recording.get("title")] = (recording, releases, matching_album_releases)
    if len(unique) != 1:
        return None
    recording, releases, matching_album_releases = next(iter(unique.values()))
    preferred = matching_album_releases if album else releases
    release_pool = preferred or releases
    release = sorted(release_pool, key=release_sort_key)[0] if release_pool else None
    return {"recording": recording, "release": release}


SCHEMA_TABLES = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artists (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    musicbrainz_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(name_key)
);
CREATE TABLE IF NOT EXISTS works (
    id INTEGER PRIMARY KEY,
    work_key TEXT NOT NULL UNIQUE,
    canonical_title TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recordings (
    id INTEGER PRIMARY KEY,
    work_id INTEGER NOT NULL REFERENCES works(id),
    title TEXT NOT NULL,
    base_title TEXT NOT NULL,
    version_type TEXT NOT NULL,
    version_flags TEXT NOT NULL DEFAULT '[]',
    version_key TEXT NOT NULL,
    musicbrainz_id TEXT,
    isrc TEXT,
    duration REAL,
    confidence TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recordings_work ON recordings(work_id);
CREATE INDEX IF NOT EXISTS idx_recordings_version ON recordings(version_key);
CREATE TABLE IF NOT EXISTS recording_artists (
    recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    artist_id INTEGER NOT NULL REFERENCES artists(id),
    role TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(recording_id, artist_id, role)
);
CREATE TABLE IF NOT EXISTS releases (
    id INTEGER PRIMARY KEY,
    musicbrainz_id TEXT,
    title TEXT NOT NULL,
    release_type TEXT,
    release_date TEXT,
    compilation INTEGER NOT NULL DEFAULT 0,
    album_artist_id INTEGER REFERENCES artists(id),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_releases_mbid ON releases(musicbrainz_id);
CREATE TABLE IF NOT EXISTS release_tracks (
    release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
    recording_id INTEGER NOT NULL REFERENCES recordings(id),
    disc_number INTEGER NOT NULL DEFAULT 1,
    track_number INTEGER,
    title TEXT NOT NULL,
    duration REAL,
    PRIMARY KEY(release_id, disc_number, track_number)
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    recording_id INTEGER NOT NULL REFERENCES recordings(id),
    release_id INTEGER REFERENCES releases(id),
    path TEXT NOT NULL UNIQUE,
    source_path TEXT,
    sha256 TEXT NOT NULL UNIQUE,
    fingerprint BLOB NOT NULL,
    fingerprint_algorithm INTEGER NOT NULL DEFAULT 2,
    codec TEXT NOT NULL,
    bitrate INTEGER,
    sample_rate INTEGER,
    bit_depth INTEGER,
    duration REAL NOT NULL,
    quality_rank INTEGER NOT NULL,
    lossless INTEGER NOT NULL,
    quality_label TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    source_type TEXT,
    source_url TEXT,
    imported_at TEXT NOT NULL,
    replaced_by_file_id INTEGER REFERENCES files(id),
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_files_recording ON files(recording_id);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    file_id INTEGER REFERENCES files(id) ON DELETE CASCADE,
    quality_upgrade_id INTEGER REFERENCES quality_upgrades(id) ON DELETE CASCADE,
    url TEXT,
    kind TEXT,
    notes TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quality_upgrades (
    id INTEGER PRIMARY KEY,
    recording_id INTEGER NOT NULL REFERENCES recordings(id),
    current_file_id INTEGER NOT NULL REFERENCES files(id),
    desired_rank INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    note TEXT,
    created_at TEXT NOT NULL,
    candidate_file_id INTEGER REFERENCES files(id),
    revision INTEGER NOT NULL DEFAULT 1,
    UNIQUE(recording_id, current_file_id)
);
CREATE TABLE IF NOT EXISTS review_queue (
    id INTEGER PRIMARY KEY,
    inbox_path TEXT,
    quarantined_path TEXT,
    sha256 TEXT,
    title TEXT,
    artist TEXT,
    album TEXT,
    reason TEXT NOT NULL,
    details_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution_note TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    review_kind TEXT NOT NULL DEFAULT 'file' CHECK (review_kind IN ('file', 'yandex_match')),
    sync_item_id INTEGER REFERENCES sync_item(id) ON DELETE SET NULL,
    connection_id TEXT,
    track_id TEXT
);
CREATE TABLE IF NOT EXISTS import_history (
    id INTEGER PRIMARY KEY,
    inbox_path TEXT,
    quarantined_path TEXT,
    sha256 TEXT,
    outcome TEXT NOT NULL,
    recording_id INTEGER,
    file_id INTEGER,
    review_id INTEGER,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS manual_overrides (
    sha256 TEXT PRIMARY KEY,
    review_id INTEGER,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    applied_at TEXT,
    applied_file_id INTEGER
);
CREATE TABLE IF NOT EXISTS duplicate_checks (
    id INTEGER PRIMARY KEY,
    checked_at TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (
        decision IN (
            'duplicate_exact',
            'duplicate_acoustic',
            'review_similar_version',
            'review_possible_duplicate',
            'no_match'
        )
    ),
    reason TEXT,
    source TEXT NOT NULL DEFAULT 'import' CHECK (
        source IN ('import', 'recompute', 'upgrade', 'migration')
    ),
    incoming_sha256 TEXT,
    incoming_path TEXT,
    incoming_version_key TEXT,
    matched_file_id INTEGER REFERENCES files(id),
    matched_recording_id INTEGER REFERENCES recordings(id),
    similarity REAL,
    coverage REAL,
    offset_frames INTEGER,
    overlap_frames INTEGER,
    score REAL,
    same_version INTEGER NOT NULL DEFAULT 0,
    details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_duplicate_checks_incoming_sha
    ON duplicate_checks(incoming_sha256);
CREATE INDEX IF NOT EXISTS idx_duplicate_checks_matched_file
    ON duplicate_checks(matched_file_id);
CREATE INDEX IF NOT EXISTS idx_duplicate_checks_decision
    ON duplicate_checks(decision);
CREATE INDEX IF NOT EXISTS idx_duplicate_checks_source
    ON duplicate_checks(source);
CREATE INDEX IF NOT EXISTS idx_duplicate_checks_checked_at
    ON duplicate_checks(checked_at);
CREATE TABLE IF NOT EXISTS sync_run (
    id TEXT PRIMARY KEY NOT NULL,
    connection_id TEXT NOT NULL DEFAULT 'default',
    playlist_uuid TEXT,
    status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'cancelled')),
    started_at TEXT NOT NULL,
    heartbeat_at TEXT,
    finished_at TEXT,
    added_count INTEGER NOT NULL DEFAULT 0,
    removed_count INTEGER NOT NULL DEFAULT 0,
    moved_count INTEGER NOT NULL DEFAULT 0,
    matched_count INTEGER NOT NULL DEFAULT 0,
    missing_count INTEGER NOT NULL DEFAULT 0,
    uncertain_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_summary TEXT,
    snapshot_hash TEXT,
    legacy_playlist_run_id INTEGER,
    created_at TEXT NOT NULL,
    trigger_type TEXT NOT NULL DEFAULT 'manual',
    diff_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS sync_item (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT REFERENCES sync_run(id) ON DELETE CASCADE,
    connection_id TEXT NOT NULL DEFAULT 'default',
    playlist_uuid TEXT,
    track_id TEXT NOT NULL,
    recording_id INTEGER REFERENCES recordings(id) ON DELETE SET NULL,
    file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
    status TEXT NOT NULL CHECK (
        status IN ('present', 'missing', 'uncertain_match', 'source_unavailable', 'removed_from_favorites')
    ),
    title TEXT,
    artists_json TEXT NOT NULL DEFAULT '[]',
    album TEXT,
    duration_ms INTEGER,
    album_id TEXT,
    isrc TEXT,
    position INTEGER,
    available INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT,
    last_seen_at TEXT,
    removed_at TEXT,
    metadata_hash TEXT,
    legacy_playlist_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT,
    match_confidence TEXT,
    match_reason_code TEXT,
    match_evidence_json TEXT NOT NULL DEFAULT '{}',
    matched_at TEXT,
    match_invalidated_at TEXT,
    CHECK (run_id IS NOT NULL OR playlist_uuid IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_sync_run_started_at ON sync_run(started_at);
CREATE INDEX IF NOT EXISTS idx_sync_run_favorites ON sync_run(connection_id, status, started_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_run_active_favorites
    ON sync_run(connection_id) WHERE playlist_uuid IS NULL AND status = 'running';
CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_run_legacy_playlist_run
    ON sync_run(legacy_playlist_run_id) WHERE legacy_playlist_run_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_sync_item_run_status ON sync_item(run_id, status);
CREATE INDEX IF NOT EXISTS idx_sync_item_status ON sync_item(status);
CREATE INDEX IF NOT EXISTS idx_sync_item_recording ON sync_item(recording_id);
CREATE INDEX IF NOT EXISTS idx_sync_item_file ON sync_item(file_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_item_legacy_snapshot
    ON sync_item(playlist_uuid, track_id) WHERE run_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_item_run_track
    ON sync_item(run_id, track_id) WHERE run_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS yandex_track_matches (
    id INTEGER PRIMARY KEY,
    connection_id TEXT NOT NULL DEFAULT 'default',
    track_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'missing',
    recording_id INTEGER REFERENCES recordings(id) ON DELETE SET NULL,
    file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
    stable_recording_id INTEGER REFERENCES recordings(id) ON DELETE SET NULL,
    stable_file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
    match_confidence TEXT,
    match_reason_code TEXT,
    match_evidence_json TEXT NOT NULL DEFAULT '{}',
    metadata_hash TEXT,
    candidate_pool_hash TEXT,
    reference_fingerprint BLOB,
    fingerprint_algorithm INTEGER,
    last_run_id TEXT REFERENCES sync_run(id) ON DELETE SET NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(connection_id, track_id)
);
CREATE INDEX IF NOT EXISTS idx_yandex_track_matches_status
    ON yandex_track_matches(status, connection_id);
CREATE TABLE IF NOT EXISTS yandex_match_invalidations (
    id INTEGER PRIMARY KEY,
    connection_id TEXT NOT NULL DEFAULT 'default',
    track_id TEXT NOT NULL,
    recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
    note TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(connection_id, track_id, recording_id)
);
CREATE INDEX IF NOT EXISTS idx_yandex_match_invalidations_track
    ON yandex_match_invalidations(connection_id, track_id);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (
        status IN ('queued', 'running', 'succeeded', 'failed_retryable', 'failed_terminal', 'cancelled')
    ),
    payload_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    review_id INTEGER REFERENCES review_queue(id),
    sync_item_id INTEGER,
    quality_upgrade_id INTEGER,
    entity_type TEXT,
    entity_id TEXT,
    revision INTEGER,
    idempotency_key TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    worker_id TEXT,
    lease_until TEXT,
    next_run_at TEXT,
    error_code TEXT,
    error_summary TEXT,
    retry_of_job_id TEXT REFERENCES jobs(id),
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_type_status ON jobs(type, status);
CREATE INDEX IF NOT EXISTS idx_jobs_review ON jobs(review_id);
CREATE INDEX IF NOT EXISTS idx_jobs_lease ON jobs(lease_until);
CREATE TABLE IF NOT EXISTS job_attempts (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    attempt_number INTEGER NOT NULL,
    worker_id TEXT,
    status TEXT NOT NULL,
    error_code TEXT,
    error_summary TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    lease_until TEXT
);
CREATE INDEX IF NOT EXISTS idx_job_attempts_job ON job_attempts(job_id);
CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    event TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_events_job ON job_events(job_id);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    actor_id TEXT NOT NULL DEFAULT 'local_operator',
    body_hash TEXT NOT NULL,
    response_status INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    job_id TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (key, method, path, actor_id)
);
CREATE INDEX IF NOT EXISTS idx_idempotency_job ON idempotency_keys(job_id);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY,
    occurred_at TEXT NOT NULL,
    actor_type TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT,
    entity_id TEXT,
    request_id TEXT,
    job_id TEXT,
    outcome TEXT NOT NULL,
    safe_details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_events(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_audit_occurred ON audit_events(occurred_at);
CREATE INDEX IF NOT EXISTS idx_audit_job ON audit_events(job_id);
CREATE TABLE IF NOT EXISTS worker_heartbeats (
    worker_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('idle', 'running', 'stopped')),
    current_job_id TEXT,
    current_job_type TEXT,
    last_success_job_id TEXT,
    last_success_job_type TEXT,
    last_success_at TEXT,
    last_error_code TEXT,
    last_error_summary TEXT,
    updated_at TEXT NOT NULL
);
"""

ACTIVE_REVIEW_INDEX_NAME = "uq_jobs_active_review_apply"
ACTIVE_INGEST_INDEX_NAME = "uq_jobs_active_ingest_snapshot"
MIGRATION_DUPLICATE_INGEST_SUMMARY = "duplicate active ingest job cancelled during migration"
MIGRATION_DUPLICATE_REVIEW_SUMMARY = "duplicate active review job cancelled during migration"

ACTIVE_REVIEW_INDEX_SQL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {ACTIVE_REVIEW_INDEX_NAME} "
    "ON jobs(review_id) "
    "WHERE type='review.apply' AND status IN ('queued', 'running', 'failed_retryable')"
)
ACTIVE_INGEST_INDEX_SQL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {ACTIVE_INGEST_INDEX_NAME} "
    "ON jobs(entity_id) "
    "WHERE type='ingest.process' AND status IN ('queued', 'running', 'failed_retryable')"
)
SCHEMA = (
    SCHEMA_TABLES
    + "\n"
    + ACTIVE_REVIEW_INDEX_SQL
    + ";\n"
    + ACTIVE_INGEST_INDEX_SQL
    + ";\n"
)

YANDEX_PLAYLIST_SCHEMA = """
CREATE TABLE IF NOT EXISTS yandex_playlists (
    id INTEGER PRIMARY KEY,
    playlist_uuid TEXT NOT NULL UNIQUE,
    title TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    poll_interval_seconds INTEGER NOT NULL DEFAULT 3600,
    status TEXT NOT NULL DEFAULT 'active',
    last_checked_at TEXT,
    last_success_at TEXT,
    last_error_code TEXT,
    last_error_summary TEXT,
    last_snapshot_hash TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS yandex_playlist_items (
    playlist_id INTEGER NOT NULL REFERENCES yandex_playlists(id) ON DELETE CASCADE,
    track_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    title TEXT,
    artists_json TEXT NOT NULL DEFAULT '[]',
    album TEXT,
    duration_ms INTEGER,
    album_id TEXT,
    isrc TEXT,
    available INTEGER NOT NULL DEFAULT 1,
    present INTEGER NOT NULL DEFAULT 1,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    removed_at TEXT,
    metadata_hash TEXT,
    PRIMARY KEY(playlist_id, track_id)
);
CREATE INDEX IF NOT EXISTS idx_yandex_playlist_items_present
    ON yandex_playlist_items(playlist_id, present, position);
CREATE TABLE IF NOT EXISTS yandex_playlist_runs (
    id INTEGER PRIMARY KEY,
    playlist_id INTEGER NOT NULL REFERENCES yandex_playlists(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    heartbeat_at TEXT,
    finished_at TEXT,
    added_count INTEGER NOT NULL DEFAULT 0,
    removed_count INTEGER NOT NULL DEFAULT 0,
    moved_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_summary TEXT,
    snapshot_hash TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_yandex_playlist_single_running
    ON yandex_playlist_runs(playlist_id) WHERE status = 'running';
CREATE INDEX IF NOT EXISTS idx_yandex_playlist_runs_playlist
    ON yandex_playlist_runs(playlist_id, status);
CREATE TABLE IF NOT EXISTS yandex_playlist_changes (
    id INTEGER PRIMARY KEY,
    playlist_id INTEGER NOT NULL REFERENCES yandex_playlists(id) ON DELETE CASCADE,
    run_id INTEGER NOT NULL REFERENCES yandex_playlist_runs(id) ON DELETE CASCADE,
    track_id TEXT NOT NULL,
    change_type TEXT NOT NULL,
    old_position INTEGER,
    new_position INTEGER,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_yandex_playlist_changes_run
    ON yandex_playlist_changes(run_id, id);
CREATE TABLE IF NOT EXISTS yandex_playlist_acquisitions (
    id INTEGER PRIMARY KEY,
    playlist_id INTEGER NOT NULL REFERENCES yandex_playlists(id) ON DELETE CASCADE,
    track_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    source_url TEXT,
    quality_label TEXT,
    sha256 TEXT,
    inbox_path TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,
    last_error_summary TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(playlist_id, track_id)
);
CREATE INDEX IF NOT EXISTS idx_yandex_playlist_acquisitions_status
    ON yandex_playlist_acquisitions(playlist_id, status);
"""


def _active_job_index_matches(conn, name, column, job_type):
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
        (name,),
    ).fetchone()
    if row is None:
        return False
    definition = " ".join(str(row["sql"] or "").lower().split())
    return (
        "unique" in definition
        and f"on jobs({column})" in definition
        and f"type='{job_type}'" in definition
        and "status in ('queued', 'running', 'failed_retryable')" in definition
    )


class CatalogDB:
    def __init__(self, path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA_TABLES)
        self._ensure_active_job_indexes()
        self.migrate()
        self.conn.commit()

    def _cancel_duplicate_active_jobs(self, *, job_type, key_column, summary):
        rows = self.conn.execute(
            f"SELECT id, {key_column} AS subject, status FROM jobs "
            f"WHERE type=? AND {key_column} IS NOT NULL "
            "AND status IN ('queued', 'running', 'failed_retryable') "
            f"ORDER BY {key_column}, created_at, id",
            (job_type,),
        ).fetchall()
        kept = set()
        stamp = now_iso()
        for row in rows:
            subject = row["subject"]
            if subject not in kept:
                kept.add(subject)
                continue
            self.conn.execute(
                "UPDATE jobs SET status='cancelled', error_code='migration_duplicate', "
                "error_summary=?, finished_at=COALESCE(finished_at, ?), updated_at=?, "
                "lease_until=NULL WHERE id=?",
                (summary, stamp, stamp, row["id"]),
            )
            self.conn.execute(
                "INSERT INTO job_events(job_id, event, from_status, to_status, "
                "details_json, created_at) VALUES(?, 'cancelled', ?, 'cancelled', ?, ?)",
                (
                    row["id"],
                    row["status"],
                    json.dumps({"error_code": "migration_duplicate"}),
                    stamp,
                ),
            )

    def _ensure_active_job_indexes(self):
        if not _active_job_index_matches(
            self.conn, ACTIVE_REVIEW_INDEX_NAME, "review_id", "review.apply"
        ):
            self.conn.execute(f"DROP INDEX IF EXISTS {ACTIVE_REVIEW_INDEX_NAME}")
            self._cancel_duplicate_active_jobs(
                job_type="review.apply",
                key_column="review_id",
                summary=MIGRATION_DUPLICATE_REVIEW_SUMMARY,
            )
            self.conn.execute(ACTIVE_REVIEW_INDEX_SQL)
        if not _active_job_index_matches(
            self.conn, ACTIVE_INGEST_INDEX_NAME, "entity_id", "ingest.process"
        ):
            self.conn.execute(f"DROP INDEX IF EXISTS {ACTIVE_INGEST_INDEX_NAME}")
            self._cancel_duplicate_active_jobs(
                job_type="ingest.process",
                key_column="entity_id",
                summary=MIGRATION_DUPLICATE_INGEST_SUMMARY,
            )
            self.conn.execute(ACTIVE_INGEST_INDEX_SQL)

    def _schema_version(self):
        row = self.conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        return int(row["value"]) if row and str(row["value"]).isdigit() else 0

    def _ensure_columns(self):
        additions = {
            "files": {"revision": "revision INTEGER NOT NULL DEFAULT 1"},
            "review_queue": {
                "revision": "revision INTEGER NOT NULL DEFAULT 1",
                "review_kind": "review_kind TEXT NOT NULL DEFAULT 'file' CHECK (review_kind IN ('file', 'yandex_match'))",
                "sync_item_id": "sync_item_id INTEGER REFERENCES sync_item(id) ON DELETE SET NULL",
                "connection_id": "connection_id TEXT",
                "track_id": "track_id TEXT",
            },
            "quality_upgrades": {
                "candidate_file_id": "candidate_file_id INTEGER REFERENCES files(id)",
                "revision": "revision INTEGER NOT NULL DEFAULT 1",
            },
            "sources": {
                "quality_upgrade_id": "quality_upgrade_id INTEGER REFERENCES quality_upgrades(id) ON DELETE CASCADE",
            },
            "sync_run": {
                "trigger_type": "trigger_type TEXT NOT NULL DEFAULT 'manual'",
                "diff_json": "diff_json TEXT NOT NULL DEFAULT '{}'",
            },
            "sync_item": {
                "match_confidence": "match_confidence TEXT",
                "match_reason_code": "match_reason_code TEXT",
                "match_evidence_json": "match_evidence_json TEXT NOT NULL DEFAULT '{}'",
                "matched_at": "matched_at TEXT",
                "match_invalidated_at": "match_invalidated_at TEXT",
            },
            "yandex_track_matches": {
                "stable_recording_id": "stable_recording_id INTEGER REFERENCES recordings(id) ON DELETE SET NULL",
                "stable_file_id": "stable_file_id INTEGER REFERENCES files(id) ON DELETE SET NULL",
                "candidate_pool_hash": "candidate_pool_hash TEXT",
            },
        }
        for table, columns in additions.items():
            existing = {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, ddl in columns.items():
                if name not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
        for statement in (
            "CREATE INDEX IF NOT EXISTS idx_sync_item_match "
            "ON sync_item(status, match_confidence)",
            "CREATE INDEX IF NOT EXISTS idx_review_queue_yandex_match "
            "ON review_queue(review_kind, status, connection_id, track_id)",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_review_queue_active_yandex_match "
            "ON review_queue(connection_id, track_id) "
            "WHERE review_kind='yandex_match' AND status IN ('pending', 'queued')",
        ):
            self.conn.execute(statement)

    def migrate(self):
        self._ensure_columns()
        version = self._schema_version()
        if version == 0:
            self.conn.executescript(YANDEX_PLAYLIST_SCHEMA)
            self.conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            return SCHEMA_VERSION
        if version < SCHEMA_VERSION:
            if version < 2:
                self.conn.executescript(YANDEX_PLAYLIST_SCHEMA)
            self.conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
            return SCHEMA_VERSION
        return version

    def close(self):
        self.conn.close()

    def counts(self):
        result = {}
        for table in ("artists", "works", "recordings", "releases", "files", "quality_upgrades", "review_queue", "import_history"):
            result[table] = self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        return result

    def find_exact_duplicate(self, sha256, status="active"):
        return self.conn.execute("SELECT * FROM files WHERE sha256=? AND status=?", (sha256, status)).fetchone()

    def active_fingerprints(self):
        rows = self.conn.execute(
            """SELECT f.id, f.path, f.fingerprint, f.duration, f.sha256, f.quality_label,
                      r.version_key, r.title, r.version_type, r.version_flags, r.id AS recording_id
               FROM files f JOIN recordings r ON r.id=f.recording_id
               WHERE f.status='active' ORDER BY f.id"""
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["array"] = fingerprint_from_raw(item.pop("fingerprint"))
            result.append(item)
        return result

    def _artist_id(self, name, musicbrainz_id=None):
        key = norm_text(name)
        row = self.conn.execute("SELECT id FROM artists WHERE name_key=?", (key,)).fetchone()
        if row:
            if musicbrainz_id and not self.conn.execute("SELECT musicbrainz_id FROM artists WHERE id=?", (row["id"],)).fetchone()[0]:
                self.conn.execute("UPDATE artists SET musicbrainz_id=? WHERE id=?", (musicbrainz_id, row["id"]))
            return row["id"]
        cursor = self.conn.execute("INSERT INTO artists(name, name_key, musicbrainz_id, created_at) VALUES(?,?,?,?)", (name, key, musicbrainz_id, now_iso()))
        return cursor.lastrowid

    def active_version_key_exists(self, version_key):
        return self.conn.execute(
            """SELECT f.id, f.path, r.title, r.id AS recording_id, r.version_key,
                      r.version_type, r.version_flags, f.duration, f.sha256, f.quality_label
               FROM files f JOIN recordings r ON r.id=f.recording_id
               WHERE f.status='active' AND r.version_key=?""",
            (version_key,),
        ).fetchone()

    def record_import(self, meta, version, file_info, confidence):
        from quality_service import validate_quality_fields

        validate_quality_fields({
            "codec": file_info.get("codec"),
            "bitrate": file_info.get("bitrate"),
            "sample_rate": file_info.get("sample_rate"),
            "bit_depth": file_info.get("bit_depth"),
            "duration": file_info.get("duration"),
            "quality_rank": file_info.get("quality_rank"),
            "lossless": bool(file_info.get("lossless")),
            "quality_label": file_info.get("quality_label"),
        })
        work_artist = primary_artist_name(meta)
        work_key = f"{norm_text(version['base_title'])}|{norm_text(work_artist)}"
        flags_json = json.dumps(version["flags"], ensure_ascii=False)
        version_key = make_version_key(meta, version)
        stamp = now_iso()
        upgrade_id = None
        with self.conn:
            row = self.conn.execute("SELECT id FROM works WHERE work_key=?", (work_key,)).fetchone()
            if row:
                work_id = row["id"]
            else:
                work_id = self.conn.execute(
                    "INSERT INTO works(work_key, canonical_title, created_at) VALUES(?,?,?)",
                    (work_key, version["base_title"], stamp),
                ).lastrowid
            recording_id = None
            candidates = self.conn.execute("SELECT id, musicbrainz_id FROM recordings WHERE version_key=?", (version_key,)).fetchall()
            for candidate in candidates:
                if meta.get("mb_recording_id") and candidate["musicbrainz_id"] == meta.get("mb_recording_id"):
                    recording_id = candidate["id"]
                    break
                if not meta.get("mb_recording_id") and not candidate["musicbrainz_id"]:
                    recording_id = candidate["id"]
                    break
            if recording_id is None:
                recording_id = self.conn.execute(
                    """INSERT INTO recordings(work_id, title, base_title, version_type, version_flags, version_key,
                       musicbrainz_id, isrc, duration, confidence, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (work_id, meta["title"], version["base_title"], version["version_type"], flags_json, version_key,
                     meta.get("mb_recording_id"), meta.get("isrc"), file_info.get("duration"), confidence, stamp),
                ).lastrowid
            artists = meta.get("artists") or [{"name": name, "role": "primary", "musicbrainz_id": None} for name in (split_artists(meta.get("artist_display")) or [meta.get("artist_display") or "Unknown Artist"])]
            for position, artist in enumerate(artists):
                artist_id = self._artist_id(artist["name"], artist.get("musicbrainz_id"))
                self.conn.execute(
                    "INSERT OR IGNORE INTO recording_artists(recording_id, artist_id, role, position) VALUES(?,?,?,?)",
                    (recording_id, artist_id, artist.get("role") or "primary", position),
                )
            release_id = None
            if meta.get("album") and meta.get("mb_release_id"):
                row = self.conn.execute("SELECT id FROM releases WHERE musicbrainz_id=?", (meta["mb_release_id"],)).fetchone()
                if row:
                    release_id = row["id"]
                else:
                    album_artist_name = meta.get("albumartist") or meta.get("artist_display")
                    album_artist_id = self._artist_id(album_artist_name) if album_artist_name else None
                    release_id = self.conn.execute(
                        """INSERT INTO releases(musicbrainz_id, title, release_type, release_date, compilation, album_artist_id, created_at)
                           VALUES(?,?,?,?,?,?,?)""",
                        (meta["mb_release_id"], meta["album"], meta.get("release_type"), meta.get("release_date"),
                         1 if meta.get("compilation") else 0, album_artist_id, stamp),
                    ).lastrowid
                self.conn.execute(
                    "INSERT OR REPLACE INTO release_tracks(release_id, recording_id, disc_number, track_number, title, duration) VALUES(?,?,?,?,?,?)",
                    (release_id, recording_id, int(meta.get("disc") or 1), int(meta["track"]) if str(meta.get("track") or "").isdigit() else None, meta["title"], file_info.get("duration")),
                )
            file_id = self.conn.execute(
                """INSERT INTO files(recording_id, release_id, path, source_path, sha256, fingerprint, codec, bitrate,
                   sample_rate, bit_depth, duration, quality_rank, lossless, quality_label, status, source_type, source_url, imported_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?,?,?)""",
                (recording_id, release_id, file_info["path"], file_info.get("source_path"), file_info["sha256"], file_info["fingerprint"],
                 file_info["codec"], file_info.get("bitrate"), file_info.get("sample_rate"), file_info.get("bit_depth"),
                 file_info["duration"], file_info["quality_rank"], 1 if file_info.get("lossless") else 0, file_info["quality_label"],
                 file_info.get("source_type"), file_info.get("source_url"), stamp),
            ).lastrowid
            if file_info.get("source_url") or file_info.get("source_type"):
                self.conn.execute("INSERT INTO sources(file_id, url, kind, created_at) VALUES(?,?,?,?)", (file_id, file_info.get("source_url"), file_info.get("source_type"), stamp))
            if not file_info.get("lossless"):
                from quality_service import ensure_lossy_candidate

                upgrade_id = ensure_lossy_candidate(
                    self,
                    file_id,
                    source_url=file_info.get("source_url"),
                    source_type=file_info.get("source_type"),
                    note="lossy file imported; lossless upgrade pending",
                    commit=False,
                )
        return {
            "work_id": work_id,
            "recording_id": recording_id,
            "release_id": release_id,
            "file_id": file_id,
            "version_key": version_key,
            "quality_upgrade_id": upgrade_id,
        }

    def add_review(self, inbox_path, quarantined_path, sha256, title, artist, album, reason, details):
        cursor = self.conn.execute(
            """INSERT INTO review_queue(inbox_path, quarantined_path, sha256, title, artist, album, reason, details_json, created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (str(inbox_path), str(quarantined_path), sha256, title, artist, album, reason, json.dumps(details, ensure_ascii=False), now_iso()),
        )
        self.conn.commit()
        return cursor.lastrowid

    def add_history(self, inbox_path, quarantined_path, sha256, outcome, recording_id=None, file_id=None, review_id=None, note=None):
        self.conn.execute(
            """INSERT INTO import_history(inbox_path, quarantined_path, sha256, outcome, recording_id, file_id, review_id, note, created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (str(inbox_path) if inbox_path else None, str(quarantined_path) if quarantined_path else None, sha256, outcome,
             recording_id, file_id, review_id, note, now_iso()),
        )
        self.conn.commit()

    def save_override(self, sha256, review_id, metadata):
        self.conn.execute(
            """INSERT INTO manual_overrides(sha256, review_id, metadata_json, created_at)
               VALUES(?,?,?,?)
               ON CONFLICT(sha256) DO UPDATE SET
                 review_id=excluded.review_id,
                 metadata_json=excluded.metadata_json,
                 created_at=excluded.created_at,
                 applied_at=NULL,
                 applied_file_id=NULL""",
            (sha256, review_id, json.dumps(metadata, ensure_ascii=False), now_iso()),
        )
        self.conn.commit()

    def get_override(self, sha256):
        row = self.conn.execute("SELECT * FROM manual_overrides WHERE sha256=?", (sha256,)).fetchone()
        if not row:
            return None
        item = dict(row)
        item["metadata"] = json.loads(item.pop("metadata_json"))
        return item

    def mark_override_applied(self, sha256, file_id):
        self.conn.execute(
            "UPDATE manual_overrides SET applied_at=?, applied_file_id=? WHERE sha256=?",
            (now_iso(), file_id, sha256),
        )
        self.conn.commit()

    def set_review_status(self, review_id, status, note=None):
        terminal = status in {"resolved", "rejected"}
        self.conn.execute(
            """UPDATE review_queue SET status=?, resolution_note=COALESCE(?, resolution_note),
               resolved_at=CASE WHEN ? THEN COALESCE(resolved_at, ?) ELSE resolved_at END WHERE id=?""",
            (status, note, 1 if terminal else 0, now_iso(), review_id),
        )
        self.conn.commit()

    def get_review(self, review_id):
        row = self.conn.execute("SELECT * FROM review_queue WHERE id=?", (review_id,)).fetchone()
        return dict(row) if row else None

    def pending_reviews(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT id, reason, title, artist, album, quarantined_path, created_at FROM review_queue WHERE status='pending' ORDER BY id"
        ).fetchall()]

    def register_existing_file(self, meta, version, file_info, confidence="seeded_library"):
        existing = self.conn.execute("SELECT id FROM files WHERE path=?", (file_info["path"],)).fetchone()
        if existing:
            return {"file_id": existing["id"], "existing": True}
        return self.record_import(meta, version, file_info, confidence)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
