import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from catalog_core import CatalogDB
from test_yandex_playlist import FakeMusicClient, make_snapshot, make_track
from yandex_music_client import HttpResponse, Token, load_token_file, save_token_file
from yandex_playlist_monitor import main


class FakeOAuthTransport:
    def __init__(self):
        self.requests = []

    def request(self, method, url, *, headers=None, params=None, form=None, timeout=30):
        self.requests.append((method, url, form))
        if url.endswith("/device/code"):
            return HttpResponse(
                200,
                {"Content-Type": "application/json"},
                json.dumps({
                    "device_code": "device-code-secret",
                    "user_code": "USER-CODE",
                    "verification_url": "https://oauth.yandex.ru/device",
                    "expires_in": 600,
                    "interval": 5,
                }).encode("utf-8"),
            )
        if url.endswith("/token"):
            return HttpResponse(
                200,
                {"Content-Type": "application/json"},
                json.dumps({
                    "access_token": "access-token-secret",
                    "refresh_token": "refresh-token-secret",
                    "expires_in": 3600,
                    "token_type": "bearer",
                }).encode("utf-8"),
            )
        raise AssertionError(f"unexpected URL: {url}")


class PlaylistCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db_path = self.base / "catalog.sqlite3"
        self.inbox = self.base / "inbox"
        self.token_path = self.base / "secrets" / "yandex-token.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, argv, **kwargs):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(argv, **kwargs)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_init_auth_saves_token_without_printing_secrets(self):
        transport = FakeOAuthTransport()
        with mock.patch.dict(os.environ, {"YANDEX_OAUTH_CLIENT_SECRET": "client-secret"}):
            code, stdout, stderr = self.run_cli(
                [
                    "init-auth",
                    "--token-file", str(self.token_path),
                    "--client-id", "client-id",
                    "--device-id", "device-id",
                ],
                transport=transport,
            )
        self.assertEqual(code, 0, stderr)
        self.assertIn("USER-CODE", stdout)
        self.assertIn("https://oauth.yandex.ru/device", stdout)
        self.assertNotIn("access-token-secret", stdout + stderr)
        self.assertNotIn("refresh-token-secret", stdout + stderr)
        self.assertNotIn("client-secret", stdout + stderr)
        self.assertEqual(transport.requests[1][2]["client_secret"], "client-secret")
        token = load_token_file(self.token_path)
        self.assertEqual(token.access_token, "access-token-secret")
        self.assertEqual(token.refresh_token, "refresh-token-secret")

    def test_register_creates_or_updates_playlist(self):
        code, stdout, stderr = self.run_cli([
            "register",
            "--db", str(self.db_path),
            "--playlist-uuid", "lk.test",
            "--poll-interval", "120",
            "--title", "Test Playlist",
        ])
        self.assertEqual(code, 0, stderr)
        data = json.loads(stdout)
        self.assertEqual(data["playlist_uuid"], "lk.test")
        self.assertEqual(data["poll_interval_seconds"], 120)
        db = CatalogDB(self.db_path)
        try:
            row = db.conn.execute("SELECT playlist_uuid, title FROM yandex_playlists").fetchone()
        finally:
            db.close()
        self.assertEqual(row["playlist_uuid"], "lk.test")
        self.assertEqual(row["title"], "Test Playlist")

    def test_once_requires_token_file(self):
        code, stdout, stderr = self.run_cli([
            "once",
            "--db", str(self.db_path),
            "--inbox", str(self.inbox),
            "--playlist-uuid", "lk.test",
        ])
        self.assertEqual(code, 2)
        self.assertIn("token", stderr.lower())

    def test_once_polls_playlist_and_acquires_into_inbox(self):
        save_token_file(self.token_path, Token(access_token="access-token-secret", expires_in=3600))
        client = FakeMusicClient([
            make_snapshot("lk.test", [
                make_track("101:201", "Song A", artists=("Artist A",), position=0),
            ])
        ])
        seen_tokens = []

        def factory(token):
            seen_tokens.append(token.access_token)
            return client

        code, stdout, stderr = self.run_cli(
            [
                "once",
                "--db", str(self.db_path),
                "--inbox", str(self.inbox),
                "--playlist-uuid", "lk.test",
                "--token-file", str(self.token_path),
            ],
            client_factory=factory,
        )
        self.assertEqual(code, 0, stderr)
        result = json.loads(stdout)
        self.assertEqual(result["status"], "succeeded")
        self.assertNotIn("access-token-secret", stdout + stderr)
        self.assertEqual(seen_tokens, ["access-token-secret"])
        files = list(self.inbox.iterdir())
        self.assertEqual(len(files), 1)
        db = CatalogDB(self.db_path)
        try:
            playlist = db.conn.execute("SELECT playlist_uuid FROM yandex_playlists").fetchone()
            acquisition = db.conn.execute("SELECT status FROM yandex_playlist_acquisitions").fetchone()
        finally:
            db.close()
        self.assertEqual(playlist["playlist_uuid"], "lk.test")
        self.assertEqual(acquisition["status"], "downloaded")
        self.assertNotIn("access-token-secret", self.sqlite_text())
        self.assertNotIn("refresh-token-secret", self.sqlite_text())

    def test_register_requires_playlist_uuid_and_oauth_requires_configuration(self):
        with mock.patch.dict(
            os.environ,
            {
                "YANDEX_PLAYLIST_UUID": "",
                "YANDEX_MUSIC_TOKEN_FILE": "",
                "YANDEX_OAUTH_CLIENT_ID": "",
                "YANDEX_OAUTH_CLIENT_SECRET": "",
            },
        ):
            code, _, stderr = self.run_cli(["register", "--db", str(self.db_path)])
            self.assertEqual(code, 2)
            self.assertIn("playlist", stderr.lower())

            code, _, stderr = self.run_cli(["init-auth"])
            self.assertEqual(code, 2)
            self.assertIn("required", stderr.lower())

    def test_invalid_poll_interval_environment_returns_clean_error(self):
        with mock.patch.dict(os.environ, {"YANDEX_POLL_INTERVAL_SECONDS": "not-a-number"}):
            code, _, stderr = self.run_cli([
                "register",
                "--db", str(self.db_path),
                "--playlist-uuid", "lk.test",
            ])
        self.assertEqual(code, 2)
        self.assertIn("YANDEX_POLL_INTERVAL_SECONDS", stderr)
        self.assertNotIn("Traceback", stderr)

    def sqlite_text(self):
        conn = sqlite3.connect(self.db_path)
        chunks = []
        try:
            tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                for row in conn.execute(f'SELECT * FROM "{table}"'):
                    chunks.append(repr(tuple(row)))
        finally:
            conn.close()
        return "\n".join(chunks)

    def test_run_loop_processes_due_playlist_until_stopped(self):
        save_token_file(self.token_path, Token(access_token="access-token-secret", expires_in=3600))
        code, _, stderr = self.run_cli([
            "register",
            "--db", str(self.db_path),
            "--playlist-uuid", "lk.test",
            "--poll-interval", "1",
        ])
        self.assertEqual(code, 0, stderr)
        client = FakeMusicClient([
            make_snapshot("lk.test", [make_track("101:201", "Song A", position=0)]),
        ])
        checks = {"count": 0}

        def should_stop():
            checks["count"] += 1
            return checks["count"] >= 2

        code, stdout, stderr = self.run_cli(
            [
                "run",
                "--db", str(self.db_path),
                "--inbox", str(self.inbox),
                "--token-file", str(self.token_path),
            ],
            client_factory=lambda token: client,
            sleep=lambda seconds: None,
            should_stop=should_stop,
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(client.fetch_calls), 1)
        self.assertNotIn("access-token-secret", stdout + stderr)


if __name__ == "__main__":
    unittest.main()
