import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from catalog_core import (
    album_matches,
    artists_match,
    classify_version,
    norm_text,
    release_allowed,
    release_sort_key,
    strip_title_qualifiers,
)

DURATION_ABSOLUTE_TOLERANCE = 3.0
DURATION_RELATIVE_TOLERANCE = 0.02


def run(command, timeout=1800):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, 124, "", "timeout")


def ffprobe_metadata(path):
    result = run([
        "ffprobe", "-v", "error", "-show_entries",
        "stream=codec_name,codec_type,bits_per_raw_sample,bits_per_sample,sample_rate,bit_rate:format=duration,bit_rate:format_tags",
        "-of", "json", str(path),
    ], timeout=120)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {result.stderr.strip()[:300]}")
    data = json.loads(result.stdout)
    streams = [stream for stream in data.get("streams", []) if stream.get("codec_type") == "audio"]
    if not streams:
        raise RuntimeError("audio stream not found")
    try:
        duration = float(data.get("format", {}).get("duration", 0))
    except (TypeError, ValueError):
        duration = 0
    if duration <= 0:
        raise RuntimeError("invalid duration")
    tags = {
        str(key).lower(): str(value).strip()
        for key, value in data.get("format", {}).get("tags", {}).items()
        if value not in (None, "")
    }
    return {"stream": streams[0], "duration": duration, "tags": tags}


def validate_audio(path):
    metadata = ffprobe_metadata(path)
    result = run([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path),
        "-map", "0:a:0", "-f", "null", "-",
    ])
    if result.returncode != 0:
        raise RuntimeError(f"decode failed: {(result.stderr or result.stdout).strip()[:500]}")
    return metadata


def parse_filename(path, strip_track_number=True):
    stem = Path(path).stem.strip()
    if strip_track_number:
        stem = re.sub(r"^\d{1,3}\s*[-._)]\s*", "", stem).strip()
    for separator in (" - ", " \u2013 ", " \u2014 "):
        if separator in stem:
            artist, title = stem.split(separator, 1)
            return artist.strip(), title.strip()
    return None, stem


def extract_metadata(path, tags):
    parsed_artist, parsed_title = parse_filename(path)
    artist = tags.get("artist") or tags.get("albumartist") or tags.get("album_artist")
    title = tags.get("title")
    if not artist and parsed_artist:
        artist = parsed_artist
        title = parsed_title
    elif not title:
        title = parsed_title
    if artist and title:
        title = re.sub(
            r"^\s*" + re.escape(artist) + r"\s*[-\u2013\u2014:]\s*",
            "",
            title,
            count=1,
            flags=re.IGNORECASE,
        ).strip()
    return {
        "artist_display": artist,
        "title": title,
        "albumartist": tags.get("albumartist") or tags.get("album_artist") or None,
        "album": tags.get("album") or None,
        "track": tags.get("track") or None,
        "disc": tags.get("disc") or None,
        "date": tags.get("date") or tags.get("year") or None,
    }


def _decided_at_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_number(value):
    if value is None:
        return None
    text = str(value).strip()
    match = re.match(r"^(\d+)", text)
    if match:
        return int(match.group(1))
    return text.casefold() or None


def _extract_year(value):
    if value is None:
        return None
    match = re.search(r"\b(\d{4})\b", str(value))
    return match.group(1) if match else None


def _credit_names(recording):
    names = []
    for credit in recording.get("artist-credit") or []:
        name = credit.get("name") or (credit.get("artist") or {}).get("name")
        if name:
            names.append(name)
    return names


def _artist_display(recording):
    parts = []
    for credit in recording.get("artist-credit") or []:
        name = credit.get("name") or (credit.get("artist") or {}).get("name") or ""
        parts.append(name + (credit.get("joinphrase") or ""))
    return "".join(parts).strip()


def _release_artist_names(release):
    names = []
    for credit in release.get("artist-credit") or []:
        name = credit.get("name") or (credit.get("artist") or {}).get("name")
        if name:
            names.append(name)
    return names


def _release_track_position(release, recording_title, duration):
    if not release:
        return None, None
    best = None
    for medium in release.get("media") or []:
        disc = medium.get("position") or 1
        for track in medium.get("track") or []:
            title_match = norm_text(track.get("title")) == norm_text(recording_title)
            length = track.get("length")
            duration_ok = not length or abs(float(length) / 1000.0 - float(duration)) <= DURATION_ABSOLUTE_TOLERANCE
            if title_match and duration_ok:
                number = track.get("number")
                number = int(number) if str(number).isdigit() else None
                candidate = (0 if number else 1, int(disc), number or 1)
                if best is None or candidate < best[0]:
                    best = (candidate, number, int(disc))
    if not best:
        return None, None
    return best[1], best[2]


def _compare_tags(metadata, recording, release, duration):
    comparisons = {}

    input_title = metadata.get("title") or ""
    candidate_title = recording.get("title") or ""
    input_title_norm = norm_text(input_title)
    candidate_title_norm = norm_text(candidate_title)
    releases = [
        item for item in recording.get("releases") or []
        if release_allowed(item) and item.get("id") and item.get("title")
    ]
    album = metadata.get("album")
    matching_releases = [
        item for item in releases
        if album and album_matches(album, item.get("title"))
    ]
    reasons = []

    if input_title_norm and input_title_norm == candidate_title_norm:
        title_status = "match"
    elif (
        input_title_norm
        and norm_text(strip_title_qualifiers(candidate_title)) == norm_text(strip_title_qualifiers(input_title))
    ):
        if album and matching_releases:
            title_status = "qualifier_match"
        else:
            title_status = "conflict"
            reasons.append("title_qualifier_needs_album_match")
    else:
        title_status = "conflict"
        reasons.append("title_mismatch")
    comparisons["title"] = {
        "status": title_status,
        "input": input_title,
        "candidate": candidate_title,
    }

    input_artist = metadata.get("artist_display") or ""
    credit_names = _credit_names(recording)
    artist_ok = bool(input_artist) and (
        artists_match(input_artist, credit_names)
        or norm_text(" ".join(credit_names)) == norm_text(input_artist)
    )
    comparisons["artist"] = {
        "status": "match" if artist_ok else "conflict",
        "input": input_artist,
        "candidate": _artist_display(recording),
    }
    if not artist_ok:
        reasons.append("artist_mismatch")

    if not album:
        album_status = "not_provided"
    elif matching_releases:
        album_status = "match"
    else:
        album_status = "conflict"
        reasons.append("album_mismatch")
    comparisons["album"] = {
        "status": album_status,
        "input": album,
        "candidate": matching_releases[0].get("title") if matching_releases else None,
    }

    release_pool = matching_releases if album else releases
    selected_release = sorted(release_pool, key=release_sort_key)[0] if release_pool else None
    if selected_release is None and releases and not album:
        selected_release = sorted(releases, key=release_sort_key)[0]

    input_albumartist = metadata.get("albumartist")
    if not input_albumartist:
        comparisons["albumartist"] = {
            "status": "not_provided",
            "input": None,
            "candidate": _artist_display(selected_release) if selected_release else None,
        }
    elif not selected_release:
        comparisons["albumartist"] = {
            "status": "not_available",
            "input": input_albumartist,
            "candidate": None,
        }
    else:
        release_names = _release_artist_names(selected_release)
        if release_names:
            release_display = _artist_display(selected_release)
        else:
            release_names = _credit_names(recording)
            release_display = _artist_display(recording)
        albumartist_ok = (
            artists_match(input_albumartist, release_names)
            or norm_text(" ".join(release_names)) == norm_text(input_albumartist)
        )
        comparisons["albumartist"] = {
            "status": "match" if albumartist_ok else "conflict",
            "input": input_albumartist,
            "candidate": release_display,
        }
        if not albumartist_ok:
            reasons.append("tag_mismatch:albumartist")

    candidate_length = recording.get("length")
    tolerance = max(DURATION_ABSOLUTE_TOLERANCE, float(duration) * DURATION_RELATIVE_TOLERANCE)
    if not candidate_length or float(candidate_length) <= 0:
        comparisons["duration"] = {
            "status": "conflict",
            "input_seconds": float(duration),
            "candidate_seconds": None,
            "delta_seconds": None,
            "tolerance_seconds": tolerance,
        }
        reasons.append("duration_missing")
    else:
        candidate_seconds = float(candidate_length) / 1000.0
        delta = abs(candidate_seconds - float(duration))
        duration_ok = delta <= tolerance
        comparisons["duration"] = {
            "status": "match" if duration_ok else "conflict",
            "input_seconds": float(duration),
            "candidate_seconds": candidate_seconds,
            "delta_seconds": round(delta, 3),
            "tolerance_seconds": tolerance,
        }
        if not duration_ok:
            reasons.append("duration_mismatch")

    input_version = {
        "version_type": (metadata.get("version") or {}).get("version_type"),
        "flags": sorted((metadata.get("version") or {}).get("flags") or []),
        "base_title": (metadata.get("version") or {}).get("base_title"),
    }
    candidate_version = classify_version(candidate_title)
    version_ok = (
        input_version["version_type"] == candidate_version["version_type"]
        and input_version["flags"] == sorted(candidate_version["flags"])
    )
    comparisons["version"] = {
        "status": "match" if version_ok else "conflict",
        "input": input_version,
        "candidate": {
            "version_type": candidate_version["version_type"],
            "flags": sorted(candidate_version["flags"]),
            "base_title": candidate_version["base_title"],
        },
    }
    if not version_ok:
        reasons.append("version_mismatch")

    candidate_track, candidate_disc = _release_track_position(
        selected_release,
        candidate_title,
        duration,
    )
    for field, input_value, candidate_value in (
        ("track", metadata.get("track"), candidate_track),
        ("disc", metadata.get("disc"), candidate_disc),
    ):
        normalized_input = _normalize_number(input_value)
        if normalized_input is None:
            status = "not_provided"
        elif candidate_value is None:
            status = "not_available"
        elif normalized_input == candidate_value:
            status = "match"
        else:
            status = "conflict"
            reasons.append(f"tag_mismatch:{field}")
        comparisons[field] = {
            "status": status,
            "input": input_value,
            "candidate": candidate_value,
        }

    candidate_date = selected_release.get("date") if selected_release else None
    if not metadata.get("date"):
        date_status = "not_provided"
    elif not candidate_date:
        date_status = "not_available"
    else:
        input_year = _extract_year(metadata.get("date"))
        candidate_year = _extract_year(candidate_date)
        if input_year and candidate_year:
            date_status = "match" if input_year == candidate_year else "conflict"
        else:
            date_status = "match" if norm_text(metadata.get("date")) == norm_text(candidate_date) else "conflict"
        if date_status == "conflict":
            reasons.append("tag_mismatch:date")
    comparisons["date"] = {
        "status": date_status,
        "input": metadata.get("date"),
        "candidate": candidate_date,
    }

    return comparisons, reasons, selected_release


def _candidate_identifiers(recording, release):
    artist_ids = []
    for credit in recording.get("artist-credit") or []:
        artist_id = (credit.get("artist") or {}).get("id")
        if artist_id and artist_id not in artist_ids:
            artist_ids.append(artist_id)
    return {
        "recording_id": recording.get("id"),
        "release_id": release.get("id") if release else None,
        "release_group_id": ((release or {}).get("release-group") or {}).get("id") if release else None,
        "isrc": next((value for value in recording.get("isrcs") or [] if value), None),
        "artist_ids": artist_ids,
    }


def evaluate_musicbrainz_candidates(metadata, version, duration, recordings, decided_at=None):
    decided_at = decided_at or _decided_at_now()
    input_metadata = dict(metadata)
    input_metadata["version"] = {
        "base_title": version.get("base_title"),
        "version_type": version.get("version_type"),
        "flags": sorted(version.get("flags") or []),
    }
    input_metadata["duration_seconds"] = float(duration)

    candidates = []
    eligible = []
    for recording in recordings or []:
        enriched_metadata = dict(input_metadata)
        comparisons, reasons, release = _compare_tags(enriched_metadata, recording, None, duration)
        identifiers = _candidate_identifiers(recording, release)
        evidence = {
            "recording_id": recording.get("id"),
            "release_id": release.get("id") if release else None,
            "release_group_id": ((release or {}).get("release-group") or {}).get("id") if release else None,
            "isrc": identifiers["isrc"],
            "title": recording.get("title"),
            "artist": _artist_display(recording),
            "recording_length_seconds": (
                round(float(recording["length"]) / 1000.0, 3)
                if recording.get("length")
                else None
            ),
            "status": "eligible" if not reasons else "rejected",
            "reasons": reasons,
            "comparisons": comparisons,
        }
        candidates.append(evidence)
        if not reasons:
            eligible.append({"recording": recording, "release": release, "evidence": evidence})

    unique_eligible = {}
    for item in eligible:
        key = item["recording"].get("id") or item["recording"].get("title")
        unique_eligible.setdefault(key, item)
    eligible = list(unique_eligible.values())

    base_evidence = {
        "input": input_metadata,
        "candidates": candidates,
        "candidate_count": len(recordings or []),
        "eligible_candidate_count": len(eligible),
    }

    if len(eligible) == 1:
        selected = eligible[0]
        selected["evidence"]["status"] = "eligible"
        matched = _candidate_identifiers(selected["recording"], selected["release"])
        decision = {
            "outcome": "matched",
            "confidence": "musicbrainz_exact",
            "decided_at": decided_at,
            "reason_code": (
                "exact_match"
                if selected["evidence"]["comparisons"]["title"]["status"] == "match"
                else "qualified_match"
            ),
            "matched": matched,
            "evidence": {
                **base_evidence,
                "comparisons": selected["evidence"]["comparisons"],
            },
        }
        return {
            "decision": decision,
            "recording": selected["recording"],
            "release": selected["release"],
        }

    if len(eligible) > 1:
        reason_code = "ambiguous_candidates"
    elif not recordings:
        reason_code = "no_candidates"
    else:
        reason_code = "no_matching_candidate"
    decision = {
        "outcome": "review_required",
        "confidence": "manual_review",
        "decided_at": decided_at,
        "reason_code": reason_code,
        "matched": None,
        "evidence": {
            **base_evidence,
            "comparisons": candidates[0]["comparisons"] if len(candidates) == 1 else {},
        },
    }
    return {"decision": decision, "recording": None, "release": None}


def manual_override_decision(metadata, version, duration, override_metadata, decided_at=None):
    decision_at = decided_at or _decided_at_now()
    input_metadata = dict(metadata)
    input_metadata["version"] = {
        "base_title": version.get("base_title"),
        "version_type": version.get("version_type"),
        "flags": sorted(version.get("flags") or []),
    }
    input_metadata["duration_seconds"] = float(duration)
    return {
        "outcome": "matched",
        "confidence": "manual_review",
        "decided_at": decision_at,
        "reason_code": "manual_override",
        "matched": {
            "recording_id": None,
            "release_id": None,
            "release_group_id": None,
            "isrc": None,
            "artist_ids": [],
        },
        "evidence": {
            "input": input_metadata,
            "override": dict(override_metadata),
            "comparisons": {},
            "candidates": [],
            "candidate_count": 0,
            "eligible_candidate_count": 0,
        },
    }
