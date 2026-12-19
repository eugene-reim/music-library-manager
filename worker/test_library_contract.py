import unittest
from pathlib import Path

from library_contract import (
    PathContractError,
    build_library_path,
    replacement_library_path,
    validate_library_path,
)


class LibraryPathContractTests(unittest.TestCase):
    def meta(self, **overrides):
        values = {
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
        values.update(overrides)
        return values

    def test_album_path_uses_album_artist_year_album_track_and_title(self):
        path = build_library_path(self.meta(), ".flac")
        self.assertEqual(path, "Album Artist/2020 - Album/03 Song.flac")

    def test_album_fallbacks_and_multi_artist_use_only_primary_artist_folder(self):
        path = build_library_path(self.meta(albumartist=None, release_date=None, track=None), ".mp3")
        self.assertEqual(path, "Artist A/0000 - Album/01 Song.mp3")

    def test_compilation_path_rules(self):
        self.assertEqual(
            build_library_path(self.meta(compilation=True, albumartist="Various Artists"), ".flac"),
            "Compilations/2020 - Album/03 Song.flac",
        )
        self.assertEqual(
            build_library_path(self.meta(albumartist="Various Artists"), ".mp3"),
            "Compilations/2020 - Album/03 Song.mp3",
        )

    def test_singleton_path_uses_primary_artist_and_title(self):
        path = build_library_path(self.meta(album=None, albumartist=None), ".opus")
        self.assertEqual(path, "Artist A/Song.opus")

    def test_path_components_are_sanitized(self):
        path = build_library_path(
            self.meta(albumartist="AC/DC:", album="Live? * 2020.", title="Song: Part 1/2", track=7),
            ".flac",
        )
        self.assertEqual(path, "AC_DC_/2020 - Live_ _ 2020/07 Song_ Part 1_2.flac")
        self.assertNotIn("..", path)
        self.assertFalse(path.startswith("/"))

    def test_validate_rejects_absolute_traversal_backslash_and_mismatch(self):
        for bad in ("/etc/passwd", "../Song.flac", "Artist/../../Song.flac", "Artist\\Song.flac", "", "Artist//Song.flac"):
            with self.assertRaises(PathContractError, msg=bad):
                validate_library_path(bad)
        valid = build_library_path(self.meta(), ".flac")
        self.assertEqual(validate_library_path(valid, self.meta()), valid)
        with self.assertRaises(PathContractError):
            validate_library_path("Wrong/Path/Song.flac", self.meta())

    def test_long_non_latin_components_fit_byte_limit_without_trailing_punctuation(self):
        long_name = ("Ж" * 200) + " ."
        path = build_library_path(
            self.meta(albumartist=long_name, album=long_name, title=long_name),
            ".flac",
        )
        for component in path.split("/"):
            self.assertLessEqual(len(component.encode("utf-8")), 255)
            self.assertNotIn(component, {"", ".", ".."})
            self.assertFalse(component.endswith((".", " ")))
        self.assertTrue(Path(path).stem.endswith("Ж"))

    def test_compilation_flag_accepts_explicit_strings_and_various_artists(self):
        from library_contract import is_compilation

        self.assertTrue(is_compilation(self.meta(compilation="true")))
        self.assertFalse(is_compilation(self.meta(compilation="false")))
        self.assertTrue(is_compilation(self.meta(compilation=False, albumartist="Various Artists")))

    def test_replacement_path_preserves_folder_and_stem(self):
        old = "Album Artist/2020 - Album/03 Song.mp3"
        new = replacement_library_path(old, ".flac")
        self.assertEqual(new, "Album Artist/2020 - Album/03 Song.flac")
        self.assertEqual(replacement_library_path(new, "flac"), new)


if __name__ == "__main__":
    unittest.main()
