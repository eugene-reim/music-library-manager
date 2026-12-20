import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from catalog_core import CatalogDB
from yandex_favorites import (
    FavoritesRunLost,
    FavoritesSyncInProgress,
    favorites_due,
    latest_favorites_run,
    main,
    normalize_favorites,
    recover_stale_favorites_runs,
    refresh_favorites,
    refresh_run_heartbeat,
    run_favorites_loop,
    snapshot_hash,
)
from yandex_music_client import (
    Token,
    Track,
    YandexAuthError,
    YandexProtocolError,
    YandexRateLimitError,
    YandexUnavailableError,
)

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


class FlakyFavoritesClient(FakeFavoritesClient):
    def __init__(self, tracks=None, first_error=None):
        super().__init__(tracks)
        self.first_error = first_error or YandexUnavailableError(
            "secret-token-value raw-body"
        )

    def fetch_favorite_tracks(self):
        self.calls += 1
        if self.calls == 1:
            raise self.first_error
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

    def run_cli(self, argv, **kwargs):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(argv, **kwargs)
        return code, stdout.getvalue(), stderr.getvalue()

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

    def insert_sync_run(
        self,
        run_id,
        *,
        connection_id="default",
        playlist_uuid=None,
        status="running",
        started_at=NOW1,
        heartbeat_at=NOW1,
        finished_at=None,
        trigger_type="manual",
    ):
        self.db.conn.execute(
            "INSERT INTO sync_run(id, connection_id, playlist_uuid, status, started_at, "
            "heartbeat_at, finished_at, created_at, trigger_type) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                connection_id,
                playlist_uuid,
                status,
                started_at,
                heartbeat_at,
                finished_at,
                started_at,
                trigger_type,
            ),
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

    def test_refresh_preserves_matching_fields_for_new_snapshot(self):
        first = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Song")]),
            now=NOW1,
        )
        self.db.conn.execute(
            "UPDATE sync_item SET status='uncertain_match', match_confidence='low', "
            "match_reason_code='version_conflict', match_evidence_json='{\"kept\":true}', "
            "matched_at=NULL, match_invalidated_at=? WHERE run_id=? AND track_id='101:201'",
            (NOW2, first["run_id"]),
        )
        self.db.conn.commit()

        second = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Song")]),
            now=NOW2,
        )

        item = self.rows(
            "SELECT * FROM sync_item WHERE run_id=? AND track_id='101:201'",
            (second["run_id"],),
        )[0]
        self.assertEqual(item["status"], "uncertain_match")
        self.assertEqual(item["match_confidence"], "low")
        self.assertEqual(item["match_reason_code"], "version_conflict")
        self.assertEqual(item["match_evidence_json"], '{"kept":true}')
        self.assertIsNone(item["matched_at"])
        self.assertEqual(item["match_invalidated_at"], NOW2)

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

    def test_fetch_failures_are_mapped_safely_and_keep_previous_snapshot(self):
        baseline = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Baseline")]),
            now=NOW1,
        )
        baseline_run = self.rows("SELECT * FROM sync_run WHERE id=?", (baseline["run_id"],))[0]
        baseline_items = self.rows(
            "SELECT * FROM sync_item WHERE run_id=? ORDER BY position",
            (baseline["run_id"],),
        )
        secret = "secret-token-value"
        cases = [
            (
                YandexAuthError(f"{secret} raw-body"),
                YandexAuthError,
                "auth_error",
                "Yandex Music authorization failed during favorites refresh.",
            ),
            (
                YandexRateLimitError(f"{secret} raw-body"),
                YandexRateLimitError,
                "rate_limited",
                "Yandex Music rate limit reached during favorites refresh.",
            ),
            (
                YandexUnavailableError(f"{secret} raw-body"),
                YandexUnavailableError,
                "upstream_unavailable",
                "Yandex Music service is temporarily unavailable during favorites refresh.",
            ),
            (
                YandexProtocolError(f"{secret} raw-body"),
                YandexProtocolError,
                "protocol_error",
                "Yandex Music returned an invalid favorites response.",
            ),
            (
                RuntimeError(f"{secret} raw-body"),
                RuntimeError,
                "fetch_failed",
                "Favorites refresh failed.",
            ),
        ]
        for error, error_type, code, summary in cases:
            with self.subTest(code=code):
                before_ids = {row["id"] for row in self.rows("SELECT id FROM sync_run")}
                with self.assertRaises(error_type) as caught:
                    refresh_favorites(self.db, FakeFavoritesClient(error=error), now=NOW2)
                self.assertNotIn(secret, str(caught.exception))
                new_runs = [
                    row for row in self.rows("SELECT * FROM sync_run") if row["id"] not in before_ids
                ]
                self.assertEqual(len(new_runs), 1)
                run = new_runs[0]
                self.assertEqual(run["status"], "failed")
                self.assertEqual(run["error_code"], code)
                self.assertEqual(run["error_summary"], summary)
                self.assertEqual(run["finished_at"], NOW2)
                self.assertEqual(self.rows("SELECT * FROM sync_item WHERE run_id=?", (run["id"],)), [])
                self.assertNotIn(secret, json.dumps(run, ensure_ascii=False))
                self.assertEqual(
                    self.rows("SELECT * FROM sync_run WHERE id=?", (baseline["run_id"],))[0],
                    baseline_run,
                )
                self.assertEqual(
                    self.rows(
                        "SELECT * FROM sync_item WHERE run_id=? ORDER BY position",
                        (baseline["run_id"],),
                    ),
                    baseline_items,
                )

    def test_refresh_heartbeat_updates_running_run_before_and_after_fetch(self):
        observed = []

        def on_fetch(calls):
            row = self.db.conn.execute(
                "SELECT id, heartbeat_at FROM sync_run WHERE status='running'"
            ).fetchone()
            observed.append(row["heartbeat_at"])
            self.db.conn.execute(
                "UPDATE sync_run SET heartbeat_at=? WHERE id=?",
                ("2000-01-01T00:00:00+00:00", row["id"]),
            )
            self.db.conn.commit()

        with patch("yandex_favorites.now_iso", side_effect=[NOW1, NOW2]), patch(
            "yandex_favorites.refresh_run_heartbeat",
            wraps=refresh_run_heartbeat,
        ) as heartbeat:
            result = refresh_favorites(
                self.db,
                FakeFavoritesClient([make_track("101:201")], on_fetch=on_fetch),
            )

        self.assertEqual(observed, [NOW1])
        self.assertEqual(heartbeat.call_count, 2)
        self.assertEqual(
            [item.kwargs["now"] for item in heartbeat.call_args_list],
            [NOW1, NOW2],
        )
        run = self.rows("SELECT * FROM sync_run WHERE id=?", (result["run_id"],))[0]
        self.assertEqual(run["started_at"], NOW1)
        self.assertEqual(run["heartbeat_at"], NOW2)
        self.assertEqual(run["finished_at"], NOW2)

    def test_refresh_run_heartbeat_only_updates_running_runs(self):
        finished = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201")]),
            now=NOW1,
        )
        self.assertFalse(refresh_run_heartbeat(self.db, finished["run_id"], now=NOW2))
        row = self.rows("SELECT heartbeat_at FROM sync_run WHERE id=?", (finished["run_id"],))[0]
        self.assertEqual(row["heartbeat_at"], NOW1)
        self.assertFalse(refresh_run_heartbeat(self.db, "sync_missing", now=NOW2))
        self.insert_sync_run("sync_running", connection_id="other")
        self.assertTrue(refresh_run_heartbeat(self.db, "sync_running", now=NOW2))
        row = self.rows(
            "SELECT status, heartbeat_at FROM sync_run WHERE id=?",
            ("sync_running",),
        )[0]
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["heartbeat_at"], NOW2)

    def test_recover_stale_favorites_runs_uses_heartbeat_then_started_at(self):
        self.insert_sync_run(
            "sync_stale_heartbeat",
            connection_id="stale-heartbeat",
            started_at=LEGACY_TIME,
            heartbeat_at=NOW1,
        )
        self.insert_sync_run(
            "sync_stale_started",
            connection_id="stale-started",
            started_at=NOW1,
            heartbeat_at=None,
        )
        self.insert_sync_run(
            "sync_recent_heartbeat",
            connection_id="recent-heartbeat",
            started_at=LEGACY_TIME,
            heartbeat_at=NOW2,
        )
        self.insert_sync_run(
            "sync_recent_started",
            connection_id="recent-started",
            started_at=NOW2,
            heartbeat_at=None,
        )
        self.insert_sync_run(
            "sync_playlist",
            connection_id="playlist-connection",
            playlist_uuid="pl-1",
            started_at=NOW1,
            heartbeat_at=None,
        )

        recovered = recover_stale_favorites_runs(
            self.db,
            now=NOW3,
            stale_seconds=7200,
        )

        self.assertEqual(
            {(item["run_id"], item["connection_id"]) for item in recovered},
            {
                ("sync_stale_heartbeat", "stale-heartbeat"),
                ("sync_stale_started", "stale-started"),
            },
        )
        for item in recovered:
            self.assertEqual(item["status"], "failed")
            self.assertEqual(item["error_code"], "interrupted")
            self.assertEqual(
                item["error_summary"],
                "Favorites refresh was interrupted before completion.",
            )
        for run_id in ("sync_stale_heartbeat", "sync_stale_started"):
            row = self.rows("SELECT * FROM sync_run WHERE id=?", (run_id,))[0]
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["error_code"], "interrupted")
            self.assertEqual(row["error_summary"], "Favorites refresh was interrupted before completion.")
            self.assertEqual(row["finished_at"], NOW3)
            self.assertEqual(row["heartbeat_at"], NOW3)
        for run_id, heartbeat in (
            ("sync_recent_heartbeat", NOW2),
            ("sync_recent_started", None),
            ("sync_playlist", None),
        ):
            row = self.rows("SELECT * FROM sync_run WHERE id=?", (run_id,))[0]
            self.assertEqual(row["status"], "running")
            self.assertIsNone(row["finished_at"])
            self.assertIsNone(row["error_code"])
            self.assertEqual(row["heartbeat_at"], heartbeat)

    def test_concurrent_refresh_rejected_and_unique_index_blocks_duplicates(self):
        self.insert_sync_run(
            "sync_active",
            connection_id="default",
            started_at=NOW1,
            heartbeat_at=NOW1,
        )
        with self.assertRaises(FavoritesSyncInProgress):
            refresh_favorites(
                self.db,
                FakeFavoritesClient([make_track("101:201")]),
                now=NOW1,
                stale_seconds=1800,
            )
        runs = self.rows(
            "SELECT * FROM sync_run WHERE connection_id='default' AND playlist_uuid IS NULL"
        )
        self.assertEqual([row["id"] for row in runs], ["sync_active"])
        self.assertEqual(runs[0]["status"], "running")
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert_sync_run(
                "sync_duplicate",
                connection_id="default",
                started_at=NOW1,
                heartbeat_at=NOW1,
            )
        self.db.conn.rollback()

    def test_stale_recovery_racing_late_worker_raises_run_lost_without_items(self):
        baseline = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Baseline")]),
            now=NOW1,
        )
        baseline_run = self.rows("SELECT * FROM sync_run WHERE id=?", (baseline["run_id"],))[0]
        baseline_items = self.rows(
            "SELECT * FROM sync_item WHERE run_id=? ORDER BY position",
            (baseline["run_id"],),
        )

        def on_fetch(calls):
            recovered = recover_stale_favorites_runs(
                self.db,
                now=NOW3,
                stale_seconds=60,
            )
            self.assertEqual(len(recovered), 1)

        with self.assertRaises(FavoritesRunLost):
            refresh_favorites(
                self.db,
                FakeFavoritesClient([make_track("102:202")], on_fetch=on_fetch),
                now=NOW2,
            )

        failed = self.rows(
            "SELECT * FROM sync_run WHERE id<>? ORDER BY rowid DESC LIMIT 1",
            (baseline["run_id"],),
        )[0]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_code"], "interrupted")
        self.assertEqual(failed["error_summary"], "Favorites refresh was interrupted before completion.")
        self.assertEqual(failed["finished_at"], NOW3)
        self.assertEqual(
            self.rows("SELECT * FROM sync_item WHERE run_id=?", (failed["id"],)),
            [],
        )
        self.assertEqual(
            self.rows("SELECT * FROM sync_run WHERE id=?", (baseline["run_id"],))[0],
            baseline_run,
        )
        self.assertEqual(
            self.rows(
                "SELECT * FROM sync_item WHERE run_id=? ORDER BY position",
                (baseline["run_id"],),
            ),
            baseline_items,
        )

    def test_finalization_failure_rolls_back_and_marks_run_failed(self):
        baseline = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201", title="Baseline")]),
            now=NOW1,
        )
        baseline_run = self.rows("SELECT * FROM sync_run WHERE id=?", (baseline["run_id"],))[0]
        baseline_items = self.rows(
            "SELECT * FROM sync_item WHERE run_id=? ORDER BY position",
            (baseline["run_id"],),
        )
        self.db.conn.execute(
            "CREATE TRIGGER fail_sync_item BEFORE INSERT ON sync_item "
            "BEGIN SELECT RAISE(ABORT, 'forced write failure'); END"
        )
        self.db.conn.commit()

        with self.assertRaises(sqlite3.IntegrityError):
            refresh_favorites(
                self.db,
                FakeFavoritesClient([
                    make_track("101:201", title="Baseline"),
                    make_track("102:202", title="New"),
                ]),
                now=NOW2,
            )

        failed = self.rows(
            "SELECT * FROM sync_run WHERE id<>? ORDER BY rowid DESC LIMIT 1",
            (baseline["run_id"],),
        )[0]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_code"], "snapshot_write_failed")
        self.assertEqual(failed["error_summary"], "Favorites snapshot could not be stored.")
        self.assertEqual(failed["finished_at"], NOW2)
        self.assertEqual(
            self.rows("SELECT * FROM sync_item WHERE run_id=?", (failed["id"],)),
            [],
        )
        self.assertEqual(
            self.rows("SELECT * FROM sync_run WHERE id=?", (baseline["run_id"],))[0],
            baseline_run,
        )
        self.assertEqual(
            self.rows(
                "SELECT * FROM sync_item WHERE run_id=? ORDER BY position",
                (baseline["run_id"],),
            ),
            baseline_items,
        )
        self.db.conn.execute("DROP TRIGGER fail_sync_item")
        self.db.conn.commit()
        retried = refresh_favorites(
            self.db,
            FakeFavoritesClient([
                make_track("101:201", title="Baseline"),
                make_track("102:202", title="New"),
            ]),
            now=NOW3,
        )
        self.assertEqual(retried["status"], "succeeded")
        self.assertEqual(retried["counts"]["active"], 2)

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


    def test_run_favorites_loop_refreshes_immediately_and_waits_interval(self):
        state = {"now": EPOCH1}
        sleeps = []

        def fake_clock():
            return state["now"]

        def fake_sleep(seconds):
            sleeps.append(seconds)
            state["now"] += seconds

        client = FakeFavoritesClient([make_track("101:201", title="Scheduled")])
        code = run_favorites_loop(
            self.db,
            client,
            interval_seconds=3600,
            sleep=fake_sleep,
            clock=fake_clock,
            should_stop=lambda: len(sleeps) >= 2,
        )

        self.assertEqual(code, 0)
        self.assertEqual(client.calls, 2)
        self.assertEqual(sleeps, [3600.0, 3600.0])
        runs = self.rows("SELECT * FROM sync_run ORDER BY started_at, id")
        self.assertEqual([row["status"] for row in runs], ["succeeded", "succeeded"])
        self.assertEqual([row["trigger_type"] for row in runs], ["scheduled", "scheduled"])
        self.assertEqual([row["started_at"] for row in runs], [NOW1, NOW2])

    def test_run_favorites_loop_waits_remaining_interval_when_not_due(self):
        refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201")]),
            now=NOW1,
        )
        state = {"now": EPOCH1 + 1000}
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            state["now"] += seconds

        code = run_favorites_loop(
            self.db,
            FakeFavoritesClient([make_track("101:201")]),
            interval_seconds=3600,
            sleep=fake_sleep,
            clock=lambda: state["now"],
            should_stop=lambda: len(sleeps) >= 1,
        )

        self.assertEqual(code, 0)
        self.assertEqual(sleeps, [2600.0])
        runs = self.rows("SELECT id FROM sync_run")
        self.assertEqual(len(runs), 1)

    def test_run_favorites_loop_survives_fetch_failure_and_retries(self):
        state = {"now": EPOCH1}
        sleeps = []
        stdout = io.StringIO()
        stderr = io.StringIO()

        def fake_sleep(seconds):
            sleeps.append(seconds)
            state["now"] += seconds

        client = FlakyFavoritesClient([make_track("101:201", title="After Failure")])
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = run_favorites_loop(
                self.db,
                client,
                interval_seconds=3600,
                sleep=fake_sleep,
                clock=lambda: state["now"],
                should_stop=lambda: len(sleeps) >= 2,
            )

        self.assertEqual(code, 0)
        self.assertEqual(client.calls, 2)
        self.assertEqual(sleeps, [3600.0, 3600.0])
        runs = self.rows("SELECT * FROM sync_run ORDER BY started_at, id")
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0]["status"], "failed")
        self.assertEqual(runs[0]["error_code"], "upstream_unavailable")
        self.assertEqual(runs[0]["trigger_type"], "scheduled")
        self.assertEqual(runs[0]["started_at"], NOW1)
        self.assertEqual(runs[1]["status"], "succeeded")
        self.assertEqual(runs[1]["trigger_type"], "scheduled")
        self.assertEqual(runs[1]["started_at"], NOW2)
        output = stdout.getvalue() + stderr.getvalue()
        self.assertNotIn("secret-token-value", output)
        self.assertNotIn("raw-body", output)
        self.assertNotIn("Traceback", output)
        self.assertIn("error", stderr.getvalue().lower())

    def test_manual_refresh_ignores_interval_and_records_trigger_types(self):
        first = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201")]),
            now=NOW1,
        )
        self.assertFalse(
            favorites_due(self.db, interval_seconds=3600, now_epoch=EPOCH1 + 10)
        )
        manual = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201")]),
            now=NOW1,
        )
        scheduled = refresh_favorites(
            self.db,
            FakeFavoritesClient([make_track("101:201")]),
            trigger_type="scheduled",
            now=NOW2,
        )

        self.assertNotEqual(manual["run_id"], first["run_id"])
        self.assertEqual(manual["trigger_type"], "manual")
        self.assertEqual(scheduled["trigger_type"], "scheduled")
        rows = {row["id"]: row for row in self.rows("SELECT * FROM sync_run")}
        self.assertEqual(rows[manual["run_id"]]["trigger_type"], "manual")
        self.assertEqual(rows[scheduled["run_id"]]["trigger_type"], "scheduled")
        with self.assertRaises(ValueError):
            run_favorites_loop(self.db, FakeFavoritesClient([]), interval_seconds=0)

    def test_run_favorites_loop_survives_generic_fetch_errors(self):
        for error in (
            RuntimeError("secret-token-value raw-body"),
            OSError("secret-token-value raw-body"),
        ):
            with self.subTest(error=type(error).__name__):
                self.db.conn.execute("DELETE FROM sync_run")
                self.db.conn.commit()
                state = {"now": EPOCH1}
                sleeps = []
                stdout = io.StringIO()
                stderr = io.StringIO()

                def fake_sleep(seconds):
                    sleeps.append(seconds)
                    state["now"] += seconds

                client = FlakyFavoritesClient(
                    [make_track("101:201", title="After Generic Failure")],
                    first_error=error,
                )
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = run_favorites_loop(
                        self.db,
                        client,
                        interval_seconds=3600,
                        sleep=fake_sleep,
                        clock=lambda: state["now"],
                        should_stop=lambda: len(sleeps) >= 2,
                    )

                self.assertEqual(code, 0)
                self.assertEqual(client.calls, 2)
                runs = self.rows("SELECT * FROM sync_run ORDER BY started_at, id")
                self.assertEqual(len(runs), 2)
                self.assertEqual(runs[0]["status"], "failed")
                self.assertEqual(runs[0]["error_code"], "fetch_failed")
                self.assertEqual(runs[1]["status"], "succeeded")
                output = stdout.getvalue() + stderr.getvalue()
                self.assertNotIn("secret-token-value", output)
                self.assertNotIn("raw-body", output)
                self.assertNotIn("Traceback", output)
                self.assertIn("error", stderr.getvalue().lower())

    def test_run_favorites_loop_uses_completion_clock_for_heartbeat(self):
        state = {"now": EPOCH1}
        sleeps = []

        def on_fetch(calls):
            state["now"] += 30

        def fake_sleep(seconds):
            sleeps.append(seconds)
            state["now"] += seconds

        client = FakeFavoritesClient(
            [make_track("101:201", title="Slow Fetch")],
            on_fetch=on_fetch,
        )
        code = run_favorites_loop(
            self.db,
            client,
            interval_seconds=3600,
            sleep=fake_sleep,
            clock=lambda: state["now"],
            should_stop=lambda: len(sleeps) >= 1,
        )

        self.assertEqual(code, 0)
        self.assertEqual(client.calls, 1)
        run = self.rows("SELECT * FROM sync_run ORDER BY rowid DESC LIMIT 1")[0]
        self.assertEqual(run["started_at"], NOW1)
        self.assertEqual(run["heartbeat_at"], "2026-01-01T00:00:30+00:00")
        self.assertEqual(run["finished_at"], "2026-01-01T00:00:30+00:00")

    def test_cli_refresh_prints_safe_json_and_ignores_interval(self):
        db_path = self.root / "cli.sqlite3"
        token_path = self.root / "token.json"
        token = Token(access_token="secret-token-value")
        seen_tokens = []
        client = FakeFavoritesClient([make_track("101:201", title="CLI Song")])

        with patch("yandex_favorites.load_token", return_value=token) as load_mock:
            code, stdout, stderr = self.run_cli(
                [
                    "refresh",
                    "--token-file", str(token_path),
                    "--connection-id", "cli",
                    "--database-file", str(db_path),
                    "--interval", "0",
                ],
                client_factory=lambda received: (
                    seen_tokens.append(received.access_token) or client
                ),
            )

        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        load_mock.assert_called_once_with(str(token_path))
        self.assertEqual(seen_tokens, ["secret-token-value"])
        report = json.loads(stdout)
        self.assertEqual(report["status"], "succeeded")
        self.assertEqual(report["trigger_type"], "manual")
        self.assertEqual(report["connection_id"], "cli")
        self.assertEqual([item["track_id"] for item in report["added"]], ["101:201"])
        self.assertNotIn("secret-token-value", stdout + stderr)
        db = CatalogDB(db_path)
        try:
            run = db.conn.execute(
                "SELECT trigger_type, connection_id FROM sync_run WHERE id=?",
                (report["run_id"],),
            ).fetchone()
        finally:
            db.close()
        self.assertEqual(run["trigger_type"], "manual")
        self.assertEqual(run["connection_id"], "cli")

    def test_cli_refresh_failure_is_safe_and_returns_one(self):
        db_path = self.root / "cli-fail.sqlite3"
        token = Token(access_token="secret-token-value")
        client = FakeFavoritesClient(
            error=YandexAuthError("secret-token-value raw-body")
        )

        with patch("yandex_favorites.load_token", return_value=token):
            code, stdout, stderr = self.run_cli(
                [
                    "refresh",
                    "--connection-id", "cli-fail",
                    "--database-file", str(db_path),
                ],
                client_factory=lambda received: client,
            )

        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("authorization", stderr.lower())
        self.assertNotIn("secret-token-value", stderr)
        self.assertNotIn("raw-body", stderr)
        self.assertNotIn("Traceback", stderr)
        db = CatalogDB(db_path)
        try:
            run = db.conn.execute(
                "SELECT status, error_code, error_summary FROM sync_run "
                "WHERE connection_id='cli-fail'"
            ).fetchone()
        finally:
            db.close()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["error_code"], "auth_error")
        self.assertNotIn("secret-token-value", run["error_summary"])
        self.assertNotIn("raw-body", run["error_summary"])

    def test_cli_refresh_generic_fetch_failure_is_safe_and_returns_one(self):
        token = Token(access_token="secret-token-value")
        for index, error in enumerate((
            RuntimeError("secret-token-value raw-body"),
            OSError("secret-token-value raw-body"),
        )):
            with self.subTest(error=type(error).__name__):
                db_path = self.root / f"cli-generic-{index}.sqlite3"
                client = FakeFavoritesClient(error=error)
                with patch("yandex_favorites.load_token", return_value=token):
                    code, stdout, stderr = self.run_cli(
                        [
                            "refresh",
                            "--connection-id", f"generic-{index}",
                            "--database-file", str(db_path),
                        ],
                        client_factory=lambda received, value=client: value,
                    )

                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn("error", stderr.lower())
                self.assertNotIn("secret-token-value", stderr)
                self.assertNotIn("raw-body", stderr)
                self.assertNotIn("Traceback", stderr)
                db = CatalogDB(db_path)
                try:
                    run = db.conn.execute(
                        "SELECT status, error_code FROM sync_run "
                        "WHERE connection_id=?",
                        (f"generic-{index}",),
                    ).fetchone()
                finally:
                    db.close()
                self.assertEqual(run["status"], "failed")
                self.assertEqual(run["error_code"], "fetch_failed")

    def test_cli_refresh_finalization_exception_is_safe_and_returns_one(self):
        db_path = self.root / "cli-finalize.sqlite3"
        token = Token(access_token="secret-token-value")
        client = FakeFavoritesClient([make_track("101:201", title="Finalize")])
        with patch("yandex_favorites.load_token", return_value=token), patch(
            "yandex_favorites._insert_favorite_item",
            side_effect=RuntimeError("secret-token-value raw-body"),
        ):
            code, stdout, stderr = self.run_cli(
                [
                    "refresh",
                    "--connection-id", "cli-finalize",
                    "--database-file", str(db_path),
                ],
                client_factory=lambda received: client,
            )

        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("error", stderr.lower())
        self.assertNotIn("secret-token-value", stderr)
        self.assertNotIn("raw-body", stderr)
        self.assertNotIn("Traceback", stderr)
        db = CatalogDB(db_path)
        try:
            run = db.conn.execute(
                "SELECT status, error_code, error_summary FROM sync_run "
                "WHERE connection_id='cli-finalize'"
            ).fetchone()
        finally:
            db.close()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["error_code"], "snapshot_write_failed")
        self.assertEqual(run["error_summary"], "Favorites snapshot could not be stored.")

    def test_cli_token_load_failure_does_not_print_secret(self):
        with patch(
            "yandex_favorites.load_token",
            side_effect=YandexAuthError("secret-token-value raw-body"),
        ):
            code, stdout, stderr = self.run_cli([
                "refresh",
                "--database-file", str(self.root / "cli-token.sqlite3"),
            ])
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("authorization", stderr.lower())
        self.assertNotIn("secret-token-value", stderr)
        self.assertNotIn("raw-body", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_cli_run_uses_loop_and_returns_zero_on_keyboard_interrupt(self):
        db_path = self.root / "cli-run.sqlite3"
        token = Token(access_token="secret-token-value")
        client = FakeFavoritesClient([])

        with patch("yandex_favorites.load_token", return_value=token), patch(
            "yandex_favorites.run_favorites_loop",
            side_effect=KeyboardInterrupt,
        ) as loop_mock:
            code, stdout, stderr = self.run_cli(
                [
                    "run",
                    "--connection-id", "cli-run",
                    "--database-file", str(db_path),
                    "--interval", "120",
                ],
                client_factory=lambda received: client,
            )

        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")
        kwargs = loop_mock.call_args.kwargs
        self.assertEqual(kwargs["connection_id"], "cli-run")
        self.assertEqual(kwargs["interval_seconds"], 120)
        self.assertTrue(callable(kwargs["sleep"]))
        self.assertTrue(callable(kwargs["clock"]))
        self.assertNotIn("secret-token-value", stdout + stderr)

    def test_cli_invalid_interval_and_connection_errors_are_safe(self):
        with patch("yandex_favorites.load_token") as load_mock:
            for value in ("0", "-5", "not-a-number"):
                with self.subTest(interval=value):
                    code, stdout, stderr = self.run_cli([
                        "run",
                        "--database-file", str(self.root / "invalid.sqlite3"),
                        "--interval", value,
                    ])
                    self.assertEqual(code, 2)
                    self.assertEqual(stdout, "")
                    self.assertIn("interval", stderr.lower())
                    self.assertNotIn("Traceback", stderr)
            load_mock.assert_not_called()
        with patch("yandex_favorites.load_token") as load_mock:
            code, stdout, stderr = self.run_cli([
                "refresh",
                "--connection-id", "bad id with spaces",
                "--database-file", str(self.root / "invalid.sqlite3"),
            ])
            self.assertEqual(code, 2)
            self.assertEqual(stdout, "")
            self.assertIn("connection_id", stderr.lower())
            self.assertNotIn("Traceback", stderr)
            load_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
