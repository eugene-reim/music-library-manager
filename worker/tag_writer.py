from pathlib import Path

from mutagen.flac import FLAC
from mutagen.id3 import ID3, TALB, TCMP, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, TXXX, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

MB_TXXX = {
    "musicbrainz_trackid": "MusicBrainz Track Id",
    "musicbrainz_albumid": "MusicBrainz Album Id",
    "musicbrainz_releasegroupid": "MusicBrainz Release Group Id",
}


def _clean_text(value):
    return str(value).strip() if value not in (None, "") else None


def _int_or_none(value):
    text = str(value or "").split("/", 1)[0].strip()
    return int(text) if text.isdigit() and int(text) > 0 else None


def _cleanup_id3(tags):
    for frame_id in ("TRCK", "TPOS"):
        for frame in tags.getall(frame_id):
            if str(frame).strip() in {"0", "0/0", ""}:
                tags.delall(frame_id)
                break
    for frame_id in ("TDRC", "TDOR"):
        for frame in tags.getall(frame_id):
            if str(frame).strip() in {"0000", "0000-00-00", "0", ""}:
                tags.delall(frame_id)
                break
    for frame_id in ("TBPM", "TCMP"):
        for frame in tags.getall(frame_id):
            if str(frame).strip() == "0":
                tags.delall(frame_id)
                break
    for frame in list(tags.getall("USLT")):
        if not str(getattr(frame, "text", "")).strip():
            tags.delall("USLT:" + frame.desc)


def _write_id3(path, meta):
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()
    _cleanup_id3(tags)
    values = {
        "TIT2": TIT2,
        "TPE1": TPE1,
        "TALB": TALB,
        "TPE2": TPE2,
        "TRCK": TRCK,
        "TPOS": TPOS,
        "TDRC": TDRC,
    }
    text_values = {
        "TIT2": _clean_text(meta.get("title")),
        "TPE1": _clean_text(meta.get("artist_display")),
        "TALB": _clean_text(meta.get("album")),
        "TPE2": _clean_text(meta.get("albumartist")),
        "TRCK": str(_int_or_none(meta.get("track")) or "") or None,
        "TPOS": str(_int_or_none(meta.get("disc")) or "") or None,
        "TDRC": _clean_text(meta.get("release_date")),
    }
    for frame_id, value in text_values.items():
        tags.delall(frame_id)
        if value:
            tags.add(values[frame_id](encoding=3, text=[value]))
    tags.delall("TCMP")
    if meta.get("compilation"):
        tags.add(TCMP(encoding=3, text=["1"]))
    vorbis_to_meta = {
        "musicbrainz_trackid": "mb_recording_id",
        "musicbrainz_albumid": "mb_release_id",
        "musicbrainz_releasegroupid": "mb_releasegroupid",
    }
    for field, description in MB_TXXX.items():
        tags.delall("TXXX:" + description)
        value = _clean_text(meta.get(vorbis_to_meta[field]))
        if value:
            tags.add(TXXX(encoding=3, desc=description, text=[value]))
    tags.save(path)


def _write_vorbis(file_obj, meta):
    if file_obj.tags is None:
        file_obj.add_tags()
    tags = file_obj.tags
    values = {
        "title": _clean_text(meta.get("title")),
        "artist": _clean_text(meta.get("artist_display")),
        "album": _clean_text(meta.get("album")),
        "albumartist": _clean_text(meta.get("albumartist")),
        "tracknumber": str(_int_or_none(meta.get("track")) or "") or None,
        "discnumber": str(_int_or_none(meta.get("disc")) or "") or None,
        "date": _clean_text(meta.get("release_date")),
        "musicbrainz_trackid": _clean_text(meta.get("mb_recording_id")),
        "musicbrainz_albumid": _clean_text(meta.get("mb_release_id")),
        "musicbrainz_releasegroupid": _clean_text(meta.get("mb_releasegroupid")),
        "compilation": "1" if meta.get("compilation") else None,
    }
    for key, value in values.items():
        if value:
            tags[key] = [value]
        elif key in tags:
            del tags[key]
    file_obj.save()


def _write_mp4(file_obj, meta):
    if file_obj.tags is None:
        file_obj.add_tags()
    tags = file_obj.tags
    values = [
        ("\xa9nam", _clean_text(meta.get("title"))),
        ("\xa9ART", _clean_text(meta.get("artist_display"))),
        ("\xa9alb", _clean_text(meta.get("album"))),
        ("aART", _clean_text(meta.get("albumartist"))),
        ("\xa9day", _clean_text(meta.get("release_date"))),
    ]
    for atom, value in values:
        if value:
            tags[atom] = [value]
        elif atom in tags:
            del tags[atom]
    track = _int_or_none(meta.get("track"))
    if track:
        tags["trkn"] = [(track, 0)]
    elif "trkn" in tags:
        del tags["trkn"]
    disc = _int_or_none(meta.get("disc"))
    if disc:
        tags["disk"] = [(disc, 0)]
    elif "disk" in tags:
        del tags["disk"]
    if meta.get("compilation"):
        tags["cpil"] = True
    elif "cpil" in tags:
        del tags["cpil"]
    freeform = {
        "musicbrainz_trackid": "----:com.apple.iTunes:MusicBrainz Track Id",
        "musicbrainz_albumid": "----:com.apple.iTunes:MusicBrainz Album Id",
        "musicbrainz_releasegroupid": "----:com.apple.iTunes:MusicBrainz Release Group Id",
    }
    vorbis_to_meta = {
        "musicbrainz_trackid": "mb_recording_id",
        "musicbrainz_albumid": "mb_release_id",
        "musicbrainz_releasegroupid": "mb_releasegroupid",
    }
    for field, key in freeform.items():
        value = _clean_text(meta.get(vorbis_to_meta[field]))
        if value:
            tags[key] = [MP4FreeForm(value.encode("utf-8"))]
        elif key in tags:
            del tags[key]
    file_obj.save()


def write_tags(path, meta):
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix in {".mp3", ".wav", ".aif", ".aiff"}:
        _write_id3(path, meta)
        return
    if suffix == ".flac":
        _write_vorbis(FLAC(path), meta)
        return
    if suffix in {".ogg", ".oga"}:
        _write_vorbis(OggVorbis(path), meta)
        return
    if suffix == ".opus":
        _write_vorbis(OggOpus(path), meta)
        return
    if suffix in {".m4a", ".mp4", ".aac"}:
        _write_mp4(MP4(path), meta)
        return
    raise RuntimeError(f"unsupported tag writer format: {suffix}")
