import hashlib
import json
import os
import stat
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from yandex_music_client import (
    MAX_RETRY_AFTER,
    AccountStatus,
    Album,
    DeviceCode,
    HttpResponse,
    Token,
    Track,
    YandexAuthError,
    YandexMusicClient,
    YandexMusicError,
    YandexOAuthClient,
    YandexProtocolError,
    YandexRateLimitError,
    YandexRestrictedError,
    YandexUnavailableError,
    _SafeRedirectHandler,
    load_token,
    load_token_file,
    mask_secret,
    redact_secrets,
    save_token_file,
)


def json_response(payload, status=200, headers=None):
    return HttpResponse(
        status=status,
        headers=headers or {"Content-Type": "application/json"},
        body=json.dumps(payload).encode("utf-8"),
    )


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def request(self, method, url, *, headers=None, params=None, form=None, timeout=30):
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": headers or {},
                "params": params,
                "form": form,
                "timeout": timeout,
            }
        )
        if not self.responses:
            raise AssertionError(f"unexpected request: {method} {url}")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class TokenFileTests(unittest.TestCase):
    def test_roundtrip_sets_private_permissions_and_hides_tokens_in_repr(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "secrets" / "yandex-token.json"
            token = Token(
                access_token="access-secret-value",
                refresh_token="refresh-secret-value",
                expires_in=3600,
                token_type="bearer",
                obtained_at=100.0,
            )
            save_token_file(path, token)

            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            loaded = load_token_file(path)
            self.assertEqual(loaded.access_token, "access-secret-value")
            self.assertEqual(loaded.refresh_token, "refresh-secret-value")
            self.assertEqual(loaded.expires_in, 3600)
            self.assertEqual(loaded.obtained_at, 100.0)
            self.assertNotIn("access-secret-value", repr(loaded))
            self.assertNotIn("refresh-secret-value", repr(loaded))

    def test_missing_token_file_raises_safe_auth_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(YandexAuthError):
                load_token_file(Path(tmp) / "missing.json")

    def test_invalid_token_file_does_not_echo_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text('{"access_token": "leaky-secret", bad}', encoding="utf-8")
            with self.assertRaises(YandexAuthError) as caught:
                load_token_file(path)
            self.assertNotIn("leaky-secret", str(caught.exception))

    def test_rejects_group_or_world_readable_token_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token.json"
            save_token_file(path, Token(access_token="secret-value"))
            os.chmod(path, 0o644)
            with self.assertRaises(YandexAuthError):
                load_token_file(path)

    def test_creates_private_parent_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "first" / "second" / "token.json"
            save_token_file(path, Token(access_token="secret-value"))
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(path.parent.parent.stat().st_mode), 0o700)

    def test_load_token_prefers_explicit_file_then_env_file_then_env_access_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            explicit = Path(tmp) / "explicit.json"
            env_file = Path(tmp) / "env.json"
            save_token_file(explicit, Token(access_token="explicit-secret"))
            save_token_file(env_file, Token(access_token="env-file-secret"))
            env = {
                "YANDEX_MUSIC_TOKEN_FILE": str(env_file),
                "YANDEX_MUSIC_ACCESS_TOKEN": "direct-secret",
            }
            self.assertEqual(load_token(explicit, env=env).access_token, "explicit-secret")
            self.assertEqual(load_token(env=env).access_token, "env-file-secret")
            direct = load_token(env={"YANDEX_MUSIC_ACCESS_TOKEN": "  direct-secret  "})
            self.assertEqual(direct.access_token, "direct-secret")
            self.assertIsNone(direct.refresh_token)
            self.assertIsNone(direct.expires_in)

    def test_load_token_rejects_missing_empty_and_whitespace_sources_without_echoing_values(self):
        with self.assertRaises(YandexAuthError) as missing:
            load_token(env={})
        self.assertNotIn("secret", str(missing.exception))
        with self.assertRaises(YandexAuthError):
            load_token(env={"YANDEX_MUSIC_ACCESS_TOKEN": "   "})
        with self.assertRaises(YandexAuthError):
            load_token(env={"YANDEX_MUSIC_TOKEN_FILE": "   "})
        with self.assertRaises(YandexAuthError) as missing_file:
            load_token(env={"YANDEX_MUSIC_TOKEN_FILE": "/tmp/does-not-exist-yandex.json"})
        self.assertNotIn("secret", str(missing_file.exception))

    def test_token_expiry_properties_and_expired_check(self):
        token = Token(access_token="secret", expires_in=60, obtained_at=100.0)
        self.assertEqual(token.expires_at, 160.0)
        self.assertFalse(token.is_expired(now=159.0))
        self.assertTrue(token.is_expired(now=160.0))
        self.assertIsNone(Token(access_token="secret", obtained_at=100.0).expires_at)
        self.assertFalse(Token(access_token="secret", obtained_at=100.0).is_expired(now=1000.0))
        self.assertIsNone(Token(access_token="secret", expires_in=0, obtained_at=100.0).expires_at)

    def test_reprs_and_redaction_never_expose_fake_secrets(self):
        token = Token(access_token="access-secret", refresh_token="refresh-secret")
        client = YandexMusicClient(FakeTransport([]), token)
        oauth = YandexOAuthClient(
            FakeTransport([]),
            client_id="test-client",
            client_secret="client-secret-value",
        )
        device = DeviceCode(
            device_code="device-secret-code",
            user_code="ABCD-EFGH",
            verification_url="https://oauth.yandex.ru/device",
            expires_in=600,
            interval=5,
        )
        for value in (repr(token), repr(device)):
            self.assertNotIn("secret", value)
        for value in (repr(client), repr(oauth)):
            for secret in ("access-secret", "refresh-secret", "client-secret-value", "token"):
                self.assertNotIn(secret, value.replace("token='***'", ""))
        self.assertIn("***", repr(client))
        self.assertIn("client_secret='***'", repr(oauth))
        self.assertEqual(mask_secret("secret-value"), "***")
        self.assertEqual(mask_secret(""), "")
        self.assertEqual(mask_secret(None), "")
        text = redact_secrets(
            "failed secret and longer-secret plus secret",
            ["secret", "longer-secret"],
        )
        self.assertNotIn("secret", text)
        self.assertEqual(text, "failed *** and *** plus ***")


class OAuthDeviceFlowTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.on_code_calls = []

    def client(self, transport):
        return YandexOAuthClient(
            transport,
            client_id="test-client",
            client_secret="test-client-secret",
            clock=self.clock.clock,
            sleep=self.clock.sleep,
            device_id="fixed-device",
            device_name="Test Device",
        )

    def test_requests_device_code_and_polls_until_token(self):
        transport = FakeTransport([
            json_response({
                "device_code": "device-secret-code",
                "user_code": "ABCD-EFGH",
                "verification_url": "https://oauth.yandex.ru/device",
                "expires_in": 600,
                "interval": 5,
            }),
            json_response({"error": "authorization_pending"}, status=400),
            json_response({
                "access_token": "oauth-access-token",
                "refresh_token": "oauth-refresh-token",
                "expires_in": 31536000,
                "token_type": "bearer",
            }),
        ])
        client = self.client(transport)

        def on_code(code):
            self.on_code_calls.append(code)

        token = client.device_auth(on_code)

        self.assertEqual(token.access_token, "oauth-access-token")
        self.assertEqual(token.refresh_token, "oauth-refresh-token")
        self.assertEqual(self.on_code_calls[0].user_code, "ABCD-EFGH")
        self.assertEqual(self.on_code_calls[0].verification_url, "https://oauth.yandex.ru/device")
        self.assertEqual(self.clock.sleeps, [5])
        first = transport.requests[0]
        self.assertEqual(first["method"], "POST")
        self.assertEqual(first["url"], "https://oauth.yandex.ru/device/code")
        self.assertEqual(first["form"]["client_id"], "test-client")
        self.assertEqual(first["form"]["device_id"], "fixed-device")
        self.assertEqual(first["form"]["device_name"], "Test Device")
        poll = transport.requests[1]
        self.assertEqual(poll["url"], "https://oauth.yandex.ru/token")
        self.assertEqual(poll["form"]["grant_type"], "device_code")
        self.assertEqual(poll["form"]["code"], "device-secret-code")
        self.assertNotIn("device-secret-code", repr(self.on_code_calls[0]))

    def test_times_out_without_successful_poll(self):
        transport = FakeTransport([
            json_response({
                "device_code": "device-code",
                "user_code": "CODE",
                "verification_url": "https://oauth.yandex.ru/device",
                "expires_in": 10,
                "interval": 5,
            }),
            json_response({"error": "authorization_pending"}, status=400),
            json_response({"error": "authorization_pending"}, status=400),
            json_response({"error": "authorization_pending"}, status=400),
        ])
        client = self.client(transport)
        with self.assertRaises(YandexAuthError):
            client.device_auth(lambda code: None)
        self.assertGreaterEqual(len(transport.requests), 3)

    def test_oauth_error_raises_without_echoing_secret(self):
        transport = FakeTransport([
            json_response({
                "device_code": "device-code",
                "user_code": "CODE",
                "verification_url": "https://oauth.yandex.ru/device",
                "expires_in": 10,
                "interval": 5,
            }),
            json_response({"error": "access_denied", "error_description": "token=leaky"}, status=400),
        ])
        client = self.client(transport)
        with self.assertRaises(YandexAuthError) as caught:
            client.device_auth(lambda code: None)
        self.assertNotIn("leaky", str(caught.exception))

    def test_oauth_slow_down_increases_poll_interval_and_continues(self):
        transport = FakeTransport([
            json_response({
                "device_code": "device-code",
                "user_code": "CODE",
                "verification_url": "https://oauth.yandex.ru/device",
                "expires_in": 60,
                "interval": 5,
            }),
            json_response({"error": "slow_down"}, status=400),
            json_response({"error": "authorization_pending"}, status=400),
            json_response({"access_token": "access-token"}),
        ])
        token = self.client(transport).device_auth(lambda code: None)
        self.assertEqual(token.access_token, "access-token")
        self.assertEqual(self.clock.sleeps, [10, 10])


class TypedTrackAlbumTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()

    def client(self, transport, max_retries=0):
        return YandexMusicClient(
            transport,
            "token-secret-value",
            sleep=self.clock.sleep,
            max_retries=max_retries,
            retry_base_seconds=0.5,
            clock=self.clock.clock,
        )

    def test_get_tracks_validates_ids_chunks_over_100_preserves_order_and_dedups(self):
        first_chunk = [
            {
                "id": number,
                "title": f"Track {number}",
                "artists": [{"name": "Artist"}],
                "albums": [{"id": number + 1000, "title": "Album"}],
                "duration_ms": 1000 + number,
            }
            for number in range(1, 101)
        ]
        transport = FakeTransport([
            json_response({"result": first_chunk}),
            json_response({"result": [
                {
                    "id": 101,
                    "title": "Track 101",
                    "artists": [{"name": "Artist"}],
                    "albums": [{"id": 1101, "title": "Album"}],
                    "duration_ms": 1101,
                }
            ]}),
        ])
        requested = [str(number) for number in range(1, 102)] + ["1"]
        tracks = self.client(transport).get_tracks(requested)

        self.assertEqual(
            [track.track_id for track in tracks],
            [f"{number}:{number + 1000}" for number in range(1, 102)],
        )
        self.assertEqual(tracks[0].title, "Track 1")
        self.assertEqual(tracks[0].artists, ("Artist",))
        self.assertEqual(tracks[0].album, "Album")
        self.assertEqual(tracks[0].album_id, "1001")
        self.assertEqual(tracks[0].duration_ms, 1001)
        self.assertEqual(tracks[-1].track_id, "101:1101")
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(transport.requests[0]["method"], "POST")
        self.assertTrue(transport.requests[0]["url"].endswith("/tracks"))
        self.assertEqual(len([item for item in transport.requests[0]["form"] if item[0] == "track-ids"]), 100)
        self.assertIn(("track-ids", "101"), transport.requests[1]["form"])
        for invalid in (
            [],
            "101",
            ["abc"],
            ["101:201:301"],
            ["  "],
            ["101:"],
            ["١٢٣"],
            ["123:\x00"],
            ["123:\x7f"],
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.client(FakeTransport([])).get_tracks(invalid)

    def test_get_tracks_returns_unavailable_placeholders_for_missing_items_and_uses_canonical_keys(self):
        transport = FakeTransport([
            json_response({"result": [
                {
                    "id": 101,
                    "title": "Song",
                    "artists": [{"name": "Artist"}],
                    "albums": [
                        {"id": 201, "title": "Album One"},
                        {"id": 202, "title": "Other"},
                    ],
                    "duration_ms": 123,
                    "available": True,
                    "isrc": "ISRC1",
                },
            ]}),
        ])
        tracks = self.client(transport).get_tracks(["101:202", "999:888", "102"])

        self.assertEqual(transport.requests[0]["form"], [
            ("track-ids", "101:202"),
            ("track-ids", "999:888"),
            ("track-ids", "102"),
        ])
        first, missing_composite, missing_numeric = tracks
        self.assertEqual(first, Track(
            track_id="101:202",
            title="Song",
            artists=("Artist",),
            album="Other",
            album_id="202",
            duration_ms=123,
            available=True,
            isrc="ISRC1",
        ))
        self.assertEqual(missing_composite.track_id, "999:888")
        self.assertEqual(missing_composite.title, "")
        self.assertFalse(missing_composite.available)
        self.assertEqual(missing_numeric.track_id, "102")
        self.assertEqual(missing_numeric.title, "")
        self.assertFalse(missing_numeric.available)

    def test_get_albums_validates_ids_chunks_over_100_preserves_order_and_unavailable_placeholders(self):
        first_chunk = [
            {
                "id": number,
                "title": f"Album {number}",
                "artists": [{"name": "Artist"}],
                "year": 2020,
                "track_count": 12,
            }
            for number in range(1, 101)
        ]
        transport = FakeTransport([
            json_response({"result": first_chunk}),
            json_response({"result": [
                {
                    "id": 101,
                    "title": "Album 101",
                    "artists": [{"name": "Artist"}],
                    "year": 2021,
                    "track_count": 8,
                }
            ]}),
        ])
        requested = [str(number) for number in range(1, 102)] + ["1"]
        albums = self.client(transport).get_albums(requested)

        self.assertEqual([album.album_id for album in albums], [str(number) for number in range(1, 102)])
        self.assertEqual(albums[0], Album(
            album_id="1",
            title="Album 1",
            artists=("Artist",),
            year=2020,
            track_count=12,
            available=True,
        ))
        self.assertEqual(albums[-1].album_id, "101")
        self.assertEqual(len(transport.requests), 2)
        self.assertEqual(transport.requests[0]["method"], "POST")
        self.assertTrue(transport.requests[0]["url"].endswith("/albums"))
        self.assertEqual(len([item for item in transport.requests[0]["form"] if item[0] == "album-ids"]), 100)
        self.assertIn(("album-ids", "101"), transport.requests[1]["form"])
        for invalid in ([], "1", ["0"], ["abc"], ["1:2"], ["  "]):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.client(FakeTransport([])).get_albums(invalid)

        partial_transport = FakeTransport([
            json_response({"result": [
                {
                    "id": 10,
                    "title": "Present",
                    "artists": [{"name": "Artist"}],
                    "year": 1999,
                    "track_count": 5,
                    "available": False,
                },
            ]}),
        ])
        present, missing = self.client(partial_transport).get_albums(["10", "20"])
        self.assertEqual(present, Album("10", "Present", ("Artist",), 1999, 5, False))
        self.assertEqual(missing, Album("20", "", (), None, None, False))

    def test_get_tracks_and_albums_reject_malformed_responses_and_chunk_failure_returns_no_partial_results(self):
        for method, args, response in (
            ("get_tracks", (["101"],), json_response({"result": {"tracks": []}})),
            ("get_tracks", (["101"],), json_response({"result": ["bad"]})),
            ("get_albums", (["10"],), json_response({"result": {"albums": []}})),
            ("get_albums", (["10"],), json_response({"result": [{"title": "No Id"}]})),
        ):
            with self.subTest(method=method, response=response.body[:30]):
                transport = FakeTransport([response])
                with self.assertRaises(YandexProtocolError):
                    getattr(self.client(transport), method)(*args)

        ids = [str(number) for number in range(1, 102)]
        for method, payload, second_form_key in (
            ("get_tracks", {"result": [{"id": number, "title": "T"} for number in range(1, 101)]}, "track-ids"),
            ("get_albums", {"result": [{"id": number, "title": "A"} for number in range(1, 101)]}, "album-ids"),
        ):
            with self.subTest(method=method):
                transport = FakeTransport([
                    json_response(payload),
                    HttpResponse(500, {}, b"{}"),
                ])
                with self.assertRaises(YandexUnavailableError):
                    getattr(self.client(transport, max_retries=0), method)(ids)
                self.assertEqual(len(transport.requests), 2)
                self.assertIn((second_form_key, "101"), transport.requests[1]["form"])

    def test_playlist_fetch_keeps_existing_playlist_track_contract_using_shared_normalization(self):
        transport = FakeTransport([
            json_response({"result": {
                "title": "Playlist",
                "tracks": [
                    {"id": 101, "album_id": 201},
                    {"id": 102},
                ],
            }}),
            json_response({"result": [
                {
                    "id": 101,
                    "title": "Song",
                    "artists": [{"name": "Artist A"}],
                    "albums": [{"id": 201, "title": "Album One"}],
                    "duration_ms": 5000,
                    "isrc": "ISRC101",
                },
                {
                    "id": 102,
                    "title": "Two",
                    "artists": [{"name": "Artist B"}],
                    "albums": [{"id": 202, "title": "Album Two"}],
                    "duration_ms": 6000,
                },
            ]}),
        ])
        snapshot = self.client(transport).fetch_playlist("lk.contract")

        self.assertEqual(snapshot.tracks[0].track_id, "101:201")
        self.assertEqual(snapshot.tracks[0].position, 0)
        self.assertEqual(snapshot.tracks[0].album, "Album One")
        self.assertEqual(snapshot.tracks[0].album_id, "201")
        self.assertEqual(snapshot.tracks[0].isrc, "ISRC101")
        self.assertEqual(snapshot.tracks[1].track_id, "102:202")
        self.assertEqual(snapshot.tracks[1].position, 1)
        self.assertEqual(snapshot.tracks[1].album_id, "202")
        self.assertEqual(snapshot.tracks[1].artists, ("Artist B",))

    def test_canonical_track_id_derives_composite_from_response_album_when_requested_numeric(self):
        track_transport = FakeTransport([
            json_response({"result": [{
                "id": 101,
                "title": "Numeric Request",
                "artists": [{"name": "A"}],
                "albums": [{"id": 201, "title": "Album"}],
            }]}),
        ])
        tracks = self.client(track_transport).get_tracks(["101"])
        self.assertEqual(tracks[0].track_id, "101:201")
        self.assertEqual(tracks[0].album_id, "201")

        favorite_transport = FakeTransport([
            json_response({"result": [{"id": 301}]}),
            json_response({"result": [{
                "id": 301,
                "title": "Favorite",
                "artists": [{"name": "B"}],
                "albums": [{"id": 401, "title": "Fav Album"}],
            }]}),
        ])
        favorite = self.client(favorite_transport).fetch_favorite_tracks(uid=1)[0]
        self.assertEqual(favorite.track_id, "301:401")
        self.assertEqual(favorite.album_id, "401")


class AccountFavoritesTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()

    def client(self, transport, token="token-secret-value", max_retries=0):
        return YandexMusicClient(
            transport,
            token,
            sleep=self.clock.sleep,
            max_retries=max_retries,
            retry_base_seconds=0.5,
            clock=self.clock.clock,
        )

    def test_account_status_parses_top_level_and_nested_account_shapes_with_expiry_and_service_flag(self):
        token = Token(access_token="token-secret-value", expires_in=3600, obtained_at=100.0)
        transport = FakeTransport([
            json_response({"result": {
                "account": {"uid": 123, "login": " user ", "display_name": "User", "service_available": True},
                "service_available": False,
            }}),
            json_response({"result": {"uid": 456, "login": "", "display_name": "Name"}}),
            json_response({"result": {
                "account": {"uid": 789, "service_available": False},
                "service_available": True,
            }}),
        ])
        client = self.client(transport, token=token)

        nested = client.get_account_status()
        self.assertEqual(nested, AccountStatus(
            authenticated=True,
            uid=123,
            login="user",
            display_name="User",
            service_available=True,
            token_expires_at=3700.0,
        ))
        self.assertEqual(transport.requests[0]["method"], "GET")
        self.assertTrue(transport.requests[0]["url"].endswith("/account/status"))
        self.assertEqual(transport.requests[0]["headers"]["Authorization"], "OAuth token-secret-value")
        self.assertNotIn("token-secret-value", repr(nested))
        self.assertNotIn("token-secret-value", repr(client))

        top_level = client.get_account_status()
        self.assertEqual(top_level.uid, 456)
        self.assertIsNone(top_level.login)
        self.assertEqual(top_level.display_name, "Name")
        self.assertTrue(top_level.service_available)
        self.assertEqual(top_level.token_expires_at, 3700.0)

        outer = client.get_account_status()
        self.assertEqual(outer.uid, 789)
        self.assertFalse(outer.service_available)
        self.assertIsNone(self.client(FakeTransport([json_response({"result": {"account": {"uid": 1}}})])).get_account_status().token_expires_at)

    def test_account_status_requires_uid_and_maps_unauthorized_to_auth_error(self):
        for payload in (
            {"result": {"account": {"login": "user"}}},
            {"result": {"account": []}},
            {"result": {"uid": "abc"}},
            {"result": "bad"},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(YandexProtocolError):
                    self.client(FakeTransport([json_response(payload)])).get_account_status()
        transport = FakeTransport([HttpResponse(401, {}, b"{}"), HttpResponse(200, {}, b"{}")])
        with self.assertRaises(YandexAuthError) as caught:
            self.client(transport, max_retries=2).get_account_status()
        self.assertEqual(len(transport.requests), 1)
        self.assertNotIn("token-secret-value", str(caught.exception))

    def test_fetch_favorite_tracks_resolves_uid_and_parses_list_tracks_and_library_shapes(self):
        list_transport = FakeTransport([
            json_response({"result": [
                {
                    "id": 101,
                    "album_id": 201,
                    "title": "One",
                    "artists": [{"name": "A"}],
                    "albums": [{"id": 201, "title": "Alb1"}],
                    "duration_ms": 1000,
                },
                {
                    "id": 102,
                    "album_id": 202,
                    "title": "Two",
                    "artists": [{"name": "B"}],
                    "albums": [{"id": 202, "title": "Alb2"}],
                },
            ]}),
        ])
        tracks = self.client(list_transport).fetch_favorite_tracks(uid=777)
        self.assertEqual([track.track_id for track in tracks], ["101:201", "102:202"])
        self.assertEqual(tracks[0].title, "One")
        self.assertEqual(tracks[0].album, "Alb1")
        self.assertEqual(tracks[0].artists, ("A",))
        self.assertEqual(tracks[0].duration_ms, 1000)
        self.assertEqual(len(list_transport.requests), 1)
        self.assertTrue(list_transport.requests[0]["url"].endswith("/users/777/likes/tracks"))
        self.assertEqual(list_transport.requests[0]["params"], None)

        short_transport = FakeTransport([
            json_response({"result": {"account": {"uid": 555}}}),
            json_response({"result": {"tracks": [{"id": 301, "album_id": 401}]}}),
            json_response({"result": [{
                "id": 301,
                "title": "Three",
                "artists": [{"name": "C"}],
                "albums": [{"id": 401, "title": "Alb3"}],
            }]}),
        ])
        short_tracks = self.client(short_transport).fetch_favorite_tracks()
        self.assertEqual([track.track_id for track in short_tracks], ["301:401"])
        self.assertEqual(short_tracks[0].title, "Three")
        self.assertEqual(len(short_transport.requests), 3)
        self.assertTrue(short_transport.requests[0]["url"].endswith("/account/status"))
        self.assertTrue(short_transport.requests[1]["url"].endswith("/users/555/likes/tracks"))
        self.assertTrue(short_transport.requests[2]["url"].endswith("/tracks"))
        self.assertIn(("track-ids", "301:401"), short_transport.requests[2]["form"])

        library_transport = FakeTransport([
            json_response({"result": {"library": {"tracks": [{
                "id": 401,
                "title": "Library Song",
                "artists": [{"name": "D"}],
                "albums": [{"id": 501, "title": "Lib Album"}],
            }]}}}),
        ])
        library_tracks = self.client(library_transport).fetch_favorite_tracks(uid=888)
        self.assertEqual([track.track_id for track in library_tracks], ["401:501"])
        self.assertEqual(library_tracks[0].album, "Lib Album")
        self.assertEqual(library_tracks[0].artists, ("D",))

    def test_fetch_favorite_tracks_enriches_short_entries_preserves_order_dedups_and_keeps_unavailable(self):
        transport = FakeTransport([
            json_response({"result": [
                {"id": 301, "album_id": 401},
                {"id": 302, "album_id": 402},
                {"id": 301, "album_id": 401},
                {"id": 303, "album_id": 403},
            ]}),
            json_response({"result": [
                {
                    "id": 301,
                    "title": "Three",
                    "artists": [{"name": "C"}],
                    "albums": [{"id": 401, "title": "Alb3"}],
                },
                {
                    "id": 302,
                    "title": "Four",
                    "artists": [{"name": "D"}],
                    "albums": [{"id": 402, "title": "Alb4"}],
                    "available": False,
                },
            ]}),
        ])
        tracks = self.client(transport).fetch_favorite_tracks(uid=999)

        self.assertEqual([track.track_id for track in tracks], ["301:401", "302:402", "303:403"])
        self.assertEqual([track.title for track in tracks], ["Three", "Four", ""])
        self.assertFalse(tracks[1].available)
        self.assertFalse(tracks[2].available)
        self.assertEqual(transport.requests[1]["form"], [
            ("track-ids", "301:401"),
            ("track-ids", "302:402"),
            ("track-ids", "303:403"),
        ])

    def test_fetch_favorite_tracks_rejects_invalid_uid_shape_and_malformed_entries_without_token_leak(self):
        for invalid in (0, -1, "123", True):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.client(FakeTransport([])).fetch_favorite_tracks(uid=invalid)
        for payload in (
            {"result": "bad"},
            {"result": {"tracks": "bad"}},
            {"result": {"library": {"tracks": "bad"}}},
            {"result": ["bad"]},
            {"result": [{"title": "No Id"}]},
            {"result": [{"id": 301, "album_id": "bad id"}]},
            {"result": [{"id": 301, "album_id": True}]},
            {"result": [{"id": 301, "album_id": 0}]},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(YandexProtocolError):
                    self.client(FakeTransport([json_response(payload)])).fetch_favorite_tracks(uid=1)
        transport = FakeTransport([HttpResponse(401, {}, b"{}")])
        with self.assertRaises(YandexAuthError) as caught:
            self.client(transport, max_retries=2).fetch_favorite_tracks(uid=1)
        self.assertEqual(len(transport.requests), 1)
        self.assertNotIn("token-secret-value", str(caught.exception))

    def test_track_and_album_response_ids_reject_malformed_values(self):
        for method, args, payload in (
            ("get_tracks", (["101"],), {"result": [{"id": "abc"}]}),
            ("get_tracks", (["101"],), {"result": [{"id": True}]}),
            ("get_albums", (["10"],), {"result": [{"id": "abc"}]}),
            ("get_albums", (["10"],), {"result": [{"id": True}]}),
        ):
            with self.subTest(method=method, payload=payload):
                with self.assertRaises(YandexProtocolError):
                    getattr(self.client(FakeTransport([json_response(payload)])), method)(*args)


class YandexMusicClientTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()

    def client(self, transport, max_retries=2):
        return YandexMusicClient(
            transport,
            "token-secret-value",
            sleep=self.clock.sleep,
            max_retries=max_retries,
            retry_base_seconds=0.5,
            clock=self.clock.clock,
        )

    def test_fetches_playlist_and_normalizes_track_metadata(self):
        transport = FakeTransport([
            json_response({
                "result": {
                    "title": "My Playlist",
                    "tracks": [
                        {"id": 101, "album_id": 201},
                        {"id": 102, "album_id": 202},
                    ],
                }
            }),
            json_response({
                "result": [
                    {
                        "id": 101,
                        "title": "Song A",
                        "artists": [{"name": "Artist A"}, {"name": "Artist B"}],
                        "albums": [{"id": 201, "title": "Album A"}],
                        "duration_ms": 200000,
                        "available": True,
                        "isrc": "ISRC1",
                    },
                    {
                        "id": 102,
                        "title": "Song B",
                        "artists": [{"name": "Artist C"}],
                        "albums": [],
                        "duration_ms": 180000,
                        "available": False,
                    },
                ]
            }),
        ])
        snapshot = self.client(transport).fetch_playlist("lk.test-playlist")

        self.assertEqual(snapshot.playlist_uuid, "lk.test-playlist")
        self.assertEqual(snapshot.title, "My Playlist")
        self.assertEqual(len(snapshot.tracks), 2)
        first = snapshot.tracks[0]
        self.assertEqual(first.track_id, "101:201")
        self.assertEqual(first.position, 0)
        self.assertEqual(first.title, "Song A")
        self.assertEqual(first.artists, ("Artist A", "Artist B"))
        self.assertEqual(first.album, "Album A")
        self.assertEqual(first.duration_ms, 200000)
        self.assertEqual(first.album_id, "201")
        self.assertTrue(first.available)
        self.assertEqual(first.isrc, "ISRC1")
        second = snapshot.tracks[1]
        self.assertEqual(second.track_id, "102:202")
        self.assertFalse(second.available)
        self.assertEqual(second.album, None)

        playlist_request = transport.requests[0]
        self.assertEqual(playlist_request["method"], "GET")
        self.assertTrue(playlist_request["url"].endswith("/playlist/lk.test-playlist"))
        self.assertEqual(playlist_request["headers"]["Authorization"], "OAuth token-secret-value")
        self.assertEqual(playlist_request["headers"]["X-Yandex-Music-Client"], "YandexMusicAndroid/24023621")
        tracks_request = transport.requests[1]
        self.assertEqual(tracks_request["method"], "POST")
        self.assertTrue(tracks_request["url"].endswith("/tracks"))
        self.assertIn(("track-ids", "101:201"), tracks_request["form"])
        self.assertIn(("track-ids", "102:202"), tracks_request["form"])
        self.assertNotIn("token-secret-value", repr(snapshot))

    def test_retries_rate_limit_and_server_errors_with_bounded_attempts(self):
        transport = FakeTransport([
            HttpResponse(429, {"Retry-After": "1"}, b"{}"),
            HttpResponse(500, {}, b"{}"),
            json_response({"result": {"title": "Recovered", "tracks": []}}),
        ])
        snapshot = self.client(transport, max_retries=2).fetch_playlist("lk.retry")
        self.assertEqual(snapshot.title, "Recovered")
        self.assertEqual(len(transport.requests), 3)
        self.assertEqual(self.clock.sleeps, [1.0, 1.0])

    def test_auth_error_is_not_retried(self):
        for status in (401, 403):
            with self.subTest(status=status):
                transport = FakeTransport([HttpResponse(status, {}, b'{"error":"unauthorized"}')])
                with self.assertRaises(YandexAuthError) as caught:
                    self.client(transport).fetch_playlist("lk.auth")
                self.assertEqual(len(transport.requests), 1)
                self.assertNotIn("token-secret-value", str(caught.exception))

    def test_exhausted_rate_limit_and_server_retries_are_bounded(self):
        rate_transport = FakeTransport([
            HttpResponse(429, {"Retry-After": "1"}, b"{}"),
            HttpResponse(429, {}, b"{}"),
        ])
        with self.assertRaises(YandexRateLimitError):
            self.client(rate_transport, max_retries=1).fetch_playlist("lk.rate")
        self.assertEqual(len(rate_transport.requests), 2)

        server_transport = FakeTransport([
            HttpResponse(500, {}, b"{}"),
            HttpResponse(502, {}, b"{}"),
        ])
        with self.assertRaises(YandexUnavailableError):
            self.client(server_transport, max_retries=1).fetch_playlist("lk.server")
        self.assertEqual(len(server_transport.requests), 2)

    def test_invalid_non_positive_and_past_retry_after_fall_back_to_backoff(self):
        transport = FakeTransport([
            HttpResponse(429, {"Retry-After": "0"}, b"{}"),
            HttpResponse(429, {"Retry-After": "-5"}, b"{}"),
            HttpResponse(429, {"Retry-After": "Thu, 01 Jan 1970 00:00:00 GMT"}, b"{}"),
            HttpResponse(500, {"Retry-After": "invalid"}, b"{}"),
            json_response({"result": {"title": "Recovered", "tracks": []}}),
        ])
        snapshot = self.client(transport, max_retries=4).fetch_playlist("lk.fallback")
        self.assertEqual(snapshot.title, "Recovered")
        self.assertEqual(self.clock.sleeps, [0.5, 1.0, 2.0, 4.0])

    def test_retry_after_http_date_with_timezone_offset_uses_utc_delta(self):
        transport = FakeTransport([
            HttpResponse(429, {"Retry-After": "Thu, 01 Jan 1970 01:00:10 +0100"}, b"{}"),
            json_response({"result": {"title": "Recovered", "tracks": []}}),
        ])
        snapshot = self.client(transport, max_retries=1).fetch_playlist("lk.tz")
        self.assertEqual(snapshot.title, "Recovered")
        self.assertEqual(self.clock.sleeps, [10.0])

    def test_retry_after_header_is_capped(self):
        transport = FakeTransport([
            HttpResponse(429, {"Retry-After": "999999"}, b"{}"),
            json_response({"result": {"title": "Recovered", "tracks": []}}),
        ])
        snapshot = self.client(transport, max_retries=1).fetch_playlist("lk.cap")
        self.assertEqual(snapshot.title, "Recovered")
        self.assertEqual(self.clock.sleeps, [MAX_RETRY_AFTER])
        self.assertEqual(MAX_RETRY_AFTER, 86400.0)

    def test_retry_after_http_date_uses_clock_and_5xx_honors_header(self):
        transport = FakeTransport([
            HttpResponse(429, {"Retry-After": "Thu, 01 Jan 1970 00:00:05 GMT"}, b"{}"),
            HttpResponse(500, {"Retry-After": "7"}, b"{}"),
            json_response({"result": {"title": "Recovered", "tracks": []}}),
        ])
        snapshot = self.client(transport, max_retries=2).fetch_playlist("lk.date")
        self.assertEqual(snapshot.title, "Recovered")
        self.assertEqual(self.clock.sleeps, [5.0, 7.0])

    def test_exhausted_retry_errors_expose_retry_after_and_auth_not_retried(self):
        rate_transport = FakeTransport([HttpResponse(429, {"Retry-After": "4"}, b"{}")])
        with self.assertRaises(YandexRateLimitError) as rate:
            self.client(rate_transport, max_retries=0).fetch_playlist("lk.rate-meta")
        self.assertEqual(rate.exception.retry_after, 4.0)

        unavailable_transport = FakeTransport([HttpResponse(503, {"Retry-After": "6"}, b"{}")])
        with self.assertRaises(YandexUnavailableError) as unavailable:
            self.client(unavailable_transport, max_retries=0).fetch_playlist("lk.unavailable-meta")
        self.assertEqual(unavailable.exception.retry_after, 6.0)

        not_found = FakeTransport([HttpResponse(404, {}, b"{}")])
        with self.assertRaises(YandexMusicError):
            self.client(not_found, max_retries=2).fetch_playlist("lk.missing")
        self.assertEqual(len(not_found.requests), 1)

    def test_malformed_json_raises_protocol_error(self):
        transport = FakeTransport([HttpResponse(200, {}, b"not-json")])
        with self.assertRaises(YandexProtocolError):
            self.client(transport).fetch_playlist("lk.bad")

    def test_download_track_selects_best_non_preview_option_and_resolves_direct_url(self):
        info = [
            {"codec": "mp3", "bitrate_in_kbps": 128, "preview": False, "download_info_url": "https://storage.mds.yandex.net/128"},
            {"codec": "aac", "bitrate_in_kbps": 256, "preview": False, "download_info_url": "https://storage.mds.yandex.net/aac"},
            {"codec": "mp3", "bitrate_in_kbps": 320, "preview": True, "download_info_url": "https://storage.mds.yandex.net/preview"},
            {"codec": "mp3", "bitrate_in_kbps": 320, "preview": False, "download_info_url": "https://storage.mds.yandex.net/320"},
        ]
        xml = (
            b"<download-info><host>music.yandex.net</host><path>/get/path/file.mp3</path>"
            b"<ts>12345</ts><s>signed</s></download-info>"
        )
        transport = FakeTransport([
            json_response({"result": info}),
            HttpResponse(200, {"Content-Type": "application/xml"}, xml),
            HttpResponse(200, {"Content-Type": "audio/mpeg"}, b"ID3-music-bytes"),
        ])
        payload = self.client(transport).download_track("101:201")

        expected_sign = hashlib.md5(
            ("XGRlBW9FXlekgbPrRHuSiA" + "get/path/file.mp3" + "signed").encode("utf-8"),
            usedforsecurity=False,
        ).hexdigest()
        expected_url = f"https://music.yandex.net/get-mp3/{expected_sign}/12345/get/path/file.mp3"
        self.assertEqual(payload.data, b"ID3-music-bytes")
        self.assertEqual(payload.extension, ".mp3")
        self.assertEqual(payload.quality_label, "mp3_320")
        self.assertEqual(payload.source_url, "https://music.yandex.ru/track/101")
        self.assertEqual(transport.requests[0]["url"], "https://api.music.yandex.net/tracks/101:201/download-info")
        self.assertEqual(transport.requests[1]["url"], "https://storage.mds.yandex.net/320")
        self.assertEqual(transport.requests[2]["url"], expected_url)

    def test_download_info_url_must_be_https_yandex_host_without_userinfo(self):
        bad_urls = [
            "http://storage.mds.yandex.net/320",
            "https://evil.example/320",
            "https://user:pass@storage.mds.yandex.net/320",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                transport = FakeTransport([
                    json_response({
                        "result": [
                            {"codec": "mp3", "bitrate_in_kbps": 320, "preview": False, "download_info_url": url},
                        ]
                    })
                ])
                with self.assertRaises(YandexProtocolError):
                    self.client(transport).download_track("101:201")
                self.assertEqual(len(transport.requests), 1)

    def test_download_xml_rejects_untrusted_host_and_malformed_fields(self):
        xml_bad_host = (
            b"<download-info><host>evil.example</host><path>/get/file.mp3</path>"
            b"<ts>12345</ts><s>signed</s></download-info>"
        )
        xml_missing_fields = b"<download-info><host>music.yandex.net</host><path>/get/file.mp3</path></download-info>"
        xml_oversized = (
            b"<download-info><host>music.yandex.net</host><path>/get/file.mp3</path>"
            b"<ts>12345</ts><s>signed</s></download-info>" + b" " * 1_100_000
        )
        for xml in (xml_bad_host, xml_missing_fields, xml_oversized):
            with self.subTest(xml=xml[:60]):
                transport = FakeTransport([
                    json_response({
                        "result": [
                            {"codec": "mp3", "bitrate_in_kbps": 320, "preview": False, "download_info_url": "https://storage.mds.yandex.net/320"},
                        ]
                    }),
                    HttpResponse(200, {"Content-Type": "application/xml"}, xml),
                ])
                with self.assertRaises(YandexProtocolError):
                    self.client(transport).download_track("101:201")
                self.assertEqual(len(transport.requests), 2)

    def test_cdn_auth_errors_are_unavailable_not_oauth_failure(self):
        option = {"result": [
            {"codec": "mp3", "bitrate_in_kbps": 320, "preview": False, "download_info_url": "https://storage.mds.yandex.net/320"},
        ]}
        xml = (
            b"<download-info><host>music.yandex.net</host><path>/get/path/file.mp3</path>"
            b"<ts>12345</ts><s>signed</s></download-info>"
        )
        for status in (401, 403):
            with self.subTest(target="xml", status=status):
                xml_transport = FakeTransport([
                    json_response(option),
                    HttpResponse(status, {}, b"forbidden"),
                ])
                with self.assertRaises(YandexUnavailableError):
                    self.client(xml_transport).download_track("101:201")
                self.assertEqual(len(xml_transport.requests), 2)
            with self.subTest(target="mp3", status=status):
                mp3_transport = FakeTransport([
                    json_response(option),
                    HttpResponse(200, {"Content-Type": "application/xml"}, xml),
                    HttpResponse(status, {}, b"forbidden"),
                ])
                with self.assertRaises(YandexUnavailableError):
                    self.client(mp3_transport).download_track("101:201")
                self.assertEqual(len(mp3_transport.requests), 3)

    def test_safe_redirect_handler_refuses_cross_host_and_http_redirects(self):
        handler = _SafeRedirectHandler()
        request = urllib.request.Request(
            "https://api.music.yandex.net/tracks",
            headers={"Authorization": "OAuth secret"},
        )
        for target in (
            "https://evil.example/tracks",
            "http://api.music.yandex.net/tracks",
        ):
            with self.subTest(target=target):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    handler.redirect_request(request, None, 302, "Found", {}, target)
                caught.exception.close()

    def test_preview_only_track_is_restricted(self):
        transport = FakeTransport([
            json_response({
                "result": [
                    {"codec": "mp3", "bitrate_in_kbps": 128, "preview": True, "download_info_url": "https://storage.example/preview"},
                ]
            })
        ])
        with self.assertRaises(YandexRestrictedError):
            self.client(transport).download_track("101:201")
        self.assertEqual(len(transport.requests), 1)

    def test_missing_available_download_info_is_restricted(self):
        transport = FakeTransport([json_response({"result": []})])
        with self.assertRaises(YandexRestrictedError):
            self.client(transport).download_track("101:201")


if __name__ == "__main__":
    unittest.main()
