"""Firefox-impersonated Instagram Polaris GraphQL client with live Relay op discovery and safety checks."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from curl_cffi.requests import AsyncSession

from backend.app.models import (
    AbortCode,
    MediaFile,
    MediaItem,
    MediaKind,
    SavedIndexItem,
    SavedIndexPage,
    SessionCookies,
)
from backend.app.rate_limiter import InstagramSafetyAbort, classify_response_error

_SECURITY_ABORT_CODES = frozenset(
    {
        AbortCode.CHECKPOINT_REQUIRED,
        AbortCode.CHALLENGE_REQUIRED,
        AbortCode.SENTRY_BLOCK,
        AbortCode.FEEDBACK_REQUIRED,
        AbortCode.SESSION_EXPIRED,
        AbortCode.LOGIN_REDIRECT,
        AbortCode.RATE_LIMITED,
    }
)

_OP_RE = re.compile(
    r'__d\("([A-Za-z0-9_]+)_instagramRelayOperation",\[\],\(function\([^)]*\)\{[a-z]\.exports="(\d+)"\}\)'
)
_GRAPHQL_DEPS_RE = re.compile(r'__d\("([A-Za-z0-9_]+)\.graphql",\[([^\]]+)\]')
_RELAY_PROVIDER_RE = re.compile(r'"([A-Za-z0-9_]+)\.relayprovider"')
_CDN_JS_RE = re.compile(
    r'https:\\?/\\?/static\.cdninstagram\.com\\?/rsrc\.php\\?/[^\s"\'<>\\]+\.js[^\s"\'<>\\]*'
)
_LSD_RE = re.compile(r'"LSD",\[\],\{"token":"([^"]+)"')
_DTSG_RE = re.compile(r'"DTSGInitialData",\[\],\{"token":"([^"]+)"')
_MEDIA_HOST_SUFFIXES = (".fbcdn.net", ".cdninstagram.com")
_PROFILE_ID_RE = re.compile(r'"profile_id"\s*:\s*"(\d+)"')

DEFAULT_RELAY_OPS: dict[str, str] = {
    "PolarisProfilePageContentQuery": "29442174885450179",
    "PolarisProfilePostsQuery": "29516884687930492",
    "PolarisProfilePostsTabContentQuery_connection": "29449724954648667",
    "PolarisProfileReelsTabContentQuery": "29591637413831202",
    "PolarisProfileReelsTabContentQuery_connection": "30449546781305106",
    "PolarisPostRootQuery": "29878971921787941",
    "PolarisProfileSavedTabContentQuery": "27584326974521636",
    "PolarisAPIUnsavePostMutation": "27203919972607144",
    "usePolarisSaveMediaUnsaveMutation": "27371251859134880",
}

DEFAULT_RELAY_PROVIDERS: dict[str, list[str]] = {
    "PolarisProfilePageContentQuery": [
        "PolarisCannesGuardianExperienceEnabled",
        "PolarisCASB976ProfileEnabled",
        "PolarisProfileInformTreatmentBannerEnabled",
        "PolarisWebSchoolsEnabled",
        "PolarisProfileRingsGradientEnabled",
        "PolarisLegalReportEnabled",
        "PolarisRepostsConsumptionEnabled",
        "PolarisShortDramaEnabled",
    ],
    "PolarisProfilePostsQuery": [
        "PolarisProductTagIndicatorEnabled",
        "PolarisLinksInMediaEnabled",
        "PolarisMultiCaptionCarouselEnabled",
        "PolarisShortDramaEnabled",
        "PolarisFeaturesViewCountEnabled",
        "PolarisSEOIsCrawler",
        "PolarisThreadsStyleCommentsEnabled",
        "PolarisReelsRecoDebugOverlayEnabled",
    ],
    "PolarisProfilePostsTabContentQuery_connection": [
        "PolarisMultiCaptionCarouselEnabled",
        "PolarisLinksInMediaEnabled",
        "PolarisProductTagIndicatorEnabled",
        "PolarisShortDramaEnabled",
        "PolarisFeaturesViewCountEnabled",
        "PolarisSEOIsCrawler",
        "PolarisThreadsStyleCommentsEnabled",
        "PolarisReelsRecoDebugOverlayEnabled",
    ],
    "PolarisProfileReelsTabContentQuery": [
        "PolarisProductTagIndicatorEnabled",
        "PolarisFeaturesViewCountEnabled",
        "PolarisShortDramaEnabled",
    ],
    "PolarisProfileReelsTabContentQuery_connection": [
        "PolarisProductTagIndicatorEnabled",
        "PolarisFeaturesViewCountEnabled",
        "PolarisShortDramaEnabled",
    ],
    "PolarisPostRootQuery": [
        "PolarisAdDebugToolEnabled",
        "PolarisFeaturesViewCountEnabled",
        "PolarisLegalReportEnabled",
        "PolarisLinksInMediaEnabled",
        "PolarisMultiCaptionCarouselEnabled",
        "PolarisProductTagIndicatorEnabled",
        "PolarisShortDramaEnabled",
        "PolarisThreadsStyleCommentsEnabled",
    ],
}


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    headers: dict[str, str]
    text: str
    cookies: dict[str, str]


class HttpTransport(Protocol):
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        cookies: dict[str, str],
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> HttpResponse: ...


class CurlCffiTransport:
    """Default production HTTP transport using curl_cffi Firefox impersonation."""

    def __init__(self, *, impersonate: str = "firefox", timeout: float = 30.0) -> None:
        self._impersonate = impersonate
        self._timeout = timeout
        self._session: AsyncSession | None = None

    def _get_session(self) -> AsyncSession:
        if self._session is None:
            self._session = AsyncSession(
                impersonate=self._impersonate,
                allow_redirects=False,
                timeout=self._timeout,
            )
        return self._session

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        cookies: dict[str, str],
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> HttpResponse:
        session = self._get_session()
        resp = await session.request(
            method,
            url,
            headers=headers,
            cookies=cookies,
            params=params,
            data=data,
            allow_redirects=False,
            timeout=self._timeout,
        )
        return HttpResponse(
            status_code=int(resp.status_code),
            headers={str(k): str(v) for k, v in resp.headers.items()},
            text=resp.text,
            cookies={str(k): str(v) for k, v in resp.cookies.items()},
        )

    async def aclose(self) -> None:
        if self._session is not None:
            session = self._session
            self._session = None
            await session.close()


_CDN_OPS_CACHE_TTL_SECONDS = 3600.0
_CDN_OPS_CACHE: dict[str, str] = {}  # only doc_ids found in JS files, never defaults
_CDN_PROVIDERS_CACHE: dict[str, list[str]] = {}
_CDN_SCANNED_URLS_CACHE: set[str] = set()
_CDN_CACHE_EXPIRES_AT: float = 0.0


def clear_cdn_ops_cache() -> None:
    """Clear process-level cached Relay doc_ids and providers."""
    global _CDN_CACHE_EXPIRES_AT
    _CDN_OPS_CACHE.clear()
    _CDN_PROVIDERS_CACHE.clear()
    _CDN_SCANNED_URLS_CACHE.clear()
    _CDN_CACHE_EXPIRES_AT = 0.0


@dataclass(frozen=True)
class ProfileInfo:
    user_id: str
    username: str
    is_private: bool
    followed_by_viewer: bool


@dataclass(frozen=True)
class FeedPage:
    items: list[MediaItem]
    next_max_id: str | None
    more_available: bool


def _get_header(headers: dict[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def _parse_json_dict(text: str, content_type: str) -> dict[str, Any] | None:
    ctype = content_type.lower()
    if "json" not in ctype and "javascript" not in ctype:
        return None
    cleaned = text.lstrip()
    if cleaned.startswith("for (;;);"):
        cleaned = cleaned[len("for (;;);") :].lstrip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        pass
    # Instagram GraphQL may stream newline-delimited JSON chunks; parse the primary envelope.
    first_line = cleaned.splitlines()[0].strip()
    if not first_line:
        return None
    try:
        parsed = json.loads(first_line)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _require_complete_feed_page(
    conn: dict[str, Any], feed_name: str
) -> tuple[list[Any], dict[str, Any]]:
    """Return (edges, page_info), or abort: a cut page must not look like the end of the feed."""
    edges = conn.get("edges")
    page_info = conn.get("page_info")
    for field_name, ok in (
        ("edges", isinstance(edges, list)),
        ("page_info", isinstance(page_info, dict)),
    ):
        if not ok:
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                f"Instagram zwrócił niekompletną stronę listy {feed_name} (brak pola '{field_name}') "
                "— przerwano, aby uniknąć fałszywego wyniku.",
                retryable_read=False,
            )
    return edges, page_info


def is_media_link(url: str) -> bool:
    """Tell if the link leads to one of Instagram's photo and video servers."""
    parts = urlsplit(url)
    return parts.scheme == "https" and (parts.hostname or "").endswith(_MEDIA_HOST_SUFFIXES)


def _links_by_width(versions: Any) -> list[tuple[int, str]]:
    return sorted(
        (v["width"], v["url"])
        for v in (versions if isinstance(versions, list) else [])
        if isinstance(v, dict)
        and isinstance(v.get("width"), int)
        and isinstance(v.get("url"), str)
        and is_media_link(v["url"])
    )


def _image_links(node: dict[str, Any]) -> list[tuple[int, str]]:
    images = node.get("image_versions2")
    return _links_by_width(images.get("candidates") if isinstance(images, dict) else None)


def _media_files(node: dict[str, Any]) -> list[MediaFile]:
    """Return every photo and video of a post in the largest size, or [] when there is no link."""
    slides = node.get("carousel_media")
    files: list[MediaFile] = []
    for slide in slides if isinstance(slides, list) and slides else [node]:
        if not isinstance(slide, dict):
            continue
        images = _image_links(slide)
        videos = _links_by_width(slide.get("video_versions"))
        files.append(
            MediaFile(
                image=images[-1][1] if images else None,
                video=videos[-1][1] if videos else None,
                is_video=bool(videos) or slide.get("media_type") == 2,
            )
        )
    return files if any(f.image or f.video for f in files) else []


def _author_username(media: dict[str, Any]) -> str:
    user = media.get("user")
    return str((user.get("username") if isinstance(user, dict) else None) or "").strip().lower()


class InstagramClient:
    """Async Instagram Polaris GraphQL client backed by a Firefox session cookie jar."""

    WEB_APP_ID = "936619743392459"
    ASBD_ID = "129477"
    BASE_URL = "https://www.instagram.com"
    GRAPHQL_URL = f"{BASE_URL}/api/graphql"
    _PRIMARY_UNSAVE_OP = "PolarisAPIUnsavePostMutation"
    _FALLBACK_UNSAVE_OP = "usePolarisSaveMediaUnsaveMutation"

    def __init__(
        self,
        session: SessionCookies,
        transport: HttpTransport | None = None,
        *,
        discover_cdn_ops: bool | None = None,
    ) -> None:
        self._cookies: dict[str, str] = dict(session.cookies)
        self._ds_user_id: str = str(self._cookies.get("ds_user_id") or "")
        self._transport: HttpTransport = (
            transport if transport is not None else CurlCffiTransport()
        )
        # Enable live static-CDN Relay op discovery for real transport by default; skip in mock tests unless enabled.
        self._discover_cdn_ops: bool = (
            (transport is None) if discover_cdn_ops is None else discover_cdn_ops
        )
        self._ops: dict[str, str] = dict(DEFAULT_RELAY_OPS)
        self._providers: dict[str, list[str]] = {
            k: list(v) for k, v in DEFAULT_RELAY_PROVIDERS.items()
        }
        self._scanned_js_urls: set[str] = set()
        self._discovered_ops: set[str] = set()
        if self._discover_cdn_ops:
            self._adopt_cdn_cache()
        self._lsd: str = ""
        self._fb_dtsg: str = ""
        self._tokens_bootstrapped: bool = False
        self._user_id_to_username: dict[str, str] = {}
        self._unsave_op_name: str = self._PRIMARY_UNSAVE_OP
        # Awaited with is_write before each request beyond the one the caller counted.
        self.before_extra_request: Callable[[bool], Awaitable[None]] | None = None

    async def _wait_for_extra_request(self, *, is_write: bool) -> None:
        if self.before_extra_request is not None:
            await self.before_extra_request(is_write)

    def set_target_username(self, user_id: str, username: str) -> None:
        """Register username for a user_id (needed for resumed/verify-only runs)."""
        if user_id and username:
            self._user_id_to_username[str(user_id)] = username

    def _build_html_headers(self) -> dict[str, str]:
        return {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

    def _build_graphql_headers(self, op_name: str, referer: str | None = None) -> dict[str, str]:
        headers = {
            "X-IG-App-ID": self.WEB_APP_ID,
            "X-ASBD-ID": self.ASBD_ID,
            "X-CSRFToken": self._cookies.get("csrftoken", ""),
            "X-FB-Friendly-Name": op_name,
            "Origin": self.BASE_URL,
            "Referer": referer or f"{self.BASE_URL}/",
            "Accept": "*/*",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }
        if self._lsd:
            headers["X-FB-LSD"] = self._lsd
        return headers

    def _build_rest_headers(self, *, referer: str | None = None) -> dict[str, str]:
        return {
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": referer or f"{self.BASE_URL}/",
            "X-CSRFToken": self._cookies.get("csrftoken", ""),
            "X-IG-App-ID": self.WEB_APP_ID,
            "X-IG-WWW-Claim": "0",
            "X-Requested-With": "XMLHttpRequest",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }

    def _rotate_cookies(self, resp: HttpResponse) -> None:
        new_csrf = resp.cookies.get("csrftoken")
        if new_csrf:
            self._cookies["csrftoken"] = new_csrf

    async def _send_raw(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        send_cookies: bool = True,
    ) -> HttpResponse:
        try:
            resp = await self._transport.request(
                method,
                url,
                headers=headers,
                cookies=dict(self._cookies) if send_cookies else {},
                params=params,
                data=data,
            )
        except InstagramSafetyAbort:
            raise
        except Exception as exc:
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                f"Błąd połączenia sieciowego z Instagramem: {exc}",
                retryable_read=True,
            ) from exc

        if send_cookies:
            self._rotate_cookies(resp)
        return resp

    def _classify_or_parse(self, resp: HttpResponse) -> dict[str, Any]:
        content_type = _get_header(resp.headers, "content-type") or ""
        location = _get_header(resp.headers, "location")
        body = _parse_json_dict(resp.text, content_type)
        err = classify_response_error(resp.status_code, body, content_type, location)
        if err is not None:
            raise err
        assert body is not None
        return body

    def _adopt_cdn_cache(self) -> None:
        if time.monotonic() >= _CDN_CACHE_EXPIRES_AT:
            clear_cdn_ops_cache()
        self._ops.update(_CDN_OPS_CACHE)
        self._providers.update(_CDN_PROVIDERS_CACHE)
        self._scanned_js_urls.update(_CDN_SCANNED_URLS_CACHE)
        self._discovered_ops.update(_CDN_OPS_CACHE)

    async def _discover_ops_from_html(self, html: str) -> None:
        global _CDN_CACHE_EXPIRES_AT
        if not self._discover_cdn_ops:
            return
        self._adopt_cdn_cache()

        js_urls = {u.replace("\\/", "/") for u in _CDN_JS_RE.findall(html)}
        unseen_urls = sorted(js_urls - self._scanned_js_urls)
        sem = asyncio.Semaphore(8)

        async def _scan(url: str) -> None:
            async with sem:
                try:
                    resp = await self._send_raw(
                        "GET",
                        url,
                        headers={"Accept": "*/*"},
                        send_cookies=False,
                    )
                except Exception:
                    return
                if resp.status_code != 200 or not resp.text:
                    return
                _CDN_SCANNED_URLS_CACHE.add(url)
                for name, doc_id in _OP_RE.findall(resp.text):
                    if name in self._ops:
                        _CDN_OPS_CACHE[name] = doc_id
                for name, deps_raw in _GRAPHQL_DEPS_RE.findall(resp.text):
                    if name in self._ops:
                        pvs = sorted(set(_RELAY_PROVIDER_RE.findall(deps_raw)))
                        if pvs:
                            _CDN_PROVIDERS_CACHE[name] = pvs

        while unseen_urls and not self._discovered_ops >= self._ops.keys():
            batch, unseen_urls = unseen_urls[:25], unseen_urls[25:]
            _CDN_CACHE_EXPIRES_AT = time.monotonic() + _CDN_OPS_CACHE_TTL_SECONDS
            await asyncio.gather(*(_scan(u) for u in batch))
            if _CDN_SCANNED_URLS_CACHE.isdisjoint(batch):
                return  # The CDN does not answer; do not wait for a timeout of every file.
            self._adopt_cdn_cache()

    async def _bootstrap_html(self, path: str) -> tuple[str, str | None]:
        """Fetch an Instagram HTML page to extract live lsd/fb_dtsg tokens and optional profile_id."""
        url = f"{self.BASE_URL}{path}"
        resp = await self._send_raw("GET", url, headers=self._build_html_headers())

        if 300 <= resp.status_code < 400:
            location = _get_header(resp.headers, "location")
            err = classify_response_error(resp.status_code, None, "", location)
            if err is not None:
                raise err

        if resp.status_code == 404:
            content_type = _get_header(resp.headers, "content-type") or ""
            body = _parse_json_dict(resp.text, content_type)
            if body is not None:
                err = classify_response_error(resp.status_code, body, content_type, None)
                if err is not None and err.code in _SECURITY_ABORT_CODES:
                    raise err
            return resp.text, None

        if resp.status_code == 429:
            raise InstagramSafetyAbort(
                AbortCode.RATE_LIMITED,
                "Instagram ograniczył liczbę zapytań (HTTP 429).",
                retryable_read=True,
            )

        if resp.status_code >= 400:
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                f"Instagram zwrócił błąd strony (HTTP {resp.status_code}) dla {path}.",
                retryable_read=resp.status_code >= 500,
            )

        html = resp.text
        if 'class="no-js not-logged-in' in html and '"DTSGInitialData"' not in html:
            raise InstagramSafetyAbort(
                AbortCode.SESSION_EXPIRED,
                "Sesja Instagrama wygasła lub nie jest zalogowana w Firefoxie.",
                retryable_read=False,
            )

        m_lsd = _LSD_RE.search(html)
        if m_lsd:
            self._lsd = m_lsd.group(1)
        m_dtsg = _DTSG_RE.search(html)
        if m_dtsg:
            self._fb_dtsg = m_dtsg.group(1)

        await self._discover_ops_from_html(html)

        m_pid = _PROFILE_ID_RE.search(html)
        return html, (m_pid.group(1) if m_pid else None)

    async def _ensure_tokens(self) -> None:
        if self._lsd and self._fb_dtsg:
            return
        if not self._tokens_bootstrapped:
            await self._wait_for_extra_request(is_write=False)
            await self._bootstrap_html("/")
            self._tokens_bootstrapped = True
        if not (self._lsd and self._fb_dtsg):
            raise InstagramSafetyAbort(
                AbortCode.SESSION_EXPIRED,
                "Nie udało się odczytać tokenów sesyjnych Instagrama (lsd/fb_dtsg) — sesja może być nieaktywna lub strona wymaga weryfikacji.",
                retryable_read=False,
            )

    def _with_relay_providers(self, op_name: str, variables: dict[str, Any]) -> dict[str, Any]:
        merged = dict(variables)
        for pv in self._providers.get(op_name, ()):
            key = f"__relay_internal__pv__{pv}relayprovider"
            merged.setdefault(key, False)
        return merged

    async def _post_graphql(
        self,
        op_name: str,
        variables: dict[str, Any],
        *,
        referer: str | None = None,
    ) -> dict[str, Any]:
        await self._ensure_tokens()
        doc_id = self._ops[op_name]
        merged_vars = self._with_relay_providers(op_name, variables)
        payload: dict[str, str] = {
            "av": self._ds_user_id,
            "__user": "0",
            "__a": "1",
            "lsd": self._lsd,
            "fb_dtsg": self._fb_dtsg,
            "doc_id": doc_id,
            "variables": json.dumps(merged_vars, separators=(",", ":")),
        }
        resp = await self._send_raw(
            "POST",
            self.GRAPHQL_URL,
            headers=self._build_graphql_headers(op_name, referer=referer),
            data=payload,
        )
        return self._classify_or_parse(resp)

    @staticmethod
    def _parse_saved_flag(
        node: dict[str, Any],
        *,
        require_saved_flag: bool,
        missing_message: str,
    ) -> bool | None:
        has_saved_key = "has_viewer_saved" in node
        if require_saved_flag and not has_saved_key:
            raise InstagramSafetyAbort(
                AbortCode.SCHEMA_MISSING_SAVED_FLAG,
                missing_message,
                retryable_read=False,
            )
        if not has_saved_key:
            return None
        raw_saved = node["has_viewer_saved"]
        if raw_saved is not None and not isinstance(raw_saved, bool):
            raise InstagramSafetyAbort(
                AbortCode.SCHEMA_MISSING_SAVED_FLAG,
                "Pole 'has_viewer_saved' ma nieoczekiwany typ — przerwano, aby uniknąć fałszywego wyniku.",
                retryable_read=False,
            )
        return raw_saved is True

    def _parse_media_item(
        self,
        node: Any,
        *,
        from_clips_endpoint: bool = False,
        require_saved_flag: bool = True,
    ) -> MediaItem:
        if not isinstance(node, dict):
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                "Odpowiedź Instagrama zawiera nieprawidłowy obiekt posta/rolki.",
                retryable_read=False,
            )

        has_viewer_saved = self._parse_saved_flag(
            node,
            require_saved_flag=require_saved_flag,
            missing_message=(
                "Odpowiedź Instagrama nie zawiera pola 'has_viewer_saved' — "
                "przerwano, aby uniknąć fałszywego wyniku 0 zapisanych treści."
            ),
        )

        raw_pk = node.get("pk")
        if raw_pk is not None and str(raw_pk) != "":
            media_pk = str(raw_pk)
        else:
            raw_id = str(node.get("id") or "")
            media_pk = raw_id.split("_", 1)[0] if raw_id else ""

        code = str(node.get("code") or "")
        if not media_pk or not code:
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                "Odpowiedź Instagrama zawiera niekompletny obiekt posta/rolki (brak pk lub code).",
                retryable_read=False,
            )

        product_type = str(node.get("product_type") or "").lower()
        is_reel = product_type == "clips" or (from_clips_endpoint and not product_type)
        kind = MediaKind.REEL if is_reel else MediaKind.POST
        url = (
            f"{self.BASE_URL}/reel/{code}/"
            if kind == MediaKind.REEL
            else f"{self.BASE_URL}/p/{code}/"
        )
        images = _image_links(node)
        return MediaItem(
            media_pk=media_pk,
            code=code,
            kind=kind,
            url=url,
            has_viewer_saved=has_viewer_saved,
            thumbnail_url=images[0][1] if images else None,
            media=_media_files(node),
            author_username=_author_username(node) or None,
        )

    async def verify_session(self) -> tuple[str, str]:
        if not self._ds_user_id:
            raise InstagramSafetyAbort(
                AbortCode.SESSION_EXPIRED,
                "Brak ciasteczka ds_user_id w aktywnej sesji Firefoxa.",
                retryable_read=False,
            )
        body = await self._post_graphql(
            "PolarisProfilePageContentQuery",
            {"id": self._ds_user_id, "enable_integrity_filters": True},
        )
        data = body.get("data")
        user = data.get("user") if isinstance(data, dict) else None
        if not isinstance(user, dict) or not user.get("username"):
            raise InstagramSafetyAbort(
                AbortCode.SESSION_EXPIRED,
                "Instagram nie potwierdził aktywnej sesji użytkownika.",
                retryable_read=False,
            )
        user_id = str(user.get("pk") or user.get("id") or self._ds_user_id)
        username = str(user["username"])
        return user_id, username

    async def get_profile(self, username: str) -> ProfileInfo:
        _html, profile_id = await self._bootstrap_html(f"/{username}/")
        if not profile_id:
            raise InstagramSafetyAbort(
                AbortCode.PROFILE_NOT_FOUND,
                f"Nie znaleziono profilu Instagrama '@{username}'.",
                retryable_read=False,
            )

        await self._wait_for_extra_request(is_write=False)
        body = await self._post_graphql(
            "PolarisProfilePageContentQuery",
            {"id": profile_id, "enable_integrity_filters": True},
            referer=f"{self.BASE_URL}/{username}/",
        )
        data = body.get("data")
        user = data.get("user") if isinstance(data, dict) else None
        if not isinstance(user, dict) or not (user.get("pk") or user.get("id")):
            raise InstagramSafetyAbort(
                AbortCode.PROFILE_NOT_FOUND,
                f"Nie znaleziono profilu Instagrama '@{username}'.",
                retryable_read=False,
            )

        user_id = str(user.get("pk") or user.get("id") or profile_id)
        resolved_username = str(user.get("username") or username)
        friendship = user.get("friendship_status")
        followed_by_viewer = (
            bool(friendship.get("following", False))
            if isinstance(friendship, dict)
            else bool(user.get("followed_by_viewer", False))
        )
        self._user_id_to_username[user_id] = resolved_username
        return ProfileInfo(
            user_id=user_id,
            username=resolved_username,
            is_private=bool(user.get("is_private", False)),
            followed_by_viewer=followed_by_viewer,
        )

    async def fetch_posts_page(
        self,
        user_id: str,
        max_id: str | None = None,
        count: int = 33,
    ) -> FeedPage:
        target_username = self._user_id_to_username.get(str(user_id))
        if not target_username:
            prof_body = await self._post_graphql(
                "PolarisProfilePageContentQuery",
                {"id": str(user_id), "enable_integrity_filters": True},
            )
            user_obj = (prof_body.get("data") or {}).get("user") or {}
            target_username = str(user_obj.get("username") or "")
            if not target_username:
                raise InstagramSafetyAbort(
                    AbortCode.PROFILE_NOT_FOUND,
                    f"Nie udało się ustalić nazwy użytkownika dla ID {user_id}.",
                    retryable_read=False,
                )
            self._user_id_to_username[str(user_id)] = target_username
            await self._wait_for_extra_request(is_write=False)

        base_data = {
            "count": count,
            "include_reel_media_seen_timestamp": True,
            "include_relationship_info": True,
            "latest_besties_reel_media": True,
            "latest_reel_media": True,
        }
        referer = f"{self.BASE_URL}/{target_username}/"
        if max_id is None:
            body = await self._post_graphql(
                "PolarisProfilePostsQuery",
                {"data": base_data, "username": target_username},
                referer=referer,
            )
        else:
            body = await self._post_graphql(
                "PolarisProfilePostsTabContentQuery_connection",
                {
                    "after": max_id,
                    "before": None,
                    "data": base_data,
                    "first": count,
                    "last": None,
                    "username": target_username,
                    "include_multi_captions": False,
                    "pass_links_in_media_enabled": False,
                    "pass_product_tag_indicator_enabled": False,
                },
                referer=referer,
            )

        data = body.get("data")
        conn = (
            data.get("xdt_api__v1__feed__user_timeline_graphql_connection")
            if isinstance(data, dict)
            else None
        )
        if not isinstance(conn, dict):
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                "Instagram zwrócił niekompletną odpowiedź listy postów (brak obiektu connection) — przerwano, aby uniknąć fałszywego wyniku.",
                retryable_read=False,
            )

        edges, page_info = _require_complete_feed_page(conn, "postów")
        items: list[MediaItem] = []
        for edge in edges:
            node = edge.get("node", edge) if isinstance(edge, dict) else edge
            items.append(
                self._parse_media_item(
                    node,
                    from_clips_endpoint=False,
                    require_saved_flag=True,
                )
            )

        more_available = bool(page_info.get("has_next_page", False))
        raw_next = page_info.get("end_cursor")
        next_max_id = str(raw_next) if raw_next is not None and str(raw_next) != "" else None
        return FeedPage(
            items=items,
            next_max_id=next_max_id,
            more_available=more_available,
        )

    async def fetch_reels_page(
        self,
        user_id: str,
        max_id: str | None = None,
        page_size: int = 12,
    ) -> FeedPage:
        target_username = self._user_id_to_username.get(str(user_id))
        referer = (
            f"{self.BASE_URL}/{target_username}/reels/"
            if target_username
            else f"{self.BASE_URL}/"
        )
        base_data = {
            "include_feed_video": True,
            "page_size": page_size,
            "target_user_id": str(user_id),
        }
        if max_id is None:
            body = await self._post_graphql(
                "PolarisProfileReelsTabContentQuery",
                {
                    "after": None,
                    "data": base_data,
                    "first": page_size,
                    "user_id": str(user_id),
                },
                referer=referer,
            )
        else:
            body = await self._post_graphql(
                "PolarisProfileReelsTabContentQuery_connection",
                {
                    "after": max_id,
                    "data": base_data,
                    "first": page_size,
                    "id": str(user_id),
                    "showProductTagBadge": False,
                },
                referer=referer,
            )

        data = body.get("data")
        conn: dict[str, Any] | None = None
        if isinstance(data, dict):
            user_holder = data.get("fetch__XDTUserDict") or data.get("node")
            if isinstance(user_holder, dict) and isinstance(
                user_holder.get("clips_connection"), dict
            ):
                conn = user_holder["clips_connection"]
            elif isinstance(data.get("xdt_api__v1__clips__user__connection_v2"), dict):
                conn = data["xdt_api__v1__clips__user__connection_v2"]

        if not isinstance(conn, dict):
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                "Instagram zwrócił niekompletną odpowiedź listy rolek (brak obiektu connection) — przerwano, aby uniknąć fałszywego wyniku.",
                retryable_read=False,
            )

        edges, page_info = _require_complete_feed_page(conn, "rolek")
        items: list[MediaItem] = []
        for edge in edges:
            node = edge.get("node", edge) if isinstance(edge, dict) else edge
            media = (
                node.get("media", node)
                if isinstance(node, dict) and isinstance(node.get("media"), dict)
                else node
            )
            items.append(
                self._parse_media_item(
                    media,
                    from_clips_endpoint=True,
                    require_saved_flag=False,
                )
            )

        more_available = bool(page_info.get("has_next_page", False))
        raw_next = page_info.get("end_cursor")
        next_max_id = str(raw_next) if raw_next is not None and str(raw_next) != "" else None
        return FeedPage(
            items=items,
            next_max_id=next_max_id,
            more_available=more_available,
        )

    async def fetch_media_saved_status(self, code: str) -> bool:
        return (await self.fetch_media_details(code))[0]

    async def fetch_media_details(self, code: str) -> tuple[bool, list[MediaFile]]:
        """Read has_viewer_saved and the file links of one post, which the Reels tab does not give."""
        body = await self._post_graphql(
            "PolarisPostRootQuery",
            {"shortcode": code, "include_longform_landscape_cover": False},
            referer=f"{self.BASE_URL}/reel/{code}/",
        )
        data = body.get("data")
        info = (
            data.get("xdt_api__v1__media__shortcode__web_info")
            if isinstance(data, dict)
            else None
        )
        items = info.get("items") if isinstance(info, dict) else None
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                f"Nie udało się odczytać szczegółów rolki/posta '{code}'.",
                retryable_read=False,
            )
        media = items[0]
        is_saved = self._parse_saved_flag(
            media,
            require_saved_flag=True,
            missing_message=(
                "Odpowiedź szczegółów rolki nie zawiera pola 'has_viewer_saved', "
                "przerwano dla bezpieczeństwa wyniku."
            ),
        )
        return bool(is_saved), _media_files(media)

    async def unsave_media(self, media_pk: str) -> None:
        variables = {"input": {"media_id": str(media_pk)}}
        try:
            body = await self._post_graphql(self._unsave_op_name, variables)
        except InstagramSafetyAbort as exc:
            if (
                exc.code not in _SECURITY_ABORT_CODES
                # A network error or HTTP 5xx says nothing about the mutation itself.
                and not exc.retryable_read
                and self._unsave_op_name == self._PRIMARY_UNSAVE_OP
            ):
                await self._wait_for_extra_request(is_write=True)
                body = await self._post_graphql(self._FALLBACK_UNSAVE_OP, variables)
                self._unsave_op_name = self._FALLBACK_UNSAVE_OP
            else:
                raise

        data = body.get("data")
        unsave_res = data.get("xig_media_unsave") if isinstance(data, dict) else None
        if not isinstance(unsave_res, dict):
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                f"Nieoczekiwana odpowiedź mutacji odzapisu dla media_pk={media_pk}.",
                retryable_read=False,
            )

    async def fetch_saved_total_count(self) -> int | None:
        """Read-only lookup of total saved media count via ALL_MEDIA_AUTO_COLLECTION."""
        body = await self._post_graphql(
            "PolarisProfileSavedTabContentQuery",
            {"collection_types": ["ALL_MEDIA_AUTO_COLLECTION"], "first": 1},
        )
        data = body.get("data")
        viewer = data.get("viewer") if isinstance(data, dict) else None
        conn = (
            viewer.get("collections_unified_with_auto_collections")
            if isinstance(viewer, dict)
            else None
        )
        edges = conn.get("edges") if isinstance(conn, dict) else None
        if not isinstance(edges, list):
            return None

        fallback_count: int | None = None
        for edge in edges:
            node = edge.get("node") if isinstance(edge, dict) else None
            if not isinstance(node, dict):
                continue
            raw_count = node.get("collection_media_count")
            if not isinstance(raw_count, int) or isinstance(raw_count, bool) or raw_count < 0:
                continue
            if node.get("__typename") == "IGAllMediaAutoCollection":
                return raw_count
            if fallback_count is None:
                fallback_count = raw_count
        return fallback_count

    async def fetch_saved_posts_page(
        self,
        max_id: str | None = None,
        *,
        count: int = 50,
    ) -> SavedIndexPage:
        """Read-only paginated fetch of authenticated user's saved posts with author usernames."""
        params: dict[str, str] = {"count": str(max(1, int(count)))}
        if max_id:
            params["max_id"] = str(max_id)

        resp = await self._send_raw(
            "GET",
            f"{self.BASE_URL}/api/v1/feed/saved/posts/",
            headers=self._build_rest_headers(),
            params=params,
        )
        body = self._classify_or_parse(resp)
        raw_items = body.get("items")
        if not isinstance(raw_items, list):
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                "Instagram zwrócił niekompletną odpowiedź listy zapisanych postów.",
                retryable_read=False,
            )

        parsed_items: list[SavedIndexItem] = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            media = entry.get("media")
            if not isinstance(media, dict):
                continue

            raw_pk = media.get("pk")
            if raw_pk is not None and str(raw_pk) != "":
                media_pk = str(raw_pk)
            else:
                raw_id = str(media.get("id") or "")
                media_pk = raw_id.split("_", 1)[0] if raw_id else ""

            code = str(media.get("code") or "").strip()
            user = media.get("user")
            username = _author_username(media)
            if not media_pk or not code or not username:
                continue

            raw_author_id = (
                user.get("pk") or user.get("id") if isinstance(user, dict) else None
            )
            author_user_id = (
                str(raw_author_id)
                if raw_author_id is not None and str(raw_author_id) != ""
                else None
            )
            product_type = str(media.get("product_type") or "").lower()
            kind = MediaKind.REEL if product_type == "clips" else MediaKind.POST
            parsed_items.append(
                SavedIndexItem(
                    media_pk=media_pk,
                    code=code,
                    kind=kind,
                    author_username=username,
                    author_user_id=author_user_id,
                )
            )

        raw_next = body.get("next_max_id")
        next_max_id = str(raw_next) if raw_next is not None and str(raw_next) != "" else None
        more_available = bool(body.get("more_available", False))
        return SavedIndexPage(
            items=parsed_items,
            next_max_id=next_max_id,
            more_available=more_available,
        )

    async def aclose(self) -> None:
        try:
            aclose_fn = getattr(self._transport, "aclose", None)
            if callable(aclose_fn):
                await aclose_fn()
        finally:
            self._cookies.clear()
            self._lsd = ""
            self._fb_dtsg = ""
