import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import metadata_pipeline


def completed(command, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)


class ValidationTests(unittest.TestCase):
    def test_validate_audio_runs_ffprobe_and_full_decode_with_xerror(self):
        calls = []

        def fake_run(command, timeout=1800):
            calls.append(command)
            if command[0] == "ffprobe":
                return completed(
                    command,
                    stdout=json.dumps({
                        "streams": [
                            {"codec_type": "video", "codec_name": "mjpeg"},
                            {"codec_type": "audio", "codec_name": "flac", "sample_rate": "44100"},
                        ],
                        "format": {
                            "duration": "210.5",
                            "tags": {"ARTIST": " Artist ", "title": "Song", "EMPTY": ""},
                        },
                    }),
                )
            return completed(command)

        with mock.patch.object(metadata_pipeline, "run", side_effect=fake_run):
            audio = metadata_pipeline.validate_audio(Path("track.flac"))

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "ffprobe")
        self.assertEqual(calls[1][0], "ffmpeg")
        self.assertIn("-xerror", calls[1])
        self.assertEqual(audio["duration"], 210.5)
        self.assertEqual(audio["stream"]["codec_name"], "flac")
        self.assertEqual(audio["tags"], {"artist": "Artist", "title": "Song"})

    def test_validate_audio_rejects_decode_failure(self):
        def fake_run(command, timeout=1800):
            if command[0] == "ffprobe":
                return completed(
                    command,
                    stdout=json.dumps({
                        "streams": [{"codec_type": "audio", "codec_name": "mp3"}],
                        "format": {"duration": "120", "tags": {}},
                    }),
                )
            return completed(command, returncode=1, stderr="corrupt stream")

        with mock.patch.object(metadata_pipeline, "run", side_effect=fake_run):
            with self.assertRaisesRegex(RuntimeError, "decode failed"):
                metadata_pipeline.validate_audio(Path("broken.mp3"))

    def test_ffprobe_rejects_missing_audio_stream_and_invalid_duration(self):
        for payload in (
            {"streams": [{"codec_type": "video"}], "format": {"duration": "120"}},
            {"streams": [{"codec_type": "audio"}], "format": {"duration": "0"}},
        ):
            with mock.patch.object(
                metadata_pipeline,
                "run",
                return_value=completed(["ffprobe"], stdout=json.dumps(payload)),
            ):
                with self.assertRaises(RuntimeError):
                    metadata_pipeline.ffprobe_metadata(Path("track.flac"))

    def test_ffprobe_failure_returns_error_message(self):
        with mock.patch.object(
            metadata_pipeline,
            "run",
            return_value=completed(["ffprobe"], returncode=1, stderr="bad file"),
        ):
            with self.assertRaisesRegex(RuntimeError, "ffprobe failed"):
                metadata_pipeline.ffprobe_metadata(Path("bad.flac"))


class MetadataExtractionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "01 - Artist Name - Song Title.flac"

    def tearDown(self):
        self.tmp.cleanup()

    def test_extract_metadata_prefers_tags_and_normalizes_fields(self):
        metadata = metadata_pipeline.extract_metadata(
            self.path,
            {
                "artist": "Tag Artist",
                "title": "Tag Artist - Tag Title",
                "album": "Tag Album",
                "album_artist": "Album Artist",
                "track": "3/12",
                "disc": "1/2",
                "year": "2020",
            },
        )
        self.assertEqual(metadata["artist_display"], "Tag Artist")
        self.assertEqual(metadata["title"], "Tag Title")
        self.assertEqual(metadata["albumartist"], "Album Artist")
        self.assertEqual(metadata["album"], "Tag Album")
        self.assertEqual(metadata["track"], "3/12")
        self.assertEqual(metadata["disc"], "1/2")
        self.assertEqual(metadata["date"], "2020")

    def test_extract_metadata_falls_back_to_filename(self):
        metadata = metadata_pipeline.extract_metadata(self.path, {})
        self.assertEqual(metadata["artist_display"], "Artist Name")
        self.assertEqual(metadata["title"], "Song Title")
        self.assertIsNone(metadata["album"])
        self.assertIsNone(metadata["albumartist"])

    def test_extract_metadata_returns_none_when_artist_missing(self):
        metadata = metadata_pipeline.extract_metadata(Path("untitled.flac"), {})
        self.assertIsNone(metadata["artist_display"])
        self.assertEqual(metadata["title"], "untitled")


if __name__ == "__main__":
    unittest.main()
