import json
import os
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union


OAUTH_BASE_URL = "https://oauth.yandex.ru"
MUSIC_BASE_URL = "https://api.music.yandex.net"
USER_AGENT = "Yandex-Music-API"
MUSIC_CLIENT_HEADER = "YandexMusicAndroid/24023621"


class YandexMusicError(Exception):
    pass


class YandexAuthError(YandexMusicError):
    pass


class YandexRateLimitError(YandexMusicError):
    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class YandexUnavailableError(YandexMusicError):
    pass


class YandexRestrictedError(YandexMusicError):
    pass


class YandexProtocolError(YandexMusicError):
    pass


@dataclass
class HttpResponse:
    status: int
    headers: Dict[str, str]
    body: bytes


class UrllibTransport:
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Union[Dict[str, Any], Sequence[Tuple[str, Any]]]] = None,
        form: Optional[Union[Dict[str, Any], Sequence[Tuple[str, Any]]]] = None,
        timeout: float = 30,
    ) -> HttpResponse:
        if params:
            query = urllib.parse.urlencode(params, doseq=True)
            url = f"{url}?{query}" if "?" not in url else f"{url}&{query}"
        body = None
        request_headers = dict(headers or {})
        if form is not None:
            body = urllib.parse.urlencode(form, doseq=True).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        request = urllib.request.Request(url, data=body, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                response_headers = {key: value for key, value in response.headers.items()}
                return HttpResponse(response.status, response_headers, response.read())
        except urllib.error.HTTPError as error:
            response_headers = {key: value for key, value in error.headers.items()} if error.headers else {}
            return HttpResponse(error.code, response_headers, error.read())
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise YandexUnavailableError("Yandex network request failed") from error


@dataclass
class Token:
    access_token: str = field(repr=False)
    refresh_token: Optional[str] = field(default=None, repr=False)
    expires_in: Optional[int] = None
    token_type: Optional[str] = None
    obtained_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_in": self.expires_in,
            "token_type": self.token_type,
            "obtained_at": self.obtained_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Token":
        access_token = data.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise YandexAuthError("token file has no access token")
        expires_in = data.get("expires_in")
        if expires_in is not None:
            try:
                expires_in = int(expires_in)
            except (TypeError, ValueError):
                raise YandexAuthError("token file has invalid expires_in") from None
        obtained_at = data.get("obtained_at", time.time())
        try:
            obtained_at = float(obtained_at)
        except (TypeError, ValueError):
            obtained_at = time.time()
        refresh_token = data.get("refresh_token")
        token_type = data.get("token_type")
        return cls(
            access_token=access_token,
            refresh_token=refresh_token if isinstance(refresh_token, str) and refresh_token else None,
            expires_in=expires_in,
            token_type=token_type if isinstance(token_type, str) and token_type else None,
            obtained_at=obtained_at,
        )


@dataclass
class DeviceCode:
    device_code: str = field(repr=False)
    user_code: str
    verification_url: str
    expires_in: int
    interval: int


def save_token_file(path: Union[str, Path], token: Token) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    payload = json.dumps(token.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
    fd, temp_name = tempfile.mkstemp(prefix=".yandex-token-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def load_token_file(path: Union[str, Path]) -> Token:
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise YandexAuthError("Yandex token file not found") from None
    except OSError:
        raise YandexAuthError("Yandex token file is not readable") from None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise YandexAuthError("Yandex token file is invalid") from None
    if not isinstance(data, dict):
        raise YandexAuthError("Yandex token file is invalid")
    return Token.from_dict(data)


def _parse_json(response: HttpResponse, context: str) -> Any:
    try:
        return json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise YandexProtocolError(f"invalid JSON in {context} response") from None


def _parse_retry_after(headers: Dict[str, str]) -> Optional[float]:
    value = None
    for key, raw in (headers or {}).items():
        if str(key).lower() == "retry-after":
            value = raw
            break
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


class YandexOAuthClient:
    def __init__(
        self,
        transport: UrllibTransport,
        client_id: str,
        client_secret: Optional[str] = None,
        base_url: str = OAUTH_BASE_URL,
        *,
        device_id: Optional[str] = None,
        device_name: str = "MusicLibraryManager",
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        if not client_id:
            raise ValueError("client_id is required")
        self.transport = transport
        self.client_id = client_id
        self.client_secret = client_secret
        self.base_url = base_url.rstrip("/")
        self.device_id = device_id
        self.device_name = device_name
        self._sleep = sleep
        self._clock = clock

    def _oauth_error(self, response: HttpResponse) -> YandexMusicError:
        error_code = "oauth_error"
        if response.status in (400, 401):
            try:
                data = _parse_json(response, "OAuth")
                if isinstance(data, dict) and isinstance(data.get("error"), str):
                    error_code = data["error"]
            except YandexMusicError:
                pass
            if error_code == "authorization_pending":
                return YandexAuthError("authorization_pending")
            if error_code == "slow_down":
                return YandexRateLimitError("authorization_pending")
            return YandexAuthError(error_code)
        if response.status == 429:
            return YandexRateLimitError("OAuth rate limit exceeded", _parse_retry_after(response.headers))
        if response.status >= 500:
            return YandexUnavailableError("OAuth service unavailable")
        return YandexMusicError(f"OAuth request failed with status {response.status}")

    def request_device_code(self) -> DeviceCode:
        device_id = self.device_id or os.urandom(5).hex()
        response = self.transport.request(
            "POST",
            f"{self.base_url}/device/code",
            form={
                "client_id": self.client_id,
                "device_id": device_id,
                "device_name": self.device_name,
            },
        )
        if response.status != 200:
            raise self._oauth_error(response)
        data = _parse_json(response, "OAuth device code")
        if not isinstance(data, dict):
            raise YandexProtocolError("invalid OAuth device code response")
        try:
            device_code = str(data["device_code"])
            user_code = str(data["user_code"])
            verification_url = str(data["verification_url"])
            expires_in = int(data["expires_in"])
            interval = int(data.get("interval", 5))
        except (KeyError, TypeError, ValueError):
            raise YandexProtocolError("incomplete OAuth device code response") from None
        if not device_code or not user_code or not verification_url or expires_in <= 0 or interval < 0:
            raise YandexProtocolError("invalid OAuth device code response")
        return DeviceCode(device_code, user_code, verification_url, expires_in, interval)

    def poll_device_token(self, device_code: str) -> Optional[Token]:
        form: Dict[str, Any] = {
            "grant_type": "device_code",
            "code": device_code,
            "client_id": self.client_id,
        }
        if self.client_secret:
            form["client_secret"] = self.client_secret
        response = self.transport.request("POST", f"{self.base_url}/token", form=form)
        if response.status == 400:
            error = self._oauth_error(response)
            if isinstance(error, YandexAuthError) and str(error) == "authorization_pending":
                return None
            raise error
        if response.status != 200:
            raise self._oauth_error(response)
        data = _parse_json(response, "OAuth token")
        if not isinstance(data, dict):
            raise YandexProtocolError("invalid OAuth token response")
        access_token = data.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise YandexProtocolError("OAuth token response has no access token")
        expires_in = data.get("expires_in")
        try:
            expires_in = int(expires_in) if expires_in is not None else None
        except (TypeError, ValueError):
            expires_in = None
        refresh_token = data.get("refresh_token")
        token_type = data.get("token_type")
        return Token(
            access_token=access_token,
            refresh_token=refresh_token if isinstance(refresh_token, str) and refresh_token else None,
            expires_in=expires_in,
            token_type=token_type if isinstance(token_type, str) and token_type else None,
        )

    def device_auth(
        self,
        on_code: Callable[[DeviceCode], None],
        *,
        timeout: Optional[float] = None,
        poll_interval: Optional[float] = None,
    ) -> Token:
        code = self.request_device_code()
        on_code(code)
        interval = poll_interval if poll_interval is not None else float(code.interval)
        deadline = self._clock() + (float(timeout) if timeout is not None else float(code.expires_in))
        while True:
            token = self.poll_device_token(code.device_code)
            if token is not None:
                return token
            if self._clock() >= deadline:
                raise YandexAuthError("OAuth device authorization timed out")
            self._sleep(interval)
