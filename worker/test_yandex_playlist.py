import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from catalog_core import SCHEMA, CatalogDB, classify_version
from yandex_music_client import (
    DownloadPayload,
    PlaylistSnapshot,
    PlaylistTrack,
    YandexAuthError,
    YandexRateLimitError,
    YandexRestrictedError,
    YandexUnavailableError,
)
from yandex_playlist_monitor import (
    list_playlists,
    poll_playlist,
    register_playlist,
    run_loop,
)


class MigrationTests(unittest.TestCase):
    def test_migrates_existing_v1_database_without_losing_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.sqlite3"
            conn = sqlite3.connect(path)
            conn.executescript(SCHEMA)
            conn.execute("INSERT INTO schema_meta(key, value) VALUES('schema_version', '1')")
            conn.execute(
                "INSERT INTO artists(name, name_key, created_at) VALUES(?, ?, ?)",
                ("Existing Artist", "existing artist", "2026-01-01T00:00:00+00:00"),
            )
            conn.commit()
            conn.close()

            db = CatalogDB(path)
            try:
                version = db.conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0]
                tables = {row[0] for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                artist_count = db.conn.execute("SELECT COUNT(*) FROM artists").fetchone()[0]
            finally:
                db.close()

            self.assertEqual(version, "3")
            self.assertEqual(artist_count, 1)
            self.assertTrue({
                "yandex_playlists",
                "yandex_playlist_items",
                "yandex_playlist_runs",
                "yandex_playlist_changes",
                "yandex_playlist_acquisitions",
            }.issubset(tables))


def make_track(track_id, title, artists=("Artist",), album="Album", duration_ms=200000, available=True, position=0):
    return PlaylistTrack(
        track_id=track_id,
        position=position,
        title=title,
        artists=tuple(artists),
        album=album,
        duration_ms=duration_ms,
        album_id=track_id.split(":", 1)[1] if ":" in track_id else None,
        available=available,
    )


def make_snapshot(uuid, tracks, title="Playlist"):
    return PlaylistSnapshot(uuid, title, [track for track in tracks])


class FakeMusicClient:
    def __init__(self, snapshots=None, downloads=None):
        self.snapshots = list(snapshots or [])
        self.downloads = dict(downloads or {})
        self.fetch_calls = []
        self.download_calls = []

    def fetch_playlist(self, uuid):
        self.fetch_calls.append(uuid)
        if not self.snapshots:
            raise AssertionError("unexpected fetch_playlist call")
        item = self.snapshots.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def download_track(self, track_id):
        self.download_calls.append(track_id)
        item = self.downloads.get(track_id)
        if item is None:
            item = DownloadPayload(
                data=f"audio-{track_id}".encode(),
                extension=".mp3",
                quality_label="mp3_320",
                source_url=f"https://music.yandex.ru/track/{track_id.split(':', 1)[0]}",
            )
        if isinstance(item, Exception):
            raise item
        return item


def add_local_file(db, title, artist, duration, path, sha):
    meta = {
        "title": title,
        "base_title": title,
        "artist_display": artist,
        "artists": [{"name": artist, "role": "primary", "musicbrainz_id": None}],
        "albumartist": artist,
        "album": None,
        "release_date": None,
        "release_type": None,
        "compilation": False,
        "mb_recording_id": None,
        "mb_release_id": None,
        "mb_releasegroupid": None,
        "isrc": None,
        "track": None,
        "disc": None,
    }
    version = classify_version(title)
    file_info = {
        "path": path,
        "source_path": path,
        "sha256": sha,
        "fingerprint": b"fingerprint",
        "codec": "mp3",
        "bitrate": 320000,
        "sample_rate": 44100,
        "bit_depth": None,
        "duration": duration,
        "quality_rank": 3,
        "lossless": False,
        "quality_label": "lossy_320",
        "source_type": "test",
        "source_url": None,
    }
    return db.record_import(meta, version, file_info, confidence="test")


class PlaylistMonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.db = CatalogDB(base / "catalog.sqlite3")
        self.inbox = base / "inbox"
        self.inbox.mkdir()
        register_playlist(self.db, "lk.test", poll_interval_seconds=60, title="Test Playlist")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def changes(self, run_id=None):
        if run_id is None:
            rows = self.db.conn.execute("SELECT change_type, track_id, old_position, new_position FROM yandex_playlist_changes ORDER BY id")
        else:
            rows = self.db.conn.execute(
                "SELECT change_type, track_id, old_position, new_position FROM yandex_playlist_changes WHERE run_id=? ORDER BY id",
                (run_id,),
            )
        return [tuple(row) for row in rows.fetchall()]

    def test_initial_snapshot_acquires_tracks_into_inbox_and_is_idempotent(self):
        snapshot = make_snapshot("lk.test", [
            make_track("101:201", "Song A", artists=("Artist A",), position=0),
            make_track("102:202", "Song B", artists=("Artist B",), position=1),
        ])
        client = FakeMusicClient([snapshot, snapshot])

        first = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(first["added_count"], 2)
        self.assertEqual(len(client.fetch_calls), 1)
        self.assertEqual(sorted(client.download_calls), ["101:201", "102:202"])
        files = sorted(path.name for path in self.inbox.iterdir())
        self.assertEqual(len(files), 2)
        self.assertTrue(all(".part" not in name for name in files))
        acquisition_rows = self.db.conn.execute(
            "SELECT track_id, status, quality_label, sha256, inbox_path FROM yandex_playlist_acquisitions ORDER BY track_id"
        ).fetchall()
        self.assertEqual([row["status"] for row in acquisition_rows], ["downloaded", "downloaded"])
        self.assertTrue(all(row["sha256"] and row["inbox_path"] and row["quality_label"] == "mp3_320" for row in acquisition_rows))
        for row in acquisition_rows:
            self.assertTrue((self.inbox / row["inbox_path"]).is_file())
            self.assertEqual((self.inbox / row["inbox_path"]).read_bytes(), f"audio-{row['track_id']}".encode())

        second = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T01:00:00+00:00")
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(second["added_count"], 0)
        self.assertEqual(len(client.download_calls), 2)
        self.assertEqual(len(self.changes()), 2)
        self.assertEqual(sorted(path.name for path in self.inbox.iterdir()), files)

    def test_diff_tracks_added_removed_readded_moved_and_metadata_changes(self):
        local_keep = self.inbox / "local-keep.mp3"
        local_keep.write_bytes(b"keep-me")
        first_snapshot = make_snapshot("lk.test", [
            make_track("101:201", "Song A", artists=("Artist A",), position=0),
            make_track("102:202", "Song B", artists=("Artist B",), position=1),
        ])
        client = FakeMusicClient([
            first_snapshot,
            make_snapshot("lk.test", [
                make_track("102:202", "Song B", artists=("Artist B",), position=0),
                make_track("103:203", "Song C", artists=("Artist C",), position=1),
            ]),
            make_snapshot("lk.test", [
                make_track("102:202", "Song B (Remastered)", artists=("Artist B",), position=0),
                make_track("103:203", "Song C", artists=("Artist C",), position=1),
            ]),
            make_snapshot("lk.test", [
                make_track("101:201", "Song A", artists=("Artist A",), position=0),
                make_track("102:202", "Song B (Remastered)", artists=("Artist B",), position=1),
                make_track("103:203", "Song C", artists=("Artist C",), position=2),
            ]),
        ])

        poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        second = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T01:00:00+00:00")
        second_changes = self.changes(second["run_id"])
        self.assertIn(("removed", "101:201", 0, None), second_changes)
        self.assertIn(("moved", "102:202", 1, 0), second_changes)
        self.assertIn(("added", "103:203", None, 1), second_changes)

        third = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T02:00:00+00:00")
        self.assertIn(("metadata_changed", "102:202", 0, 0), self.changes(third["run_id"]))

        fourth = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T03:00:00+00:00")
        fourth_changes = self.changes(fourth["run_id"])
        self.assertIn(("added", "101:201", None, 0), fourth_changes)
        self.assertIn(("moved", "102:202", 0, 1), fourth_changes)
        self.assertIn(("moved", "103:203", 1, 2), fourth_changes)
        acquisition_count = self.db.conn.execute(
            "SELECT COUNT(*) FROM yandex_playlist_acquisitions WHERE track_id='101:201'"
        ).fetchone()[0]
        self.assertEqual(acquisition_count, 1)
        self.assertEqual(local_keep.read_bytes(), b"keep-me")
        self.assertTrue(local_keep.exists())
        statuses = dict(self.db.conn.execute(
            "SELECT track_id, present FROM yandex_playlist_items WHERE playlist_id=(SELECT id FROM yandex_playlists WHERE playlist_uuid='lk.test')"
        ).fetchall())
        self.assertEqual(statuses["101:201"], 1)

    def test_removed_track_does_not_modify_catalog_or_downloaded_file(self):
        add_local_file(self.db, "Song A", "Artist A", 200.0, "Artist A/Song A.mp3", "sha-a")
        before = self.db.counts()
        client = FakeMusicClient([
            make_snapshot("lk.test", [make_track("101:201", "Song Z", artists=("Artist Z",), position=0)]),
            make_snapshot("lk.test", []),
        ])
        poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        downloaded = [path for path in self.inbox.iterdir() if path.name.startswith("Artist Z")]
        self.assertEqual(len(downloaded), 1)
        original = downloaded[0].read_bytes()
        after_first = self.db.counts()
        self.assertEqual(after_first, before)
        poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T01:00:00+00:00")
        self.assertEqual(self.db.counts(), before)
        self.assertTrue(downloaded[0].exists())
        self.assertEqual(downloaded[0].read_bytes(), original)

    def test_restricted_track_is_recorded_without_file(self):
        client = FakeMusicClient(
            [make_snapshot("lk.test", [make_track("101:201", "Song A", position=0)])],
            downloads={"101:201": YandexRestrictedError("preview only")},
        )
        result = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        self.assertEqual(result["status"], "succeeded")
        row = self.db.conn.execute("SELECT status, last_error_code FROM yandex_playlist_acquisitions WHERE track_id='101:201'").fetchone()
        self.assertEqual(row["status"], "restricted")
        self.assertEqual(row["last_error_code"], "restricted")
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_auth_failure_pauses_until_force_retry(self):
        client = FakeMusicClient([
            YandexAuthError("expired"),
            make_snapshot("lk.test", []),
        ])
        failed = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        self.assertEqual(failed["status"], "requires_reauth")
        self.assertEqual(len(client.fetch_calls), 1)
        playlist = self.db.conn.execute("SELECT status FROM yandex_playlists WHERE playlist_uuid='lk.test'").fetchone()
        self.assertEqual(playlist["status"], "requires_reauth")
        run = self.db.conn.execute("SELECT status, error_code FROM yandex_playlist_runs ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["error_code"], "requires_reauth")

        skipped = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T01:00:00+00:00")
        self.assertEqual(skipped["status"], "requires_reauth")
        self.assertTrue(skipped.get("skipped"))
        self.assertEqual(len(client.fetch_calls), 1)

        recovered = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T02:00:00+00:00", force=True)
        self.assertEqual(recovered["status"], "succeeded")
        self.assertEqual(len(client.fetch_calls), 2)
        playlist = self.db.conn.execute("SELECT status FROM yandex_playlists WHERE playlist_uuid='lk.test'").fetchone()
        self.assertEqual(playlist["status"], "active")

    def test_rate_limit_failure_preserves_previous_snapshot(self):
        client = FakeMusicClient([
            make_snapshot("lk.test", [make_track("101:201", "Song A", position=0)]),
            YandexRateLimitError("limited", 60),
            make_snapshot("lk.test", [make_track("101:201", "Song A", position=0)]),
        ])
        first = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        hash_before = self.db.conn.execute("SELECT last_snapshot_hash FROM yandex_playlists WHERE playlist_uuid='lk.test'").fetchone()[0]
        failed = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T01:00:00+00:00")
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_code"], "rate_limited")
        row = self.db.conn.execute("SELECT last_snapshot_hash, last_error_code FROM yandex_playlists WHERE playlist_uuid='lk.test'").fetchone()
        self.assertEqual(row["last_snapshot_hash"], hash_before)
        self.assertEqual(row["last_error_code"], "rate_limited")
        items = self.db.conn.execute("SELECT COUNT(*) FROM yandex_playlist_items WHERE present=1").fetchone()[0]
        self.assertEqual(items, 1)
        recovered = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T02:00:00+00:00")
        self.assertEqual(recovered["status"], "succeeded")
        self.assertEqual(first["run_id"] + 2, recovered["run_id"])

    def test_concurrent_run_is_rejected_before_client_call(self):
        playlist_id = self.db.conn.execute("SELECT id FROM yandex_playlists WHERE playlist_uuid='lk.test'").fetchone()[0]
        self.db.conn.execute(
            "INSERT INTO yandex_playlist_runs(playlist_id, status, started_at) VALUES(?, 'running', ?)",
            (playlist_id, "2026-01-01T00:00:00+00:00"),
        )
        self.db.conn.commit()
        client = FakeMusicClient([make_snapshot("lk.test", [])])
        result = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:01:00+00:00")
        self.assertEqual(result["status"], "already_running")
        self.assertEqual(client.fetch_calls, [])

    def test_catalog_exact_match_skips_download_and_ambiguous_match_goes_to_review(self):
        add_local_file(self.db, "Song A", "Artist A", 200.0, "Artist A/Song A.mp3", "sha-a")
        add_local_file(self.db, "Song B", "Artist B", 200.0, "Artist B/Song B.mp3", "sha-b1")
        add_local_file(self.db, "Song B", "Artist B", 200.0, "Artist B/Song B copy.mp3", "sha-b2")
        client = FakeMusicClient([
            make_snapshot("lk.test", [
                make_track("101:201", "Song A", artists=("Artist A",), duration_ms=200000, position=0),
                make_track("102:202", "Song B", artists=("Artist B",), duration_ms=200000, position=1),
            ])
        ])
        poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        statuses = dict(self.db.conn.execute("SELECT track_id, status FROM yandex_playlist_acquisitions").fetchall())
        self.assertEqual(statuses["101:201"], "exists")
        self.assertEqual(statuses["102:202"], "review")
        self.assertEqual(client.download_calls, [])
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_transient_download_failure_retries_on_next_poll(self):
        snapshot = make_snapshot("lk.test", [make_track("101:201", "Song A", position=0)])
        client = FakeMusicClient(
            [snapshot, snapshot],
            downloads={"101:201": YandexUnavailableError("temporary")},
        )
        poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00", max_attempts=2)
        row = self.db.conn.execute("SELECT status, attempts, last_error_code FROM yandex_playlist_acquisitions").fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(row["last_error_code"], "transient_failure")
        self.assertEqual(len(client.download_calls), 1)

        client.downloads["101:201"] = DownloadPayload(b"ok", ".mp3", "mp3_320", "https://music.yandex.ru/track/101")
        poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T01:00:00+00:00", max_attempts=2)
        row = self.db.conn.execute("SELECT status, attempts FROM yandex_playlist_acquisitions").fetchone()
        self.assertEqual(row["status"], "downloaded")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(len(client.download_calls), 2)
        self.assertEqual(len(list(self.inbox.iterdir())), 1)

    def test_register_playlist_is_idempotent_and_lists_playlists(self):
        register_playlist(self.db, "lk.other", poll_interval_seconds=120, title="Other")
        register_playlist(self.db, "lk.other", poll_interval_seconds=180, title="Other Renamed")
        rows = list_playlists(self.db)
        by_uuid = {row["playlist_uuid"]: row for row in rows}
        self.assertEqual(by_uuid["lk.other"]["poll_interval_seconds"], 180)
        self.assertEqual(by_uuid["lk.other"]["title"], "Other Renamed")
        self.assertEqual(len([row for row in rows if row["playlist_uuid"] == "lk.other"]), 1)

    def test_unexpected_exception_marks_run_failed_and_next_poll_recovers(self):
        snapshot = make_snapshot("lk.test", [make_track("101:201", "Song A", position=0)])
        client = FakeMusicClient([snapshot, snapshot])
        with mock.patch("yandex_playlist_monitor._write_inbox_file", side_effect=OSError("disk full")):
            failed = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_code"], "internal_error")
        run = self.db.conn.execute(
            "SELECT status, error_code, finished_at FROM yandex_playlist_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["error_code"], "internal_error")
        self.assertIsNotNone(run["finished_at"])

        recovered = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:10:00+00:00")
        self.assertEqual(recovered["status"], "succeeded")
        self.assertEqual(len(client.download_calls), 2)
        self.assertEqual(len(list(self.inbox.iterdir())), 1)

    def test_stale_running_run_is_recovered(self):
        playlist_id = self.db.conn.execute(
            "SELECT id FROM yandex_playlists WHERE playlist_uuid='lk.test'"
        ).fetchone()[0]
        self.db.conn.execute(
            "INSERT INTO yandex_playlist_runs(playlist_id, status, started_at) VALUES(?, 'running', ?)",
            (playlist_id, "2000-01-01T00:00:00+00:00"),
        )
        self.db.conn.commit()
        client = FakeMusicClient([make_snapshot("lk.test", [make_track("101:201", "Song A", position=0)])])
        result = poll_playlist(
            self.db,
            "lk.test",
            client,
            self.inbox,
            now="2026-01-01T00:00:00+00:00",
            stale_run_seconds=3600,
        )
        self.assertEqual(result["status"], "succeeded")
        old_run = self.db.conn.execute(
            "SELECT status, error_code FROM yandex_playlist_runs ORDER BY id LIMIT 1"
        ).fetchone()
        self.assertEqual(old_run["status"], "failed")
        self.assertEqual(old_run["error_code"], "stale_run")

    def test_auth_failure_during_acquisition_marks_run_failed(self):
        client = FakeMusicClient(
            [make_snapshot("lk.test", [make_track("101:201", "Song A", position=0)])],
            downloads={"101:201": YandexAuthError("expired")},
        )
        result = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        self.assertEqual(result["status"], "requires_reauth")
        run = self.db.conn.execute(
            "SELECT status, error_code FROM yandex_playlist_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["error_code"], "requires_reauth")
        playlist = self.db.conn.execute(
            "SELECT status FROM yandex_playlists WHERE playlist_uuid='lk.test'"
        ).fetchone()
        self.assertEqual(playlist["status"], "requires_reauth")
        acquisition = self.db.conn.execute(
            "SELECT status, attempts FROM yandex_playlist_acquisitions WHERE track_id='101:201'"
        ).fetchone()
        self.assertEqual(acquisition["status"], "pending")
        self.assertEqual(acquisition["attempts"], 1)

    def test_rate_limit_during_acquisition_stops_batch_and_defers_without_attempt(self):
        snapshot = make_snapshot("lk.test", [
            make_track("101:201", "Song A", position=0),
            make_track("102:202", "Song B", position=1),
        ])
        client = FakeMusicClient(
            [snapshot],
            downloads={"101:201": YandexRateLimitError("limited", 60)},
        )
        poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        self.assertEqual(client.download_calls, ["101:201"])
        rows = {
            row["track_id"]: row
            for row in self.db.conn.execute(
                "SELECT track_id, status, attempts, last_error_code FROM yandex_playlist_acquisitions"
            ).fetchall()
        }
        self.assertEqual(rows["101:201"]["status"], "pending")
        self.assertEqual(rows["101:201"]["attempts"], 0)
        self.assertEqual(rows["101:201"]["last_error_code"], "rate_limited")
        self.assertEqual(rows["102:202"]["status"], "pending")
        self.assertEqual(rows["102:202"]["attempts"], 0)
        self.assertIsNone(rows["102:202"]["last_error_code"])

    def test_unavailable_track_with_missing_metadata_is_restricted(self):
        client = FakeMusicClient([
            make_snapshot("lk.test", [
                make_track("101:201", "", artists=(), album=None, duration_ms=None, available=False, position=0),
            ])
        ])
        poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        row = self.db.conn.execute(
            "SELECT status, last_error_code FROM yandex_playlist_acquisitions WHERE track_id='101:201'"
        ).fetchone()
        self.assertEqual(row["status"], "restricted")
        self.assertEqual(row["last_error_code"], "unavailable")
        self.assertEqual(client.download_calls, [])
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_catalog_match_with_unknown_duration_requires_review(self):
        add_local_file(self.db, "Song A", "Artist A", 200.0, "Artist A/Song A.mp3", "sha-a")
        client = FakeMusicClient([
            make_snapshot("lk.test", [
                make_track("101:201", "Song A", artists=("Artist A",), duration_ms=None, position=0),
            ])
        ])
        poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        row = self.db.conn.execute(
            "SELECT status FROM yandex_playlist_acquisitions WHERE track_id='101:201'"
        ).fetchone()
        self.assertEqual(row["status"], "review")
        self.assertEqual(client.download_calls, [])
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_downloaded_filename_is_sanitized_and_stays_in_inbox(self):
        client = FakeMusicClient([
            make_snapshot("lk.test", [
                make_track(
                    "101:201",
                    "../../Song A",
                    artists=("../Artist/Sub",),
                    album="../../Album",
                    position=0,
                ),
            ])
        ])
        poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        files = [path for path in self.inbox.rglob("*") if path.is_file()]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].parent.resolve(), self.inbox.resolve())
        self.assertNotIn("..", files[0].name)
        self.assertFalse((self.inbox.parent / "Song A").exists())
        row = self.db.conn.execute(
            "SELECT inbox_path FROM yandex_playlist_acquisitions WHERE track_id='101:201'"
        ).fetchone()
        self.assertTrue(row["inbox_path"])
        self.assertNotIn("/", row["inbox_path"])
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o644)

    def test_cdn_auth_failure_during_acquisition_does_not_pause_playlist(self):
        client = FakeMusicClient(
            [make_snapshot("lk.test", [make_track("101:201", "Song A", position=0)])],
            downloads={"101:201": YandexUnavailableError("CDN 403")},
        )
        result = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        self.assertEqual(result["status"], "succeeded")
        playlist = self.db.conn.execute(
            "SELECT status FROM yandex_playlists WHERE playlist_uuid='lk.test'"
        ).fetchone()
        self.assertEqual(playlist["status"], "active")
        acquisition = self.db.conn.execute(
            "SELECT status, last_error_code FROM yandex_playlist_acquisitions WHERE track_id='101:201'"
        ).fetchone()
        self.assertEqual(acquisition["status"], "pending")
        self.assertEqual(acquisition["last_error_code"], "transient_failure")

    def test_unavailable_during_acquisition_stops_batch_and_fails_at_limit(self):
        snapshot = make_snapshot("lk.test", [
            make_track("101:201", "Song A", position=0),
            make_track("102:202", "Song B", position=1),
        ])
        client = FakeMusicClient(
            [snapshot],
            downloads={"101:201": YandexUnavailableError("service unavailable")},
        )
        poll_playlist(
            self.db,
            "lk.test",
            client,
            self.inbox,
            now="2026-01-01T00:00:00+00:00",
            max_attempts=1,
        )
        self.assertEqual(client.download_calls, ["101:201"])
        rows = {
            row["track_id"]: row
            for row in self.db.conn.execute(
                "SELECT track_id, status, attempts FROM yandex_playlist_acquisitions"
            ).fetchall()
        }
        self.assertEqual(rows["101:201"]["status"], "failed")
        self.assertEqual(rows["101:201"]["attempts"], 1)
        self.assertEqual(rows["102:202"]["status"], "pending")
        self.assertEqual(rows["102:202"]["attempts"], 0)

    def test_long_cyrillic_filename_is_truncated_by_utf8_bytes(self):
        artist = "Исполнитель " * 30
        title = "Очень длинное название " * 25
        client = FakeMusicClient([
            make_snapshot("lk.test", [
                make_track("101:201", title, artists=(artist,), position=0),
            ])
        ])
        result = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        self.assertEqual(result["status"], "succeeded")
        files = [path for path in self.inbox.iterdir() if path.is_file()]
        self.assertEqual(len(files), 1)
        self.assertLessEqual(len(files[0].name.encode("utf-8")), 255)
        acquisition = self.db.conn.execute(
            "SELECT status FROM yandex_playlist_acquisitions WHERE track_id='101:201'"
        ).fetchone()
        self.assertEqual(acquisition["status"], "downloaded")

    def test_broken_symlink_candidate_is_skipped_without_looping(self):
        candidate = self.inbox / "Artist A - Song A [ym101].mp3"
        os.symlink(self.inbox / "missing-target.mp3", candidate)
        client = FakeMusicClient([
            make_snapshot("lk.test", [make_track("101:201", "Song A", artists=("Artist A",), position=0)])
        ])
        result = poll_playlist(self.db, "lk.test", client, self.inbox, now="2026-01-01T00:00:00+00:00")
        self.assertEqual(result["status"], "succeeded")
        acquisition = self.db.conn.execute(
            "SELECT status, inbox_path FROM yandex_playlist_acquisitions WHERE track_id='101:201'"
        ).fetchone()
        self.assertEqual(acquisition["status"], "downloaded")
        self.assertTrue(acquisition["inbox_path"].endswith("-2.mp3"))
        self.assertEqual((self.inbox / acquisition["inbox_path"]).read_bytes(), b"audio-101:201")

    def test_heartbeat_advances_during_acquisition_progress(self):
        snapshot = make_snapshot("lk.test", [
            make_track("101:201", "Song A", position=0),
            make_track("102:202", "Song B", position=1),
        ])
        client = FakeMusicClient([snapshot])
        ticks = {"value": 0}

        def time_fn():
            ticks["value"] += 1
            return f"2026-01-01T00:{ticks['value']:02d}:00+00:00"

        result = poll_playlist(self.db, "lk.test", client, self.inbox, time_fn=time_fn)
        self.assertEqual(result["status"], "succeeded")
        run = self.db.conn.execute(
            "SELECT started_at, heartbeat_at FROM yandex_playlist_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertLess(run["started_at"], run["heartbeat_at"])
        self.assertGreaterEqual(ticks["value"], 3)

    def test_fresh_heartbeat_prevents_stale_run_recovery(self):
        playlist_id = self.db.conn.execute(
            "SELECT id FROM yandex_playlists WHERE playlist_uuid='lk.test'"
        ).fetchone()[0]
        self.db.conn.execute(
            """INSERT INTO yandex_playlist_runs(
                   playlist_id, status, started_at, heartbeat_at
               ) VALUES(?, 'running', ?, ?)""",
            (playlist_id, "2000-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        self.db.conn.commit()
        client = FakeMusicClient([make_snapshot("lk.test", [])])
        result = poll_playlist(
            self.db,
            "lk.test",
            client,
            self.inbox,
            now="2026-01-01T00:01:00+00:00",
            stale_run_seconds=3600,
        )
        self.assertEqual(result["status"], "already_running")
        self.assertEqual(client.fetch_calls, [])

    def test_run_loop_force_retries_paused_playlist_only_once(self):
        self.db.conn.execute(
            "UPDATE yandex_playlists SET status='requires_reauth', last_checked_at=? WHERE playlist_uuid='lk.test'",
            ("2026-01-01T00:00:00+00:00",),
        )
        self.db.conn.commit()
        client = FakeMusicClient([YandexAuthError("expired"), YandexAuthError("expired")])
        now = {"value": 2000000000.0}
        checks = {"count": 0}

        def should_stop():
            checks["count"] += 1
            return checks["count"] >= 4

        def sleep(seconds):
            now["value"] += max(1.0, seconds)

        run_loop(
            self.db,
            client,
            self.inbox,
            sleep=sleep,
            clock=lambda: now["value"],
            should_stop=should_stop,
            force=True,
        )
        self.assertEqual(len(client.fetch_calls), 1)


if __name__ == "__main__":
    unittest.main()
