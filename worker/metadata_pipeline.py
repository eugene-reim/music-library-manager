import json
import re
import subprocess
from pathlib import Path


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
