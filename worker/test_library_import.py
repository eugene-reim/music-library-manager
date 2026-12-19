import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import library_import
from audio_fixtures import fixture_bytes
from library_import import LibraryImportError, import_to_library
from mutagen.flac import FLAC


class LibraryImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.inbox = root / "inbox"
        self.library = root / "library"
        self.inbox.mkdir()
        self.library.mkdir()
        self.source = self.inbox / "Artist - Song.flac"
        self.source.write_bytes(b"audio-bytes")
        self.meta = {
            "title": "Song",
            "artist_display": "Artist A, Artist B",
            "artists": [
                {"name": "Artist A", "role": "primary"},
                {"name": "Artist B", "role": "featured"},
            ],
            "album": "Album",
            "albumartist": "Album Artist",
            "release_date": "2020-05-01",
            "track": 3,
            "disc": 1,
            "compilation": False,
        }

    def test_tags_are_written_to_source_before_canonical_move(self):
        calls = []

        def fake_write(path, meta):
            calls.append((Path(path), path.exists()))
            Path(path).write_bytes(b"tagged-audio")

        with mock.patch.object(library_import, "write_tags", side_effect=fake_write):
            destination = import_to_library(self.source, self.meta, self.library)

        relative = "Album Artist/2020 - Album/03 Song.flac"
        self.assertEqual(destination, self.library / relative)
        self.assertFalse(self.source.exists())
        self.assertEqual(destination.read_bytes(), b"tagged-audio")
        self.assertEqual(calls, [(self.source, True)])

    def test_existing_library_file_is_never_overwritten(self):
        relative = "Album Artist/2020 - Album/03 Song.flac"
        existing = self.library / relative
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"existing-audio")

        with mock.patch.object(library_import, "write_tags", side_effect=lambda path, meta: Path(path).write_bytes(b"new-audio")):
            destination = import_to_library(self.source, self.meta, self.library)

        self.assertEqual(existing.read_bytes(), b"existing-audio")
        self.assertNotEqual(destination, existing)
        self.assertEqual(destination.parent, existing.parent)
        self.assertEqual(destination.read_bytes(), b"new-audio")
        self.assertFalse(self.source.exists())

    def test_tag_failure_leaves_source_intact_and_library_untouched(self):
        with mock.patch.object(library_import, "write_tags", side_effect=RuntimeError("bad tags")):
            with self.assertRaises(LibraryImportError):
                import_to_library(self.source, self.meta, self.library)

        self.assertEqual(self.source.read_bytes(), b"audio-bytes")
        self.assertEqual(list(self.library.rglob("*")), [])

    def test_move_failure_leaves_source_and_no_partial_destination(self):
        with mock.patch.object(library_import, "write_tags", side_effect=lambda path, meta: None):
            with mock.patch.object(library_import, "safe_move", side_effect=OSError("disk full")):
                with self.assertRaises(LibraryImportError):
                    import_to_library(self.source, self.meta, self.library)

        self.assertEqual(self.source.read_bytes(), b"audio-bytes")
        self.assertEqual([path for path in self.library.rglob("*") if path.is_file()], [])

    def test_cross_device_copy_preserves_file_and_cleans_temp(self):
        real_link = os.link

        def link_with_cross_device(source, destination):
            if Path(source) == self.source:
                raise OSError(errno.EXDEV, "cross-device link")
            return real_link(source, destination)

        with mock.patch.object(library_import, "write_tags", side_effect=lambda path, meta: Path(path).write_bytes(b"tagged-audio")):
            with mock.patch("file_ops.os.link", side_effect=link_with_cross_device):
                destination = import_to_library(self.source, self.meta, self.library)

        self.assertFalse(self.source.exists())
        self.assertEqual(destination.read_bytes(), b"tagged-audio")
        self.assertEqual(sorted(path.name for path in destination.parent.iterdir()), [destination.name])

    def test_real_flac_is_tagged_and_moved_by_import_to_library(self):
        self.source.write_bytes(fixture_bytes(".flac"))
        destination = import_to_library(self.source, self.meta, self.library)
        expected = self.library / "Album Artist/2020 - Album/03 Song.flac"
        self.assertEqual(destination, expected)
        self.assertFalse(self.source.exists())
        tags = FLAC(destination)
        self.assertEqual(tags["title"], ["Song"])
        self.assertEqual(tags["album"], ["Album"])
        self.assertEqual(tags["albumartist"], ["Album Artist"])
        self.assertEqual(tags["tracknumber"], ["3"])
        self.assertEqual(tags["date"], ["2020-05-01"])

    def test_symlinked_library_directory_cannot_escape_root(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (self.library / "Album Artist").symlink_to(outside, target_is_directory=True)
        with mock.patch.object(library_import, "write_tags", side_effect=lambda path, meta: None):
            with self.assertRaises(LibraryImportError):
                import_to_library(self.source, self.meta, self.library)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.source.read_bytes(), b"audio-bytes")

    def test_unsafe_metadata_cannot_escape_library_root(self):
        self.meta["album"] = None
        self.meta["albumartist"] = None
        self.meta["artist_display"] = "../escape"
        self.meta["artists"] = [{"name": "../escape", "role": "primary"}]
        with mock.patch.object(library_import, "write_tags", side_effect=lambda path, meta: None):
            destination = import_to_library(self.source, self.meta, self.library)
        self.assertTrue(destination.is_relative_to(self.library))
        self.assertEqual(destination, self.library / "_escape/Song.flac")

    def test_before_move_callback_is_called_once_with_chosen_destination_before_move(self):
        events = []

        def before_move(source, destination, kind, metadata):
            events.append((Path(source), Path(destination), kind, metadata, Path(source).is_file(), Path(destination).exists()))

        with mock.patch.object(library_import, "write_tags", side_effect=lambda path, meta: None):
            destination = import_to_library(self.source, self.meta, self.library, before_move=before_move)

        expected = self.library / "Album Artist/2020 - Album/03 Song.flac"
        self.assertEqual(destination, expected)
        self.assertEqual(events, [(self.source, expected, "library", None, True, False)])
        self.assertFalse(self.source.exists())
        self.assertEqual(destination.read_bytes(), b"audio-bytes")

    def test_before_move_callback_receives_collision_destination(self):
        existing = self.library / "Album Artist/2020 - Album/03 Song.flac"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"existing-audio")
        events = []

        def before_move(source, destination, kind, metadata):
            events.append((Path(source), Path(destination), kind, metadata))

        with mock.patch.object(library_import, "write_tags", side_effect=lambda path, meta: None):
            destination = import_to_library(self.source, self.meta, self.library, before_move=before_move)

        self.assertNotEqual(destination, existing)
        self.assertEqual(events, [(self.source, destination, "library", None)])
        self.assertEqual(existing.read_bytes(), b"existing-audio")
        self.assertFalse(self.source.exists())
        self.assertTrue(destination.is_file())

    def test_before_move_callback_failure_leaves_source_and_library_untouched(self):
        calls = []

        def before_move(source, destination, kind, metadata):
            calls.append((Path(source), Path(destination), kind, metadata))
            raise RuntimeError("intent failed")

        with mock.patch.object(library_import, "write_tags", side_effect=lambda path, meta: None):
            with self.assertRaises(LibraryImportError):
                import_to_library(self.source, self.meta, self.library, before_move=before_move)

        self.assertEqual(len(calls), 1)
        self.assertTrue(self.source.is_file())
        self.assertEqual(self.source.read_bytes(), b"audio-bytes")
        self.assertEqual(list(self.library.rglob("*")), [])


if __name__ == "__main__":
    unittest.main()
