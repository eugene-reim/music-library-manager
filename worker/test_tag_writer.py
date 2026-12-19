import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tag_writer
from mutagen.id3 import APIC, ID3, TALB, TDRC, TRCK


class FakeVorbis:
    def __init__(self, tags=None):
        self.tags = tags
        self.pictures = [{"mime": "image/jpeg", "data": b"cover"}]
        self.saved = False

    def add_tags(self):
        self.tags = {}

    def save(self):
        self.saved = True


class FakeMP4:
    def __init__(self, tags=None):
        self.tags = tags
        self.saved = False

    def add_tags(self):
        self.tags = {}

    def save(self):
        self.saved = True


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


class VorbisFormatTests(unittest.TestCase):
    def test_vorbis_fields_compilation_and_cover_preservation(self):
        fake = FakeVorbis(tags={"comment": ["keep me"], "album": ["Old"]})
        tag_writer._write_vorbis(fake, full_meta())
        self.assertTrue(fake.saved)
        self.assertEqual(fake.pictures, [{"mime": "image/jpeg", "data": b"cover"}])
        self.assertEqual(fake.tags["comment"], ["keep me"])
        self.assertEqual(fake.tags["title"], ["Song"])
        self.assertEqual(fake.tags["artist"], ["Artist A, Artist B"])
        self.assertEqual(fake.tags["album"], ["Album"])
        self.assertEqual(fake.tags["albumartist"], ["Album Artist"])
        self.assertEqual(fake.tags["tracknumber"], ["3"])
        self.assertEqual(fake.tags["discnumber"], ["2"])
        self.assertEqual(fake.tags["date"], ["2020-05-01"])
        self.assertEqual(fake.tags["musicbrainz_trackid"], ["mb-rec"])
        self.assertEqual(fake.tags["musicbrainz_albumid"], ["mb-rel"])
        self.assertEqual(fake.tags["musicbrainz_releasegroupid"], ["mb-rg"])
        self.assertEqual(fake.tags["compilation"], ["1"])

    def test_vorbis_empty_fields_are_not_written_and_stale_values_removed(self):
        fake = FakeVorbis(tags={
            "album": ["Old"], "tracknumber": ["0"], "compilation": ["1"], "comment": ["keep"],
        })
        tag_writer._write_vorbis(fake, {"title": "Song", "artist_display": "Artist"})
        self.assertEqual(fake.tags, {"title": ["Song"], "artist": ["Artist"], "comment": ["keep"]})


class Mp4FormatTests(unittest.TestCase):
    def test_mp4_fields_compilation_and_unknown_tags_preserved(self):
        fake = FakeMP4(tags={"----:custom": ["keep"], "covr": [b"cover"]})
        tag_writer._write_mp4(fake, full_meta())
        self.assertTrue(fake.saved)
        self.assertEqual(fake.tags["----:custom"], ["keep"])
        self.assertEqual(fake.tags["covr"], [b"cover"])
        self.assertEqual(fake.tags["\xa9nam"], ["Song"])
        self.assertEqual(fake.tags["\xa9ART"], ["Artist A, Artist B"])
        self.assertEqual(fake.tags["\xa9alb"], ["Album"])
        self.assertEqual(fake.tags["aART"], ["Album Artist"])
        self.assertEqual(fake.tags["\xa9day"], ["2020-05-01"])
        self.assertEqual(fake.tags["trkn"], [(3, 0)])
        self.assertEqual(fake.tags["disk"], [(2, 0)])
        self.assertEqual(bytes(fake.tags["----:com.apple.iTunes:MusicBrainz Track Id"][0]), b"mb-rec")
        self.assertIs(fake.tags["cpil"], True)

    def test_mp4_empty_fields_are_not_written_and_stale_values_removed(self):
        fake = FakeMP4(tags={
            "\xa9alb": ["Old"], "trkn": [(0, 0)], "disk": [(1, 0)], "cpil": True, "custom": ["keep"],
        })
        tag_writer._write_mp4(fake, {"title": "Song", "artist_display": "Artist"})
        self.assertEqual(fake.tags, {"\xa9nam": ["Song"], "\xa9ART": ["Artist"], "custom": ["keep"]})


class Id3FormatTests(unittest.TestCase):
    def test_id3_fields_cover_preservation_and_zero_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "song.mp3"
            path.write_bytes(b"")
            existing = ID3()
            existing.add(TALB(encoding=3, text=["Old Album"]))
            existing.add(TRCK(encoding=3, text=["0/0"]))
            existing.add(TDRC(encoding=3, text=["0000"]))
            existing.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="cover", data=b"cover-bytes"))
            existing.save(path)

            tag_writer.write_tags(path, full_meta())
            tags = ID3(path)
            self.assertEqual(str(tags["TIT2"]), "Song")
            self.assertEqual(str(tags["TPE1"]), "Artist A, Artist B")
            self.assertEqual(str(tags["TALB"]), "Album")
            self.assertEqual(str(tags["TPE2"]), "Album Artist")
            self.assertEqual(str(tags["TRCK"]), "3")
            self.assertEqual(str(tags["TPOS"]), "2")
            self.assertEqual(str(tags["TDRC"]), "2020-05-01")
            self.assertEqual(str(tags["TCMP"]), "1")
            self.assertEqual(str(tags["TXXX:MusicBrainz Track Id"]), "mb-rec")
            covers = tags.getall("APIC")
            self.assertEqual(len(covers), 1)
            self.assertEqual(covers[0].data, b"cover-bytes")

            tag_writer.write_tags(path, {"title": "Only", "artist_display": "Artist"})
            tags = ID3(path)
            for frame in ("TALB", "TPE2", "TRCK", "TPOS", "TDRC", "TCMP"):
                self.assertNotIn(frame, tags)
            self.assertEqual(len(tags.getall("APIC")), 1)


class DispatchTests(unittest.TestCase):
    def test_write_tags_dispatches_supported_formats_and_preserves_covers(self):
        for suffix in (".flac", ".ogg", ".opus"):
            fake = FakeVorbis()
            constructor = {"flac": "FLAC", "ogg": "OggVorbis", "opus": "OggOpus"}[suffix[1:]]
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / f"song{suffix}"
                with mock.patch.object(tag_writer, constructor, return_value=fake):
                    tag_writer.write_tags(path, {"title": "Song", "artist_display": "Artist"})
                self.assertTrue(fake.saved)
                self.assertEqual(fake.pictures, [{"mime": "image/jpeg", "data": b"cover"}])
        fake_mp4 = FakeMP4()
        with mock.patch.object(tag_writer, "MP4", return_value=fake_mp4):
            tag_writer.write_tags(Path("song.m4a"), {"title": "Song", "artist_display": "Artist"})
        self.assertTrue(fake_mp4.saved)
        with self.assertRaises(RuntimeError):
            tag_writer.write_tags(Path("song.xyz"), {"title": "Song", "artist_display": "Artist"})


if __name__ == "__main__":
    unittest.main()
