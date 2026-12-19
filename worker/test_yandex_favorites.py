import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from catalog_core import CatalogDB
from yandex_favorites import (
    favorites_due,
    latest_favorites_run,
    normalize_favorites,
    refresh_favorites,
    snapshot_hash,
)
from yandex_music_client import Track

NOW1 = "2026-01-01T00:00:00+00:00"
NOW2 = "2026-01-01T01:00:00+00:00"
NOW3 = "2026-01-01T02:00:00+00:00"
EARLIER = "2025-12-31T00:00:00+00:00"
LEGACY_TIME = "2020-01-01T00:00:00+00:00"
EPOCH1 = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
EPOCH2 = datetime(2026, 1, 1, 1, tzinfo=timezone.utc).timestamp()
EPOCH3 = datetime(2026, 1, 1, 2, tzinfo=timezone.utc).timestamp()


class FakeFavoritesClient:
    def __init__(self, tracks=None, error=None, on_fetch=None):
        self.tracks = list(tracks or [])
        self.error = error
        self.on_fetch = on_fetch
        self.calls = 0

    def fetch_favorite_tracks(self):
        self.calls += 1
        if self.on_fetch is not None:
            self.on_fetch(self.calls)
        if self.error is not None:
            raise self.error
        return list(self.tracks)


def make_track(
    track_id,
    title="Song",
    artists=("Artist",),
    album="Album",
    album_id=None,
    duration_ms=200000,
    available=True,
    isrc="ISRC1",
):
    if album_id is None and ":" in track_id:
        album_id = track_id.split(":", 1)[1]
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


class FavoritesEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = CatalogDB(self.root / "catalog.sqlite3")
        self.addCleanup(self.db.close)

    def rows(self, query, params=()):
        return [dict(row) for row in self.db.conn.execute(query, params).fetchall()]

    def seed_catalog_link(self, stamp=NOW1):
        self.db.conn.execute(
            "INSERT OR IGNORE INTO works(id, work_key, canonical_title, created_at) "
            "VALUES(1, 'work-key', 'Song', ?)",
            (stamp,),
        )
        self.db.conn.execute(
            "INSERT OR IGNORE INTO recordings(id, work_id, title, base_title, version_type, "
            "version_flags, version_key, confidence, created_at) "
            "VALUES(1, 1, 'Song', 'Song', 'original', '[]', 'version-key', 'musicbrainz_exact', ?)",
            (stamp,),
        )
        self.db.conn.execute(
            "INSERT OR IGNORE INTO files(id, recording_id, path, source_path, sha256, fingerprint, "
            "codec, bitrate, sample_rate, bit_depth, duration, quality_rank, lossless, quality_label, "
            "source_type, imported_at) "
            "VALUES(1, 1, 'Artist/Album/Song.flac', 'inbox/Song.flac', 'sha-file', X'00', 'flac', "
            "1000000, 44100, 16, 200.0, 2, 1, 'lossless_16_or_unknown', 'existing_library', ?)",
            (stamp,),
        )
        self.db.conn.commit()

    def test_normalize_favorites_builds_metadata_hashes_and_snapshot_hash(self):
        tracks = [
            make_track("101:201", title="Song A", artists=("Artist A", "Artist B")),
            make_track("102:202", title="Song B", available=False),
        ]
        items = normalize_favorites(tracks)
        self.assertEqual([item["track_id"] for item in items], ["101:201", "102:202"])
        self.assertEqual([item["position"] for item in items], [0, 1])
        self.assertEqual(items[0]["metadata"]["artists"], ["Artist A", "Artist B"])
        self.assertTrue(items[0]["metadata"]["available"])
        self.assertFalse(items[1]["metadata"]["available"])
        self.assertEqual(len(items[0]["metadata_hash"]), 64)
        first_hash = snapshot_hash(items)
        self.assertEqual(first_hash, snapshot_hash(normalize_favorites(tracks)))
        changed = normalize_favorites([make_track("101:201", title="Changed"), tracks[1]])
        self.assertNotEqual(first_hash, snapshot_hash(changed))
        reordered = normalize_favorites([tracks[1], tracks[0]])
        self.assertNotEqual(first_hash, snapshot_hash(reordered))

    def test_initial_refresh_stores_snapshot_items_metadata_and_diff(self):
        tracks = [
            make_track(
                "101:201",
                title="Song A",
                artists=("Artist A", "Artist B"),
                album="Album A",
                album_id="201",
                duration_ms=200000,
                available=True,
                isrc="ISRC1",
            ),
            make_track(
                "102:202",
                title="Song B",
                artists=("Artist C",),
                album="Album B",
                album_id="202",
                duration_ms=180000,
                available=False,
                isrc=None,
            ),
        ]
        client = FakeFavoritesClient(tracks)
        report = refresh_favorites(self.db, client, now=NOW1)

        self.assertTrue(report["run_id"].startswith("sync_"))
        self.assertEqual(report["status"], "succeeded")
        self.assertEqual(report["connection_id"], "default")
        self.assertEqual(report["trigger_type"], "manual")
        self.assertEqual(report["counts"], {
            "added": 2,
            "removed": 0,
            "re_added": 0,
            "renamed": 0,
            "active": 2,
            "matched": 0,
            "missing": 2,
            "uncertain": 0,
        })
        self.assertEqual([item["track_id"] for item in report["added"]], ["101:201", "102:202"])
        self.assertEqual(report["removed"], [])
        self.assertEqual(report["re_added"], [])
        self.assertEqual(report["renamed"], [])
        self.assertEqual(report["snapshot_hash"], snapshot_hash(normalize_favorites(tracks)))

        run = self.rows("SELECT * FROM sync_run WHERE id=?", (report["run_id"],))[0]
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(run["connection_id"], "default")
        self.assertIsNone(run["playlist_uuid"])
        self.assertEqual(run["trigger_type"], "manual")
        self.assertEqual(run["started_at"], NOW1)
        self.assertEqual(run["finished_at"], NOW1)
        self.assertEqual(run["heartbeat_at"], NOW1)
        self.assertEqual(run["added_count"], 2)
        self.assertEqual(run["removed_count"], 0)
        self.assertEqual(run["missing_count"], 2)
        self.assertEqual(json.loads(run["diff_json"]), report)

        items = self.rows("SELECT * FROM sync_item WHERE run_id=? ORDER BY position", (report["run_id"],))
        self.assertEqual([item["track_id"] for item in items], ["101:201", "102:202"])
        first = items[0]
        self.assertEqual(first["status"], "missing")
        self.assertIsNone(first["recording_id"])
        self.assertIsNone(first["file_id"])
        self.assertEqual(first["title"], "Song A")
        self.assertEqual(json.loads(first["artists_json"]), ["Artist A", "Artist B"])
        self.assertEqual(first["album"], "Album A")
        self.assertEqual(first["album_id"], "201")
        self.assertEqual(first["duration_ms"], 200000)
        self.assertEqual(first["isrc"], "ISRC1")
        self.assertEqual(first["available"], 1)
        self.assertEqual(first["position"], 0)
        self.assertEqual(first["first_seen_at"], NOW1)
        self.assertEqual(first["last_seen_at"], NOW1)
        self.assertIsNone(first["removed_at"])
        self.assertEqual(first["metadata_hash"], normalize_favorites(tracks)[0]["metadata_hash"])
        self.assertEqual(items[1]["available"], 0)

    def test_unchanged_refresh_reports_empty_diff_and_preserves_previous_run(self):
        tracks = [make_track("101:201", title="Song"), make_track("102:202", title="Other")]
        first = refresh_favorites(self.db, FakeFavoritesClient(tracks), now=NOW1)
        first_items = self.rows("SELECT * FROM sync_item WHERE run_id=? ORDER BY position", (first["run_id"],))

        second = refresh_favorites(self.db, FakeFavoritesClient(tracks), now=NOW2)

        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual(second["added"], [])
        self.assertEqual(second["removed"], [])
        self.assertEqual(second["re_added"], [])
        self.assertEqual(second["renamed"], [])
        self.assertEqual(second["counts"]["active"], 2)
        self.assertEqual(second["counts"]["missing"], 2)
        self.assertEqual(latest_favorites_run(self.db)["id"], second["run_id"])
        self.assertEqual(
            self.rows("SELECT * FROM sync_item WHERE run_id=? ORDER BY position", (first["run_id"],)),
            first_items,
        )
        second_items = self.rows("SELECT * FROM sync_item WHERE run_id=? ORDER BY position", (second["run_id"],))
        self.assertEqual([item["first_seen_at"] for item in second_items], [NOW1, NOW1])
        self.assertEqual([item["last_seen_at"] for item in second_items], [NOW2, NOW2])
        self.assertEqual([item["status"] for item in second_items], ["missing", "missing"])

    def test_added_and_removed_favorites_update_snapshot_and_leave_local_files_untouched(self):
        local_file = self.root / "local-audio.flac"
        local_file.write_bytes(b"local-audio-bytes")
        first = refresh_favorites(
            self.db,
            FakeFavoritesClient([
                make_track("101:201", title="Old Favorite"),
                make_track("102:202", title="Stay Favorite"),
            ]),
            now=NOW1,
        )
        self.seed_catalog_link()
        self.db.conn.execute(
            "UPDATE sync_item SET status='present', recording_id=1, file_id=1 "
            "WHERE run_id=? AND track_id='101:201'",
            (first["run_id"],),
        )
        self.db.conn.commit()

        second = refresh_favorites(
            self.db,
            FakeFavoritesClient([
                make_track("102:202", title="Stay Favorite"),
                make_track("103:203", title="New Favorite"),
            ]),
            now=NOW2,
        )

        self.assertEqual([item["track_id"] for item in second["added"]], ["103:203"])
        self.assertEqual([item["track_id"] for item in second["removed"]], ["101:201"])
        self.assertEqual(second["re_added"], [])
        self.assertEqual(second["counts"]["added"], 1)
        self.assertEqual(second["counts"]["removed"], 1)
        self.assertEqual(second["counts"]["active"], 2)
        self.assertEqual(local_file.read_bytes(), b"local-audio-bytes")
        previous = self.rows("SELECT status, recording_id, file_id FROM sync_item WHERE run_id=? AND track_id='101:201'", (first["run_id"],))
        self.assertEqual(previous, [{"status": "present", "recording_id": 1, "file_id": 1}])

        items = {
            row["track_id"]: row
            for row in self.rows("SELECT * FROM sync_item WHERE run_id=?", (second["run_id"],))
        }
        self.assertNotIn("101:201", [key for key, row in items.items() if row["status"] != "removed_from_favorites"])
        removed = items["101:201"]
        self.assertEqual(removed["status"], "removed_from_favorites")
        self.assertEqual(removed["title"], "Old Favorite")
        self.assertEqual(removed["recording_id"], 1)
        self.assertEqual(removed["file_id"], 1)
        self.assertEqual(removed["removed_at"], NOW2)
        self.assertEqual(removed["first_seen_at"], NOW1)
        self.assertEqual(items["102:202"]["status"], "missing")
        self.assertEqual(items["103:203"]["status"], "missing")

    def test_re_added_favorite_restores_history_without_stale_links(self):
        first = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Favorite")]),
            now=NOW1,
        )
        self.seed_catalog_link()
        self.db.conn.execute(
            "UPDATE sync_item SET status='present', recording_id=1, file_id=1, first_seen_at=? "
            "WHERE run_id=? AND track_id='101:201'",
            (EARLIER, first["run_id"]),
        )
        self.db.conn.commit()
        removed_run = refresh_favorites(self.db, FakeFavoritesClient([]), now=NOW2)
        self.assertEqual([item["track_id"] for item in removed_run["removed"]], ["101:201"])
        self.db.conn.execute(
            "INSERT INTO sync_item(connection_id, playlist_uuid, track_id, status, title, "
            "first_seen_at, last_seen_at, created_at) "
            "VALUES('default', 'legacy-playlist', '101:201', 'removed_from_favorites', "
            "'Legacy Favorite', ?, ?, ?)",
            (LEGACY_TIME, LEGACY_TIME, LEGACY_TIME),
        )
        self.db.conn.commit()

        re_added = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Favorite")]),
            now=NOW3,
        )

        self.assertEqual([item["track_id"] for item in re_added["added"]], ["101:201"])
        self.assertEqual(re_added["re_added"], ["101:201"])
        self.assertEqual(re_added["removed"], [])
        row = self.rows("SELECT * FROM sync_item WHERE run_id=? AND track_id='101:201'", (re_added["run_id"],))[0]
        self.assertEqual(row["status"], "missing")
        self.assertIsNone(row["recording_id"])
        self.assertIsNone(row["file_id"])
        self.assertIsNone(row["removed_at"])
        self.assertEqual(row["first_seen_at"], EARLIER)
        self.assertEqual(row["last_seen_at"], NOW3)

    def test_renamed_favorite_reports_before_after_and_preserves_matched_status(self):
        first = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Old Title", artists=("Artist",))]),
            now=NOW1,
        )
        self.seed_catalog_link()
        self.db.conn.execute(
            "UPDATE sync_item SET status='present', recording_id=1, file_id=1 "
            "WHERE run_id=? AND track_id='101:201'",
            (first["run_id"],),
        )
        self.db.conn.commit()

        second = refresh_favorites(
            self.db,
            FakeFavoritesClient([
                make_track("101:201", title="New Title", artists=("Artist", "Guest")),
            ]),
            now=NOW2,
        )

        self.assertEqual(second["added"], [])
        self.assertEqual(second["removed"], [])
        self.assertEqual(len(second["renamed"]), 1)
        renamed = second["renamed"][0]
        self.assertEqual(renamed["track_id"], "101:201")
        self.assertEqual(renamed["before"]["title"], "Old Title")
        self.assertEqual(renamed["before"]["artists"], ["Artist"])
        self.assertEqual(renamed["after"]["title"], "New Title")
        self.assertEqual(renamed["after"]["artists"], ["Artist", "Guest"])
        self.assertEqual(second["counts"]["matched"], 1)
        self.assertEqual(second["counts"]["missing"], 0)
        self.assertNotEqual(first["snapshot_hash"], second["snapshot_hash"])
        row = self.rows("SELECT * FROM sync_item WHERE run_id=? AND track_id='101:201'", (second["run_id"],))[0]
        self.assertEqual(row["status"], "present")
        self.assertEqual(row["recording_id"], 1)
        self.assertEqual(row["file_id"], 1)
        self.assertEqual(row["title"], "New Title")
        self.assertEqual(row["first_seen_at"], NOW1)
        self.assertEqual(row["last_seen_at"], NOW2)
        self.assertEqual(row["metadata_hash"], normalize_favorites([
            make_track("101:201", title="New Title", artists=("Artist", "Guest"))
        ])[0]["metadata_hash"])

    def test_preserves_uncertain_status_counts_and_stores_diff(self):
        tracks = [make_track("101:201", title="Candidate")]
        first = refresh_favorites(self.db, FakeFavoritesClient(tracks), now=NOW1)
        self.seed_catalog_link()
        self.db.conn.execute(
            "UPDATE sync_item SET status='uncertain_match', recording_id=1, file_id=1 "
            "WHERE run_id=? AND track_id='101:201'",
            (first["run_id"],),
        )
        self.db.conn.commit()

        second = refresh_favorites(self.db, FakeFavoritesClient(tracks), now=NOW2)

        self.assertEqual(second["counts"]["matched"], 0)
        self.assertEqual(second["counts"]["missing"], 0)
        self.assertEqual(second["counts"]["uncertain"], 1)
        row = self.rows("SELECT * FROM sync_item WHERE run_id=? AND track_id='101:201'", (second["run_id"],))[0]
        self.assertEqual(row["status"], "uncertain_match")
        self.assertEqual(row["recording_id"], 1)
        self.assertEqual(row["file_id"], 1)
        self.assertEqual(row["first_seen_at"], NOW1)
        run = self.rows("SELECT diff_json FROM sync_run WHERE id=?", (second["run_id"],))[0]
        self.assertEqual(json.loads(run["diff_json"]), second)

    def test_latest_run_due_and_validation(self):
        self.assertIsNone(latest_favorites_run(self.db))
        self.assertTrue(favorites_due(self.db, interval_seconds=3600, now_epoch=EPOCH1))
        first = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201")]),
            now=NOW1,
        )
        self.assertEqual(latest_favorites_run(self.db)["id"], first["run_id"])
        self.assertFalse(favorites_due(self.db, interval_seconds=3600, now_epoch=EPOCH1 + 3599))
        self.assertTrue(favorites_due(self.db, interval_seconds=3600, now_epoch=EPOCH1 + 3600))
        self.db.conn.execute(
            "INSERT INTO sync_run(id, connection_id, playlist_uuid, status, started_at, "
            "heartbeat_at, finished_at, created_at, trigger_type) "
            "VALUES('sync_failed', 'default', NULL, 'failed', ?, ?, ?, ?, 'scheduled')",
            (NOW2, NOW2, NOW2, NOW2),
        )
        self.db.conn.commit()
        self.assertEqual(latest_favorites_run(self.db)["id"], "sync_failed")
        self.assertEqual(latest_favorites_run(self.db, status="succeeded")["id"], first["run_id"])
        self.assertFalse(favorites_due(self.db, interval_seconds=3600, now_epoch=EPOCH2 + 3599))
        self.assertTrue(favorites_due(self.db, interval_seconds=3600, now_epoch=EPOCH2 + 3600))
        self.assertTrue(favorites_due(self.db, interval_seconds=3600, now_epoch=EPOCH3 + 1))
        with self.assertRaises(ValueError):
            refresh_favorites(self.db, FakeFavoritesClient([]), connection_id="")
        with self.assertRaises(ValueError):
            refresh_favorites(self.db, FakeFavoritesClient([]), trigger_type="automatic")


if __name__ == "__main__":
    unittest.main()
