"""Music streaming services integration: Spotify (PKCE), Apple Music, Amazon Music, and MPRIS2."""

from __future__ import annotations

import base64
import hashlib
import html
import http.client
import http.server
import json
import math
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import locale
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from corners import bounded_output
from .net import _DeadlineWatchdog
from .paths import atomic_write_json, config_dir, read_json_file
from .station import RadioStation, sanitize_text

VALID_PROVIDERS = ("spotify", "apple_music", "amazon_music", "mpris")
VALID_KINDS = ("track", "playlist", "album", "show", "episode", "station", "link")

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"
SPOTIFY_PREFERRED_PORT = 8888
SPOTIFY_REDIRECT_URI = f"http://127.0.0.1:{SPOTIFY_PREFERRED_PORT}/callback"
SPOTIFY_SCOPES = (
    "user-read-playback-state",
    "user-modify-playback-state",
    "user-read-currently-playing",
    "user-read-playback-position",
    "playlist-read-private",
    "user-library-read",
)

APPLE_MUSIC_API_BASE = "https://api.music.apple.com/v1"

_SAFE_SPOTIFY_URI_RE = re.compile(r"^spotify:[a-z]+:[A-Za-z0-9]+$")
_MPRIS_PLAYER_PREFIX = "org.mpris.MediaPlayer2."


def _is_https_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    u = url.strip()
    if not u or len(u) > 1024 or any(c.isspace() or ord(c) < 32 for c in u):
        return False
    try:
        parsed = urllib.parse.urlparse(u)
        _ = parsed.port  # reject malformed ports such as :99999 or :abc
    except ValueError:
        return False
    return parsed.scheme.lower() == "https" and bool(parsed.hostname)


def is_safe_streaming_uri(uri: str) -> bool:
    if not isinstance(uri, str):
        return False
    u = uri.strip()
    if not u or len(u) > 1024:
        return False
    if _SAFE_SPOTIFY_URI_RE.match(u):
        return True
    return _is_https_url(u)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject all HTTP 3xx redirects so authenticated requests never forward tokens."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "Redirect refused for authenticated streaming request",
            headers,
            fp,
        )


_SPOTIFY_WEB_KINDS = frozenset({"track", "album", "playlist", "episode", "show", "artist"})


def _spotify_open_url(uri: str) -> str:
    """Return a canonical https://open.spotify.com/<kind>/<id> URL, or '' if invalid."""
    u = str(uri or "").strip()
    if not u:
        return ""
    if u.startswith("spotify:"):
        parts = u.split(":")
        if (
            len(parts) == 3
            and parts[0] == "spotify"
            and parts[1] in _SPOTIFY_WEB_KINDS
            and re.match(r"^[A-Za-z0-9]{1,64}$", parts[2])
        ):
            return f"https://open.spotify.com/{parts[1]}/{parts[2]}"
        return ""
    if not _is_https_url(u):
        return ""
    try:
        parsed = urllib.parse.urlparse(u)
        if parsed.port is not None:
            return ""
    except ValueError:
        return ""
    if (parsed.hostname or "").lower() != "open.spotify.com":
        return ""
    segs = [s for s in (parsed.path or "").split("/") if s]
    # Support optional locale prefix like /intl-de/track/<id>
    if segs and segs[0].startswith("intl-"):
        segs = segs[1:]
    if len(segs) >= 2 and segs[0] in _SPOTIFY_WEB_KINDS and re.match(r"^[A-Za-z0-9]{1,64}$", segs[1]):
        return f"https://open.spotify.com/{segs[0]}/{segs[1]}"
    return ""


def spotify_uri_to_web_url(uri: str) -> str:
    """Convert a `spotify:<kind>:<id>` URI or open.spotify.com URL into a canonical Spotify web URL."""
    return _spotify_open_url(uri) or "https://open.spotify.com/"


_APPLE_STOREFRONTS = frozenset({
    "us", "gb", "de", "at", "ch", "fr", "es", "it", "nl", "be",
    "pl", "pt", "br", "ca", "au", "nz", "jp", "se", "no", "dk", "fi", "ie",
})


def _default_apple_storefront() -> str:
    try:
        loc = (locale.getlocale()[0] or os.environ.get("LANG") or "").lower()
    except ValueError:
        loc = (os.environ.get("LANG") or "").lower()
    base = re.split(r"[.@]", loc)[0]
    parts = [p for p in re.split(r"[-_]", base) if p]
    if len(parts) >= 2 and parts[1] in _APPLE_STOREFRONTS:
        return parts[1]
    if parts and parts[0] in ("de", "fr", "es", "it", "nl", "pl", "pt"):
        return parts[0]
    return "us"


def _https_request_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 10.0,
    max_bytes: int = 2 * 1024 * 1024,
) -> tuple[int, Any]:
    """Execute an HTTPS-only, no-redirect request with total wall-clock deadline and size cap."""
    if not _is_https_url(url):
        raise ValueError("Only https:// URLs are permitted")
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    timeout_s = max(0.5, float(timeout))
    deadline = time.monotonic() + timeout_s
    watchdog = _DeadlineWatchdog(timeout_s)

    def _remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Streaming HTTP response exceeded deadline")
        return left

    class _DeadlineHTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            self.timeout = _remaining()
            super().connect()
            if self.sock is not None:
                watchdog.watch(self.sock)

    class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, r: urllib.request.Request):
            def _make_conn(host: str, **kw: Any) -> _DeadlineHTTPSConnection:
                kw["timeout"] = _remaining()
                return _DeadlineHTTPSConnection(host, **kw)

            return self.do_open(_make_conn, r)

    opener = urllib.request.build_opener(_NoRedirectHandler(), _DeadlineHTTPSHandler())
    try:
        with opener.open(req, timeout=_remaining()) as resp:
            status = getattr(resp, "status", 200)
            raw_sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
            if raw_sock is not None:
                watchdog.watch(raw_sock)
            chunks: list[bytes] = []
            total = 0
            while True:
                if watchdog.fired or time.monotonic() >= deadline:
                    raise TimeoutError("Streaming HTTP response exceeded deadline")
                if raw_sock is not None:
                    try:
                        raw_sock.settimeout(_remaining())
                    except OSError:
                        pass
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("Streaming HTTP response exceeded maximum allowed size")
                chunks.append(chunk)
            if watchdog.fired:
                raise TimeoutError("Streaming HTTP response exceeded deadline")
            raw = b"".join(chunks)
            if not raw:
                return status, None
            return status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if watchdog.fired:
            raise TimeoutError("Streaming HTTP response exceeded deadline") from None
        err_payload: Any = None
        try:
            raw_err = exc.read(65536)
            if raw_err:
                err_payload = json.loads(raw_err.decode("utf-8", errors="replace"))
        except Exception:
            err_payload = None
        try:
            exc.close()
        except Exception:
            pass
        return exc.code, err_payload
    except (OSError, TimeoutError, ValueError):
        if watchdog.fired:
            raise TimeoutError("Streaming HTTP response exceeded deadline") from None
        raise
    finally:
        watchdog.cancel()


def _open_external_url(url: str) -> bool:
    """Open an https:// or spotify: URI using xdg-open without shell=True."""
    if not is_safe_streaming_uri(url):
        return False
    try:
        subprocess.Popen(
            ["xdg-open", url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError:
        return False


@dataclass(frozen=True)
class StreamingItem:
    id: str
    provider: str
    kind: str
    title: str
    subtitle: str = ""
    artwork_url: str = ""
    uri: str = ""
    duration_sec: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "provider": self.provider,
            "kind": self.kind,
            "title": self.title,
            "subtitle": self.subtitle,
            "artwork_url": self.artwork_url,
            "uri": self.uri,
            "duration_sec": int(max(0, self.duration_sec)),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> StreamingItem | None:
        if not isinstance(raw, dict):
            return None
        item_id = sanitize_text(raw.get("id") or "", 160)
        provider = str(raw.get("provider") or "").strip().lower()
        kind = str(raw.get("kind") or "track").strip().lower()
        title = sanitize_text(raw.get("title") or "", 200)
        uri = str(raw.get("uri") or "").strip()
        if not item_id or provider not in VALID_PROVIDERS or not title:
            return None
        if kind not in VALID_KINDS:
            kind = "track"
        if uri and not is_safe_streaming_uri(uri):
            return None
        art = str(raw.get("artwork_url") or "").strip()
        if art and not _is_https_url(art):
            art = ""
        dur_raw = raw.get("duration_sec", 0)
        dur = int(dur_raw) if isinstance(dur_raw, int) and not isinstance(dur_raw, bool) and dur_raw >= 0 else 0
        return cls(
            id=item_id,
            provider=provider,
            kind=kind,
            title=title,
            subtitle=sanitize_text(raw.get("subtitle") or "", 200),
            artwork_url=art,
            uri=uri,
            duration_sec=dur,
        )


def streaming_placeholder_station(item: StreamingItem) -> RadioStation:
    """Create a valid RadioStation placeholder so streaming items work with ScheduleStore."""
    url = item.uri if _is_https_url(item.uri) else "https://open.spotify.com/"
    return RadioStation(
        uuid=f"streaming:{item.provider}:{item.id}",
        name=item.title,
        stream_url=url,
        country=item.provider.replace("_", " ").title(),
        tags=[item.provider, item.kind],
    )


class StreamingFavoritesStore:
    """Persistent favorites store for streaming items (streaming_favorites.json)."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (config_dir() / "streaming_favorites.json")
        self._items: list[StreamingItem] = []
        self.load()

    @property
    def items(self) -> list[StreamingItem]:
        return list(self._items)

    def load(self) -> list[StreamingItem]:
        raw = read_json_file(self._path)
        out: list[StreamingItem] = []
        seen: set[tuple[str, str]] = set()
        if isinstance(raw, list):
            for entry in raw:
                item = StreamingItem.from_dict(entry)
                if item is None:
                    continue
                key = (item.provider, item.id)
                if key in seen:
                    continue
                seen.add(key)
                out.append(item)
        self._items = out
        return list(self._items)

    def save(self) -> None:
        try:
            atomic_write_json(self._path, [i.to_dict() for i in self._items], mode=0o600)
        except OSError:
            pass

    def is_favorite(self, provider: str, item_id: str) -> bool:
        return any(i.provider == provider and i.id == item_id for i in self._items)

    def toggle(self, item: StreamingItem) -> bool:
        for idx, existing in enumerate(self._items):
            if existing.provider == item.provider and existing.id == item.id:
                self._items.pop(idx)
                self.save()
                return False
        self._items.append(item)
        self.save()
        return True

    def add(self, item: StreamingItem) -> None:
        if self.is_favorite(item.provider, item.id):
            return
        self._items.append(item)
        self.save()

    def remove(self, provider: str, item_id: str) -> bool:
        for idx, existing in enumerate(self._items):
            if existing.provider == provider and existing.id == item_id:
                self._items.pop(idx)
                self.save()
                return True
        return False


class StreamingAuthStore:
    """Hardened 0600 auth token store (streaming_auth.json). Never logs tokens."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (config_dir() / "streaming_auth.json")
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {}
        self.last_error: str | None = None
        self.load()

    def load(self) -> dict[str, Any]:
        with self._lock:
            raw = read_json_file(self._path)
            self._data = dict(raw) if isinstance(raw, dict) else {}
            return dict(self._data)

    def _persist_copy(self, next_data: dict[str, Any]) -> bool:
        try:
            atomic_write_json(self._path, next_data, mode=0o600)
            self._data = next_data
            self.last_error = None
            return True
        except OSError as exc:
            self.last_error = str(exc)
            return False

    def save(self) -> bool:
        with self._lock:
            return self._persist_copy(dict(self._data))

    def get_spotify(self) -> dict[str, Any]:
        with self._lock:
            sp = self._data.get("spotify")
            return dict(sp) if isinstance(sp, dict) else {}

    def set_spotify(
        self,
        *,
        client_id: str,
        access_token: str = "",
        refresh_token: str = "",
        expires_at: int = 0,
    ) -> bool:
        with self._lock:
            next_data = dict(self._data)
            next_data["spotify"] = {
                "client_id": str(client_id or "").strip(),
                "access_token": str(access_token or "").strip(),
                "refresh_token": str(refresh_token or "").strip(),
                "expires_at": int(expires_at or 0),
            }
            return self._persist_copy(next_data)

    def clear_spotify(self) -> bool:
        with self._lock:
            next_data = dict(self._data)
            sp = next_data.get("spotify")
            cid = sp.get("client_id", "") if isinstance(sp, dict) else ""
            next_data["spotify"] = {"client_id": cid, "access_token": "", "refresh_token": "", "expires_at": 0}
            return self._persist_copy(next_data)

    def get_apple_music(self) -> dict[str, str]:
        with self._lock:
            am = self._data.get("apple_music")
            if not isinstance(am, dict):
                return {"developer_token": "", "user_token": ""}
            return {
                "developer_token": str(am.get("developer_token") or ""),
                "user_token": str(am.get("user_token") or ""),
            }

    def set_apple_music(self, *, developer_token: str, user_token: str = "") -> bool:
        with self._lock:
            next_data = dict(self._data)
            next_data["apple_music"] = {
                "developer_token": str(developer_token or "").strip(),
                "user_token": str(user_token or "").strip(),
            }
            return self._persist_copy(next_data)

    def clear_apple_music(self) -> bool:
        with self._lock:
            next_data = dict(self._data)
            next_data["apple_music"] = {"developer_token": "", "user_token": ""}
            return self._persist_copy(next_data)


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 (code_verifier, S256 code_challenge) pair."""
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class SpotifyClient:
    """Spotify OAuth 2.0 PKCE + Web API client (HTTPS only)."""

    def __init__(self, auth_store: StreamingAuthStore) -> None:
        self._auth = auth_store

    @staticmethod
    def item_from_url(url: str, *, title: str = "") -> StreamingItem | None:
        """Parse a validated open.spotify.com URL or spotify: URI into a StreamingItem."""
        trimmed = str(url or "").strip()
        if not is_safe_streaming_uri(trimmed):
            return None
        allowed = {"track", "album", "playlist", "show", "episode"}
        kind_str = ""
        item_id = ""
        if trimmed.lower().startswith("spotify:"):
            parts = trimmed.split(":")
            if len(parts) == 3 and parts[1].lower() in allowed:
                kind_str = parts[1].lower()
                item_id = parts[2].strip()
        else:
            try:
                parsed = urllib.parse.urlparse(trimmed)
                if parsed.port is not None:
                    return None
            except ValueError:
                return None
            if parsed.scheme.lower() != "https":
                return None
            if parsed.username is not None or parsed.password is not None:
                return None
            if (parsed.hostname or "").lower() != "open.spotify.com":
                return None
            segs = [s for s in parsed.path.split("/") if s]
            offset = 1 if segs and re.fullmatch(r"intl-[a-z]{2}(?:-[a-z]{2})?", segs[0], re.IGNORECASE) else 0
            if len(segs) == offset + 2 and segs[offset].lower() in allowed:
                kind_str = segs[offset].lower()
                item_id = segs[offset + 1].strip()
        if not kind_str or not re.fullmatch(r"[A-Za-z0-9]{15,32}", item_id):
            return None
        canonical = f"spotify:{kind_str}:{item_id}"
        clean_title = sanitize_text(title, 120) if title else f"Spotify {kind_str.title()}"
        return StreamingItem(
            id=canonical,
            provider="spotify",
            kind=kind_str,
            title=clean_title or f"Spotify {kind_str.title()}",
            subtitle="Spotify",
            uri=canonical,
        )

    def is_connected(self) -> bool:
        sp = self._auth.get_spotify()
        return bool(sp.get("client_id") and (sp.get("access_token") or sp.get("refresh_token")))

    def build_authorize_url(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        state: str,
    ) -> str:
        params = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "code_challenge_method": "S256",
                "code_challenge": code_challenge,
                "state": state,
                "scope": " ".join(SPOTIFY_SCOPES),
            }
        )
        return f"{SPOTIFY_AUTH_URL}?{params}"

    def exchange_code(
        self,
        *,
        client_id: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
        expected_gen: int | None = None,
    ) -> dict[str, Any]:
        body = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            }
        ).encode("utf-8")
        status, payload = _https_request_json(
            SPOTIFY_TOKEN_URL,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=body,
        )
        if status >= 400 or not isinstance(payload, dict) or not payload.get("access_token"):
            raise RuntimeError(f"Spotify token exchange failed (HTTP {status})")
        expires_in = int(payload.get("expires_in") or 3600)
        auth_lock, _ = self._ensure_locks()
        with auth_lock:
            if expected_gen is not None and expected_gen != getattr(self, "_auth_gen", 0):
                raise RuntimeError("Spotify sign-in was cancelled")
            if not self._auth.set_spotify(
                client_id=client_id,
                access_token=str(payload["access_token"]),
                refresh_token=str(payload.get("refresh_token") or ""),
                expires_at=int(time.time()) + expires_in,
            ):
                raise RuntimeError(self._auth.last_error or "Could not save Spotify credentials")
            return self._auth.get_spotify()

    def _ensure_locks(self) -> tuple[threading.Lock, threading.Lock]:
        if not hasattr(self, "_auth_lock"):
            self._auth_lock = threading.Lock()
        if not hasattr(self, "_refresh_lock"):
            self._refresh_lock = threading.Lock()
        return self._auth_lock, self._refresh_lock

    def invalidate_pending_auth(self) -> None:
        """Prevent any in-flight token refresh from resurrecting signed-out credentials."""
        auth_lock, _ = self._ensure_locks()
        with auth_lock:
            self._auth_gen = getattr(self, "_auth_gen", 0) + 1

    def refresh_access_token(self, *, force: bool = False) -> str | None:
        auth_lock, refresh_lock = self._ensure_locks()
        with refresh_lock:
            with auth_lock:
                gen = getattr(self, "_auth_gen", 0)
                sp = self._auth.get_spotify()
                client_id = str(sp.get("client_id") or "")
                refresh_token = str(sp.get("refresh_token") or "")
                cur_token = str(sp.get("access_token") or "")
                cur_exp = int(sp.get("expires_at") or 0)
            if not force and cur_token and (cur_exp == 0 or cur_exp - 60 > time.time()):
                return cur_token
            if not client_id or not refresh_token:
                return None
            body = urllib.parse.urlencode(
                {
                    "client_id": client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                }
            ).encode("utf-8")
            status, payload = _https_request_json(
                SPOTIFY_TOKEN_URL,
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=body,
            )
            if status >= 400 or not isinstance(payload, dict) or not payload.get("access_token"):
                err_code = payload.get("error") if isinstance(payload, dict) else ""
                if status == 401 or (status == 400 and err_code == "invalid_grant"):
                    with auth_lock:
                        current = self._auth.get_spotify()
                        if (
                            gen == getattr(self, "_auth_gen", 0)
                            and current.get("refresh_token") == refresh_token
                        ):
                            self._auth.clear_spotify()
                return None
            expires_in = int(payload.get("expires_in") or 3600)
            new_access = str(payload["access_token"])
            new_refresh = str(payload.get("refresh_token") or refresh_token)
            with auth_lock:
                if gen != getattr(self, "_auth_gen", 0):
                    return None
                current = self._auth.get_spotify()
                if current.get("refresh_token") != refresh_token:
                    return None
                if not self._auth.set_spotify(
                    client_id=client_id,
                    access_token=new_access,
                    refresh_token=new_refresh,
                    expires_at=int(time.time()) + expires_in,
                ):
                    return None
            return new_access

    def ensure_token(self) -> str | None:
        sp = self._auth.get_spotify()
        token = str(sp.get("access_token") or "")
        expires_at = int(sp.get("expires_at") or 0)
        if token and (expires_at == 0 or expires_at - 60 > time.time()):
            return token
        return self.refresh_access_token()

    def authorize_pkce(
        self,
        client_id: str,
        *,
        open_browser: Callable[[str], Any] | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        cid = str(client_id or "").strip()
        if not cid:
            raise ValueError("Spotify Client ID is required")
        auth_lock, _ = self._ensure_locks()
        with auth_lock:
            auth_gen = getattr(self, "_auth_gen", 0)
        verifier, challenge = generate_pkce_pair()
        expected_state = secrets.token_urlsafe(24)
        result: dict[str, str] = {}
        done = threading.Event()

        class _CallbackHandler(http.server.BaseHTTPRequestHandler):
            def setup(self) -> None:
                super().setup()
                if self.request is not None:
                    self.request.settimeout(5.0)

            def do_GET(self) -> None:  # noqa: N802
                if len(self.path) > 2048:
                    self.send_response(414)
                    self.end_headers()
                    return
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                state = (qs.get("state") or [""])[0]
                code = (qs.get("code") or [""])[0]
                err = (qs.get("error") or [""])[0]
                if not secrets.compare_digest(state.encode("utf-8"), expected_state.encode("utf-8")):
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Invalid OAuth state.")
                    return
                if err:
                    result["error"] = err
                elif code:
                    result["code"] = code
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                msg = html.escape(err) if err else "Spotify connected. You may close this tab."
                self.wfile.write(f"<html><body><p>{msg}</p></body></html>".encode("utf-8"))
                done.set()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        try:
            server = http.server.HTTPServer(("127.0.0.1", SPOTIFY_PREFERRED_PORT), _CallbackHandler)
        except OSError:
            server = http.server.HTTPServer(("127.0.0.1", 0), _CallbackHandler)
        redirect_uri = f"http://127.0.0.1:{server.server_port}/callback"
        auth_url = self.build_authorize_url(
            client_id=cid,
            redirect_uri=redirect_uri,
            code_challenge=challenge,
            state=expected_state,
        )

        def _serve() -> None:
            server.timeout = 0.5
            deadline = time.monotonic() + timeout
            while not done.is_set() and time.monotonic() < deadline:
                try:
                    server.handle_request()
                except OSError:
                    break

        srv_thread = threading.Thread(target=_serve, daemon=True)
        srv_thread.start()
        try:
            if open_browser is not None:
                opened = open_browser(auth_url)
                if opened is False:
                    raise RuntimeError("Could not open browser for Spotify authorization")
            else:
                if not _open_external_url(auth_url):
                    raise RuntimeError("Could not open browser for Spotify authorization")
            if not done.wait(timeout=timeout):
                raise TimeoutError("Spotify authorization timed out")
        finally:
            done.set()
            server.server_close()

        if "error" in result:
            raise RuntimeError(f"Spotify authorization error: {result['error']}")
        code = result.get("code", "")
        if not code:
            raise RuntimeError("No authorization code received")
        with auth_lock:
            if auth_gen != getattr(self, "_auth_gen", 0):
                raise RuntimeError("Spotify sign-in was cancelled")
        return self.exchange_code(
            client_id=cid,
            code=code,
            redirect_uri=redirect_uri,
            code_verifier=verifier,
            expected_gen=auth_gen,
        )

    def _api(self, path: str, *, method: str = "GET", payload: dict[str, Any] | None = None) -> tuple[int, Any]:
        token = self.ensure_token()
        if not token:
            return 401, None
        url = f"{SPOTIFY_API_BASE}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {token}"}
        data: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        status, resp = _https_request_json(url, method=method, headers=headers, data=data)
        if status == 401 and self.refresh_access_token(force=True):
            token = str(self._auth.get_spotify().get("access_token") or "")
            if token:
                headers["Authorization"] = f"Bearer {token}"
                status, resp = _https_request_json(url, method=method, headers=headers, data=data)
        return status, resp

    def get_playlists(self, limit: int = 20) -> list[StreamingItem]:
        status, data = self._api(f"me/playlists?limit={max(1, min(50, int(limit)))}")
        if status >= 400 or not isinstance(data, dict):
            return []
        out: list[StreamingItem] = []
        for row in data.get("items") or []:
            if not isinstance(row, dict):
                continue
            item = _spotify_playlist_item(row)
            if item is not None:
                out.append(item)
        return out

    def get_saved_tracks(self, limit: int = 20) -> list[StreamingItem]:
        status, data = self._api(f"me/tracks?limit={max(1, min(50, int(limit)))}")
        if status >= 400 or not isinstance(data, dict):
            return []
        out: list[StreamingItem] = []
        for row in data.get("items") or []:
            track = row.get("track") if isinstance(row, dict) else None
            if isinstance(track, dict):
                item = _spotify_track_item(track)
                if item is not None:
                    out.append(item)
        return out

    def get_saved_shows(self, limit: int = 20) -> list[StreamingItem]:
        status, data = self._api(f"me/shows?limit={max(1, min(50, int(limit)))}")
        if status >= 400 or not isinstance(data, dict):
            return []
        out: list[StreamingItem] = []
        for row in data.get("items") or []:
            show = row.get("show") if isinstance(row, dict) else None
            if isinstance(show, dict):
                item = _spotify_show_item(show)
                if item is not None:
                    out.append(item)
        return out

    def get_saved_episodes(self, limit: int = 30) -> list[StreamingItem]:
        status, data = self._api(f"me/episodes?limit={max(1, min(50, int(limit)))}")
        if status >= 400 or not isinstance(data, dict):
            return []
        out: list[StreamingItem] = []
        for row in data.get("items") or []:
            ep = row.get("episode") if isinstance(row, dict) else None
            if isinstance(ep, dict):
                item = _spotify_episode_item(ep)
                if item is not None:
                    out.append(item)
        return out

    def get_show_episodes(self, show_id_or_uri: str, *, show_name: str = "", limit: int = 30) -> list[StreamingItem]:
        show_id = extract_spotify_id(show_id_or_uri, expected_type="show")
        if not show_id:
            return []
        status, data = self._api(f"shows/{show_id}/episodes?limit={max(1, min(50, int(limit)))}")
        if status >= 400 or not isinstance(data, dict):
            return []
        out: list[StreamingItem] = []
        for row in data.get("items") or []:
            if isinstance(row, dict):
                item = _spotify_episode_item(row, fallback_show_name=show_name)
                if item is not None:
                    out.append(item)
        return out

    def add_to_queue(self, uri: str) -> bool:
        trimmed = str(uri or "").strip()
        if not is_safe_streaming_uri(trimmed):
            return False
        if not (trimmed.startswith("spotify:track:") or trimmed.startswith("spotify:episode:")):
            return False
        qs = urllib.parse.urlencode({"uri": trimmed})
        status, _ = self._api(f"me/player/queue?{qs}", method="POST")
        return status in (200, 202, 204)

    def search(self, query: str, *, limit: int = 10) -> list[StreamingItem]:
        q = str(query or "").strip()
        if not q:
            return []
        qs = urllib.parse.urlencode(
            {"q": q, "type": "track,playlist,album,show,episode", "limit": max(1, min(10, int(limit)))}
        )
        status, data = self._api(f"search?{qs}")
        if status >= 400 or not isinstance(data, dict):
            return []
        out: list[StreamingItem] = []
        for row in (data.get("tracks") or {}).get("items") or []:
            if isinstance(row, dict):
                item = _spotify_track_item(row)
                if item is not None:
                    out.append(item)
        for row in (data.get("playlists") or {}).get("items") or []:
            if isinstance(row, dict):
                item = _spotify_playlist_item(row)
                if item is not None:
                    out.append(item)
        for row in (data.get("albums") or {}).get("items") or []:
            if isinstance(row, dict):
                item = _spotify_album_item(row)
                if item is not None:
                    out.append(item)
        for row in (data.get("shows") or {}).get("items") or []:
            if isinstance(row, dict):
                item = _spotify_show_item(row)
                if item is not None:
                    out.append(item)
        for row in (data.get("episodes") or {}).get("items") or []:
            if isinstance(row, dict):
                item = _spotify_episode_item(row)
                if item is not None:
                    out.append(item)
        return out

    def search_tracks(
        self,
        *,
        artist: str = "",
        title: str = "",
        genre: str = "",
        query: str = "",
        limit: int = 10,
    ) -> list[StreamingItem]:
        """Track-focused Spotify search using artist:/track:/genre: filters with fallback."""
        def _clean_term(raw: str) -> str:
            return re.sub(r"\s+", " ", re.sub(r'["\x00-\x1f\x7f]', " ", str(raw or ""))).strip()

        a, t, g, q = _clean_term(artist), _clean_term(title), _clean_term(genre), _clean_term(query)
        parts: list[str] = []
        if a:
            parts.append(f'artist:"{a}"')
        if t:
            parts.append(f'track:"{t}"')
        if g:
            parts.append(f'genre:"{g}"')
        if q:
            parts.append(q)
        if not parts:
            return []
        clamped = max(1, min(10, int(limit)))

        def _run(expr: str) -> list[StreamingItem]:
            qs = urllib.parse.urlencode({"q": expr, "type": "track", "limit": clamped})
            status, data = self._api(f"search?{qs}")
            if status >= 400 or not isinstance(data, dict):
                return []
            out: list[StreamingItem] = []
            for row in (data.get("tracks") or {}).get("items") or []:
                if isinstance(row, dict):
                    item = _spotify_track_item(row)
                    if item is not None:
                        out.append(item)
            return out

        structured = " ".join(parts)
        results = _run(structured)
        plain = " ".join(p for p in (a, t, g, q) if p)
        if not results and plain and plain != structured:
            results = _run(plain)
        return results

    def resume(self) -> bool:
        status, _ = self._api("me/player/play", method="PUT", payload=None)
        return status in (200, 202, 204)

    def play_with_outcome(self, uri: str = "") -> str:
        """Start Spotify Connect playback; returns 'playing', 'opened_external', or 'failed'."""
        if uri and not self.is_connected():
            web_url = _spotify_open_url(uri)
            return "opened_external" if (web_url and _open_external_url(web_url)) else "failed"
        body: dict[str, Any] | None = None
        if uri:
            if ":track:" in uri or ":episode:" in uri:
                body = {"uris": [uri]}
            else:
                body = {"context_uri": uri}
        status, _ = self._api("me/player/play", method="PUT", payload=body)
        if status in (200, 202, 204):
            return "playing"
        if status in (403, 404) and uri:
            web_url = _spotify_open_url(uri)
            return "opened_external" if (web_url and _open_external_url(web_url)) else "failed"
        return "failed"

    def play(self, uri: str = "") -> bool:
        return self.play_with_outcome(uri) != "failed"

    def pause(self) -> bool:
        status, _ = self._api("me/player/pause", method="PUT")
        return status in (200, 202, 204)

    def next_track(self) -> bool:
        status, _ = self._api("me/player/next", method="POST")
        return status in (200, 202, 204)

    def previous_track(self) -> bool:
        status, _ = self._api("me/player/previous", method="POST")
        return status in (200, 202, 204)

    def currently_playing(self) -> dict[str, Any] | None:
        status, data = self._api("me/player/currently-playing?additional_types=track,episode")
        if status == 204 or status >= 400 or not isinstance(data, dict):
            return None
        item = data.get("item")
        if not isinstance(item, dict):
            return None
        uri = str(item.get("uri") or "")
        is_ep = item.get("type") == "episode" or uri.startswith("spotify:episode:")
        if is_ep:
            show = item.get("show") if isinstance(item.get("show"), dict) else {}
            artists = str(show.get("name") or show.get("publisher") or "")
        else:
            artists = ", ".join(str(a.get("name") or "") for a in (item.get("artists") or []) if isinstance(a, dict))
        return {
            "bus_name": "spotify_connect",
            "provider": "spotify",
            "playing": bool(data.get("is_playing")),
            "title": sanitize_text(item.get("name") or "", 200),
            "artist": sanitize_text(artists, 200),
            "uri": uri,
        }


def _first_image_url(images: Any) -> str:
    if isinstance(images, list) and images and isinstance(images[0], dict):
        url = str(images[0].get("url") or "")
        return url if _is_https_url(url) else ""
    return ""


def _spotify_track_item(row: dict[str, Any]) -> StreamingItem | None:
    artists = ", ".join(str(a.get("name") or "") for a in (row.get("artists") or []) if isinstance(a, dict))
    album = row.get("album") if isinstance(row.get("album"), dict) else {}
    uri = str(row.get("uri") or ((row.get("external_urls") or {}).get("spotify") if isinstance(row.get("external_urls"), dict) else "") or "")
    return StreamingItem.from_dict(
        {
            "id": str(row.get("id") or ""),
            "provider": "spotify",
            "kind": "track",
            "title": str(row.get("name") or ""),
            "subtitle": artists,
            "artwork_url": _first_image_url(album.get("images")),
            "uri": uri,
            "duration_sec": _duration_sec_from_ms(row.get("duration_ms")),
        }
    )


def _spotify_playlist_item(row: dict[str, Any]) -> StreamingItem | None:
    owner = row.get("owner") if isinstance(row.get("owner"), dict) else {}
    uri = str(row.get("uri") or ((row.get("external_urls") or {}).get("spotify") if isinstance(row.get("external_urls"), dict) else "") or "")
    return StreamingItem.from_dict(
        {
            "id": str(row.get("id") or ""),
            "provider": "spotify",
            "kind": "playlist",
            "title": str(row.get("name") or ""),
            "subtitle": str(owner.get("display_name") or ""),
            "artwork_url": _first_image_url(row.get("images")),
            "uri": uri,
        }
    )


def _spotify_album_item(row: dict[str, Any]) -> StreamingItem | None:
    artists = ", ".join(str(a.get("name") or "") for a in (row.get("artists") or []) if isinstance(a, dict))
    uri = str(row.get("uri") or ((row.get("external_urls") or {}).get("spotify") if isinstance(row.get("external_urls"), dict) else "") or "")
    return StreamingItem.from_dict(
        {
            "id": str(row.get("id") or ""),
            "provider": "spotify",
            "kind": "album",
            "title": str(row.get("name") or ""),
            "subtitle": artists,
            "artwork_url": _first_image_url(row.get("images")),
            "uri": uri,
        }
    )


_SPOTIFY_ID_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")


def extract_spotify_id(id_or_uri: str, *, expected_type: str = "show") -> str | None:
    """Extract a Spotify resource ID from a bare ID, spotify URI, or open.spotify.com URL."""
    trimmed = str(id_or_uri or "").strip()
    if not trimmed:
        return None
    if _SPOTIFY_ID_RE.match(trimmed):
        return trimmed
    parts = trimmed.split(":")
    if len(parts) == 3 and parts[0] == "spotify" and parts[1] == expected_type and _SPOTIFY_ID_RE.match(parts[2]):
        return parts[2]
    try:
        parsed = urllib.parse.urlparse(trimmed)
    except ValueError:
        return None
    if (parsed.hostname or "").lower() == "open.spotify.com":
        segs = [s for s in (parsed.path or "").split("/") if s]
        if len(segs) >= 2 and segs[0] == expected_type and _SPOTIFY_ID_RE.match(segs[1]):
            return segs[1]
    return None


def _fmt_ms(ms: int) -> str:
    total = max(0, int(ms) // 1000)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def _spotify_show_item(row: dict[str, Any]) -> StreamingItem | None:
    uri = str(row.get("uri") or ((row.get("external_urls") or {}).get("spotify") if isinstance(row.get("external_urls"), dict) else "") or "")
    return StreamingItem.from_dict(
        {
            "id": str(row.get("id") or ""),
            "provider": "spotify",
            "kind": "show",
            "title": str(row.get("name") or ""),
            "subtitle": str(row.get("publisher") or ""),
            "artwork_url": _first_image_url(row.get("images")),
            "uri": uri,
        }
    )


def _spotify_episode_item(row: dict[str, Any], *, fallback_show_name: str = "") -> StreamingItem | None:
    show = row.get("show") if isinstance(row.get("show"), dict) else {}
    show_name = str(show.get("name") or fallback_show_name or "").strip()
    release_date = str(row.get("release_date") or "").strip()
    parts = [p for p in (show_name, release_date) if p]
    resume_point = row.get("resume_point")
    if isinstance(resume_point, dict):
        pos_sec = _duration_sec_from_ms(resume_point.get("resume_position_ms"))
        if resume_point.get("fully_played") is True:
            parts.append("Played")
        elif pos_sec >= 5:
            parts.append(_fmt_ms(pos_sec * 1000))
    uri = str(row.get("uri") or ((row.get("external_urls") or {}).get("spotify") if isinstance(row.get("external_urls"), dict) else "") or "")
    raw_id = str(row.get("id") or uri)
    dur_sec = _duration_sec_from_ms(row.get("duration_ms"))
    return StreamingItem.from_dict(
        {
            "id": raw_id,
            "provider": "spotify",
            "kind": "episode",
            "title": str(row.get("name") or ""),
            "subtitle": " · ".join(parts),
            "artwork_url": _first_image_url(row.get("images")) or _first_image_url(show.get("images")),
            "uri": uri,
            "duration_sec": dur_sec,
        }
    )


_APPLE_MUSIC_HOSTS = frozenset(
    {
        "music.apple.com",
        "beta.music.apple.com",
        "itunes.apple.com",
        "podcasts.apple.com",
    }
)


def _is_apple_music_url(url: str) -> bool:
    """Return True only for HTTPS Apple Music / iTunes / Apple Podcasts URLs with a resource path."""
    u = str(url or "").strip()
    if not _is_https_url(u):
        return False
    try:
        parsed = urllib.parse.urlparse(u)
        if parsed.port is not None:
            return False
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host not in _APPLE_MUSIC_HOSTS:
        return False
    path = parsed.path or ""
    return path.startswith("/") and len(path) > 1


def _duration_sec_from_ms(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        if raw <= 0:
            return 0
        return min(raw // 1000, 86400 * 7)
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw <= 0:
            return 0
        return min(int(raw) // 1000, 86400 * 7)
    return 0


class AppleMusicClient:
    """Apple Music API client (Developer JWT + Music User Token, HTTPS only)."""

    def __init__(self, auth_store: StreamingAuthStore) -> None:
        self._auth = auth_store

    def is_configured(self) -> bool:
        am = self._auth.get_apple_music()
        return bool(am.get("developer_token"))

    def _api(self, path: str, *, include_user_token: bool = True) -> tuple[int, Any]:
        am = self._auth.get_apple_music()
        dev = am.get("developer_token", "")
        usr = am.get("user_token", "")
        if not dev:
            return 401, None
        headers = {"Authorization": f"Bearer {dev}"}
        if include_user_token and usr:
            headers["Music-User-Token"] = usr
        return _https_request_json(f"{APPLE_MUSIC_API_BASE}/{path.lstrip('/')}", headers=headers)

    def get_library_playlists(self, limit: int = 25) -> list[StreamingItem]:
        am = self._auth.get_apple_music()
        if not am.get("user_token"):
            return []
        status, data = self._api(f"me/library/playlists?limit={max(1, min(50, int(limit)))}")
        if status >= 400 or not isinstance(data, dict):
            return []
        out: list[StreamingItem] = []
        for row in data.get("data") or []:
            if not isinstance(row, dict):
                continue
            attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
            row_id = str(row.get("id") or "").strip()
            raw_url = str(attrs.get("url") or "").strip()
            if raw_url:
                uri = raw_url if _is_apple_music_url(raw_url) else ""
            elif re.match(r"^[A-Za-z0-9._-]+$", row_id):
                uri = f"https://music.apple.com/library/playlist/{row_id}"
            else:
                uri = ""
            if not uri:
                continue
            item = StreamingItem.from_dict(
                {
                    "id": row_id,
                    "provider": "apple_music",
                    "kind": "playlist",
                    "title": str(attrs.get("name") or ""),
                    "subtitle": str((attrs.get("curatorName") or "Apple Music")),
                    "uri": uri,
                }
            )
            if item is not None:
                out.append(item)
        return out

    def search_catalog(self, query: str, *, storefront: str | None = None, limit: int = 15) -> list[StreamingItem]:
        q = str(query or "").strip()
        if not q:
            return []
        sf = re.sub(r"[^a-zA-Z]", "", storefront or _default_apple_storefront()).lower() or "us"
        qs = urllib.parse.urlencode(
            {"term": q, "types": "songs,playlists,albums", "limit": max(1, min(25, int(limit)))}
        )
        status, data = self._api(f"catalog/{sf}/search?{qs}", include_user_token=False)
        if status >= 400 or not isinstance(data, dict):
            return []
        results = data.get("results") if isinstance(data.get("results"), dict) else {}
        out: list[StreamingItem] = []
        for key, kind in (("songs", "track"), ("playlists", "playlist"), ("albums", "album")):
            section = results.get(key) if isinstance(results.get(key), dict) else {}
            for row in section.get("data") or []:
                if not isinstance(row, dict):
                    continue
                attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
                item_url = str(attrs.get("url") or "").strip()
                if not _is_apple_music_url(item_url):
                    continue
                art = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
                art_url = str(art.get("url") or "").replace("{w}", "200").replace("{h}", "200")
                item = StreamingItem.from_dict(
                    {
                        "id": str(row.get("id") or ""),
                        "provider": "apple_music",
                        "kind": kind,
                        "title": str(attrs.get("name") or ""),
                        "subtitle": str(attrs.get("artistName") or attrs.get("curatorName") or ""),
                        "artwork_url": art_url if _is_https_url(art_url) else "",
                        "uri": item_url,
                        "duration_sec": _duration_sec_from_ms(attrs.get("durationInMillis")),
                    }
                )
                if item is not None:
                    out.append(item)
        return out

    def search_tracks(
        self,
        *,
        artist: str = "",
        title: str = "",
        genre: str = "",
        query: str = "",
        storefront: str | None = None,
        limit: int = 10,
    ) -> list[StreamingItem]:
        """Track-focused Apple Music catalog search (omits Music-User-Token)."""
        terms = " ".join(p.strip() for p in (artist, title, genre, query) if str(p or "").strip())
        if not terms:
            return []
        sf = re.sub(r"[^a-zA-Z]", "", storefront or _default_apple_storefront()).lower() or "us"
        qs = urllib.parse.urlencode({"term": terms, "types": "songs", "limit": max(1, min(10, int(limit)))})
        status, data = self._api(f"catalog/{sf}/search?{qs}", include_user_token=False)
        if status >= 400 or not isinstance(data, dict):
            return []
        songs = ((data.get("results") or {}).get("songs") or {}).get("data") or []
        out: list[StreamingItem] = []
        for row in songs:
            if not isinstance(row, dict):
                continue
            attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
            item_url = str(attrs.get("url") or "").strip()
            if not _is_apple_music_url(item_url):
                continue
            art = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
            art_url = str(art.get("url") or "").replace("{w}", "256").replace("{h}", "256")
            item = StreamingItem.from_dict(
                {
                    "id": str(row.get("id") or ""),
                    "provider": "apple_music",
                    "kind": "track",
                    "title": str(attrs.get("name") or ""),
                    "subtitle": str(attrs.get("artistName") or "Apple Music"),
                    "artwork_url": art_url if _is_https_url(art_url) else "",
                    "uri": item_url,
                    "duration_sec": _duration_sec_from_ms(attrs.get("durationInMillis")),
                }
            )
            if item is not None:
                out.append(item)
        return out

    def search_public_itunes_tracks(
        self,
        *,
        artist: str = "",
        title: str = "",
        genre: str = "",
        query: str = "",
        storefront: str | None = None,
        limit: int = 10,
    ) -> list[StreamingItem]:
        """Zero-login public iTunes Music catalog search via hardened radio.net.fetch."""
        from . import net as _net

        a = str(artist or "").strip()
        t = str(title or "").strip()
        g = str(genre or "").strip()
        q = str(query or "").strip()
        terms = " ".join(p for p in (a, t, g, q) if p)
        if not terms:
            return []
        sf = re.sub(r"[^a-zA-Z]", "", storefront or _default_apple_storefront()).upper() or "US"
        params: dict[str, Any] = {
            "term": terms,
            "media": "music",
            "entity": "song",
            "country": sf,
            "limit": max(1, min(30, int(limit))),
        }
        if a and not (t or g or q):
            params["attribute"] = "artistTerm"
        elif t and not (a or g or q):
            params["attribute"] = "songTerm"
        url = f"https://itunes.apple.com/search?{urllib.parse.urlencode(params)}"
        try:
            body = _net.fetch(url, max_bytes=512 * 1024, timeout=10.0)
            payload = json.loads(body.decode("utf-8", errors="replace"))
        except Exception as exc:
            raise RuntimeError("Public Apple Music search failed.") from exc
        rows = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return []
        out: list[StreamingItem] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            track_id = row.get("trackId")
            name = str(row.get("trackName") or "").strip()
            view_url = str(row.get("trackViewUrl") or "").strip()
            if track_id is None or not name or not _is_apple_music_url(view_url):
                continue
            art_url = str(row.get("artworkUrl100") or "").replace("100x100bb", "256x256bb")
            dur_sec = _duration_sec_from_ms(row.get("trackTimeMillis"))
            item = StreamingItem.from_dict(
                {
                    "id": str(track_id),
                    "provider": "apple_music",
                    "kind": "track",
                    "title": name,
                    "subtitle": str(row.get("artistName") or "Apple Music"),
                    "artwork_url": art_url if _is_https_url(art_url) else "",
                    "uri": view_url,
                    "duration_sec": dur_sec,
                }
            )
            if item is not None:
                out.append(item)
        return out

    @staticmethod
    def item_from_url(url: str, *, title: str = "") -> StreamingItem | None:
        """Parse a validated https://music.apple.com/... URL into a StreamingItem."""
        trimmed = str(url or "").strip()
        if not is_safe_streaming_uri(trimmed):
            return None
        try:
            parsed = urllib.parse.urlparse(trimmed)
            if parsed.port is not None:
                return None
        except ValueError:
            return None
        if parsed.scheme.lower() != "https":
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        if (parsed.hostname or "").lower() != "music.apple.com":
            return None
        segs = [s for s in parsed.path.split("/") if s]
        if not segs:
            return None
        start = 1 if len(segs) >= 2 and re.fullmatch(r"[a-z]{2}", segs[0], re.IGNORECASE) else 0
        resource = segs[start].lower()
        rest = segs[start + 1 :]
        qs = urllib.parse.parse_qs(parsed.query)
        song_id = (qs.get("i") or [""])[0].strip()

        kind = "link"
        id_part = ""
        slug = ""
        is_song_from_album = False
        if resource == "playlist":
            if not rest or len(rest) > 2:
                return None
            if not re.fullmatch(r"pl\.[A-Za-z0-9._-]+", rest[-1]):
                return None
            kind = "playlist"
            id_part = rest[-1]
            slug = rest[0] if len(rest) == 2 else ""
        elif resource == "album":
            if not rest or len(rest) > 2:
                return None
            if not re.fullmatch(r"\d+", rest[-1]):
                return None
            if song_id:
                if not re.fullmatch(r"\d+", song_id):
                    return None
                kind = "track"
                id_part = song_id
                is_song_from_album = True
            else:
                kind = "album"
                id_part = rest[-1]
            slug = rest[0] if len(rest) == 2 else ""
        elif resource == "song":
            if not rest or len(rest) > 2:
                return None
            if not re.fullmatch(r"\d+", rest[-1]):
                return None
            kind = "track"
            id_part = rest[-1]
            slug = rest[0] if len(rest) == 2 else ""
        else:
            return None

        resolved_title = sanitize_text(title, 120) if title else ""
        if not resolved_title and slug:
            decoded = urllib.parse.unquote(slug)
            words = [w for w in re.split(r"[-_\s]+", decoded.strip()) if w]
            pretty = " ".join(w[0].upper() + w[1:] for w in words)
            if pretty and not re.match(r"^(id|pl\.)", pretty, re.IGNORECASE):
                resolved_title = sanitize_text(
                    f"Track ({pretty})" if is_song_from_album else pretty,
                    120,
                )
        fallback = {
            "track": "Apple Music Track",
            "album": "Apple Music Album",
            "playlist": "Apple Music Playlist",
        }.get(kind, "Apple Music")
        return StreamingItem(
            id=f"apple:{kind}:{id_part}",
            provider="apple_music",
            kind=kind,
            title=resolved_title or fallback,
            subtitle="Apple Music",
            uri=trimmed,
        )

    def open_item(self, item_or_uri: StreamingItem | str) -> bool:
        uri = item_or_uri.uri if isinstance(item_or_uri, StreamingItem) else str(item_or_uri or "")
        u = uri.strip()
        if u.startswith("apple:"):
            parts = u.split(":")
            if len(parts) >= 3 and re.match(r"^[A-Za-z0-9._-]+$", parts[2]):
                kind = "song" if parts[1] in ("track", "song") else parts[1]
                if kind in ("song", "playlist", "album"):
                    u = f"https://music.apple.com/{_default_apple_storefront()}/{kind}/{parts[2]}"
        if not _is_apple_music_url(u):
            return False
        return _open_external_url(u)


_AMAZON_MUSIC_TLDS = frozenset(
    {
        "com",
        "de",
        "co.uk",
        "fr",
        "es",
        "it",
        "nl",
        "pl",
        "ca",
        "com.au",
        "co.jp",
        "in",
        "com.br",
        "com.mx",
        "se",
        "sg",
        "ae",
        "sa",
        "com.tr",
        "com.be",
    }
)


class AmazonMusicHelper:
    """Validates and opens https://music.amazon.* URLs for Favorites & Schedules."""

    @staticmethod
    def validate_url(url: str) -> str | None:
        if not isinstance(url, str):
            return None
        u = url.strip()
        if not _is_https_url(u):
            return None
        parsed = urllib.parse.urlparse(u)
        if parsed.username or parsed.password:
            return None
        host = (parsed.hostname or "").lower()
        if not host.startswith("music.amazon."):
            return None
        suffix = host[len("music.amazon."):]
        if suffix not in _AMAZON_MUSIC_TLDS:
            return None
        return u

    @classmethod
    def item_from_url(cls, url: str, title: str = "") -> StreamingItem | None:
        valid = cls.validate_url(url)
        if valid is None:
            return None
        digest = hashlib.sha256(valid.encode("utf-8")).hexdigest()[:16]
        label = sanitize_text(title, 200) or "Amazon Music"
        return StreamingItem(
            id=f"amz-{digest}",
            provider="amazon_music",
            kind="link",
            title=label,
            subtitle="Amazon Music",
            uri=valid,
        )

    @classmethod
    def open_url(cls, url: str) -> bool:
        valid = cls.validate_url(url)
        if valid is None:
            return False
        return _open_external_url(valid)


def parse_mpris_list_names(raw: str) -> list[str]:
    """Parse D-Bus ListNames GVariant output into MPRIS player bus names."""
    if not isinstance(raw, str):
        return []
    names = re.findall(r"'([^']+)'", raw)
    return [
        n
        for n in names
        if n.startswith(_MPRIS_PLAYER_PREFIX) and n != "org.mpris.MediaPlayer2.EarthRadioMap"
    ]


def _extract_mpris_string(text: str, key: str) -> str:
    m = re.search(
        rf"'{re.escape(key)}':\s*<(?:\[)?(?:'((?:\\'|[^'])*)'|\"((?:\\\"|[^\"])*)\")",
        text,
    )
    if m:
        raw = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        raw = raw.replace(r"\'", "'").replace(r'\"', '"')
        return sanitize_text(raw, 200)
    return ""


def _provider_from_metadata_url(raw: str, *, allow_artwork_cdn: bool) -> str | None:
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    if not trimmed:
        return None
    try:
        parsed = urllib.parse.urlparse(trimmed)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    if (
        host in ("music.apple.com", "beta.music.apple.com")
        or (allow_artwork_cdn and (host == "mzstatic.com" or host.endswith(".mzstatic.com")))
    ):
        return "apple_music"
    if (
        host in ("open.spotify.com", "play.spotify.com")
        or (allow_artwork_cdn and (host == "scdn.co" or host.endswith(".scdn.co")))
    ):
        return "spotify"
    if not allow_artwork_cdn and host.startswith("music.amazon."):
        return "amazon_music"
    return None


def _detect_mpris_provider(bus_name: str, *, url: str = "", art_url: str = "") -> str:
    lower_bus = (bus_name or "").lower()
    if "spotify" in lower_bus or "librespot" in lower_bus:
        return "spotify"
    if "apple" in lower_bus or "cider" in lower_bus or "itunes" in lower_bus:
        return "apple_music"
    if "amazon" in lower_bus:
        return "amazon_music"
    return (
        _provider_from_metadata_url(url, allow_artwork_cdn=False)
        or _provider_from_metadata_url(art_url, allow_artwork_cdn=True)
        or "mpris"
    )


def parse_mpris_properties(raw: str, bus_name: str = "") -> dict[str, Any]:
    """Parse gdbus GetAll org.mpris.MediaPlayer2.Player output."""
    if not isinstance(raw, str):
        return {}
    status_m = re.search(r"'PlaybackStatus':\s*<'([^']+)'>", raw)
    status = status_m.group(1) if status_m else "Stopped"
    title = _extract_mpris_string(raw, "xesam:title")
    artist = _extract_mpris_string(raw, "xesam:artist")
    album = _extract_mpris_string(raw, "xesam:album")
    media_url = _extract_mpris_string(raw, "xesam:url")
    art_m = re.search(r"'mpris:artUrl':\s*<'([^']+)'>", raw)
    art_url = art_m.group(1) if art_m and _is_https_url(art_m.group(1)) else ""

    provider = _detect_mpris_provider(bus_name, url=media_url, art_url=art_url)

    return {
        "bus_name": bus_name,
        "provider": provider,
        "status": status,
        "playing": status == "Playing",
        "title": title,
        "artist": artist,
        "album": album,
        "artwork_url": art_url,
    }


class MprisBridge:
    """Queries and controls org.mpris.MediaPlayer2.* players via gdbus (list args, no shell)."""

    def __init__(self, timeout: float = 1.5) -> None:
        self._timeout = max(0.3, float(timeout))

    def _run_gdbus(self, args: list[str]) -> str:
        try:
            return bounded_output(["gdbus", *args], timeout=self._timeout, max_bytes=64 * 1024)
        except (OSError, subprocess.SubprocessError):
            return ""

    def list_players(self) -> list[str]:
        out = self._run_gdbus(
            [
                "call",
                "--session",
                "--dest",
                "org.freedesktop.DBus",
                "--object-path",
                "/org/freedesktop/DBus",
                "--method",
                "org.freedesktop.DBus.ListNames",
            ]
        )
        return parse_mpris_list_names(out)

    def _pick_bus(self, bus_name: str | None = None) -> str | None:
        if bus_name and bus_name.startswith(_MPRIS_PLAYER_PREFIX):
            return bus_name
        players = self.list_players()
        if not players:
            return None
        for pref in ("spotify", "apple", "cider", "amazon"):
            for p in players:
                if pref in p.lower():
                    return p
        return players[0]

    def get_active(self, bus_name: str | None = None) -> dict[str, Any] | None:
        players = [bus_name] if (bus_name and bus_name.startswith(_MPRIS_PLAYER_PREFIX)) else self.list_players()
        best: dict[str, Any] | None = None
        for bus in players:
            raw = self._run_gdbus(
                [
                    "call",
                    "--session",
                    "--dest",
                    bus,
                    "--object-path",
                    "/org/mpris/MediaPlayer2",
                    "--method",
                    "org.freedesktop.DBus.Properties.GetAll",
                    "org.mpris.MediaPlayer2.Player",
                ]
            )
            if not raw:
                continue
            info = parse_mpris_properties(raw, bus_name=bus)
            if info.get("playing"):
                return info
            if best is None and info.get("title"):
                best = info
        return best

    def _call_player(self, method: str, bus_name: str | None = None) -> bool:
        bus = self._pick_bus(bus_name)
        if not bus:
            return False
        try:
            proc = subprocess.run(
                [
                    "gdbus",
                    "call",
                    "--session",
                    "--dest",
                    bus,
                    "--object-path",
                    "/org/mpris/MediaPlayer2",
                    "--method",
                    f"org.mpris.MediaPlayer2.Player.{method}",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=self._timeout,
                check=False,
            )
            return proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def play_pause(self, bus_name: str | None = None) -> bool:
        return self._call_player("PlayPause", bus_name=bus_name)

    def next_track(self, bus_name: str | None = None) -> bool:
        return self._call_player("Next", bus_name=bus_name)

    def previous_track(self, bus_name: str | None = None) -> bool:
        return self._call_player("Previous", bus_name=bus_name)


def search_configured_streaming(
    query: str,
    *,
    spotify_client: SpotifyClient | None = None,
    apple_client: AppleMusicClient | None = None,
    favorites_store: StreamingFavoritesStore | None = None,
    limit: int = 8,
) -> list[StreamingItem]:
    """Search configured streaming services and saved streaming favorites by title, artist, etc."""
    q = str(query or "").strip()
    if not q:
        return []
    q_low = q.lower()
    cap = max(1, int(limit))
    out: list[StreamingItem] = []
    seen: set[tuple[str, str]] = set()

    def _add(item: StreamingItem) -> None:
        key = (item.provider, item.id)
        if key not in seen:
            seen.add(key)
            out.append(item)

    if favorites_store is not None:
        for fav in favorites_store.items:
            hay = f"{fav.title} {fav.subtitle} {fav.kind} {fav.provider}".lower()
            if q_low in hay:
                _add(fav)

    if spotify_client is not None and spotify_client.is_connected():
        try:
            for item in spotify_client.search(q, limit=cap):
                _add(item)
        except Exception:
            pass

    if apple_client is not None and apple_client.is_configured():
        try:
            for item in apple_client.search_catalog(q, limit=cap):
                _add(item)
        except Exception:
            pass

    return out[: cap * 2]

