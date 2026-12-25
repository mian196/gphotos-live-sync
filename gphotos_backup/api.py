"""Client for the internal Google Photos web RPCs (batchexecute).

RPC ids and payload shapes follow the current web UI as documented by the open-source
google_photos_web_client and Google-Photos-Toolkit projects (MIT). Google does not
document or promise this protocol. If a response shape changes, this module raises a
clear PhotosApiError instead of returning partial data.
"""

from __future__ import annotations

import json
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Iterator

import requests

from .paths import parse_wiz_global_data

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BUILD_LABEL_FALLBACK = "boq_photosuiserver_20240101.00_p0"

DEFAULT_DELAY = 0.8
DEFAULT_WORKERS = 2
BATCH_INFO_CHUNK = 200


class AuthError(RuntimeError):
    """No valid Google session. Run the login command again."""


class RateLimitError(RuntimeError):
    """Google answered HTTP 429. Slow down and try later."""


class PhotosApiError(RuntimeError):
    """Google returned an error or a response shape this version does not understand."""


def safe_get(obj: Any, *keys: Any, default: Any = None) -> Any:
    for key in keys:
        try:
            if isinstance(key, int):
                if not isinstance(obj, (list, tuple)) or not -len(obj) <= key < len(obj):
                    return default
                obj = obj[key]
            elif isinstance(key, str):
                if not isinstance(obj, dict) or key not in obj:
                    return default
                obj = obj[key]
            else:
                return default
        except (IndexError, KeyError, TypeError):
            return default
    return obj


def _clean_token(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value)
    return None


_EXT_KEYS = {
    "76647426",
    "146008172",
    "163238866",
    "396644657",
    "129168200",
    "318563170",
    "225032867",
    "525000000",
    "15",
}


def find_ext(obj: Any) -> dict | None:
    """Find the sparse extension dict inside a listing row or item-info row."""
    if isinstance(obj, dict):
        return obj if _EXT_KEYS.intersection(obj.keys()) else None
    if isinstance(obj, (list, tuple)):
        for value in reversed(obj):
            if isinstance(value, dict) and _EXT_KEYS.intersection(value.keys()):
                return value
    return None


# ---------------------------------------------------------------------------
# Response models and parsers
# ---------------------------------------------------------------------------


@dataclass
class MediaItem:
    media_key: str
    filename: str | None = None
    description: str | None = None
    taken_ts: int | None = None
    tz_offset: int | None = None
    upload_ts: int | None = None
    is_video: bool = False
    is_live: bool = False
    video_duration_ms: int | None = None
    size_bytes: int | None = None
    width: int | None = None
    height: int | None = None
    thumb_url: str | None = None
    archived: bool = False


@dataclass
class AlbumRecord:
    album_key: str
    title: str | None = None
    auth_key: str | None = None
    is_shared: bool = False
    item_count: int | None = None
    modified_ts: int | None = None
    owner_actor_id: str | None = None
    cover_url: str | None = None


@dataclass
class LibraryPage:
    items: list[MediaItem] = field(default_factory=list)
    next_page_id: str | None = None
    last_item_timestamp: int | None = None


@dataclass
class AlbumListPage:
    albums: list[AlbumRecord] = field(default_factory=list)
    next_page_id: str | None = None


@dataclass
class AlbumPage:
    items: list[MediaItem] = field(default_factory=list)
    next_page_id: str | None = None
    title: str | None = None
    auth_key: str | None = None
    item_count: int | None = None


@dataclass
class BatchInfo:
    media_key: str
    filename: str | None = None
    description: str | None = None
    taken_ts: int | None = None
    tz_offset: int | None = None
    upload_ts: int | None = None
    size_bytes: int | None = None


@dataclass
class ItemInfo:
    media_key: str
    taken_ts: int | None = None
    tz_offset: int | None = None
    upload_ts: int | None = None
    is_video: bool = False
    is_live: bool = False
    video_duration_ms: int | None = None
    download_original_url: str | None = None
    download_url: str | None = None
    live_clip_url: str | None = None
    base_url: str | None = None

    def primary_urls(self) -> list[str]:
        urls = [self.download_original_url, self.download_url]
        result: list[str] = []
        for url in urls:
            if isinstance(url, str) and url and url not in result:
                result.append(url)
        return result


@dataclass
class ExtInfo:
    media_key: str
    filename: str | None = None
    description: str | None = None
    taken_ts: int | None = None
    tz_offset: int | None = None
    size_bytes: int | None = None


def parse_media_item(item: Any, *, archived_default: bool = False) -> MediaItem:
    media_key = safe_get(item, 0)
    if not isinstance(media_key, str) or not media_key:
        raise PhotosApiError("A media item has no media key; Google may have changed the list response.")
    ext = find_ext(item)
    duration = None
    if ext is not None and "76647426" in ext:
        value = safe_get(ext, "76647426", 0)
        duration = _as_int(value) if value is not None else 0
    live = safe_get(ext, "146008172") if ext is not None else None
    flagged_archived = safe_get(item, 13)
    archived = flagged_archived if isinstance(flagged_archived, bool) else archived_default
    return MediaItem(
        media_key=media_key,
        taken_ts=_as_int(safe_get(item, 2)),
        tz_offset=_as_int(safe_get(item, 4)),
        upload_ts=_as_int(safe_get(item, 5)),
        is_video=ext is not None and "76647426" in ext,
        is_live=bool(live),
        video_duration_ms=duration,
        width=_as_int(safe_get(item, 1, 1)),
        height=_as_int(safe_get(item, 1, 2)),
        thumb_url=safe_get(item, 1, 0) if isinstance(safe_get(item, 1, 0), str) else None,
        archived=bool(archived),
    )


def parse_library_page(data: Any) -> LibraryPage:
    if not isinstance(data, list):
        raise PhotosApiError("lcxiM (library timeline) returned an unexpected shape; expected a list.")
    raw_items = safe_get(data, 0)
    if raw_items is None:
        raw_items = []
    if not isinstance(raw_items, list):
        raise PhotosApiError("lcxiM (library timeline) items are not a list; Google may have changed the RPC.")
    items = [parse_media_item(item) for item in raw_items]
    return LibraryPage(
        items=items,
        next_page_id=_clean_token(safe_get(data, 1)),
        last_item_timestamp=_as_int(safe_get(data, 2)),
    )


def parse_recent_page(data: Any) -> LibraryPage:
    if not isinstance(data, list):
        raise PhotosApiError("EzkLib (recently added) returned an unexpected shape; expected a list.")
    raw_items = safe_get(data, 0) or []
    if not isinstance(raw_items, list):
        raise PhotosApiError("EzkLib (recently added) items are not a list; Google may have changed the RPC.")
    return LibraryPage(
        items=[parse_media_item(item) for item in raw_items], next_page_id=_clean_token(safe_get(data, 1))
    )


def parse_album(item: Any) -> AlbumRecord:
    album_key = safe_get(item, 0)
    if not isinstance(album_key, str) or not album_key:
        raise PhotosApiError("An album has no album key; Google may have changed the album list response.")
    title = safe_get(item, -1, "72930366", 1)
    if not isinstance(title, str):
        title = None
    return AlbumRecord(
        album_key=album_key,
        title=title,
        auth_key=safe_get(item, -1, "72930366", 5) if isinstance(safe_get(item, -1, "72930366", 5), str) else None,
        is_shared=bool(safe_get(item, -1, "72930366", 4) or False),
        item_count=_as_int(safe_get(item, -1, "72930366", 3)),
        modified_ts=_as_int(safe_get(item, -1, "72930366", 2, 9)),
        owner_actor_id=safe_get(item, 6, 0) if isinstance(safe_get(item, 6, 0), str) else None,
        cover_url=safe_get(item, 1, 0) if isinstance(safe_get(item, 1, 0), str) else None,
    )


def parse_album_list_page(data: Any) -> AlbumListPage:
    if not isinstance(data, list):
        raise PhotosApiError("Z5xsfc (album list) returned an unexpected shape; expected a list.")
    raw_albums = safe_get(data, 0) or []
    if not isinstance(raw_albums, list):
        raise PhotosApiError("Z5xsfc (album list) albums are not a list; Google may have changed the RPC.")
    return AlbumListPage(
        albums=[parse_album(item) for item in raw_albums],
        next_page_id=_clean_token(safe_get(data, 1)),
    )


def parse_album_page(data: Any) -> AlbumPage:
    if not isinstance(data, list) or not data:
        raise PhotosApiError("snAcKc (album page) returned no data; the album may be gone or the RPC changed.")
    raw_items = safe_get(data, 1) or []
    if not isinstance(raw_items, list):
        raise PhotosApiError("snAcKc (album page) items are not a list; Google may have changed the RPC.")
    meta = safe_get(data, 3)
    title = safe_get(meta, 1)
    auth_key = safe_get(meta, 19)
    return AlbumPage(
        items=[parse_media_item(item) for item in raw_items],
        next_page_id=_clean_token(safe_get(data, 2)),
        title=title if isinstance(title, str) else None,
        auth_key=auth_key if isinstance(auth_key, str) and auth_key else None,
        item_count=_as_int(safe_get(meta, 21)),
    )


def parse_batch_media_info(data: Any) -> list[BatchInfo]:
    rows = safe_get(data, 0, 1)
    if not isinstance(rows, list):
        raise PhotosApiError("EWgK9e (batch media info) returned an unexpected shape; Google may have changed the RPC.")
    result: list[BatchInfo] = []
    for row in rows:
        media_key = safe_get(row, 0)
        if not isinstance(media_key, str) or not media_key:
            continue
        result.append(
            BatchInfo(
                media_key=media_key,
                description=safe_get(row, 1, 2) if isinstance(safe_get(row, 1, 2), str) else None,
                filename=safe_get(row, 1, 3) if isinstance(safe_get(row, 1, 3), str) else None,
                taken_ts=_as_int(safe_get(row, 1, 6)),
                tz_offset=_as_int(safe_get(row, 1, 7)),
                upload_ts=_as_int(safe_get(row, 1, 8)),
                size_bytes=_as_int(safe_get(row, 1, 9)),
            )
        )
    return result


def parse_item_info(data: Any) -> ItemInfo:
    if not isinstance(data, list) or not data:
        raise PhotosApiError("VrseUb (item info) returned no data; Google may have changed the RPC.")
    row = safe_get(data, 0)
    media_key = safe_get(row, 0)
    if not isinstance(media_key, str) or not media_key:
        raise PhotosApiError("VrseUb (item info) has no media key; Google may have changed the RPC.")
    ext = find_ext(row)
    video_duration = None
    if ext is not None and "76647426" in ext:
        video_duration = _as_int(safe_get(ext, "76647426", 0)) or 0
    live = safe_get(ext, "146008172") if ext is not None else None
    is_live = bool(live)
    live_url = safe_get(live, 3) if isinstance(live, list) and isinstance(safe_get(live, 3), str) else None
    base_url = safe_get(row, 1, 0) if isinstance(safe_get(row, 1, 0), str) else None
    if not base_url and isinstance(safe_get(data, 12), str):
        base_url = safe_get(data, 12)
    original = safe_get(data, 7) if isinstance(safe_get(data, 7), str) and safe_get(data, 7) else None
    download = safe_get(data, 1) if isinstance(safe_get(data, 1), str) and safe_get(data, 1) else None

    # Since around October 2026 VrseUb omits both URLs for videos. The thumbnail base
    # URL with =dv redirects to the original video download. This is not a preview.
    if not original and not download and video_duration is not None and base_url:
        original = download = f"{base_url}=dv"
    if is_live and not live_url and base_url:
        live_url = f"{base_url}=dv"
    # Last-resort photo route used by the web UI "Download original". Older VrseUb
    # responses always carry [1]/[7], so this only runs if those fields disappear.
    if not original and not download and not is_live and base_url:
        original = f"{base_url}=d"

    return ItemInfo(
        media_key=media_key,
        taken_ts=_as_int(safe_get(row, 2)),
        tz_offset=_as_int(safe_get(row, 4)),
        upload_ts=_as_int(safe_get(row, 5)),
        is_video=video_duration is not None,
        is_live=is_live,
        video_duration_ms=video_duration,
        download_original_url=original,
        download_url=download,
        live_clip_url=live_url,
        base_url=base_url,
    )


def parse_item_info_ext(data: Any) -> ExtInfo:
    row = safe_get(data, 0)
    media_key = safe_get(row, 0)
    if not isinstance(media_key, str) or not media_key:
        raise PhotosApiError("fDcn4b (item details) returned no media key; Google may have changed the RPC.")
    return ExtInfo(
        media_key=media_key,
        description=safe_get(row, 1) if isinstance(safe_get(row, 1), str) else None,
        filename=safe_get(row, 2) if isinstance(safe_get(row, 2), str) else None,
        taken_ts=_as_int(safe_get(row, 3)),
        tz_offset=_as_int(safe_get(row, 4)),
        size_bytes=_as_int(safe_get(row, 5)),
    )


def extract_rpc_payload(body: str, rpcid: str) -> Any:
    """Pull one RPC result out of the line-delimited batchexecute response."""
    for line in body.splitlines():
        if "wrb.fr" not in line:
            continue
        line = line.strip()
        if not line or line[0] not in "[(":
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, list):
            continue
        for entry in parsed:
            if not (isinstance(entry, list) and len(entry) >= 3 and entry[0] == "wrb.fr" and entry[1] == rpcid):
                continue
            payload = entry[2]
            if payload is None:
                code = entry[5] if len(entry) > 5 else None
                raise PhotosApiError(
                    f"Google RPC {rpcid} returned an error (code {code}). The internal API may have changed, "
                    "or this album/item is no longer accessible."
                )
            try:
                return json.loads(payload) if isinstance(payload, str) else payload
            except json.JSONDecodeError as exc:
                raise PhotosApiError(f"Google RPC {rpcid} returned malformed JSON.") from exc
    raise PhotosApiError(
        f"No result envelope for RPC {rpcid} in the batchexecute response. "
        "The Google session may be invalid, Google may be rate-limiting this account, or the API changed."
    )


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


class RateLimiter:
    """Shared start-to-start spacing for RPC calls and downloads in all worker threads."""

    def __init__(
        self, delay: float = DEFAULT_DELAY, jitter: float = 0.2, sleep=time.sleep, clock=time.monotonic, rng=None
    ):
        self.delay = max(0.0, float(delay))
        self.jitter = max(0.0, float(jitter))
        self._sleep = sleep
        self._clock = clock
        self._rng = rng or random.Random()
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        interval = self.delay + (self._rng.uniform(0.0, self.jitter) if self.jitter else 0.0)
        with self._lock:
            now = self._clock()
            slot = max(now, self._next)
            self._next = slot + interval
        pause = slot - now
        if pause > 0:
            self._sleep(pause)


def _new_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    return session


def _is_google_cookie_domain(domain: str | None) -> bool:
    host = (domain or "").lstrip(".").lower()
    return host == "google.com" or host.endswith(".google.com")


class PhotosClient:
    """Requests-based client. Cookies come from the Playwright profile after login."""

    def __init__(
        self,
        cookies: list[dict],
        *,
        delay: float = DEFAULT_DELAY,
        jitter: float = 0.2,
        timeout: float = 60,
        base_url: str = "https://photos.google.com",
        session: requests.Session | None = None,
        limiter: RateLimiter | None = None,
        sleep=time.sleep,
        max_retries: int = 3,
        retry_base: float = 5.0,
        bootstrap: bool = True,
        global_data: dict | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.retry_base = max(0.0, float(retry_base))
        self._sleep = sleep
        self.limiter = limiter or RateLimiter(delay, jitter=jitter, sleep=sleep)
        self.session = session or _new_session()
        self._cookies = [
            {
                "name": str(c["name"]),
                "value": str(c["value"]),
                "domain": c.get("domain") or "photos.google.com",
                "path": c.get("path") or "/",
            }
            for c in cookies
            if c.get("name") and c.get("value") is not None and _is_google_cookie_domain(c.get("domain"))
        ]
        for cookie in self._cookies:
            try:
                self.session.cookies.set(cookie["name"], cookie["value"], domain=cookie["domain"], path=cookie["path"])
            except (ValueError, KeyError):
                continue
        self.global_data: dict = dict(global_data or {})
        self.email: str | None = None
        if bootstrap:
            self._bootstrap()

    def clone(self) -> "PhotosClient":
        """New requests session + cookie jar, same bootstrap data and shared rate limiter."""
        return PhotosClient(
            self._cookies,
            delay=self.limiter.delay,
            timeout=self.timeout,
            base_url=self.base_url,
            limiter=self.limiter,
            sleep=self._sleep,
            max_retries=self.max_retries,
            retry_base=self.retry_base,
            bootstrap=False,
            global_data=self.global_data,
        )

    @staticmethod
    def _auth_message(detail: str = "") -> str:
        extra = f" ({detail})" if detail else ""
        return (
            "Google sign-in is missing or expired" + extra + ". "
            "Run the login command, finish sign-in in the Chrome window, then run sync again."
        )

    def _bootstrap(self) -> None:
        self.limiter.wait()
        try:
            response = self.session.get(self.base_url + "/", timeout=self.timeout, allow_redirects=True)
        except requests.RequestException as exc:
            raise PhotosApiError(f"Could not reach Google Photos: {exc}") from exc
        try:
            final_url = response.url or ""
            if "accounts.google.com" in final_url or "ServiceLogin" in final_url or "consent.google.com" in final_url:
                raise AuthError(self._auth_message("redirected to Google sign-in"))
            if response.status_code >= 400:
                raise PhotosApiError(f"Google Photos returned HTTP {response.status_code} on startup.")
            try:
                data = parse_wiz_global_data(response.text)
            except (ValueError, json.JSONDecodeError) as exc:
                raise AuthError(
                    self._auth_message("Photos page did not contain app data; complete any 2FA or captcha")
                ) from exc
        finally:
            response.close()
        for key in ("SNlM0e", "FdrFJe", "cfb2h", "Im6cmf"):
            if key not in data:
                raise AuthError(self._auth_message(f"startup data is missing {key}"))
        self.global_data = data
        email = data.get("oPEP7c")
        self.email = email if isinstance(email, str) and "@" in email else None

    def whoami(self) -> str:
        return self.email or "signed-in Google account"

    def _backoff(self, attempt: int, retry_after: str | None = None) -> float:
        if retry_after:
            try:
                return max(0.0, min(120.0, float(retry_after)))
            except ValueError:
                pass
        return min(90.0, self.retry_base * (2**attempt))

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        kwargs.setdefault("timeout", self.timeout)
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self.limiter.wait()
            try:
                response = self.session.request(method, url, **kwargs)
            except requests.RequestException as exc:
                last_error = exc
                if attempt < self.max_retries:
                    self._sleep(self._backoff(attempt))
                    continue
                raise PhotosApiError(f"Network error talking to Google: {exc}") from exc
            status = response.status_code
            if status == 429 or 500 <= status < 600:
                retry_after = response.headers.get("Retry-After")
                response.close()
                if attempt < self.max_retries:
                    self._sleep(self._backoff(attempt, retry_after))
                    continue
                if status == 429:
                    raise RateLimitError(
                        "Google answered HTTP 429 (too many requests). The account needs a longer pause."
                    )
                raise PhotosApiError(f"Google answered HTTP {status} after {self.max_retries + 1} attempts.")
            return response
        raise PhotosApiError(f"Request failed: {last_error}")

    def rpc(self, rpcid: str, data: Any) -> Any:
        if not self.global_data:
            self._bootstrap()
        query = {
            "rpcids": rpcid,
            "source-path": "/",
            "f.sid": self.global_data["FdrFJe"],
            "bl": self.global_data.get("cfb2h") or BUILD_LABEL_FALLBACK,
            "rt": "c",
        }
        body = {
            "f.req": json.dumps(
                [[[rpcid, json.dumps(data, separators=(",", ":")), None, "generic"]]],
                separators=(",", ":"),
            ),
            "at": self.global_data["SNlM0e"],
        }
        prefix = str(self.global_data["Im6cmf"])
        if not prefix.startswith("/"):
            prefix = "/" + prefix
        url = f"{self.base_url}{prefix}/data/batchexecute"
        response = self._request("POST", url, params=query, data=body, timeout=self.timeout)
        try:
            final_url = response.url or ""
            text = response.text
        finally:
            response.close()
        if "accounts.google.com" in final_url or "ServiceLogin" in final_url:
            raise AuthError(self._auth_message("batchexecute redirected to sign-in"))
        if response.status_code == 401:
            raise AuthError(self._auth_message("HTTP 401"))
        if response.status_code >= 400:
            if "text/html" in response.headers.get("content-type", "").lower() and (
                "sign in" in text.lower() or "accounts.google" in text.lower()
            ):
                raise AuthError(self._auth_message(f"HTTP {response.status_code}"))
            raise PhotosApiError(f"RPC {rpcid} failed with HTTP {response.status_code}.")
        head = text.lstrip()[:800].lower()
        if "accounts.google.com" in text[:5000] or head.startswith("<!doctype html") or head.startswith("<html"):
            raise AuthError(self._auth_message("batchexecute returned an HTML page"))
        return extract_rpc_payload(text, rpcid)

    # ---- RPC wrappers ---------------------------------------------------
    def iter_library(
        self, *, source: int = 3, page_size: int = 500, max_pages: int | None = None
    ) -> Iterator[LibraryPage]:
        page_id: str | None = None
        timestamp: int | None = None
        seen_tokens: set[str] = set()
        seen_keys: set[str] = set()
        pages = 0
        while True:
            if max_pages is not None and pages >= max_pages:
                return
            data = self.rpc("lcxiM", [page_id, timestamp, page_size, None, 1, source])
            page = parse_library_page(data)
            pages += 1
            fresh = [item for item in page.items if item.media_key not in seen_keys]
            seen_keys.update(item.media_key for item in fresh)
            yield LibraryPage(items=fresh, next_page_id=page.next_page_id, last_item_timestamp=page.last_item_timestamp)
            token = page.next_page_id
            if not token:
                return
            if token in seen_tokens:
                raise PhotosApiError("lcxiM returned the same page token twice; stopping to avoid a loop.")
            if not fresh:
                return
            seen_tokens.add(token)
            page_id = token
            timestamp = page.last_item_timestamp or timestamp

    def iter_recent_uploads(self, *, max_pages: int = 3) -> Iterator[LibraryPage]:
        """The 'Recently added' view, ordered by upload time (EzkLib)."""
        page_id: str | None = None
        seen_tokens: set[str] = set()
        seen_keys: set[str] = set()
        for _ in range(max(1, max_pages)):
            data = self.rpc("EzkLib", ["", [[4, "ra", 0, 0]], page_id])
            page = parse_recent_page(data)
            fresh = [item for item in page.items if item.media_key not in seen_keys]
            seen_keys.update(item.media_key for item in fresh)
            yield LibraryPage(items=fresh, next_page_id=page.next_page_id)
            token = page.next_page_id
            if not token:
                return
            if token in seen_tokens:
                raise PhotosApiError("EzkLib returned the same page token twice; stopping to avoid a loop.")
            if not fresh:
                return
            seen_tokens.add(token)
            page_id = token

    def iter_albums(self, page_size: int = 100) -> Iterator[AlbumListPage]:
        page_id: str | None = None
        seen_tokens: set[str] = set()
        pages = 0
        while True:
            pages += 1
            if pages > 10000:
                raise PhotosApiError("Album list has more than 10000 pages; stopping.")
            data = self.rpc("Z5xsfc", [page_id, None, None, None, 1, None, None, page_size, [2], 5])
            page = parse_album_list_page(data)
            yield page
            token = page.next_page_id
            if not token:
                return
            if token in seen_tokens:
                raise PhotosApiError("Z5xsfc returned the same page token twice; stopping to avoid a loop.")
            seen_tokens.add(token)
            page_id = token

    def iter_album_pages(
        self, album_key: str, auth_key: str | None = None, *, max_pages: int | None = None
    ) -> Iterator[AlbumPage]:
        page_id: str | None = None
        seen_tokens: set[str] = set()
        seen_keys: set[str] = set()
        pages = 0
        current_auth = auth_key
        while True:
            if max_pages is not None and pages >= max_pages:
                return
            data = self.rpc("snAcKc", [album_key, page_id, None, current_auth])
            page = parse_album_page(data)
            pages += 1
            current_auth = page.auth_key or current_auth
            fresh = [item for item in page.items if item.media_key not in seen_keys]
            seen_keys.update(item.media_key for item in fresh)
            yield AlbumPage(
                items=fresh,
                next_page_id=page.next_page_id,
                title=page.title,
                auth_key=page.auth_key,
                item_count=page.item_count,
            )
            token = page.next_page_id
            if not token:
                return
            if token in seen_tokens:
                raise PhotosApiError(f"snAcKc returned the same page token twice for album {album_key}; stopping.")
            if not fresh:
                return
            seen_tokens.add(token)
            page_id = token

    def get_batch_media_info(self, media_keys: list[str]) -> list[BatchInfo]:
        keys = [[key] for key in media_keys]
        if not keys:
            return []
        data = self.rpc("EWgK9e", [[[keys], [[*([None] * 24), [], *([None] * 10), []]]]])
        return parse_batch_media_info(data)

    def get_item_info(self, media_key: str, album_key: str | None = None, auth_key: str | None = None) -> ItemInfo:
        data = self.rpc("VrseUb", [media_key, None, auth_key, None, album_key])
        return parse_item_info(data)

    def get_item_info_ext(self, media_key: str, auth_key: str | None = None) -> ExtInfo:
        data = self.rpc("fDcn4b", [media_key, 1, auth_key, None, 1])
        return parse_item_info_ext(data)

    def get_fallback_download_url(self, media_key: str, auth_key: str | None = None) -> str | None:
        data = self.rpc("pLFTfd", [[media_key], None, auth_key])
        url = safe_get(data, 0)
        return url if isinstance(url, str) and url else None

    # ---- original file download -----------------------------------------
    def fetch_original(self, url: str, tmp_path: str) -> dict:
        """Stream one download URL to tmp_path. Returns lowercase response headers."""
        response = self._request(
            "GET",
            url,
            stream=True,
            timeout=(30, 600),
            allow_redirects=True,
            headers={"Accept": "*/*"},
        )
        try:
            final_url = response.url or ""
            if "accounts.google.com" in final_url or "ServiceLogin" in final_url:
                raise AuthError(self._auth_message("download redirected to sign-in"))
            if response.status_code in (401, 403):
                if "accounts.google.com" in final_url or response.headers.get("content-type", "").lower().startswith(
                    "text/html"
                ):
                    raise AuthError(self._auth_message(f"download HTTP {response.status_code}"))
            if response.status_code >= 400:
                raise PhotosApiError(f"Download failed with HTTP {response.status_code}.")
            ctype = response.headers.get("content-type", "")
            mime = ctype.lower().split(";", 1)[0].strip()
            if mime == "text/html":
                raise AuthError(self._auth_message("download returned an HTML page"))
            if mime.startswith("text/") or mime in {"application/json", "application/xml", "application/xhtml+xml"}:
                raise PhotosApiError(f"Download returned {mime} instead of media; refusing to save it as an original.")
            declared = response.headers.get("content-length")
            expected = int(declared) if declared and declared.isdigit() else None
            written = 0
            try:
                with open(tmp_path, "wb") as handle:
                    for chunk in response.iter_content(chunk_size=256 * 1024):
                        if chunk:
                            handle.write(chunk)
                            written += len(chunk)
                    handle.flush()
                    try:
                        import os

                        os.fsync(handle.fileno())
                    except OSError:
                        pass
            except requests.RequestException as exc:
                raise PhotosApiError(f"Download interrupted after {written} bytes: {exc}") from exc
            if written == 0:
                raise PhotosApiError("Download returned zero bytes.")
            if expected is not None and written != expected:
                raise PhotosApiError(f"Download incomplete: got {written} of {expected} bytes.")
            return {str(key).lower(): str(value) for key, value in response.headers.items()}
        finally:
            response.close()
