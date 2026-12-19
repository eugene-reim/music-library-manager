import base64
import tempfile
import unittest
from pathlib import Path

import tag_writer
from audio_fixtures import fixture_bytes
from mutagen.aiff import AIFF
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE

COVER = b"cover-bytes"
ID3_SUFFIXES = {".mp3", ".wav", ".aiff"}
VORBIS_SUFFIXES = {".flac", ".ogg", ".opus"}
ALL_SUFFIXES = (".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aiff")


def full_meta():
    return {
        "title": "Song",
        "artist_display": "Artist A, Artist B",
        "album": "Album",
        "albumartist": "Album Artist",
        "track": 3,
        "disc": 2,
        "release_date": "2020-05-01",
        "mb_recording_id": "mb-rec",
        "mb_release_id": "mb-rel",
        "mb_releasegroupid": "mb-rg",
        "compilation": True,
    }


def minimal_meta(**overrides):
    meta = {"title": "Only", "artist_display": "Artist"}
    meta.update(overrides)
    return meta


def picture_bytes():
    picture = Picture()
    picture.type = 3
    picture.mime = "image/jpeg"
    picture.data = COVER
    return picture


class RealFormatContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def fixture(self, suffix):
        path = self.root / f"sample{suffix}"
        path.write_bytes(fixture_bytes(suffix))
        return path

    def seed_cover(self, path, suffix):
        if suffix == ".mp3":
            tags = ID3()
            tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="cover", data=COVER))
            tags.save(path)
        elif suffix in {".wav", ".aiff"}:
            audio = WAVE(path) if suffix == ".wav" else AIFF(path)
            if audio.tags is None:
                audio.add_tags()
            audio.tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="cover", data=COVER))
            audio.save()
        elif suffix == ".flac":
            audio = FLAC(path)
            audio.add_picture(picture_bytes())
            audio["comment"] = ["keep me"]
            audio.save()
        elif suffix in {".ogg", ".opus"}:
            audio = OggVorbis(path) if suffix == ".ogg" else OggOpus(path)
            if audio.tags is None:
                audio.add_tags()
            audio["comment"] = ["keep me"]
            audio["metadata_block_picture"] = [base64.b64encode(picture_bytes().write()).decode("ascii")]
            audio.save()
        elif suffix == ".m4a":
            audio = MP4(path)
            if audio.tags is None:
                audio.add_tags()
            audio["covr"] = [MP4Cover(COVER, imageformat=MP4Cover.FORMAT_JPEG)]
            audio["----:com.apple.iTunes:custom"] = [MP4FreeForm(b"keep me")]
            audio.save()

    def load(self, path, suffix):
        if suffix == ".mp3":
            return ID3(path)
        if suffix == ".wav":
            return WAVE(path)
        if suffix == ".aiff":
            return AIFF(path)
        if suffix == ".flac":
            return FLAC(path)
        if suffix == ".ogg":
            return OggVorbis(path)
        if suffix == ".opus":
            return OggOpus(path)
        return MP4(path)

    def assert_cover(self, audio, suffix, encoded_picture=None):
        if suffix in ID3_SUFFIXES:
            covers = audio.getall("APIC") if suffix == ".mp3" else audio.tags.getall("APIC")
            self.assertEqual(len(covers), 1)
            self.assertEqual(covers[0].data, COVER)
        elif suffix == ".flac":
            self.assertEqual([picture.data for picture in audio.pictures], [COVER])
        elif suffix in {".ogg", ".opus"}:
            self.assertEqual(audio.tags["metadata_block_picture"], [encoded_picture])
            self.assertEqual(list(audio.tags["comment"]), ["keep me"])
        else:
            self.assertEqual(bytes(audio.tags["covr"][0]), COVER)
            self.assertEqual(bytes(audio.tags["----:com.apple.iTunes:custom"][0]), b"keep me")

    def test_all_formats_roundtrip_fields_clear_stale_metadata_and_preserve_covers(self):
        for suffix in ALL_SUFFIXES:
            with self.subTest(suffix=suffix):
                path = self.fixture(suffix)
                self.seed_cover(path, suffix)
                encoded_picture = None
                if suffix in {".ogg", ".opus"}:
                    encoded_picture = base64.b64encode(picture_bytes().write()).decode("ascii")

                tag_writer.write_tags(path, full_meta())
                audio = self.load(path, suffix)
                if suffix in ID3_SUFFIXES:
                    tags = audio if suffix == ".mp3" else audio.tags
                    self.assertEqual(str(tags["TIT2"]), "Song")
                    self.assertEqual(str(tags["TPE1"]), "Artist A, Artist B")
                    self.assertEqual(str(tags["TALB"]), "Album")
                    self.assertEqual(str(tags["TPE2"]), "Album Artist")
                    self.assertEqual(str(tags["TRCK"]), "3")
                    self.assertEqual(str(tags["TPOS"]), "2")
                    self.assertEqual(str(tags["TDRC"]), "2020-05-01")
                    self.assertEqual(str(tags["TCMP"]), "1")
                    self.assertEqual(str(tags["TXXX:MusicBrainz Track Id"]), "mb-rec")
                    self.assertEqual(str(tags["TXXX:MusicBrainz Album Id"]), "mb-rel")
                    self.assertEqual(str(tags["TXXX:MusicBrainz Release Group Id"]), "mb-rg")
                elif suffix in VORBIS_SUFFIXES:
                    tags = audio.tags
                    self.assertEqual(tags["title"], ["Song"])
                    self.assertEqual(tags["artist"], ["Artist A, Artist B"])
                    self.assertEqual(tags["album"], ["Album"])
                    self.assertEqual(tags["albumartist"], ["Album Artist"])
                    self.assertEqual(tags["tracknumber"], ["3"])
                    self.assertEqual(tags["discnumber"], ["2"])
                    self.assertEqual(tags["date"], ["2020-05-01"])
                    self.assertEqual(tags["compilation"], ["1"])
                    self.assertEqual(tags["musicbrainz_trackid"], ["mb-rec"])
                    self.assertEqual(tags["musicbrainz_albumid"], ["mb-rel"])
                    self.assertEqual(tags["musicbrainz_releasegroupid"], ["mb-rg"])
                else:
                    tags = audio.tags
                    self.assertEqual(tags["\xa9nam"], ["Song"])
                    self.assertEqual(tags["\xa9ART"], ["Artist A, Artist B"])
                    self.assertEqual(tags["\xa9alb"], ["Album"])
                    self.assertEqual(tags["aART"], ["Album Artist"])
                    self.assertEqual(tags["\xa9day"], ["2020-05-01"])
                    self.assertEqual(tags["trkn"], [(3, 0)])
                    self.assertEqual(tags["disk"], [(2, 0)])
                    self.assertIs(tags["cpil"], True)
                    self.assertEqual(bytes(tags["----:com.apple.iTunes:MusicBrainz Track Id"][0]), b"mb-rec")
                    self.assertEqual(bytes(tags["----:com.apple.iTunes:MusicBrainz Album Id"][0]), b"mb-rel")
                    self.assertEqual(
                        bytes(tags["----:com.apple.iTunes:MusicBrainz Release Group Id"][0]), b"mb-rg"
                    )
                self.assert_cover(audio, suffix, encoded_picture)
                if suffix in {".wav", ".aiff"}:
                    header = path.read_bytes()[:4]
                    self.assertEqual(header, b"RIFF" if suffix == ".wav" else b"FORM")
                    self.load(path, suffix)

                tag_writer.write_tags(path, minimal_meta(release_date="0000-00-00", track="0/0", disc="0", compilation="false"))
                audio = self.load(path, suffix)
                if suffix in ID3_SUFFIXES:
                    tags = audio if suffix == ".mp3" else audio.tags
                    for frame in ("TALB", "TPE2", "TRCK", "TPOS", "TDRC", "TCMP"):
                        self.assertNotIn(frame, tags)
                    self.assertNotIn("TXXX:MusicBrainz Track Id", tags)
                    self.assertEqual(str(tags["TIT2"]), "Only")
                elif suffix in VORBIS_SUFFIXES:
                    tags = audio.tags
                    for key in (
                        "album", "albumartist", "tracknumber", "discnumber", "date",
                        "compilation", "musicbrainz_trackid", "musicbrainz_albumid", "musicbrainz_releasegroupid",
                    ):
                        self.assertNotIn(key, tags)
                    self.assertEqual(tags["title"], ["Only"])
                    self.assertEqual(tags["artist"], ["Artist"])
                else:
                    tags = audio.tags
                    for key in (
                        "\xa9alb", "aART", "trkn", "disk", "\xa9day", "cpil",
                        "----:com.apple.iTunes:MusicBrainz Track Id",
                        "----:com.apple.iTunes:MusicBrainz Album Id",
                        "----:com.apple.iTunes:MusicBrainz Release Group Id",
                    ):
                        self.assertNotIn(key, tags)
                    self.assertEqual(tags["\xa9nam"], ["Only"])
                    self.assertEqual(tags["\xa9ART"], ["Artist"])
                self.assert_cover(audio, suffix, encoded_picture)

    def test_zero_dates_are_not_written_for_each_tag_family(self):
        for suffix in (".mp3", ".flac", ".m4a"):
            for zero in ("0000", "0000-00-00", 0):
                with self.subTest(suffix=suffix, zero=zero):
                    path = self.fixture(suffix)
                    tag_writer.write_tags(path, minimal_meta(release_date=zero))
                    audio = self.load(path, suffix)
                    if suffix == ".mp3":
                        self.assertNotIn("TDRC", audio)
                    elif suffix == ".flac":
                        self.assertNotIn("date", audio.tags)
                    else:
                        self.assertNotIn("\xa9day", audio.tags)

    def test_compilation_flag_uses_shared_rule_for_various_artists(self):
        for suffix in (".mp3", ".flac", ".m4a"):
            with self.subTest(suffix=suffix):
                path = self.fixture(suffix)
                tag_writer.write_tags(
                    path,
                    minimal_meta(album="Collection", albumartist="Various Artists", compilation=False),
                )
                audio = self.load(path, suffix)
                if suffix == ".mp3":
                    self.assertEqual(str(audio["TCMP"]), "1")
                elif suffix == ".flac":
                    self.assertEqual(audio.tags["compilation"], ["1"])
                else:
                    self.assertIs(audio.tags["cpil"], True)

                other = self.root / f"other{suffix}"
                other.write_bytes(fixture_bytes(suffix))
                tag_writer.write_tags(
                    other,
                    minimal_meta(album="Album", albumartist="Artist", compilation="false"),
                )
                audio = self.load(other, suffix)
                if suffix == ".mp3":
                    self.assertNotIn("TCMP", audio)
                elif suffix == ".flac":
                    self.assertNotIn("compilation", audio.tags)
                else:
                    self.assertNotIn("cpil", audio.tags)

    def test_unsupported_suffix_is_rejected(self):
        with self.assertRaises(RuntimeError):
            tag_writer.write_tags(self.root / "song.xyz", minimal_meta())


if __name__ == "__main__":
    unittest.main()
