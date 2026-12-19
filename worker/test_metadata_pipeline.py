import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import metadata_pipeline
from catalog_core import classify_version


def completed(command, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)


DECIDED_AT = "2026-01-02T03:04:05+00:00"


def make_release(
    release_id="rel-1",
    title="Album",
    date="2020-05-01",
    track_title="Song",
    track_number="1",
    disc_number=1,
    length=200000,
    artist="Artist",
    release_group_id="rg-1",
    primary_type="Album",
    secondary_types=None,
):
    return {
        "id": release_id,
        "title": title,
        "date": date,
        "release-group": {
            "id": release_group_id,
            "primary-type": primary_type,
            "secondary-types": secondary_types or [],
        },
        "artist-credit": [{"name": artist, "artist": {"id": "release-artist-1"}}],
        "media": [{
            "position": disc_number,
            "track": [{
                "title": track_title,
                "length": length,
                "number": track_number,
            }],
        }],
    }


def make_candidate(
    recording_id="rec-1",
    title="Song",
    artist="Artist",
    artist_id="artist-1",
    length=200000,
    releases=None,
    isrcs=None,
):
    return {
        "id": recording_id,
        "title": title,
        "length": length,
        "artist-credit": [{"name": artist, "artist": {"id": artist_id}}],
        "isrcs": list(isrcs if isrcs is not None else ["ISRC1"]),
        "releases": releases if releases is not None else [make_release(track_title=title, length=length, artist=artist)],
    }


def make_metadata(**overrides):
    metadata = {
        "artist_display": "Artist",
        "title": "Song",
        "album": "Album",
        "albumartist": "Artist",
        "track": "1/10",
        "disc": "1/1",
        "date": "2020",
    }
    metadata.update(overrides)
    return metadata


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


class MusicBrainzDecisionTests(unittest.TestCase):
    def evaluate(self, metadata=None, recordings=None, duration=200.5, decided_at=DECIDED_AT):
        metadata = metadata or make_metadata()
        version = classify_version(metadata["title"])
        if recordings is None:
            recordings = [make_candidate()]
        return metadata_pipeline.evaluate_musicbrainz_candidates(
            metadata,
            version,
            duration,
            recordings,
            decided_at=decided_at,
        )

    def test_exact_match_produces_json_safe_decision_with_identifiers_and_evidence(self):
        result = self.evaluate()
        decision = result["decision"]

        self.assertEqual(decision["outcome"], "matched")
        self.assertEqual(decision["confidence"], "musicbrainz_exact")
        self.assertEqual(decision["decided_at"], DECIDED_AT)
        self.assertEqual(decision["reason_code"], "exact_match")
        self.assertEqual(decision["matched"], {
            "recording_id": "rec-1",
            "release_id": "rel-1",
            "release_group_id": "rg-1",
            "isrc": "ISRC1",
            "artist_ids": ["artist-1"],
        })
        comparisons = decision["evidence"]["comparisons"]
        self.assertEqual(comparisons["title"]["status"], "match")
        self.assertEqual(comparisons["artist"]["status"], "match")
        self.assertEqual(comparisons["album"]["status"], "match")
        self.assertEqual(comparisons["albumartist"]["status"], "match")
        self.assertEqual(comparisons["duration"]["status"], "match")
        self.assertAlmostEqual(comparisons["duration"]["delta_seconds"], 0.5)
        self.assertAlmostEqual(comparisons["duration"]["tolerance_seconds"], 4.01)
        self.assertEqual(comparisons["version"]["status"], "match")
        self.assertEqual(comparisons["track"]["status"], "match")
        self.assertEqual(comparisons["disc"]["status"], "match")
        self.assertEqual(comparisons["date"]["status"], "match")
        self.assertEqual(decision["evidence"]["candidate_count"], 1)
        self.assertEqual(decision["evidence"]["candidates"][0]["recording_id"], "rec-1")
        self.assertEqual(result["recording"]["id"], "rec-1")
        self.assertEqual(result["release"]["id"], "rel-1")
        json.dumps(decision)

    def test_ambiguous_candidates_require_review_without_selection(self):
        recordings = [
            make_candidate(recording_id="rec-1"),
            make_candidate(recording_id="rec-2", releases=[make_release(release_id="rel-2")]),
        ]
        result = self.evaluate(recordings=recordings)
        decision = result["decision"]

        self.assertEqual(decision["outcome"], "review_required")
        self.assertEqual(decision["confidence"], "manual_review")
        self.assertEqual(decision["reason_code"], "ambiguous_candidates")
        self.assertIsNone(decision["matched"])
        self.assertIsNone(result["recording"])
        self.assertIsNone(result["release"])
        self.assertEqual(decision["evidence"]["eligible_candidate_count"], 2)
        self.assertEqual(len(decision["evidence"]["candidates"]), 2)

    def test_no_candidates_require_review(self):
        result = self.evaluate(recordings=[])
        decision = result["decision"]

        self.assertEqual(decision["outcome"], "review_required")
        self.assertEqual(decision["reason_code"], "no_candidates")
        self.assertEqual(decision["evidence"]["candidate_count"], 0)
        self.assertIsNone(decision["matched"])
        self.assertIsNone(result["recording"])

    def test_duration_mismatch_rejects_candidate(self):
        result = self.evaluate(recordings=[make_candidate(length=260000)])
        decision = result["decision"]

        self.assertEqual(decision["outcome"], "review_required")
        self.assertEqual(decision["reason_code"], "no_matching_candidate")
        candidate = decision["evidence"]["candidates"][0]
        self.assertEqual(candidate["status"], "rejected")
        self.assertIn("duration_mismatch", candidate["reasons"])
        self.assertEqual(candidate["comparisons"]["duration"]["status"], "conflict")
        self.assertIsNone(result["recording"])

    def test_missing_candidate_duration_rejects_candidate(self):
        result = self.evaluate(recordings=[make_candidate(length=None)])
        candidate = result["decision"]["evidence"]["candidates"][0]

        self.assertEqual(result["decision"]["outcome"], "review_required")
        self.assertIn("duration_missing", candidate["reasons"])

    def test_version_mismatch_rejects_candidate(self):
        metadata = make_metadata(title="Song (Live)")
        result = self.evaluate(metadata=metadata, recordings=[make_candidate(title="Song")])
        candidate = result["decision"]["evidence"]["candidates"][0]

        self.assertEqual(result["decision"]["outcome"], "review_required")
        self.assertIn("version_mismatch", candidate["reasons"])
        self.assertEqual(candidate["comparisons"]["version"]["status"], "conflict")

    def test_album_mismatch_rejects_candidate(self):
        metadata = make_metadata(album="Another Album")
        result = self.evaluate(metadata=metadata, recordings=[make_candidate()])
        candidate = result["decision"]["evidence"]["candidates"][0]

        self.assertEqual(result["decision"]["outcome"], "review_required")
        self.assertIn("album_mismatch", candidate["reasons"])
        self.assertEqual(candidate["comparisons"]["album"]["status"], "conflict")

    def test_tag_mismatch_rejects_candidate(self):
        metadata = make_metadata(track="2/10", albumartist="Different Artist")
        result = self.evaluate(metadata=metadata, recordings=[make_candidate()])
        candidate = result["decision"]["evidence"]["candidates"][0]

        self.assertEqual(result["decision"]["outcome"], "review_required")
        self.assertIn("tag_mismatch:track", candidate["reasons"])
        self.assertIn("tag_mismatch:albumartist", candidate["reasons"])
        self.assertEqual(candidate["comparisons"]["track"]["status"], "conflict")

    def test_qualifier_title_requires_matching_album(self):
        candidate = make_candidate(
            title="Song (Choir version)",
            releases=[make_release(
                title="Game Soundtrack (Original Game Soundtrack)",
                track_title="Song (Choir version)",
                artist="Choir",
            )],
            artist="Choir",
        )
        metadata = make_metadata(
            title="Song",
            artist_display="Choir",
            album="Game Soundtrack",
            albumartist="Choir",
            track="1",
            disc="1",
            date="2018-03-27",
        )
        candidate["releases"][0]["date"] = "2018-03-27"
        accepted = self.evaluate(metadata=metadata, recordings=[candidate])
        self.assertEqual(accepted["decision"]["outcome"], "matched")
        self.assertEqual(
            accepted["decision"]["evidence"]["comparisons"]["title"]["status"],
            "qualifier_match",
        )

        without_album = make_metadata(
            title="Song",
            artist_display="Choir",
            album=None,
            albumartist=None,
            track=None,
            disc=None,
            date=None,
        )
        rejected = self.evaluate(metadata=without_album, recordings=[candidate])
        self.assertEqual(rejected["decision"]["outcome"], "review_required")
        self.assertIn(
            "title_qualifier_needs_album_match",
            rejected["decision"]["evidence"]["candidates"][0]["reasons"],
        )

    def test_manual_override_decision_has_timestamp_reason_and_evidence(self):
        metadata = make_metadata()
        version = classify_version(metadata["title"])
        decision = metadata_pipeline.manual_override_decision(
            metadata,
            version,
            200.0,
            {"title": "Manual Title", "artist": "Manual Artist"},
            decided_at=DECIDED_AT,
        )
        self.assertEqual(decision["outcome"], "matched")
        self.assertEqual(decision["confidence"], "manual_review")
        self.assertEqual(decision["reason_code"], "manual_override")
        self.assertEqual(decision["decided_at"], DECIDED_AT)
        self.assertEqual(decision["matched"]["recording_id"], None)
        self.assertEqual(decision["evidence"]["override"], {"title": "Manual Title", "artist": "Manual Artist"})
        self.assertEqual(decision["evidence"]["input"]["version"]["version_type"], "original")
        json.dumps(decision)

    def test_generates_utc_timestamp_when_not_provided(self):
        metadata = make_metadata()
        result = metadata_pipeline.evaluate_musicbrainz_candidates(
            metadata,
            classify_version(metadata["title"]),
            200.0,
            [make_candidate()],
        )
        decided_at = result["decision"]["decided_at"]
        self.assertTrue(decided_at.endswith("+00:00"))
        self.assertIn("T", decided_at)


if __name__ == "__main__":
    unittest.main()
