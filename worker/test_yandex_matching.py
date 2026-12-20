import contextlib
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from catalog_core import CatalogDB, classify_version, make_version_key, norm_text
from yandex_favorites import refresh_favorites
from yandex_matching import invalidate_favorite_match, main, match_favorites
from yandex_music_client import Track

NOW1 = "2026-01-01T00:00:00+00:00"
NOW2 = "2026-01-01T01:00:00+00:00"
NOW3 = "2026-01-01T02:00:00+00:00"
NOW4 = "2026-01-01T03:00:00+00:00"


class FakeFavoritesClient:
    def __init__(self, tracks):
        self.tracks = list(tracks)

    def fetch_favorite_tracks(self):
        return list(self.tracks)


def make_track(
    track_id,
    title="Song",
    artists=("Artist",),
    album="Album",
    album_id="201",
    duration_ms=200000,
    available=True,
    isrc=None,
):
    return Track(
        track_id=track_id,
        title=title,
        artists=tuple(artists),
        album=album,
        album_id=album_id,
        duration_ms=duration_ms,
        available=available,
        isrc=isrc,
    )


def fingerprint_bytes(seed=1):
    rng = np.random.default_rng(seed)
    return rng.integers(0, 2**32, size=800, dtype=np.uint32).tobytes()


class FavoritesMatchingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = CatalogDB(self.root / "catalog.sqlite3")
        self.addCleanup(self.db.close)

    def rows(self, query, params=()):
        return [dict(row) for row in self.db.conn.execute(query, params).fetchall()]

    def run_cli(self, argv, *, env=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.dict(os.environ, env or {}, clear=True), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def artist_id(self, name):
        key = norm_text(name)
        row = self.db.conn.execute(
            "SELECT id FROM artists WHERE name_key=?",
            (key,),
        ).fetchone()
        if row is not None:
            return row["id"]
        cursor = self.db.conn.execute(
            "INSERT INTO artists(name, name_key, created_at) VALUES(?,?,?)",
            (name, key, NOW1),
        )
        return cursor.lastrowid

    def seed_local(
        self,
        recording_id,
        file_id,
        *,
        title,
        artists,
        version_type=None,
        version_flags=None,
        duration_sec=200.0,
        isrc=None,
        fingerprint=None,
    ):
        classified = classify_version(title)
        effective_type = version_type or classified["version_type"]
        effective_flags = sorted(
            version_flags if version_flags is not None else classified["flags"]
        )
        base_title = classified["base_title"]
        version = {
            "base_title": base_title,
            "version_type": effective_type,
            "flags": effective_flags,
        }
        metadata = {
            "artists": [
                {"name": name, "role": "primary"}
                for name in artists
            ]
        }
        version_key = make_version_key(metadata, version) if artists else f"version-{recording_id}"
        self.db.conn.execute(
            "INSERT INTO works(id, work_key, canonical_title, created_at) VALUES(?,?,?,?)",
            (recording_id, f"work-{recording_id}", base_title, NOW1),
        )
        self.db.conn.execute(
            "INSERT INTO recordings(id, work_id, title, base_title, version_type, version_flags, "
            "version_key, musicbrainz_id, isrc, duration, confidence, created_at) "
            "VALUES(?,?,?,?,?,?,?,NULL,?,?,?,?)",
            (
                recording_id,
                recording_id,
                title,
                base_title,
                effective_type,
                json.dumps(effective_flags),
                version_key,
                isrc,
                duration_sec,
                "test",
                NOW1,
            ),
        )
        for position, name in enumerate(artists):
            self.db.conn.execute(
                "INSERT INTO recording_artists(recording_id, artist_id, role, position) "
                "VALUES(?,?,?,?)",
                (recording_id, self.artist_id(name), "primary", position),
            )
        relative_path = f"Artist/Album/{file_id}.flac"
        local_path = self.root / relative_path
        local_path.parent.mkdir(parents=True, exist_ok=True)
        if not local_path.exists():
            local_path.write_bytes(f"audio-bytes-{file_id}".encode("utf-8"))
        raw_fingerprint = fingerprint or (b"\x01\x02\x03\x04" * 16)
        self.db.conn.execute(
            "INSERT INTO files(id, recording_id, release_id, path, source_path, sha256, "
            "fingerprint, fingerprint_algorithm, codec, bitrate, sample_rate, bit_depth, "
            "duration, quality_rank, lossless, quality_label, status, source_type, source_url, imported_at) "
            "VALUES(?,?,NULL,?,?,?,?,2,'flac',NULL,44100,16,?,2,1,'lossless_16_or_unknown',"
            "'active',NULL,NULL,?)",
            (
                file_id,
                recording_id,
                relative_path,
                relative_path,
                f"sha-{file_id}",
                raw_fingerprint,
                duration_sec,
                NOW1,
            ),
        )
        self.db.conn.commit()
        return local_path

    def add_replacement_file(
        self,
        recording_id,
        new_file_id,
        *,
        old_file_id,
        fingerprint,
        duration_sec=200.0,
    ):
        self.db.conn.execute(
            "UPDATE files SET status='replaced' WHERE id=?",
            (old_file_id,),
        )
        relative_path = f"Artist/Album/{new_file_id}.flac"
        local_path = self.root / relative_path
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(f"audio-bytes-{new_file_id}".encode("utf-8"))
        self.db.conn.execute(
            "INSERT INTO files(id, recording_id, release_id, path, source_path, sha256, "
            "fingerprint, fingerprint_algorithm, codec, bitrate, sample_rate, bit_depth, "
            "duration, quality_rank, lossless, quality_label, status, source_type, source_url, imported_at) "
            "VALUES(?,?,NULL,?,?,?,?,2,'flac',NULL,44100,16,?,2,1,'lossless_16_or_unknown',"
            "'active',NULL,NULL,?)",
            (
                new_file_id,
                recording_id,
                relative_path,
                relative_path,
                f"sha-{new_file_id}",
                fingerprint,
                duration_sec,
                NOW1,
            ),
        )
        self.db.conn.commit()
        return local_path

    def seed_snapshot(
        self,
        run_id,
        tracks,
        *,
        connection_id="default",
        status="succeeded",
        playlist_uuid=None,
        started_at=NOW1,
        finished_at=NOW1,
        trigger_type="manual",
    ):
        counts = {
            "added": len(tracks),
            "removed": 0,
            "re_added": 0,
            "renamed": 0,
            "active": len(tracks),
            "matched": sum(1 for item in tracks if item.get("status") == "present"),
            "missing": sum(1 for item in tracks if item.get("status", "missing") == "missing"),
            "uncertain": sum(
                1 for item in tracks if item.get("status") == "uncertain_match"
            ),
        }
        diff = {
            "run_id": run_id,
            "connection_id": connection_id,
            "trigger_type": trigger_type,
            "status": status,
            "snapshot_hash": "test-snapshot",
            "counts": counts,
            "added": [],
            "removed": [],
            "re_added": [],
            "renamed": [],
        }
        self.db.conn.execute(
            "INSERT INTO sync_run(id, connection_id, playlist_uuid, status, started_at, "
            "heartbeat_at, finished_at, added_count, removed_count, matched_count, "
            "missing_count, uncertain_count, created_at, trigger_type, diff_json) "
            "VALUES(?,?,?,?,?,?,?,?,0,?,?,?,?,?,?)",
            (
                run_id,
                connection_id,
                playlist_uuid,
                status,
                started_at,
                finished_at,
                finished_at if status != "running" else None,
                len(tracks),
                counts["matched"],
                counts["missing"],
                counts["uncertain"],
                started_at,
                trigger_type,
                json.dumps(diff),
            ),
        )
        for position, item in enumerate(tracks):
            artists = list(item.get("artists", ["Artist"]))
            metadata = {
                "title": item.get("title", "Song"),
                "artists": artists,
                "album": item.get("album", "Album"),
                "duration_ms": item.get("duration_ms", 200000),
                "album_id": item.get("album_id", "201"),
                "isrc": item.get("isrc"),
                "available": item.get("available", True),
            }
            metadata_hash = hashlib.sha256(
                json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            self.db.conn.execute(
                "INSERT INTO sync_item(run_id, connection_id, playlist_uuid, track_id, recording_id, "
                "file_id, status, title, artists_json, album, duration_ms, album_id, isrc, position, "
                "available, first_seen_at, last_seen_at, metadata_hash, created_at, updated_at, "
                "match_confidence, match_reason_code, match_evidence_json, matched_at, match_invalidated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    connection_id,
                    playlist_uuid,
                    item["track_id"],
                    item.get("recording_id"),
                    item.get("file_id"),
                    item.get("status", "missing"),
                    metadata["title"],
                    json.dumps(artists, ensure_ascii=False),
                    metadata["album"],
                    metadata["duration_ms"],
                    metadata["album_id"],
                    metadata["isrc"],
                    position,
                    1 if metadata["available"] else 0,
                    NOW1,
                    NOW1,
                    metadata_hash,
                    NOW1,
                    NOW1,
                    item.get("match_confidence"),
                    item.get("match_reason_code"),
                    item.get("match_evidence_json", "{}"),
                    item.get("matched_at"),
                    item.get("match_invalidated_at"),
                ),
            )
        self.db.conn.commit()

    def test_exact_metadata_duration_match_sets_present_evidence_and_counters(self):
        local_path = self.seed_local(
            1,
            1,
            title="Song A",
            artists=["Artist A", "Artist B"],
            duration_sec=200.0,
        )
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "Song A",
                "artists": ["Artist A", "Artist B"],
                "duration_ms": 200500,
            }],
        )
        local_bytes = local_path.read_bytes()
        recordings_before = self.rows("SELECT * FROM recordings ORDER BY id")
        files_before = self.rows("SELECT * FROM files ORDER BY id")

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result, {
            "run_id": "sync_run",
            "connection_id": "default",
            "processed": 1,
            "present": 1,
            "missing": 0,
            "uncertain": 0,
            "reviews_created": 0,
            "reviews_updated": 0,
            "reviews_resolved": 0,
            "invalidated_skipped": 0,
        })
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual(item["recording_id"], 1)
        self.assertEqual(item["file_id"], 1)
        self.assertEqual(item["match_confidence"], "high")
        self.assertEqual(item["match_reason_code"], "metadata_exact")
        self.assertEqual(item["matched_at"], NOW2)
        self.assertIsNone(item["match_invalidated_at"])
        evidence = json.loads(item["match_evidence_json"])
        self.assertEqual(set(evidence), {"track", "signals", "candidates", "selected", "review_reason"})
        self.assertEqual(evidence["selected"], {"recording_id": 1, "file_id": 1})
        self.assertEqual(evidence["signals"]["duration_delta_ms"], 500)
        self.assertTrue(evidence["signals"]["metadata"]["title_match"])
        self.assertFalse(evidence["signals"]["fingerprint"]["available"])
        self.assertNotIn("1.flac", item["match_evidence_json"])
        self.assertNotIn(str(self.root), item["match_evidence_json"])
        state = self.rows("SELECT * FROM yandex_track_matches WHERE connection_id='default' AND track_id='101:201'")[0]
        self.assertEqual(state["status"], "present")
        self.assertEqual(state["recording_id"], 1)
        self.assertEqual(state["file_id"], 1)
        self.assertEqual(state["match_confidence"], "high")
        self.assertEqual(state["match_reason_code"], "metadata_exact")
        self.assertEqual(state["match_evidence_json"], item["match_evidence_json"])
        self.assertEqual(state["revision"], 1)
        self.assertEqual(state["last_run_id"], "sync_run")
        run = self.rows("SELECT * FROM sync_run WHERE id='sync_run'")[0]
        self.assertEqual((run["matched_count"], run["missing_count"], run["uncertain_count"]), (1, 0, 0))
        diff_counts = json.loads(run["diff_json"])["counts"]
        self.assertEqual(diff_counts["matched"], 1)
        self.assertEqual(diff_counts["missing"], 0)
        self.assertEqual(diff_counts["uncertain"], 0)
        self.assertEqual(diff_counts["added"], 1)
        self.assertEqual(diff_counts["removed"], 0)
        self.assertEqual(local_path.read_bytes(), local_bytes)
        self.assertEqual(self.rows("SELECT * FROM recordings ORDER BY id"), recordings_before)
        self.assertEqual(self.rows("SELECT * FROM files ORDER BY id"), files_before)

    def test_isrc_exact_conflict_and_no_candidate(self):
        self.seed_local(
            1,
            1,
            title="Localized Title",
            artists=["Artist"],
            duration_sec=200.0,
            isrc="us-abc-12345",
        )
        self.seed_local(
            2,
            2,
            title="Conflict Song",
            artists=["Artist"],
            duration_sec=200.0,
            isrc="US-YYY-00002",
        )
        self.seed_snapshot(
            "sync_run",
            [
                {
                    "track_id": "101:201",
                    "title": "Original Title",
                    "artists": ["Artist"],
                    "duration_ms": 200000,
                    "isrc": "USABC12345",
                },
                {
                    "track_id": "102:202",
                    "title": "Conflict Song",
                    "artists": ["Artist"],
                    "duration_ms": 200000,
                    "isrc": "US-XXX-00001",
                },
                {
                    "track_id": "103:203",
                    "title": "Unknown Song",
                    "artists": ["Nobody"],
                    "duration_ms": 180000,
                },
            ],
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual((result["processed"], result["present"], result["missing"], result["uncertain"]), (3, 1, 1, 1))
        items = {
            row["track_id"]: row
            for row in self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")
        }
        isrc_item = items["101:201"]
        self.assertEqual(isrc_item["status"], "present")
        self.assertEqual((isrc_item["recording_id"], isrc_item["file_id"]), (1, 1))
        self.assertEqual(isrc_item["match_confidence"], "high")
        self.assertEqual(isrc_item["match_reason_code"], "isrc_exact")
        conflict = items["102:202"]
        self.assertEqual(conflict["status"], "uncertain_match")
        self.assertIsNone(conflict["recording_id"])
        self.assertIsNone(conflict["file_id"])
        self.assertEqual(conflict["match_confidence"], "low")
        self.assertEqual(conflict["match_reason_code"], "isrc_conflict")
        missing = items["103:203"]
        self.assertEqual(missing["status"], "missing")
        self.assertEqual(missing["match_confidence"], "none")
        self.assertEqual(missing["match_reason_code"], "no_local_candidate")
        self.assertEqual(missing["match_evidence_json"], json.dumps(
            json.loads(missing["match_evidence_json"]),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ))

    def test_plausible_candidate_with_missing_or_bad_duration_enters_review(self):
        self.seed_local(
            1,
            1,
            title="Missing Duration",
            artists=["Artist"],
            duration_sec=200.0,
        )
        self.seed_local(
            2,
            2,
            title="Wrong Duration",
            artists=["Artist"],
            duration_sec=200.0,
        )
        self.seed_snapshot(
            "sync_run",
            [
                {
                    "track_id": "101:201",
                    "title": "Missing Duration",
                    "artists": ["Artist"],
                    "duration_ms": None,
                },
                {
                    "track_id": "102:202",
                    "title": "Wrong Duration",
                    "artists": ["Artist"],
                    "duration_ms": 205000,
                },
            ],
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual((result["present"], result["uncertain"], result["missing"]), (0, 2, 0))
        items = {
            row["track_id"]: row
            for row in self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")
        }
        for track_id, reason in (
            ("101:201", "duration_unavailable"),
            ("102:202", "duration_mismatch"),
        ):
            item = items[track_id]
            self.assertEqual(item["status"], "uncertain_match")
            self.assertEqual(item["match_confidence"], "low")
            self.assertEqual(item["match_reason_code"], reason)
            self.assertIsNone(item["recording_id"])
            self.assertIsNone(item["file_id"])
            self.assertIsNone(item["matched_at"])

    def test_source_unavailable_rows_are_skipped(self):
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "Unavailable",
                "artists": ["Artist"],
                "status": "source_unavailable",
                "match_confidence": "low",
                "match_reason_code": "source_missing",
                "match_evidence_json": '{"kept":true}',
            }],
        )
        before = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["processed"], 0)
        self.assertEqual(self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'"), before)

    def test_latest_run_and_validation(self):
        self.seed_snapshot("sync_failed", [], status="failed", finished_at=NOW2)
        self.seed_snapshot("sync_good", [{
            "track_id": "101:201",
            "title": "Song",
            "artists": ["Artist"],
            "duration_ms": 200000,
        }], finished_at=NOW1)
        self.seed_snapshot(
            "sync_playlist",
            [{
                "track_id": "999:999",
                "title": "Playlist",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            playlist_uuid="pl-1",
            finished_at=NOW3,
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["run_id"], "sync_good")
        self.assertEqual(result["missing"], 1)
        for kwargs in (
            {"connection_id": "../bad"},
            {"run_id": "sync_failed"},
            {"run_id": "sync_playlist"},
            {"run_id": "unknown"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    match_favorites(self.db, now=NOW2, **kwargs)

    def test_remix_and_same_title_collisions_enter_review(self):
        self.seed_local(1, 1, title="Song", artists=["Artist"])
        self.seed_local(2, 2, title="Track X", artists=["Artist"])
        self.seed_local(3, 3, title="Track X (Remix)", artists=["Artist"])
        self.seed_local(4, 4, title="Collision", artists=["Artist"])
        self.seed_local(5, 5, title="Collision", artists=["Artist"])
        self.seed_local(6, 6, title="Overlap", artists=["Artist A"])
        self.seed_local(7, 7, title="NoArtistSong", artists=["Some Artist"])
        self.seed_snapshot(
            "sync_run",
            [
                {
                    "track_id": "101:201",
                    "title": "Song (Remix)",
                    "artists": ["Artist"],
                    "duration_ms": 200000,
                },
                {
                    "track_id": "102:202",
                    "title": "Track X (Remix)",
                    "artists": ["Artist"],
                    "duration_ms": 200000,
                },
                {
                    "track_id": "103:203",
                    "title": "Collision",
                    "artists": ["Artist"],
                    "duration_ms": 200000,
                },
                {
                    "track_id": "104:204",
                    "title": "Overlap",
                    "artists": ["Artist A", "Artist B"],
                    "duration_ms": 200000,
                },
                {
                    "track_id": "105:205",
                    "title": "NoArtistSong",
                    "artists": [],
                    "duration_ms": 200000,
                },
            ],
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual((result["present"], result["uncertain"], result["missing"]), (1, 4, 0))
        items = {
            row["track_id"]: row
            for row in self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")
        }
        remix_conflict = items["101:201"]
        self.assertEqual(remix_conflict["status"], "uncertain_match")
        self.assertEqual(remix_conflict["match_reason_code"], "version_conflict")
        self.assertIsNone(remix_conflict["recording_id"])
        remix_match = items["102:202"]
        self.assertEqual(remix_match["status"], "present")
        self.assertEqual((remix_match["recording_id"], remix_match["file_id"]), (3, 3))
        ambiguous = items["103:203"]
        self.assertEqual(ambiguous["status"], "uncertain_match")
        self.assertEqual(ambiguous["match_reason_code"], "ambiguous_candidates")
        self.assertIsNone(ambiguous["recording_id"])
        overlap = items["104:204"]
        self.assertEqual(overlap["status"], "uncertain_match")
        self.assertEqual(overlap["match_confidence"], "low")
        self.assertIsNone(overlap["recording_id"])
        no_artist = items["105:205"]
        self.assertEqual(no_artist["status"], "uncertain_match")
        self.assertEqual(no_artist["match_reason_code"], "insufficient_metadata")
        self.assertIsNone(no_artist["recording_id"])

    def test_same_title_disjoint_artist_does_not_block_unique_match(self):
        self.seed_local(1, 1, title="Shared Title", artists=["Other Artist"])
        self.seed_local(2, 2, title="Shared Title", artists=["Target Artist"])
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "Shared Title",
                "artists": ["Target Artist"],
                "duration_ms": 200000,
            }],
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual((result["present"], result["uncertain"]), (1, 0))
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual((item["recording_id"], item["file_id"]), (2, 2))
        evidence = json.loads(item["match_evidence_json"])
        candidate_ids = {candidate["recording_id"] for candidate in evidence["candidates"]}
        self.assertEqual(candidate_ids, {2})

    def test_snapshot_refresh_preserves_matching_fields(self):
        self.seed_local(1, 1, title="First", artists=["Artist"])
        first = refresh_favorites(
            self.db,
            FakeFavoritesClient([
                make_track("101:201", title="First", artists=("Artist",)),
                make_track("102:202", title="Removed", artists=("Artist",)),
            ]),
            now=NOW1,
        )
        self.db.conn.execute(
            "UPDATE sync_item SET status='present', recording_id=1, file_id=1, "
            "match_confidence='high', match_reason_code='metadata_exact', "
            "match_evidence_json='{\"selected\":1}', matched_at=?, match_invalidated_at=NULL "
            "WHERE run_id=? AND track_id='101:201'",
            (NOW2, first["run_id"]),
        )
        self.db.conn.execute(
            "UPDATE sync_item SET status='uncertain_match', recording_id=NULL, file_id=NULL, "
            "match_confidence='low', match_reason_code='version_conflict', "
            "match_evidence_json='{\"conflict\":true}', matched_at=NULL, match_invalidated_at=? "
            "WHERE run_id=? AND track_id='102:202'",
            (NOW3, first["run_id"]),
        )
        self.db.conn.commit()

        second = refresh_favorites(
            self.db,
            FakeFavoritesClient([
                make_track("101:201", title="First", artists=("Artist",)),
                make_track("103:203", title="New", artists=("Artist",)),
            ]),
            now=NOW2,
        )

        rows = {
            row["track_id"]: row
            for row in self.rows("SELECT * FROM sync_item WHERE run_id=?", (second["run_id"],))
        }
        kept = rows["101:201"]
        self.assertEqual(kept["status"], "present")
        self.assertEqual((kept["recording_id"], kept["file_id"]), (1, 1))
        self.assertEqual(kept["match_confidence"], "high")
        self.assertEqual(kept["match_reason_code"], "metadata_exact")
        self.assertEqual(kept["match_evidence_json"], '{"selected":1}')
        self.assertEqual(kept["matched_at"], NOW2)
        removed = rows["102:202"]
        self.assertEqual(removed["status"], "removed_from_favorites")
        self.assertEqual(removed["match_confidence"], "low")
        self.assertEqual(removed["match_reason_code"], "version_conflict")
        self.assertEqual(removed["match_evidence_json"], '{"conflict":true}')
        self.assertEqual(removed["match_invalidated_at"], NOW3)
        new_item = rows["103:203"]
        self.assertIsNone(new_item["match_confidence"])
        self.assertIsNone(new_item["match_reason_code"])
        self.assertEqual(new_item["match_evidence_json"], "{}")
        self.assertIsNone(new_item["matched_at"])
        self.assertIsNone(new_item["match_invalidated_at"])


    def test_stable_link_reused_across_snapshot(self):
        base = fingerprint_bytes(1)
        self.seed_local(
            1,
            1,
            title="Stable Song",
            artists=["Artist"],
            fingerprint=base,
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Stable Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        first = match_favorites(self.db, now=NOW1)

        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(first["present"], 1)
        self.assertEqual(state["match_reason_code"], "metadata_exact")
        self.assertEqual(state["reference_fingerprint"], base)
        self.assertEqual(state["fingerprint_algorithm"], 2)

        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Stable Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )
        second = match_favorites(self.db, now=NOW2)

        self.assertEqual(second["run_id"], "sync_second")
        self.assertEqual(second["present"], 1)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual((item["recording_id"], item["file_id"]), (1, 1))
        self.assertEqual(item["match_reason_code"], "yandex_id_match")
        self.assertEqual(item["match_confidence"], "high")
        evidence = json.loads(item["match_evidence_json"])
        self.assertTrue(evidence["signals"]["yandex_id"])
        self.assertEqual(evidence["selected"], {"recording_id": 1, "file_id": 1})
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["match_reason_code"], "yandex_id_match")
        self.assertEqual(state["revision"], 2)

    def test_stable_link_follows_recording_active_file_replacement(self):
        base = fingerprint_bytes(1)
        self.seed_local(
            1,
            1,
            title="Replacement Song",
            artists=["Artist"],
            fingerprint=base,
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Replacement Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        self.add_replacement_file(
            1,
            2,
            old_file_id=1,
            fingerprint=base,
        )

        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Replacement Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )
        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["present"], 1)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual((item["recording_id"], item["file_id"]), (1, 2))
        self.assertEqual(item["match_reason_code"], "yandex_id_match")
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual((state["recording_id"], state["file_id"]), (1, 2))

    def test_stable_link_conflict_does_not_fall_through(self):
        self.seed_local(
            1,
            1,
            title="Linked Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_local(
            2,
            2,
            title="Linked Song (Remix)",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(2),
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Linked Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        first = match_favorites(self.db, now=NOW1)
        self.assertEqual(first["present"], 1)
        state_before = self.rows(
            "SELECT * FROM yandex_track_matches WHERE track_id='101:201'"
        )[0]
        self.assertEqual((state_before["recording_id"], state_before["file_id"]), (1, 1))

        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Linked Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )
        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["uncertain"], 1)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        self.assertEqual(item["status"], "uncertain_match")
        self.assertEqual(item["match_confidence"], "low")
        self.assertEqual(item["match_reason_code"], "linked_candidate_conflict")
        self.assertIsNone(item["recording_id"])
        self.assertIsNone(item["file_id"])
        self.assertNotEqual(item["recording_id"], 2)
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["status"], "uncertain_match")
        self.assertIsNone(state["recording_id"])
        self.assertEqual(state["reference_fingerprint"], fingerprint_bytes(1))

    def test_reference_fingerprint_matches_after_metadata_change(self):
        base = fingerprint_bytes(1)
        self.seed_local(
            1,
            1,
            title="Old Tag",
            artists=["Old Artist"],
            fingerprint=base,
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Old Tag",
                "artists": ["Old Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["reference_fingerprint"], base)
        self.db.conn.execute("UPDATE files SET status='replaced' WHERE id=1")
        self.db.conn.commit()
        self.seed_local(
            2,
            2,
            title="New Tag",
            artists=["New Artist"],
            fingerprint=base,
        )
        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Completely Different",
                "artists": ["Someone Else"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["present"], 1)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual((item["recording_id"], item["file_id"]), (2, 2))
        self.assertEqual(item["match_confidence"], "high")
        self.assertEqual(item["match_reason_code"], "fingerprint_match")
        evidence = json.loads(item["match_evidence_json"])
        self.assertTrue(evidence["signals"]["fingerprint"]["available"])
        self.assertEqual(evidence["signals"]["fingerprint"]["similarity"], 1.0)
        self.assertEqual(evidence["signals"]["fingerprint"]["coverage"], 1.0)

    def test_reference_fingerprint_unrelated_falls_back_to_metadata(self):
        base = fingerprint_bytes(1)
        other = fingerprint_bytes(2)
        self.seed_local(
            1,
            1,
            title="Seed Song",
            artists=["Artist"],
            fingerprint=base,
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Seed Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        self.db.conn.execute("UPDATE files SET status='replaced' WHERE id=1")
        self.db.conn.commit()
        self.seed_local(
            2,
            2,
            title="Fallback Song",
            artists=["Artist"],
            fingerprint=other,
        )
        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Fallback Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["present"], 1)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual((item["recording_id"], item["file_id"]), (2, 2))
        self.assertEqual(item["match_reason_code"], "metadata_exact")

    def test_fingerprint_match_with_version_conflict_enters_review(self):
        base = fingerprint_bytes(1)
        self.seed_local(
            1,
            1,
            title="Seed Song",
            artists=["Artist"],
            fingerprint=base,
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Seed Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        self.db.conn.execute("UPDATE files SET status='replaced' WHERE id=1")
        self.db.conn.commit()
        self.seed_local(
            2,
            2,
            title="Different Version",
            artists=["Artist"],
            fingerprint=base,
        )
        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Different Version (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["uncertain"], 1)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        self.assertEqual(item["status"], "uncertain_match")
        self.assertEqual(item["match_confidence"], "low")
        self.assertEqual(item["match_reason_code"], "version_conflict")
        self.assertIsNone(item["recording_id"])
        self.assertIsNone(item["file_id"])

    def test_multiple_favorites_can_match_same_recording(self):
        self.seed_local(
            1,
            1,
            title="Shared Favorite",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_run",
            [
                {
                    "track_id": "101:201",
                    "title": "Shared Favorite",
                    "artists": ["Artist"],
                    "duration_ms": 200000,
                },
                {
                    "track_id": "102:202",
                    "title": "Shared Favorite",
                    "artists": ["Artist"],
                    "duration_ms": 200000,
                },
            ],
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["present"], 2)
        items = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run' ORDER BY position")
        self.assertEqual([(row["recording_id"], row["file_id"]) for row in items], [(1, 1), (1, 1)])
        states = self.rows(
            "SELECT * FROM yandex_track_matches ORDER BY track_id"
        )
        self.assertEqual([row["track_id"] for row in states], ["101:201", "102:202"])
        self.assertTrue(all(row["status"] == "present" for row in states))

    def test_removed_favorite_sets_state_removed_and_keeps_history(self):
        self.seed_local(
            1,
            1,
            title="Keep Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        first = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Keep Song", artists=("Artist",))]),
            now=NOW1,
        )
        match_favorites(self.db, now=NOW2)
        before = self.rows("SELECT * FROM sync_item WHERE run_id=?", (first["run_id"],))[0]
        self.assertEqual(before["status"], "present")

        second = refresh_favorites(
            self.db,
            FakeFavoritesClient([]),
            now=NOW2,
        )
        removed_item = self.rows(
            "SELECT * FROM sync_item WHERE run_id=? AND track_id='101:201'",
            (second["run_id"],),
        )[0]
        self.assertEqual(removed_item["status"], "removed_from_favorites")
        self.assertEqual((removed_item["recording_id"], removed_item["file_id"]), (1, 1))
        self.assertEqual(removed_item["match_confidence"], "high")
        self.assertEqual(removed_item["match_reason_code"], "metadata_exact")

        removed_result = match_favorites(self.db, now=NOW2)

        self.assertEqual(removed_result["processed"], 0)
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["status"], "removed")
        self.assertEqual((state["recording_id"], state["file_id"]), (1, 1))
        self.assertEqual(state["reference_fingerprint"], fingerprint_bytes(1))
        self.assertEqual(
            self.rows("SELECT * FROM sync_item WHERE run_id=? AND track_id='101:201'", (second["run_id"],))[0],
            removed_item,
        )

        third = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Keep Song", artists=("Artist",))]),
            now=NOW3,
        )
        re_added = self.rows(
            "SELECT * FROM sync_item WHERE run_id=? AND track_id='101:201'",
            (third["run_id"],),
        )[0]
        self.assertEqual(re_added["status"], "missing")
        re_added_result = match_favorites(self.db, now=NOW4)

        self.assertEqual(re_added_result["present"], 1)
        item = self.rows(
            "SELECT * FROM sync_item WHERE run_id=? AND track_id='101:201'",
            (third["run_id"],),
        )[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual((item["recording_id"], item["file_id"]), (1, 1))
        self.assertEqual(item["match_reason_code"], "yandex_id_match")
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["status"], "present")

    def test_repeated_matching_is_idempotent(self):
        self.seed_local(
            1,
            1,
            title="Idem Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "Idem Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
        )
        first = match_favorites(self.db, now=NOW2)
        item_before = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        state_before = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        run_before = self.rows("SELECT * FROM sync_run WHERE id='sync_run'")[0]
        self.assertEqual(state_before["revision"], 1)

        second = match_favorites(self.db, now=NOW2)

        self.assertEqual(second, first)
        self.assertEqual(self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0], item_before)
        self.assertEqual(
            self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0],
            state_before,
        )
        self.assertEqual(self.rows("SELECT * FROM sync_run WHERE id='sync_run'")[0], run_before)

        self.db.conn.execute(
            "UPDATE sync_item SET title='Idem Song (Remix)' WHERE run_id='sync_run' AND track_id='101:201'"
        )
        self.db.conn.commit()
        changed = match_favorites(self.db, now=NOW3)
        state_changed = self.rows(
            "SELECT * FROM yandex_track_matches WHERE track_id='101:201'"
        )[0]
        self.assertEqual(changed["uncertain"], 1)
        self.assertEqual(changed["reviews_created"], 1)
        self.assertEqual(state_changed["revision"], 2)
        item_changed = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        review_before = self.rows(
            "SELECT * FROM review_queue WHERE review_kind='yandex_match'"
        )[0]
        repeated = match_favorites(self.db, now=NOW3)
        self.assertEqual(repeated["uncertain"], 1)
        self.assertEqual(repeated["reviews_created"], 0)
        self.assertEqual(repeated["reviews_updated"], 0)
        self.assertEqual(repeated["reviews_resolved"], 0)
        self.assertEqual(
            self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]["revision"],
            2,
        )
        self.assertEqual(
            self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0],
            item_changed,
        )
        self.assertEqual(
            self.rows("SELECT * FROM review_queue WHERE id=?", (review_before["id"],))[0],
            review_before,
        )

    def test_historical_snapshot_targets_are_rejected(self):
        self.seed_local(
            1,
            1,
            title="History Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "History Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        old_item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_first'")[0]
        old_state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "History Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )

        with self.assertRaises(ValueError):
            match_favorites(self.db, run_id="sync_first", now=NOW3)

        self.assertEqual(self.rows("SELECT * FROM sync_item WHERE run_id='sync_first'")[0], old_item)
        self.assertEqual(
            self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0],
            old_state,
        )


    def test_uncertain_match_creates_pending_safe_review(self):
        local_path = self.seed_local(
            1,
            1,
            title="Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        local_bytes = local_path.read_bytes()
        recordings_before = self.rows("SELECT * FROM recordings ORDER BY id")
        files_before = self.rows("SELECT * FROM files ORDER BY id")

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["reviews_created"], 1)
        self.assertEqual(result["reviews_updated"], 0)
        self.assertEqual(result["reviews_resolved"], 0)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        reviews = self.rows("SELECT * FROM review_queue WHERE review_kind='yandex_match'")
        self.assertEqual(len(reviews), 1)
        review = reviews[0]
        self.assertEqual(review["reason"], "yandex_match_review")
        self.assertEqual(review["status"], "pending")
        self.assertEqual(review["revision"], 1)
        self.assertEqual(review["sync_item_id"], item["id"])
        self.assertEqual(review["connection_id"], "default")
        self.assertEqual(review["track_id"], "101:201")
        self.assertEqual(review["title"], "Song (Remix)")
        self.assertEqual(review["artist"], "Artist")
        self.assertEqual(review["album"], "Album")
        self.assertIsNone(review["inbox_path"])
        self.assertIsNone(review["quarantined_path"])
        self.assertIsNone(review["sha256"])
        self.assertEqual(review["created_at"], NOW2)
        self.assertIsNone(review["resolved_at"])
        details = json.loads(review["details_json"])
        self.assertEqual(details["review_kind"], "yandex_match")
        self.assertEqual(details["connection_id"], "default")
        self.assertEqual(details["track_id"], "101:201")
        self.assertEqual(details["sync_item_id"], item["id"])
        self.assertEqual(details["reason_code"], "version_conflict")
        self.assertEqual(details["match_confidence"], "low")
        self.assertEqual(details["evidence"]["review_reason"], "version_conflict")
        self.assertNotIn("1.flac", review["details_json"])
        self.assertNotIn(str(self.root), review["details_json"])
        self.assertEqual(local_path.read_bytes(), local_bytes)
        self.assertEqual(self.rows("SELECT * FROM recordings ORDER BY id"), recordings_before)
        self.assertEqual(self.rows("SELECT * FROM files ORDER BY id"), files_before)

    def test_review_created_once_and_updated_in_place(self):
        self.seed_local(
            1,
            1,
            title="Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        first = match_favorites(self.db, now=NOW1)
        self.assertEqual(first["reviews_created"], 1)
        review_before = self.rows("SELECT * FROM review_queue WHERE review_kind='yandex_match'")[0]
        item_first = self.rows("SELECT * FROM sync_item WHERE run_id='sync_first'")[0]
        repeated = match_favorites(self.db, now=NOW1)
        self.assertEqual(repeated["reviews_created"], 0)
        self.assertEqual(repeated["reviews_updated"], 0)
        self.assertEqual(
            self.rows("SELECT * FROM review_queue WHERE id=?", (review_before["id"],))[0],
            review_before,
        )

        self.seed_local(
            2,
            2,
            title="Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(2),
        )
        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )
        updated = match_favorites(self.db, now=NOW2)

        self.assertEqual(updated["reviews_created"], 0)
        self.assertEqual(updated["reviews_updated"], 1)
        self.assertEqual(updated["reviews_resolved"], 0)
        reviews = self.rows("SELECT * FROM review_queue WHERE review_kind='yandex_match'")
        self.assertEqual(len(reviews), 1)
        review = reviews[0]
        self.assertEqual(review["id"], review_before["id"])
        self.assertEqual(review["revision"], 2)
        self.assertEqual(review["status"], "pending")
        item_second = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        self.assertNotEqual(item_second["id"], item_first["id"])
        self.assertEqual(review["sync_item_id"], item_second["id"])
        details = json.loads(review["details_json"])
        self.assertEqual(details["sync_item_id"], item_second["id"])
        self.assertEqual(len(details["evidence"]["candidates"]), 2)

        self.seed_snapshot(
            "sync_other",
            [{
                "track_id": "101:201",
                "title": "Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            connection_id="other",
            finished_at=NOW3,
        )
        other = match_favorites(self.db, connection_id="other", now=NOW3)
        self.assertEqual(other["reviews_created"], 1)
        all_reviews = self.rows("SELECT * FROM review_queue WHERE review_kind='yandex_match' ORDER BY id")
        self.assertEqual(len(all_reviews), 2)
        self.assertEqual(
            (all_reviews[1]["connection_id"], all_reviews[1]["track_id"], all_reviews[1]["revision"]),
            ("other", "101:201", 1),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.conn.execute(
                "INSERT INTO review_queue(review_kind, connection_id, track_id, reason, details_json, status, created_at) "
                "VALUES('yandex_match', 'default', '101:201', 'another_reason', '{}', 'pending', ?)",
                (NOW3,),
            )
        self.db.conn.rollback()

    def test_confident_and_removed_outcomes_resolve_pending_review(self):
        self.seed_local(
            1,
            1,
            title="Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        review = self.rows("SELECT * FROM review_queue WHERE review_kind='yandex_match'")[0]
        self.assertEqual(review["status"], "pending")

        self.seed_local(
            2,
            2,
            title="Song (Remix)",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(2),
        )
        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )
        confident = match_favorites(self.db, now=NOW2)

        self.assertEqual(confident["present"], 1)
        self.assertEqual(confident["reviews_resolved"], 1)
        resolved_first = self.rows("SELECT * FROM review_queue WHERE id=?", (review["id"],))[0]
        self.assertEqual(resolved_first["status"], "resolved")
        self.assertEqual(resolved_first["resolved_at"], NOW2)
        self.assertTrue(resolved_first["resolution_note"])
        self.assertEqual(resolved_first["revision"], 2)
        item_second = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        self.assertEqual((item_second["recording_id"], item_second["file_id"]), (2, 2))

        self.db.conn.execute("UPDATE files SET status='replaced' WHERE id=2")
        self.db.conn.commit()
        self.seed_snapshot(
            "sync_third",
            [{
                "track_id": "101:201",
                "title": "Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW3,
        )
        uncertain_again = match_favorites(self.db, now=NOW3)

        self.assertEqual(uncertain_again["reviews_created"], 1)
        reviews_after_uncertain = self.rows(
            "SELECT * FROM review_queue WHERE review_kind='yandex_match' ORDER BY id"
        )
        self.assertEqual(len(reviews_after_uncertain), 2)
        pending_second = reviews_after_uncertain[1]
        self.assertEqual((pending_second["status"], pending_second["revision"]), ("pending", 1))
        self.assertEqual(
            reviews_after_uncertain[0]["status"],
            "resolved",
        )

        self.seed_snapshot(
            "sync_fourth",
            [{
                "track_id": "101:201",
                "title": "Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
                "status": "removed_from_favorites",
            }],
            finished_at=NOW4,
        )
        removed = match_favorites(self.db, now=NOW4)

        self.assertEqual(removed["processed"], 0)
        self.assertEqual(removed["reviews_resolved"], 1)
        resolved_second = self.rows(
            "SELECT * FROM review_queue WHERE id=?",
            (pending_second["id"],),
        )[0]
        self.assertEqual(resolved_second["status"], "resolved")
        self.assertEqual(resolved_second["resolved_at"], NOW4)
        self.assertIn("no longer active", resolved_second["resolution_note"].lower())


    def test_invalidate_match_clears_links_and_recomputes_remaining(self):
        first_local = self.seed_local(
            1,
            1,
            title="Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
        )
        match_favorites(self.db, now=NOW1)
        second_local = self.seed_local(
            2,
            2,
            title="Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(2),
        )
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        first_bytes = first_local.read_bytes()
        second_bytes = second_local.read_bytes()

        result = invalidate_favorite_match(
            self.db,
            track_id="101:201",
            note="wrong local copy",
            now=NOW2,
        )

        self.assertEqual(result, {
            "connection_id": "default",
            "track_id": "101:201",
            "sync_item_id": item["id"],
            "rejected_recording_id": 1,
            "rejected_file_id": 1,
            "created_invalidation": True,
            "status": "present",
            "match_reason_code": "metadata_exact",
        })
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual((item["recording_id"], item["file_id"]), (2, 2))
        self.assertEqual(item["match_confidence"], "high")
        self.assertEqual(item["match_reason_code"], "metadata_exact")
        self.assertEqual(item["matched_at"], NOW2)
        self.assertEqual(item["match_invalidated_at"], NOW2)
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual((state["status"], state["recording_id"], state["file_id"]), ("present", 2, 2))
        self.assertEqual(state["reference_fingerprint"], fingerprint_bytes(2))
        invalidation = self.rows("SELECT * FROM yandex_match_invalidations")[0]
        self.assertEqual(
            (
                invalidation["connection_id"],
                invalidation["track_id"],
                invalidation["recording_id"],
                invalidation["file_id"],
                invalidation["note"],
                invalidation["created_at"],
            ),
            ("default", "101:201", 1, 1, "wrong local copy", NOW2),
        )

        second = invalidate_favorite_match(
            self.db,
            track_id="101:201",
            now=NOW3,
        )

        self.assertEqual(second["rejected_recording_id"], 2)
        self.assertEqual(second["rejected_file_id"], 2)
        self.assertTrue(second["created_invalidation"])
        self.assertEqual(second["status"], "missing")
        self.assertEqual(second["match_reason_code"], "manual_match_invalidated")
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        self.assertEqual(item["status"], "missing")
        self.assertIsNone(item["recording_id"])
        self.assertIsNone(item["file_id"])
        self.assertEqual(item["match_confidence"], "none")
        self.assertEqual(item["match_reason_code"], "manual_match_invalidated")
        self.assertIsNone(item["matched_at"])
        self.assertEqual(item["match_invalidated_at"], NOW3)
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["status"], "missing")
        self.assertIsNone(state["recording_id"])
        self.assertIsNone(state["file_id"])
        self.assertEqual(state["match_reason_code"], "manual_match_invalidated")
        self.assertIsNone(state["reference_fingerprint"])
        self.assertEqual(first_local.read_bytes(), first_bytes)
        self.assertEqual(second_local.read_bytes(), second_bytes)

    def test_invalidate_resolves_pending_review_and_missing_reason(self):
        self.seed_local(
            1,
            1,
            title="Review Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "Review Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
        )
        match_favorites(self.db, now=NOW1)
        review = self.rows("SELECT * FROM review_queue WHERE review_kind='yandex_match'")[0]
        self.assertEqual(review["status"], "pending")

        result = invalidate_favorite_match(
            self.db,
            track_id="101:201",
            recording_id=1,
            note="candidate rejected",
            now=NOW2,
        )

        self.assertEqual(result["status"], "missing")
        self.assertEqual(result["match_reason_code"], "manual_match_invalidated")
        self.assertEqual(result["rejected_recording_id"], 1)
        self.assertEqual(result["rejected_file_id"], 1)
        resolved = self.rows("SELECT * FROM review_queue WHERE id=?", (review["id"],))[0]
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(resolved["resolved_at"], NOW2)
        self.assertTrue(resolved["resolution_note"])

    def test_invalidation_is_idempotent(self):
        self.seed_local(
            1,
            1,
            title="Idem Invalidate",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "Idem Invalidate",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
        )
        match_favorites(self.db, now=NOW1)

        first = invalidate_favorite_match(
            self.db,
            track_id="101:201",
            recording_id=1,
            note="first note",
            now=NOW2,
        )
        second = invalidate_favorite_match(
            self.db,
            track_id="101:201",
            recording_id=1,
            note="updated note",
            now=NOW3,
        )

        self.assertTrue(first["created_invalidation"])
        self.assertFalse(second["created_invalidation"])
        self.assertEqual(first["status"], second["status"])
        self.assertEqual(first["match_reason_code"], second["match_reason_code"])
        self.assertEqual(second["rejected_recording_id"], 1)
        rows = self.rows("SELECT * FROM yandex_match_invalidations")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["note"], "updated note")
        self.assertEqual(rows[0]["created_at"], NOW2)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        self.assertEqual(item["status"], "missing")
        self.assertEqual(item["match_reason_code"], "manual_match_invalidated")

    def test_invalidation_persists_across_snapshots(self):
        self.seed_local(
            1,
            1,
            title="Persist Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        first = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Persist Song", artists=("Artist",))]),
            now=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        invalidate_favorite_match(
            self.db,
            track_id="101:201",
            note="reject recording",
            now=NOW2,
        )
        first_after_invalidation = self.rows(
            "SELECT * FROM sync_item WHERE run_id=?",
            (first["run_id"],),
        )[0]
        self.assertEqual(first_after_invalidation["status"], "missing")
        self.assertEqual(
            first_after_invalidation["match_reason_code"],
            "manual_match_invalidated",
        )
        second = refresh_favorites(self.db, FakeFavoritesClient([]), now=NOW2)
        removed = match_favorites(self.db, now=NOW2)
        self.assertEqual(removed["processed"], 0)
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["status"], "removed")

        third = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Persist Song", artists=("Artist",))]),
            now=NOW3,
        )
        re_added = match_favorites(self.db, now=NOW4)

        self.assertEqual(re_added["missing"], 1)
        self.assertEqual(re_added["invalidated_skipped"], 1)
        item = self.rows(
            "SELECT * FROM sync_item WHERE run_id=? AND track_id='101:201'",
            (third["run_id"],),
        )[0]
        self.assertEqual(item["status"], "missing")
        self.assertEqual(item["match_reason_code"], "manual_match_invalidated")
        self.assertIsNone(item["recording_id"])
        self.assertEqual(item["match_invalidated_at"], NOW2)
        self.assertEqual(len(self.rows("SELECT * FROM yandex_match_invalidations")), 1)
        self.assertEqual(
            self.rows("SELECT * FROM sync_item WHERE run_id=?", (first["run_id"],))[0],
            first_after_invalidation,
        )
        self.assertEqual(
            self.rows("SELECT * FROM sync_item WHERE run_id=?", (second["run_id"],))[0]["status"],
            "removed_from_favorites",
        )
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual((state["status"], state["match_reason_code"]), ("missing", "manual_match_invalidated"))

    def test_invalidation_does_not_affect_other_favorite(self):
        self.seed_local(
            1,
            1,
            title="Shared File",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_run",
            [
                {
                    "track_id": "101:201",
                    "title": "Shared File",
                    "artists": ["Artist"],
                    "duration_ms": 200000,
                },
                {
                    "track_id": "102:202",
                    "title": "Shared File",
                    "artists": ["Artist"],
                    "duration_ms": 200000,
                },
            ],
        )
        match_favorites(self.db, now=NOW1)

        result = invalidate_favorite_match(
            self.db,
            track_id="101:201",
            now=NOW2,
        )

        self.assertEqual(result["status"], "missing")
        items = {
            row["track_id"]: row
            for row in self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")
        }
        self.assertEqual(items["101:201"]["status"], "missing")
        self.assertIsNone(items["101:201"]["recording_id"])
        self.assertEqual(items["102:202"]["status"], "present")
        self.assertEqual((items["102:202"]["recording_id"], items["102:202"]["file_id"]), (1, 1))
        states = {
            row["track_id"]: row
            for row in self.rows("SELECT * FROM yandex_track_matches")
        }
        self.assertEqual(states["101:201"]["status"], "missing")
        self.assertEqual(states["102:202"]["status"], "present")
        self.assertEqual((states["102:202"]["recording_id"], states["102:202"]["file_id"]), (1, 1))
        invalidations = self.rows("SELECT * FROM yandex_match_invalidations")
        self.assertEqual([(row["track_id"], row["recording_id"]) for row in invalidations], [("101:201", 1)])

    def test_historical_targets_are_rejected(self):
        self.seed_local(
            1,
            1,
            title="Historical Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Historical Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        old_item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_first'")[0]
        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Historical Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )
        with self.assertRaises(ValueError):
            invalidate_favorite_match(
                self.db,
                sync_item_id=old_item["id"],
                recording_id=1,
                now=NOW3,
            )
        with self.assertRaises(ValueError):
            match_favorites(self.db, run_id="sync_first", now=NOW3)

        self.seed_snapshot(
            "sync_third",
            [{
                "track_id": "101:201",
                "title": "Historical Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
                "status": "removed_from_favorites",
            }],
            finished_at=NOW3,
        )
        removed_item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_third'")[0]
        for kwargs in (
            {"track_id": "101:201", "recording_id": 1},
            {"sync_item_id": removed_item["id"], "recording_id": 1},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    invalidate_favorite_match(self.db, now=NOW4, **kwargs)
        self.assertEqual(self.rows("SELECT * FROM yandex_match_invalidations"), [])

    def test_cli_match_prints_safe_json_and_handles_errors(self):
        self.seed_local(
            1,
            1,
            title="CLI Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "CLI Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
        )

        code, stdout, stderr = self.run_cli([
            "match",
            "--database-file",
            self.db.path,
            "--connection-id",
            "default",
        ])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertEqual(payload["run_id"], "sync_run")
        self.assertEqual(payload["present"], 1)
        self.assertNotIn("secret-token-value", stdout + stderr)

        code, stdout, stderr = self.run_cli([
            "match",
            "--database-file",
            self.db.path,
            "--connection-id",
            "bad id",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("connection_id", stderr.lower())
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn(str(self.root), stderr)

        for env in (
            {"MUSIC_DATABASE_FILE": self.db.path},
            {"MUSIC_DATABASE_DIR": str(self.root)},
        ):
            with self.subTest(env=env):
                code, stdout, stderr = self.run_cli(["match"], env=env)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(json.loads(stdout)["present"], 1)

        with patch(
            "yandex_matching.match_favorites",
            side_effect=RuntimeError("secret-token-value /host/private/path"),
        ):
            code, stdout, stderr = self.run_cli([
                "match",
                "--database-file",
                self.db.path,
            ])
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("operation failed", stderr.lower())
        self.assertNotIn("secret-token-value", stderr)
        self.assertNotIn("/host/private", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_cli_invalidate_prints_safe_json(self):
        self.seed_local(
            1,
            1,
            title="CLI Invalidate",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "CLI Invalidate",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
        )
        match_favorites(self.db, now=NOW1)

        code, stdout, stderr = self.run_cli([
            "invalidate",
            "--database-file",
            self.db.path,
            "--connection-id",
            "default",
            "--track-id",
            "101:201",
            "--recording-id",
            "1",
            "--note",
            "wrong local copy",
        ])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        result = json.loads(stdout)
        self.assertEqual(result["status"], "missing")
        self.assertEqual(result["match_reason_code"], "manual_match_invalidated")
        self.assertTrue(result["created_invalidation"])
        self.assertEqual(result["rejected_recording_id"], 1)
        self.assertEqual(result["rejected_file_id"], 1)
        self.assertNotIn("secret-token-value", stdout + stderr)
        self.assertEqual(len(self.rows("SELECT * FROM yandex_match_invalidations")), 1)

        code, stdout, stderr = self.run_cli([
            "invalidate",
            "--database-file",
            self.db.path,
            "--track-id",
            "999:999",
            "--recording-id",
            "1",
        ])
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("target", stderr.lower())
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn(str(self.root), stderr)
        self.assertNotIn("secret-token-value", stderr)


    def test_repeated_stable_link_match_is_idempotent(self):
        self.seed_local(
            1,
            1,
            title="Stable Repeat",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Stable Repeat",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Stable Repeat",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )
        first = match_favorites(self.db, now=NOW2)
        item_before = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        state_before = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(item_before["match_reason_code"], "yandex_id_match")
        self.assertEqual(state_before["revision"], 2)

        second = match_favorites(self.db, now=NOW2)

        self.assertEqual(second, first)
        self.assertEqual(self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0], item_before)
        self.assertEqual(
            self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0],
            state_before,
        )

    def test_stable_link_conflict_repeats_across_calls_and_snapshots(self):
        self.seed_local(
            1,
            1,
            title="Locked Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_local(
            2,
            2,
            title="Locked Song (Remix)",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(2),
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Locked Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Locked Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )
        first = match_favorites(self.db, now=NOW2)
        first_item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        first_state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        first_reviews = self.rows("SELECT * FROM review_queue WHERE review_kind='yandex_match'")
        self.assertEqual(first["uncertain"], 1)
        self.assertEqual(first_item["match_reason_code"], "linked_candidate_conflict")
        self.assertIsNone(first_item["recording_id"])
        self.assertEqual(first_state["stable_recording_id"], 1)
        self.assertEqual(len(first_reviews), 1)

        second = match_favorites(self.db, now=NOW2)

        self.assertEqual(second["uncertain"], 1)
        self.assertEqual(second["present"], 0)
        self.assertEqual(
            self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0],
            first_item,
        )
        second_state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(second_state["stable_recording_id"], 1)
        self.assertEqual(second_state["revision"], first_state["revision"])
        self.assertEqual(
            self.rows("SELECT * FROM review_queue WHERE review_kind='yandex_match'")[0],
            first_reviews[0],
        )

        self.seed_snapshot(
            "sync_third",
            [{
                "track_id": "101:201",
                "title": "Locked Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW3,
        )
        third = match_favorites(self.db, now=NOW3)

        self.assertEqual(third["uncertain"], 1)
        self.assertEqual(third["present"], 0)
        third_item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_third'")[0]
        self.assertEqual(third_item["match_reason_code"], "linked_candidate_conflict")
        self.assertIsNone(third_item["recording_id"])
        third_state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(third_state["stable_recording_id"], 1)
        self.assertIsNone(third_state["recording_id"])

    def test_metadata_poor_favorite_without_candidate_is_missing(self):
        self.seed_local(
            1,
            1,
            title="Unrelated Local Song",
            artists=["Other Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "No Local Title",
                "artists": [],
                "duration_ms": 200000,
            }],
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["missing"], 1)
        self.assertEqual(result["uncertain"], 0)
        self.assertEqual(result["reviews_created"], 0)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        self.assertEqual(item["status"], "missing")
        self.assertEqual(item["match_confidence"], "none")
        self.assertEqual(item["match_reason_code"], "no_local_candidate")
        self.assertIsNone(item["recording_id"])
        self.assertEqual(self.rows("SELECT * FROM review_queue WHERE review_kind='yandex_match'"), [])

    def test_metadata_poor_favorite_can_match_by_isrc(self):
        self.seed_local(
            1,
            1,
            title="Local Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
            isrc="us-abc-12345",
        )
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "No Local Title",
                "artists": [],
                "duration_ms": 200000,
                "isrc": "USABC12345",
            }],
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["present"], 1)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual((item["recording_id"], item["file_id"]), (1, 1))
        self.assertEqual(item["match_confidence"], "high")
        self.assertEqual(item["match_reason_code"], "isrc_exact")

    def test_invalidation_timestamp_persists_for_invalidated_outcome(self):
        self.seed_local(
            1,
            1,
            title="Timestamp Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Timestamp Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        invalidate_favorite_match(
            self.db,
            track_id="101:201",
            note="reject",
            now=NOW2,
        )
        same_snapshot = match_favorites(self.db, now=NOW3)
        self.assertEqual(same_snapshot["missing"], 1)
        item_same = self.rows("SELECT * FROM sync_item WHERE run_id='sync_first'")[0]
        self.assertEqual(item_same["match_reason_code"], "manual_match_invalidated")
        self.assertEqual(item_same["match_invalidated_at"], NOW2)

        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Timestamp Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW3,
        )
        next_snapshot = match_favorites(self.db, now=NOW4)
        self.assertEqual(next_snapshot["missing"], 1)
        item_next = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        self.assertEqual(item_next["status"], "missing")
        self.assertEqual(item_next["match_reason_code"], "manual_match_invalidated")
        self.assertEqual(item_next["match_invalidated_at"], NOW2)

    def test_invalidation_after_linked_conflict_clears_reference_fingerprint(self):
        first_fingerprint = fingerprint_bytes(1)
        second_fingerprint = fingerprint_bytes(2)
        self.seed_local(
            1,
            1,
            title="Fingerprint Song",
            artists=["Artist"],
            fingerprint=first_fingerprint,
        )
        self.seed_local(
            2,
            2,
            title="Fingerprint Song (Remix)",
            artists=["Artist"],
            fingerprint=second_fingerprint,
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Fingerprint Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Fingerprint Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )
        match_favorites(self.db, now=NOW2)
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["stable_recording_id"], 1)
        self.assertEqual(state["reference_fingerprint"], first_fingerprint)

        result = invalidate_favorite_match(
            self.db,
            track_id="101:201",
            recording_id=1,
            note="reject original candidate",
            now=NOW3,
        )

        self.assertEqual(result["rejected_recording_id"], 1)
        self.assertEqual(result["status"], "present")
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["recording_id"], 2)
        self.assertEqual(state["stable_recording_id"], 2)
        self.assertEqual(state["reference_fingerprint"], second_fingerprint)
        self.assertNotEqual(state["reference_fingerprint"], first_fingerprint)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual((item["recording_id"], item["file_id"]), (2, 2))
        self.assertEqual(item["match_reason_code"], "metadata_exact")


    def test_same_run_missing_to_present_reevaluates_local_changes(self):
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "Late Local Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
        )
        first = match_favorites(self.db, now=NOW1)
        self.assertEqual(first["missing"], 1)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        self.assertEqual(item["status"], "missing")
        self.assertEqual(item["match_reason_code"], "no_local_candidate")

        self.seed_local(
            1,
            1,
            title="Late Local Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        second = match_favorites(self.db, now=NOW2)

        self.assertEqual(second["present"], 1)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual((item["recording_id"], item["file_id"]), (1, 1))
        self.assertEqual(item["match_reason_code"], "metadata_exact")
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["status"], "present")
        self.assertEqual((state["recording_id"], state["file_id"]), (1, 1))

    def test_same_run_stable_file_replacement_updates_file_id(self):
        base = fingerprint_bytes(1)
        self.seed_local(
            1,
            1,
            title="Replace Same Run",
            artists=["Artist"],
            fingerprint=base,
        )
        self.seed_snapshot(
            "sync_run",
            [{
                "track_id": "101:201",
                "title": "Replace Same Run",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
        )
        match_favorites(self.db, now=NOW1)
        self.add_replacement_file(
            1,
            2,
            old_file_id=1,
            fingerprint=base,
        )

        result = match_favorites(self.db, now=NOW2)

        self.assertEqual(result["present"], 1)
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_run'")[0]
        self.assertEqual(item["status"], "present")
        self.assertEqual((item["recording_id"], item["file_id"]), (1, 2))
        self.assertEqual(item["match_reason_code"], "yandex_id_match")
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual((state["recording_id"], state["file_id"]), (1, 2))

    def test_invalidating_unrelated_candidate_preserves_stable_conflict_fence(self):
        self.seed_local(
            1,
            1,
            title="Fence Song",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(1),
        )
        self.seed_local(
            2,
            2,
            title="Fence Song (Remix)",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(2),
        )
        self.seed_local(
            3,
            3,
            title="Fence Song (Remix)",
            artists=["Artist"],
            fingerprint=fingerprint_bytes(3),
        )
        self.seed_snapshot(
            "sync_first",
            [{
                "track_id": "101:201",
                "title": "Fence Song",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW1,
        )
        match_favorites(self.db, now=NOW1)
        self.seed_snapshot(
            "sync_second",
            [{
                "track_id": "101:201",
                "title": "Fence Song (Remix)",
                "artists": ["Artist"],
                "duration_ms": 200000,
            }],
            finished_at=NOW2,
        )
        match_favorites(self.db, now=NOW2)
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["stable_recording_id"], 1)
        self.assertEqual(state["status"], "uncertain_match")

        result = invalidate_favorite_match(
            self.db,
            track_id="101:201",
            recording_id=2,
            note="unrelated candidate",
            now=NOW3,
        )

        self.assertEqual(result["rejected_recording_id"], 2)
        self.assertEqual(result["status"], "uncertain_match")
        self.assertEqual(result["match_reason_code"], "linked_candidate_conflict")
        item = self.rows("SELECT * FROM sync_item WHERE run_id='sync_second'")[0]
        self.assertEqual(item["status"], "uncertain_match")
        self.assertEqual(item["match_reason_code"], "linked_candidate_conflict")
        self.assertIsNone(item["recording_id"])
        self.assertIsNone(item["file_id"])
        state = self.rows("SELECT * FROM yandex_track_matches WHERE track_id='101:201'")[0]
        self.assertEqual(state["status"], "uncertain_match")
        self.assertEqual(state["stable_recording_id"], 1)
        self.assertIsNone(state["recording_id"])


if __name__ == "__main__":
    unittest.main()
