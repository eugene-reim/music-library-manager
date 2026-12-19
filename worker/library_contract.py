import re
import unicodedata
from pathlib import Path

from catalog_core import primary_artist_name


class PathContractError(ValueError):
    pass


def is_compilation(meta):
    value = meta.get("compilation")
    if isinstance(value, bool):
        compilation = value
    elif value is None:
        compilation = False
    else:
        compilation = str(value).strip().casefold() in {"1", "true", "yes", "on"}
    if not compilation:
        albumartist = str(meta.get("albumartist") or "").strip().casefold()
        compilation = albumartist == "various artists"
    return compilation


def _truncate_component(text, limit=150):
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore")


def _clean_component(value, fallback="Unknown"):
    text = unicodedata.normalize("NFC", str(value or "")).strip()
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text)
    text = re.sub(r"\s+", " ", text)
    text = _truncate_component(text).strip(" .")
    if not text or text in {".", ".."}:
        return fallback
    return text


def _year(value):
    match = re.search(r"(?<!\d)(\d{4})(?!\d)", str(value or ""))
    return match.group(1) if match else "0000"


def _track(value):
    text = str(value or "").split("/", 1)[0].strip()
    number = int(text) if text.isdigit() and int(text) > 0 else 1
    return f"{number:02d}"


def _normalized_suffix(suffix):
    suffix = str(suffix or "").strip().lower()
    if not suffix:
        return ""
    return suffix if suffix.startswith(".") else f".{suffix}"


def build_library_path(meta, suffix):
    suffix = _normalized_suffix(suffix)
    title = _clean_component(meta.get("title"), "Untitled")
    album = meta.get("album")
    if not album or not str(album).strip():
        artist = _clean_component(primary_artist_name(meta) or meta.get("artist_display"), "Unknown Artist")
        return f"{artist}/{title}{suffix}"
    year = _year(meta.get("release_date") or meta.get("date"))
    album_dir = f"{year} - {_clean_component(album, 'Unknown Album')}"
    track_title = f"{_track(meta.get('track'))} {title}"
    if is_compilation(meta):
        return f"Compilations/{album_dir}/{track_title}{suffix}"
    albumartist = _clean_component(
        meta.get("albumartist") or primary_artist_name(meta) or meta.get("artist_display"),
        "Unknown Artist",
    )
    return f"{albumartist}/{album_dir}/{track_title}{suffix}"


def validate_library_path(relative_path, meta=None, suffix=None):
    raw = str(relative_path or "")
    if not raw or raw.startswith("/") or "\\" in raw:
        raise PathContractError("library path must be a relative forward-slash path")
    if any(ord(character) < 32 for character in raw):
        raise PathContractError("library path contains control characters")
    parts = raw.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise PathContractError("library path must not contain empty, current or parent segments")
    if suffix is not None:
        expected_suffix = _normalized_suffix(suffix)
        if Path(raw).suffix.lower() != expected_suffix:
            raise PathContractError(f"library path suffix must be {expected_suffix}")
    if meta is not None:
        expected = build_library_path(meta, Path(raw).suffix)
        if raw != expected:
            raise PathContractError(f"library path does not match contract; expected {expected}, got {raw}")
    return raw


def replacement_library_path(existing_path, new_suffix):
    suffix = _normalized_suffix(new_suffix)
    current = Path(existing_path)
    if current.suffix.lower() == suffix:
        return current.as_posix()
    return current.with_suffix(suffix).as_posix()
