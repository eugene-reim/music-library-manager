import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

OAUTH_BASE_URL = "https://oauth.yandex.ru"
MUSIC_BASE_URL = "https://api.music.yandex.net"
USER_AGENT = "Yandex-Music-API"
MUSIC_CLIENT_HEADER = "YandexMusicAndroid/24023621"
_DOWNLOAD_SIGN_SALT = "XGRlBW9FXlekgbPrRHuSiA"
_TRACK_CHUNK_SIZE = 100
MAX_RETRY_AFTER = 86400.0
MAX_DOWNLOAD_INFO_BYTES = 1_000_000
ALLOWED_DOWNLOAD_HOST_SUFFIXES = ("yandex.net", "yandex.ru", "yandex.com")


class YandexMusicError(Exception):
    pass


class YandexAuthError(YandexMusicError):
    pass


class YandexRateLimitError(YandexMusicError):
    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class YandexUnavailableError(YandexMusicError):
    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class YandexRestrictedError(YandexMusicError):
    pass


class YandexProtocolError(YandexMusicError):
    pass


@dataclass
class HttpResponse:
    status: int
    headers: Dict[str, str]
    body: bytes


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(newurl)
        if (
            new.scheme.lower() != "https"
            or old.scheme.lower() != "https"
            or new.netloc.lower() != old.netloc.lower()
        ):
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                "unsafe redirect refused",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class UrllibTransport:
    def __init__(self):
        self._opener = urllib.request.build_opener(_SafeRedirectHandler())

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
            with self._opener.open(request, timeout=timeout) as response:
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

    @property
    def expires_at(self) -> Optional[float]:
        if self.expires_in is None or self.expires_in <= 0:
            return None
        return float(self.obtained_at) + float(self.expires_in)

    def is_expired(self, now: Optional[float] = None) -> bool:
        expires_at = self.expires_at
        if expires_at is None:
            return False
        return (time.time() if now is None else float(now)) >= expires_at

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
    missing_parents = []
    parent = path.parent
    while not parent.exists():
        missing_parents.append(parent)
        if parent.parent == parent:
            break
        parent = parent.parent
    for directory in reversed(missing_parents):
        directory.mkdir(mode=0o700, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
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
        file_stat = path.stat()
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise YandexAuthError("Yandex token file not found") from None
    except OSError:
        raise YandexAuthError("Yandex token file is not readable") from None
    if os.name == "posix" and stat.S_IMODE(file_stat.st_mode) & 0o077:
        raise YandexAuthError("Yandex token file permissions are too broad")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise YandexAuthError("Yandex token file is invalid") from None
    if not isinstance(data, dict):
        raise YandexAuthError("Yandex token file is invalid")
    return Token.from_dict(data)


def mask_secret(value: Optional[str]) -> str:
    if value is None:
        return ""
    text = str(value)
    return "***" if text.strip() else ""


def redact_secrets(text: str, secrets: Sequence[str]) -> str:
    result = str(text)
    for secret in sorted(
        {str(value) for value in secrets if value is not None and str(value)},
        key=len,
        reverse=True,
    ):
        result = result.replace(secret, "***")
    return result


def load_token(
    source: Optional[Union[str, Path]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Token:
    if source is not None:
        return load_token_file(source)
    values = os.environ if env is None else env
    token_file = values.get("YANDEX_MUSIC_TOKEN_FILE")
    if isinstance(token_file, str) and token_file.strip():
        return load_token_file(token_file.strip())
    access_token = values.get("YANDEX_MUSIC_ACCESS_TOKEN")
    if isinstance(access_token, str) and access_token.strip():
        return Token(access_token=access_token.strip())
    raise YandexAuthError("Yandex Music token source is not configured")


def _parse_json(response: HttpResponse, context: str) -> Any:
    try:
        return json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise YandexProtocolError(f"invalid JSON in {context} response") from None


def _parse_retry_after(
    headers: Dict[str, str],
    now: Optional[Callable[[], float]] = None,
) -> Optional[float]:
    value = None
    for key, raw in (headers or {}).items():
        if str(key).lower() == "retry-after":
            value = raw
            break
    if value is None:
        return None
    try:
        delay = float(value)
        if not math.isfinite(delay) or delay <= 0:
            return None
        return min(MAX_RETRY_AFTER, delay)
    except (TypeError, ValueError):
        pass
    try:
        parsed = parsedate_to_datetime(str(value))
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    current = (time.time if now is None else now)()
    delay = parsed.timestamp() - float(current)
    if delay <= 0:
        return None
    return min(MAX_RETRY_AFTER, delay)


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

    def __repr__(self) -> str:
        secret = "***" if self.client_secret else None
        return (
            f"YandexOAuthClient(base_url={self.base_url!r}, client_id={self.client_id!r}, "
            f"client_secret={secret!r})"
        )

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
                return YandexRateLimitError("slow_down")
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
            try:
                token = self.poll_device_token(code.device_code)
            except YandexRateLimitError as error:
                if str(error) != "slow_down":
                    raise
                interval += 5.0
                if self._clock() >= deadline:
                    raise YandexAuthError("OAuth device authorization timed out") from None
                self._sleep(interval)
                continue
            if token is not None:
                return token
            if self._clock() >= deadline:
                raise YandexAuthError("OAuth device authorization timed out")
            self._sleep(interval)


class YandexMusicClient:
    def __init__(
        self,
        transport: UrllibTransport,
        token: Union[str, Token],
        base_url: str = MUSIC_BASE_URL,
        *,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 2,
        retry_base_seconds: float = 0.5,
        timeout: float = 30,
        clock: Callable[[], float] = time.time,
    ):
        token_value = token.access_token if isinstance(token, Token) else str(token or "")
        if not token_value:
            raise ValueError("Yandex Music token is required")
        self._token = token_value
        self._token_expires_at = token.expires_at if isinstance(token, Token) else None
        self.transport = transport
        self.base_url = base_url.rstrip("/")
        self._sleep = sleep
        self._clock = clock
        self.max_retries = max(0, int(max_retries))
        self.retry_base_seconds = max(0.0, float(retry_base_seconds))
        self.timeout = timeout

    def __repr__(self) -> str:
        return (
            f"YandexMusicClient(base_url={self.base_url!r}, token='***', "
            f"max_retries={self.max_retries})"
        )

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"OAuth {self._token}",
            "X-Yandex-Music-Client": MUSIC_CLIENT_HEADER,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }

    def _request_raw(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Union[Dict[str, Any], Sequence[Tuple[str, Any]]]] = None,
        form: Optional[Union[Dict[str, Any], Sequence[Tuple[str, Any]]]] = None,
        auth_required: bool = True,
    ) -> HttpResponse:
        last_exception: Optional[YandexMusicError] = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self.transport.request(
                    method,
                    url,
                    headers=headers or self._headers(),
                    params=params,
                    form=form,
                    timeout=self.timeout,
                )
            except YandexUnavailableError as error:
                last_exception = error
                if attempt < self.max_retries:
                    self._sleep(self.retry_base_seconds * (2 ** attempt))
                    continue
                raise
            status = response.status
            if status in (401, 403):
                if auth_required:
                    raise YandexAuthError("Yandex Music authorization failed or token expired")
                raise YandexUnavailableError("Yandex download link rejected")
            if status == 429:
                retry_after = _parse_retry_after(response.headers, self._clock)
                if attempt < self.max_retries:
                    delay = retry_after if retry_after is not None else self.retry_base_seconds * (2 ** attempt)
                    self._sleep(delay)
                    continue
                raise YandexRateLimitError("Yandex Music rate limit exceeded", retry_after)
            if 500 <= status < 600:
                retry_after = _parse_retry_after(response.headers, self._clock)
                last_exception = YandexUnavailableError(
                    f"Yandex Music service unavailable ({status})",
                    retry_after=retry_after,
                )
                if attempt < self.max_retries:
                    delay = retry_after if retry_after is not None else self.retry_base_seconds * (2 ** attempt)
                    self._sleep(delay)
                    continue
                raise last_exception
            if status == 404:
                raise YandexMusicError("Yandex Music resource not found")
            if not 200 <= status < 300:
                raise YandexMusicError(f"Yandex Music request failed with status {status}")
            return response
        if last_exception is not None:
            raise last_exception
        raise YandexUnavailableError("Yandex Music request failed")

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Union[Dict[str, Any], Sequence[Tuple[str, Any]]]] = None,
        form: Optional[Union[Dict[str, Any], Sequence[Tuple[str, Any]]]] = None,
    ) -> Any:
        response = self._request_raw(
            method,
            f"{self.base_url}{path}",
            params=params,
            form=form,
        )
        data = _parse_json(response, "Yandex Music")
        if isinstance(data, dict):
            if data.get("result") is None and data.get("error") is not None:
                error = data.get("error")
                if isinstance(error, dict):
                    name = error.get("name") or error.get("message") or "api_error"
                else:
                    name = error
                text = str(name)[:80]
                raise YandexMusicError(f"Yandex Music API error: {text}")
            if "result" in data:
                return data["result"]
        return data

    def fetch_playlist(self, playlist_uuid: str) -> "PlaylistSnapshot":
        if not playlist_uuid:
            raise ValueError("playlist_uuid is required")
        encoded_uuid = urllib.parse.quote(str(playlist_uuid), safe=".:_-")
        data = self._request_json("GET", f"/playlist/{encoded_uuid}")
        if not isinstance(data, dict):
            raise YandexProtocolError("invalid playlist response")
        raw_tracks = data.get("tracks")
        if raw_tracks is None:
            raw_tracks = []
        if not isinstance(raw_tracks, list):
            raise YandexProtocolError("invalid playlist tracks response")
        shorts: List[Dict[str, Any]] = []
        keys: List[str] = []
        seen_keys = set()
        for raw in raw_tracks:
            if not isinstance(raw, dict) or raw.get("id") is None:
                raise YandexProtocolError("invalid playlist track entry")
            short = dict(raw)
            numeric_id = str(short["id"])
            album_id = short.get("album_id", short.get("albumId"))
            track_key = f"{numeric_id}:{album_id}" if album_id not in (None, "") else numeric_id
            short["_track_key"] = track_key
            short["_numeric_id"] = numeric_id
            short["_album_id"] = str(album_id) if album_id not in (None, "") else None
            shorts.append(short)
            if track_key not in seen_keys:
                seen_keys.add(track_key)
                keys.append(track_key)

        full_tracks = self._fetch_full_tracks_by_numeric(keys, lenient=True, with_positions=True)
        normalized_tracks = []
        for position, short in enumerate(shorts):
            key = short["_track_key"]
            numeric_id = short["_numeric_id"]
            nested = short.get("track") if isinstance(short.get("track"), dict) else None
            full = nested or full_tracks.get(numeric_id)
            track = _normalize_track(full, key, short.get("_album_id"))
            normalized_tracks.append(
                PlaylistTrack(
                    track_id=track.track_id,
                    position=position,
                    title=track.title,
                    artists=track.artists,
                    album=track.album,
                    duration_ms=track.duration_ms,
                    album_id=track.album_id,
                    available=track.available,
                    isrc=track.isrc,
                )
            )
        title_value = data.get("title")
        return PlaylistSnapshot(
            playlist_uuid=str(playlist_uuid),
            title=str(title_value) if title_value is not None else None,
            tracks=normalized_tracks,
        )

    def _fetch_full_tracks_by_numeric(
        self,
        keys: Sequence[str],
        *,
        lenient: bool = False,
        with_positions: bool = False,
    ) -> Dict[str, Dict[str, Any]]:
        full_tracks: Dict[str, Dict[str, Any]] = {}
        for start in range(0, len(keys), _TRACK_CHUNK_SIZE):
            chunk = keys[start:start + _TRACK_CHUNK_SIZE]
            form = [("track-ids", key) for key in chunk]
            if with_positions:
                form.append(("with-positions", "True"))
            result = self._request_json("POST", "/tracks", form=form)
            if not isinstance(result, list):
                raise YandexProtocolError("invalid tracks response")
            for item in result:
                if not isinstance(item, dict):
                    if lenient:
                        continue
                    raise YandexProtocolError("invalid track item")
                numeric_id = _response_positive_id(item.get("id"))
                if numeric_id is None:
                    if lenient:
                        continue
                    raise YandexProtocolError("invalid track item")
                full_tracks[numeric_id] = item
        return full_tracks

    def get_tracks(self, track_ids: Sequence[str]) -> List["Track"]:
        keys = _validate_track_ids(track_ids)
        tracks: List[Track] = []
        for start in range(0, len(keys), _TRACK_CHUNK_SIZE):
            chunk = keys[start:start + _TRACK_CHUNK_SIZE]
            full_tracks = self._fetch_full_tracks_by_numeric(chunk, lenient=False)
            for key in chunk:
                numeric_id, album_id = _split_track_key(key)
                full = full_tracks.get(numeric_id)
                tracks.append(_normalize_track(full, key, album_id))
        return tracks

    def get_account_status(self) -> "AccountStatus":
        data = self._request_json("GET", "/account/status")
        if not isinstance(data, dict):
            raise YandexProtocolError("invalid account status response")
        if "account" in data:
            account = data.get("account")
            if not isinstance(account, dict):
                raise YandexProtocolError("invalid account status response")
        else:
            account = data
        uid = _positive_int(account.get("uid"))
        if uid is None:
            raise YandexProtocolError("account status has no uid")
        login_value = account.get("login")
        login = str(login_value).strip() if isinstance(login_value, str) and login_value.strip() else None
        display_value = account.get("display_name")
        display_name = (
            str(display_value).strip()
            if isinstance(display_value, str) and display_value.strip()
            else None
        )
        service_available = True
        if isinstance(account.get("service_available"), bool):
            service_available = account["service_available"]
        elif isinstance(data.get("service_available"), bool):
            service_available = data["service_available"]
        return AccountStatus(
            authenticated=True,
            uid=uid,
            login=login,
            display_name=display_name,
            service_available=service_available,
            token_expires_at=self._token_expires_at,
        )

    def fetch_favorite_tracks(self, uid: Optional[int] = None) -> List["Track"]:
        if uid is None:
            uid = self.get_account_status().uid
        elif isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
            raise ValueError("uid must be a positive integer")
        encoded_uid = urllib.parse.quote(str(uid), safe="")
        data = self._request_json("GET", f"/users/{encoded_uid}/likes/tracks")
        entries = _favorite_entries(data)
        ordered: List[Tuple[str, Optional[Track]]] = []
        seen = set()
        missing_keys: List[str] = []
        for entry in entries:
            key, full, album_id = _favorite_entry(entry)
            if key in seen:
                continue
            seen.add(key)
            if full is not None:
                ordered.append((key, _normalize_track(full, key, album_id)))
            else:
                ordered.append((key, None))
                missing_keys.append(key)
        enriched: Dict[str, Track] = {}
        if missing_keys:
            enriched = dict(zip(missing_keys, self.get_tracks(missing_keys)))
        return [track if track is not None else enriched.get(key, _normalize_track(None, key)) for key, track in ordered]

    def get_albums(self, album_ids: Sequence[str]) -> List["Album"]:
        keys = _validate_album_ids(album_ids)
        albums: List[Album] = []
        for start in range(0, len(keys), _TRACK_CHUNK_SIZE):
            chunk = keys[start:start + _TRACK_CHUNK_SIZE]
            form = [("album-ids", album_id) for album_id in chunk]
            result = self._request_json("POST", "/albums", form=form)
            if not isinstance(result, list):
                raise YandexProtocolError("invalid albums response")
            by_id: Dict[str, Dict[str, Any]] = {}
            for item in result:
                if not isinstance(item, dict):
                    raise YandexProtocolError("invalid album item")
                album_key = _response_positive_id(item.get("id"))
                if album_key is None:
                    raise YandexProtocolError("invalid album item")
                by_id[album_key] = item
            for album_id in chunk:
                raw = by_id.get(album_id)
                if raw is None:
                    albums.append(Album(album_id, "", (), None, None, False))
                    continue
                title_value = raw.get("title")
                title = str(title_value) if title_value is not None else ""
                artists = tuple(
                    str(artist["name"])
                    for artist in (raw.get("artists") or [])
                    if isinstance(artist, dict) and artist.get("name")
                )
                year = _positive_int(raw.get("year"))
                track_count = _positive_int(_first_value(raw, "track_count", "trackCount"))
                available = raw.get("available") is not False
                albums.append(Album(album_id, title, artists, year, track_count, available))
        return albums

    def get_download_options(self, track_id: str) -> List["DownloadOption"]:
        encoded_id = urllib.parse.quote(str(track_id), safe=":")
        data = self._request_json("GET", f"/tracks/{encoded_id}/download-info")
        if not isinstance(data, list):
            raise YandexProtocolError("invalid download info response")
        options = []
        for raw in data:
            if not isinstance(raw, dict):
                continue
            codec = str(raw.get("codec") or "").strip().lower()
            bitrate = _positive_int(
                _first_value(raw, "bitrate_in_kbps", "bitrateInKbps", "bitrate")
            )
            url = _first_value(raw, "download_info_url", "downloadInfoUrl")
            if not codec or bitrate is None or not isinstance(url, str) or not url:
                continue
            options.append(
                DownloadOption(
                    codec=codec,
                    bitrate_kbps=bitrate,
                    preview=bool(raw.get("preview", False)),
                    download_info_url=url,
                    direct=bool(raw.get("direct", False)),
                )
            )
        return options

    @staticmethod
    def choose_download_option(options: Sequence["DownloadOption"]) -> "DownloadOption":
        permitted = [
            option
            for option in options
            if option.codec == "mp3" and not option.preview and option.bitrate_kbps > 0
        ]
        if not permitted:
            raise YandexRestrictedError("no permitted non-preview MP3 download option")
        return max(permitted, key=lambda option: option.bitrate_kbps)

    def resolve_direct_url(self, option: "DownloadOption") -> str:
        download_info_url = _validate_download_url(option.download_info_url)
        response = self._request_raw(
            "GET",
            download_info_url,
            headers={"User-Agent": USER_AGENT},
            auth_required=False,
        )
        if len(response.body) > MAX_DOWNLOAD_INFO_BYTES:
            raise YandexProtocolError("download info XML is too large")
        try:
            root = ET.fromstring(response.body)
        except ET.ParseError:
            raise YandexProtocolError("invalid download info XML") from None
        if root.tag != "download-info":
            raise YandexProtocolError("invalid download info XML root")

        def node_text(tag: str) -> str:
            node = root.find(tag)
            if node is None or not node.text or not node.text.strip():
                raise YandexProtocolError(f"download info XML has no {tag}")
            return node.text.strip()

        host = node_text("host").lower()
        path = node_text("path")
        ts = node_text("ts")
        signature_seed = node_text("s")
        if not re.fullmatch(r"[a-z0-9.-]+", host) or host.startswith(".") or host.endswith(".") or ".." in host:
            raise YandexProtocolError("invalid download host")
        if not _host_is_allowed(host):
            raise YandexProtocolError("download host is not allowed")
        if not re.fullmatch(r"\d+", ts):
            raise YandexProtocolError("invalid download timestamp")
        if not re.fullmatch(r"[A-Za-z0-9+/=_-]+", signature_seed):
            raise YandexProtocolError("invalid download signature field")
        if not path.startswith("/") or any(ch.isspace() or ord(ch) < 32 for ch in path):
            raise YandexProtocolError("invalid download path")
        sign_source = _DOWNLOAD_SIGN_SALT + path[1:] + signature_seed
        sign = hashlib.md5(sign_source.encode("utf-8"), usedforsecurity=False).hexdigest()
        direct_url = f"https://{host}/get-mp3/{sign}/{ts}{path}"
        return _validate_download_url(direct_url)

    def download_track(self, track_id: str) -> "DownloadPayload":
        options = self.get_download_options(track_id)
        option = self.choose_download_option(options)
        direct_url = self.resolve_direct_url(option)
        response = self._request_raw(
            "GET",
            direct_url,
            headers={"User-Agent": USER_AGENT},
            auth_required=False,
        )
        if not response.body:
            raise YandexProtocolError("downloaded track is empty")
        numeric_id = str(track_id).split(":", 1)[0]
        return DownloadPayload(
            data=response.body,
            extension=".mp3",
            quality_label=f"mp3_{option.bitrate_kbps}",
            source_url=f"https://music.yandex.ru/track/{numeric_id}",
        )


def _first_value(data: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def _host_is_allowed(host: str) -> bool:
    host = host.lower().rstrip(".")
    return any(
        host == suffix or host.endswith("." + suffix)
        for suffix in ALLOWED_DOWNLOAD_HOST_SUFFIXES
    )


def _validate_download_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(str(url))
    except ValueError:
        raise YandexProtocolError("invalid download URL") from None
    if parsed.scheme.lower() != "https":
        raise YandexProtocolError("download URL must use HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise YandexProtocolError("download URL must not include credentials")
    try:
        port = parsed.port
    except ValueError:
        raise YandexProtocolError("invalid download URL port") from None
    if port not in (None, 443):
        raise YandexProtocolError("unsupported download URL port")
    hostname = (parsed.hostname or "").lower()
    if not hostname or not _host_is_allowed(hostname):
        raise YandexProtocolError("download URL host is not allowed")
    return urllib.parse.urlunsplit(parsed)


def _positive_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _positive_ascii_digits(value: str) -> bool:
    return bool(value) and value.isascii() and value.isdigit() and int(value) > 0


def _response_positive_id(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if _positive_ascii_digits(text):
            return str(int(text))
    return None


def _validate_track_ids(track_ids: Sequence[str]) -> List[str]:
    if isinstance(track_ids, (str, bytes)) or not isinstance(track_ids, Sequence):
        raise ValueError("track_ids must be a non-empty sequence")
    keys: List[str] = []
    seen = set()
    for raw in track_ids:
        if not isinstance(raw, str):
            raise ValueError("invalid track id")
        key = raw.strip()
        if not key or not key.isascii():
            raise ValueError("invalid track id")
        numeric_part, separator, album_part = key.partition(":")
        if not _positive_ascii_digits(numeric_part):
            raise ValueError("invalid track id")
        if separator and (
            not album_part
            or ":" in album_part
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in album_part)
        ):
            raise ValueError("invalid track id")
        normalized = str(int(numeric_part)) + (f":{album_part}" if separator else "")
        if normalized not in seen:
            seen.add(normalized)
            keys.append(normalized)
    if not keys:
        raise ValueError("track_ids is required")
    return keys


def _validate_album_ids(album_ids: Sequence[str]) -> List[str]:
    if isinstance(album_ids, (str, bytes)) or not isinstance(album_ids, Sequence):
        raise ValueError("album_ids must be a non-empty sequence")
    keys: List[str] = []
    seen = set()
    for raw in album_ids:
        if not isinstance(raw, str):
            raise ValueError("invalid album id")
        key = raw.strip()
        if not _positive_ascii_digits(key):
            raise ValueError("invalid album id")
        normalized = str(int(key))
        if normalized not in seen:
            seen.add(normalized)
            keys.append(normalized)
    if not keys:
        raise ValueError("album_ids is required")
    return keys


def _split_track_key(track_key: str) -> Tuple[str, Optional[str]]:
    parts = str(track_key).split(":", 1)
    return parts[0], parts[1] if len(parts) > 1 else None


def _normalize_track(
    full: Optional[Dict[str, Any]],
    track_key: str,
    preferred_album_id: Optional[str] = None,
) -> "Track":
    numeric_id, key_album_id = _split_track_key(track_key)
    target_album_id = preferred_album_id if preferred_album_id is not None else key_album_id
    if not isinstance(full, dict):
        final_album_id = str(target_album_id) if target_album_id is not None else None
        canonical_id = f"{numeric_id}:{final_album_id}" if final_album_id is not None else numeric_id
        return Track(
            track_id=canonical_id,
            title="",
            artists=(),
            album=None,
            album_id=final_album_id,
            duration_ms=None,
            available=False,
            isrc=None,
        )
    title_value = full.get("title")
    title = str(title_value) if title_value is not None else ""
    artists_list = []
    for artist in full.get("artists") or []:
        if isinstance(artist, dict):
            name = artist.get("name")
            if name:
                artists_list.append(str(name))
    if not artists_list and full.get("ugc_artist_name"):
        artists_list.append(str(full["ugc_artist_name"]))
    albums = [item for item in (full.get("albums") or []) if isinstance(item, dict)]
    chosen_album = None
    if target_album_id:
        for item in albums:
            if item.get("id") is not None and str(item.get("id")) == str(target_album_id):
                chosen_album = item
                break
    if chosen_album is None and albums:
        chosen_album = albums[0]
    album = str(chosen_album.get("title")) if chosen_album and chosen_album.get("title") else None
    album_id = str(target_album_id) if target_album_id is not None else None
    if album_id is None:
        for item in albums:
            if item.get("id") is None:
                continue
            album_id = _response_positive_id(item.get("id"))
            if album_id is None:
                raise YandexProtocolError("invalid track album id")
            break
    canonical_id = f"{numeric_id}:{album_id}" if album_id is not None else numeric_id
    duration_ms = _positive_int(_first_value(full, "duration_ms", "durationMs"))
    available = full.get("available") is not False
    isrc_value = full.get("isrc")
    isrc = str(isrc_value) if isrc_value else None
    return Track(
        track_id=canonical_id,
        title=title,
        artists=tuple(artists_list),
        album=album,
        album_id=album_id,
        duration_ms=duration_ms,
        available=available,
        isrc=isrc,
    )


def _favorite_entries(data: Any) -> List[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if "library" in data:
            library = data.get("library")
            if not isinstance(library, dict) or not isinstance(library.get("tracks"), list):
                raise YandexProtocolError("invalid favorite tracks response")
            return library["tracks"]
        if isinstance(data.get("tracks"), list):
            return data["tracks"]
    raise YandexProtocolError("invalid favorite tracks response")


def _favorite_album_id(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise YandexProtocolError("invalid favorite album id")
    if isinstance(value, int):
        if value <= 0:
            raise YandexProtocolError("invalid favorite album id")
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        if not text and value != "":
            raise YandexProtocolError("invalid favorite album id")
        if not _positive_ascii_digits(text):
            raise YandexProtocolError("invalid favorite album id")
        return str(int(text))
    raise YandexProtocolError("invalid favorite album id")


def _favorite_entry(raw: Any) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(raw, dict):
        raise YandexProtocolError("invalid favorite track entry")
    nested = raw.get("track") if isinstance(raw.get("track"), dict) else None
    base = nested or raw
    numeric_id = _response_positive_id(_first_value(raw, "id"))
    if numeric_id is None:
        numeric_id = _response_positive_id(_first_value(base, "id"))
    if numeric_id is None:
        raise YandexProtocolError("invalid favorite track entry")
    album_value = _first_value(raw, "album_id", "albumId")
    if album_value in (None, "") and nested is not None:
        album_value = _first_value(nested, "album_id", "albumId")
    album_id = _favorite_album_id(album_value)
    if album_id is None:
        for item in base.get("albums") or []:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            album_id = _response_positive_id(item.get("id"))
            if album_id is None:
                raise YandexProtocolError("invalid favorite album id")
            break
    key = f"{numeric_id}:{album_id}" if album_id is not None else numeric_id
    looks_full = nested is not None or any(field in raw for field in ("title", "artists", "albums"))
    full = nested if nested is not None else (raw if looks_full else None)
    return key, full, album_id


@dataclass(frozen=True)
class AccountStatus:
    authenticated: bool
    uid: Optional[int]
    login: Optional[str]
    display_name: Optional[str]
    service_available: bool
    token_expires_at: Optional[float]


@dataclass(frozen=True)
class Track:
    track_id: str
    title: str
    artists: Tuple[str, ...]
    album: Optional[str]
    album_id: Optional[str]
    duration_ms: Optional[int]
    available: bool = True
    isrc: Optional[str] = None


@dataclass(frozen=True)
class Album:
    album_id: str
    title: str
    artists: Tuple[str, ...]
    year: Optional[int] = None
    track_count: Optional[int] = None
    available: bool = True


@dataclass(frozen=True)
class PlaylistTrack:
    track_id: str
    position: int
    title: str
    artists: Tuple[str, ...]
    album: Optional[str]
    duration_ms: Optional[int]
    album_id: Optional[str]
    available: bool = True
    isrc: Optional[str] = None


@dataclass
class PlaylistSnapshot:
    playlist_uuid: str
    title: Optional[str]
    tracks: List[PlaylistTrack]


@dataclass(frozen=True)
class DownloadOption:
    codec: str
    bitrate_kbps: int
    preview: bool
    download_info_url: str
    direct: bool = False


@dataclass
class DownloadPayload:
    data: bytes
    extension: str
    quality_label: str
    source_url: str
