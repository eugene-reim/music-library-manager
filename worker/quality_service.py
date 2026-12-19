from catalog_core import LOSSLESS_CODECS

QUALITY_RANK_TITLES = {
    1: "24-bit Lossless",
    2: "16-bit Lossless",
    3: "MP3 320 kbps or other 320 kbps Lossy",
    4: "Lower Lossy",
}


class QualityError(ValueError):
    pass


def _value(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _positive_number(name, value, *, required=False):
    if value is None or value == "":
        if required:
            raise QualityError(f"{name} is required")
        return None
    try:
        number = float(value) if name == "duration" else int(value)
    except (TypeError, ValueError) as error:
        raise QualityError(f"{name} must be numeric") from error
    if number <= 0:
        raise QualityError(f"{name} must be positive")
    return number


def validate_quality_fields(row):
    codec = str(_value(row, "codec", "") or "").strip().lower()
    if not codec:
        raise QualityError("codec is required")
    lossless = bool(int(_value(row, "lossless", 0) or 0)) if str(_value(row, "lossless", 0)).isdigit() else bool(_value(row, "lossless", False))
    try:
        quality_rank = int(_value(row, "quality_rank"))
    except (TypeError, ValueError) as error:
        raise QualityError("quality_rank must be an integer") from error
    if quality_rank not in QUALITY_RANK_TITLES:
        raise QualityError(f"unsupported quality_rank: {quality_rank}")
    bitrate = _positive_number("bitrate", _value(row, "bitrate"))
    _positive_number("sample_rate", _value(row, "sample_rate"))
    bit_depth = _positive_number("bit_depth", _value(row, "bit_depth"))
    _positive_number("duration", _value(row, "duration"), required=True)

    codec_is_lossless = codec in LOSSLESS_CODECS or codec.startswith("pcm_")
    if codec_is_lossless and not lossless:
        raise QualityError("lossless codec cannot be marked lossy")
    if not codec_is_lossless and lossless:
        raise QualityError("lossy codec cannot be marked lossless")

    if quality_rank in (1, 2) and not lossless:
        raise QualityError("lossless rank requires lossless file")
    if quality_rank in (3, 4) and lossless:
        raise QualityError("lossy rank cannot be marked lossless")
    if quality_rank == 1 and (bit_depth is None or bit_depth < 24):
        raise QualityError("24-bit Lossless rank requires bit depth >= 24")
    if quality_rank == 2 and bit_depth is not None and bit_depth >= 24:
        raise QualityError("16-bit Lossless rank conflicts with 24-bit depth")
    if quality_rank == 3 and (bitrate is None or bitrate < 300000):
        raise QualityError("320 kbps Lossy rank requires bitrate >= 300000")
    if quality_rank == 4 and bitrate is not None and bitrate >= 300000:
        raise QualityError("lower Lossy rank conflicts with bitrate >= 300000")
    return True


def quality_passport(row):
    validate_quality_fields(row)
    lossless_value = _value(row, "lossless", 0)
    lossless = bool(lossless_value) if isinstance(lossless_value, bool) else bool(int(lossless_value or 0))
    return {
        "file_id": _value(row, "id", _value(row, "file_id")),
        "recording_id": _value(row, "recording_id"),
        "path": _value(row, "path"),
        "source_path": _value(row, "source_path"),
        "sha256": _value(row, "sha256"),
        "fingerprint_algorithm": _value(row, "fingerprint_algorithm"),
        "fingerprint_present": bool(_value(row, "fingerprint", None)),
        "codec": str(_value(row, "codec", "")).strip().lower(),
        "bitrate": _positive_number("bitrate", _value(row, "bitrate")),
        "sample_rate": _positive_number("sample_rate", _value(row, "sample_rate")),
        "bit_depth": _positive_number("bit_depth", _value(row, "bit_depth")),
        "duration": _positive_number("duration", _value(row, "duration"), required=True),
        "lossless": lossless,
        "quality_rank": int(_value(row, "quality_rank")),
        "quality_label": _value(row, "quality_label"),
        "rank_title": QUALITY_RANK_TITLES[int(_value(row, "quality_rank"))],
        "status": _value(row, "status"),
        "source_type": _value(row, "source_type"),
        "source_url": _value(row, "source_url"),
        "imported_at": _value(row, "imported_at"),
        "revision": _value(row, "revision", 1),
    }
