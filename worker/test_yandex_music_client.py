import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from yandex_music_client import (
    DeviceCode,
    HttpResponse,
    Token,
    YandexAuthError,
    YandexOAuthClient,
    load_token_file,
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


if __name__ == "__main__":
    unittest.main()
