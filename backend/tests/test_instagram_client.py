"""Tests for the Firefox-impersonated Instagram Polaris GraphQL client."""

from __future__ import annotations

import json
from typing import Any

import pytest

from backend.app.instagram_client import (
    DEFAULT_RELAY_OPS,
    CurlCffiTransport,
    FeedPage,
    HttpResponse,
    InstagramClient,
    ProfileInfo,
    clear_cdn_ops_cache,
)
from backend.app.models import AbortCode, MediaKind, SessionCookies
from backend.app.rate_limiter import InstagramSafetyAbort


class MockTransport:
    def __init__(self, responses: list[HttpResponse | Exception]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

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
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "cookies": dict(cookies),
                "params": dict(params) if params is not None else None,
                "data": dict(data) if data is not None else None,
            }
        )
        next_item = self.responses.pop(0)
        if isinstance(next_item, Exception):
            raise next_item
        return next_item

    async def aclose(self) -> None:
        self.closed = True


def _session() -> SessionCookies:
    return SessionCookies(
        cookies={"sessionid": "s1", "ds_user_id": "99", "csrftoken": "csrf1"},
        profile_name="default-release",
        container=None,
    )


def _html_bootstrap(profile_id: str | None = "555", js_url: str | None = None) -> HttpResponse:
    parts = [
        '<html><script>["LSD",[],{"token":"lsd_tok_1"}],["DTSGInitialData",[],{"token":"dtsg_tok_1"}]</script>'
    ]
    if profile_id is not None:
        parts.append(f'<script>{{"profile_id":"{profile_id}"}}</script>')
    if js_url is not None:
        parts.append(f'<script src="{js_url}"></script>')
    parts.append("</html>")
    return HttpResponse(200, {"content-type": "text/html; charset=utf-8"}, "".join(parts), {})


def _gql_resp(
    payload: dict[str, Any],
    *,
    status_code: int = 200,
    content_type: str = "text/javascript; charset=utf-8",
    prefix: str = "for (;;);",
    cookies: dict[str, str] | None = None,
) -> HttpResponse:
    return HttpResponse(
        status_code,
        {"content-type": content_type},
        f"{prefix}{json.dumps(payload)}",
        cookies or {},
    )


async def test_fetches_profile_posts_and_reels_with_canonical_urls_and_csrf_rotation() -> None:
    transport = MockTransport(
        [
            # 1. GET /creator/ HTML bootstrap
            _html_bootstrap(profile_id="555"),
            # 2. POST /api/graphql PolarisProfilePageContentQuery (with rotated csrftoken)
            _gql_resp(
                {
                    "data": {
                        "user": {
                            "pk": "555",
                            "username": "creator",
                            "media_count": 1200,
                            "is_private": False,
                            "friendship_status": {"following": True},
                        }
                    }
                },
                cookies={"csrftoken": "csrf2"},
            ),
            # 3. POST /api/graphql PolarisProfilePostsQuery (page 1)
            _gql_resp(
                {
                    "data": {
                        "xdt_api__v1__feed__user_timeline_graphql_connection": {
                            "edges": [
                                {"node": {"pk": "101", "code": "POST1", "product_type": "feed", "has_viewer_saved": True}},
                                {"node": {"pk": "102", "code": "REEL1", "product_type": "clips", "has_viewer_saved": None}},
                            ],
                            "page_info": {"end_cursor": "cursor_2", "has_next_page": True},
                        }
                    }
                }
            ),
            # 4. POST /api/graphql PolarisProfilePostsTabContentQuery_connection (page 2)
            _gql_resp(
                {
                    "data": {
                        "xdt_api__v1__feed__user_timeline_graphql_connection": {
                            "edges": [
                                {"node": {"pk": "103", "code": "POST2", "product_type": "feed", "has_viewer_saved": False}},
                            ],
                            "page_info": {"end_cursor": None, "has_next_page": False},
                        }
                    }
                }
            ),
            # 5. POST /api/graphql PolarisProfileReelsTabContentQuery_connection (page 2, omits has_viewer_saved)
            _gql_resp(
                {
                    "data": {
                        "fetch__XDTUserDict": {
                            "clips_connection": {
                                "edges": [
                                    {"node": {"media": {"pk": "104", "code": "REEL2", "product_type": "clips"}}}
                                ],
                                "page_info": {"end_cursor": None, "has_next_page": False},
                            }
                        }
                    }
                }
            ),
            # 6. POST /api/graphql PolarisPostRootQuery (single reel saved lookup)
            _gql_resp(
                {
                    "data": {
                        "xdt_api__v1__media__shortcode__web_info": {
                            "items": [{"pk": "104", "code": "REEL2", "has_viewer_saved": True}]
                        }
                    }
                }
            ),
        ]
    )
    client = InstagramClient(_session(), transport=transport)

    profile = await client.get_profile("creator")
    assert profile == ProfileInfo(
        user_id="555",
        username="creator",
        is_private=False,
        followed_by_viewer=True,
    )
    assert transport.calls[1]["url"] == InstagramClient.GRAPHQL_URL
    assert transport.calls[1]["headers"]["X-IG-App-ID"] == InstagramClient.WEB_APP_ID
    assert transport.calls[1]["headers"]["X-CSRFToken"] == "csrf1"
    assert transport.calls[1]["headers"]["X-FB-LSD"] == "lsd_tok_1"
    assert transport.calls[1]["data"]["doc_id"] == DEFAULT_RELAY_OPS["PolarisProfilePageContentQuery"]

    posts_p1 = await client.fetch_posts_page("555")
    assert isinstance(posts_p1, FeedPage)
    assert transport.calls[2]["headers"]["X-CSRFToken"] == "csrf2"  # rotated CSRF applied
    assert transport.calls[2]["cookies"]["csrftoken"] == "csrf2"
    assert transport.calls[2]["data"]["doc_id"] == DEFAULT_RELAY_OPS["PolarisProfilePostsQuery"]
    assert posts_p1.next_max_id == "cursor_2"
    assert posts_p1.more_available is True
    assert posts_p1.items[0].url == "https://www.instagram.com/p/POST1/"
    assert posts_p1.items[0].kind == MediaKind.POST
    assert posts_p1.items[0].has_viewer_saved is True
    assert posts_p1.items[1].url == "https://www.instagram.com/reel/REEL1/"
    assert posts_p1.items[1].kind == MediaKind.REEL
    assert posts_p1.items[1].has_viewer_saved is False  # None in XDT posts grid means unsaved

    posts_p2 = await client.fetch_posts_page("555", max_id="cursor_2")
    assert transport.calls[3]["data"]["doc_id"] == DEFAULT_RELAY_OPS["PolarisProfilePostsTabContentQuery_connection"]
    assert posts_p2.more_available is False

    reels = await client.fetch_reels_page("555", max_id="reel_cur_1")
    assert transport.calls[4]["data"]["doc_id"] == DEFAULT_RELAY_OPS["PolarisProfileReelsTabContentQuery_connection"]
    assert reels.more_available is False
    assert reels.items[0].url == "https://www.instagram.com/reel/REEL2/"
    assert reels.items[0].kind == MediaKind.REEL
    assert reels.items[0].has_viewer_saved is None  # reels grid omits flag; resolved via PostRootQuery

    assert await client.fetch_media_saved_status("REEL2") is True
    assert transport.calls[5]["data"]["doc_id"] == DEFAULT_RELAY_OPS["PolarisPostRootQuery"]


async def test_unsave_falls_back_to_secondary_mutation_and_caches_it() -> None:
    transport = MockTransport(
        [
            _html_bootstrap(profile_id=None),
            _gql_resp({"errors": [{"message": "unknown doc_id"}], "data": None}),
            _gql_resp({"data": {"xig_media_unsave": {"media": {"id": "101_555"}}}}),
            _gql_resp({"data": {"xig_media_unsave": {"media": {"id": "102_555"}}}}),
        ]
    )
    client = InstagramClient(_session(), transport=transport)

    await client.unsave_media("101")
    await client.unsave_media("102")

    assert transport.calls[1]["data"]["doc_id"] == DEFAULT_RELAY_OPS["PolarisAPIUnsavePostMutation"]
    assert transport.calls[2]["data"]["doc_id"] == DEFAULT_RELAY_OPS["usePolarisSaveMediaUnsaveMutation"]
    assert transport.calls[3]["data"]["doc_id"] == DEFAULT_RELAY_OPS["usePolarisSaveMediaUnsaveMutation"]  # cached


async def test_unsave_does_not_fallback_on_security_or_rate_limit_errors() -> None:
    transport = MockTransport(
        [
            _html_bootstrap(profile_id=None),
            _gql_resp({"message": "Please wait a few minutes"}, status_code=429, prefix=""),
            _gql_resp({"data": {"xig_media_unsave": None}}),
        ]
    )
    client = InstagramClient(_session(), transport=transport)

    with pytest.raises(InstagramSafetyAbort) as exc1:
        await client.unsave_media("101")
    assert exc1.value.code == AbortCode.RATE_LIMITED
    assert len(transport.calls) == 2  # bootstrap + 1 unsave call, no fallback

    with pytest.raises(InstagramSafetyAbort) as exc2:
        await client.unsave_media("102")
    assert exc2.value.code == AbortCode.NETWORK_ERROR


async def test_http_200_html_login_wall_and_soft_block_classified_without_retry() -> None:
    transport = MockTransport(
        [
            _html_bootstrap(profile_id=None),
            HttpResponse(200, {"content-type": "text/html"}, "<html>Login</html>", {}),
            _gql_resp({"status": "fail", "message": "feedback_required"}, prefix=""),
            HttpResponse(200, {"content-type": "application/json"}, "{not valid json", {}),
        ]
    )
    client = InstagramClient(_session(), transport=transport)
    client.set_target_username("555", "creator")

    with pytest.raises(InstagramSafetyAbort) as exc1:
        await client.fetch_posts_page("555")
    assert exc1.value.code == AbortCode.SESSION_EXPIRED
    assert exc1.value.retryable_read is False

    with pytest.raises(InstagramSafetyAbort) as exc2:
        await client.unsave_media("101")
    assert exc2.value.code == AbortCode.FEEDBACK_REQUIRED
    assert exc2.value.retryable_read is False

    with pytest.raises(InstagramSafetyAbort) as exc3:
        await client.fetch_posts_page("555")
    assert exc3.value.code == AbortCode.SESSION_EXPIRED
    assert exc3.value.retryable_read is False


async def test_missing_has_viewer_saved_raises_schema_error() -> None:
    transport = MockTransport(
        [
            _html_bootstrap(profile_id=None),
            _gql_resp(
                {
                    "data": {
                        "xdt_api__v1__feed__user_timeline_graphql_connection": {
                            "edges": [{"node": {"pk": "101", "code": "POST1", "product_type": "feed"}}],
                            "page_info": {"end_cursor": None, "has_next_page": False},
                        }
                    }
                }
            ),
            _gql_resp(
                {
                    "data": {
                        "xdt_api__v1__media__shortcode__web_info": {
                            "items": [{"pk": "102", "code": "REEL1"}]
                        }
                    }
                }
            ),
        ]
    )
    client = InstagramClient(_session(), transport=transport)
    client.set_target_username("555", "creator")

    with pytest.raises(InstagramSafetyAbort) as exc1:
        await client.fetch_posts_page("555")
    assert exc1.value.code == AbortCode.SCHEMA_MISSING_SAVED_FLAG
    assert exc1.value.retryable_read is False

    with pytest.raises(InstagramSafetyAbort) as exc2:
        await client.fetch_media_saved_status("REEL1")
    assert exc2.value.code == AbortCode.SCHEMA_MISSING_SAVED_FLAG
    assert exc2.value.retryable_read is False


async def test_verify_session_returns_user_id_and_username_and_detects_invalid() -> None:
    transport = MockTransport(
        [
            _html_bootstrap(profile_id=None),
            _gql_resp({"data": {"user": {"pk": "99", "username": "logged_user"}}}),
            HttpResponse(
                302,
                {"content-type": "text/html", "Location": "https://www.instagram.com/accounts/login/"},
                "",
                {},
            ),
        ]
    )
    client = InstagramClient(_session(), transport=transport)

    user_id, username = await client.verify_session()
    assert (user_id, username) == ("99", "logged_user")
    assert transport.calls[1]["url"] == InstagramClient.GRAPHQL_URL

    with pytest.raises(InstagramSafetyAbort) as exc:
        await client.verify_session()
    assert exc.value.code == AbortCode.LOGIN_REDIRECT


async def test_get_profile_maps_404_and_null_user_to_profile_not_found() -> None:
    transport = MockTransport(
        [
            HttpResponse(404, {"content-type": "text/html; charset=utf-8"}, "<html>Not Found</html>", {}),
            _html_bootstrap(profile_id=None),
            _html_bootstrap(profile_id="555"),
            _gql_resp({"data": {"user": None}}),
            HttpResponse(
                404,
                {"content-type": "application/json"},
                json.dumps({"message": "checkpoint_required", "checkpoint_url": "/challenge/"}),
                {},
            ),
        ]
    )
    client = InstagramClient(_session(), transport=transport)

    with pytest.raises(InstagramSafetyAbort) as exc_html_404:
        await client.get_profile("ghost_html")
    assert exc_html_404.value.code == AbortCode.PROFILE_NOT_FOUND

    with pytest.raises(InstagramSafetyAbort) as exc_no_pid:
        await client.get_profile("ghost_no_pid")
    assert exc_no_pid.value.code == AbortCode.PROFILE_NOT_FOUND

    with pytest.raises(InstagramSafetyAbort) as exc_null_user:
        await client.get_profile("ghost_null")
    assert exc_null_user.value.code == AbortCode.PROFILE_NOT_FOUND

    with pytest.raises(InstagramSafetyAbort) as exc_checkpoint:
        await client.get_profile("creator")
    assert exc_checkpoint.value.code == AbortCode.CHECKPOINT_REQUIRED


async def test_discovers_live_relay_ops_from_static_cdn_js_when_enabled() -> None:
    clear_cdn_ops_cache()
    js_url = "https://static.cdninstagram.com/rsrc.php/v4/test_bundle.js"
    js_body = (
        '__d("PolarisProfilePostsQuery_instagramRelayOperation",[],(function(t,n,r,o,a,i){a.exports="99999999999999999"}),null);'
        '__d("PolarisProfilePostsQuery.graphql",["PolarisProfilePostsQuery_instagramRelayOperation","CustomFlag.relayprovider"],(function(){}),null);'
    )
    transport = MockTransport(
        [
            _html_bootstrap(profile_id="555", js_url=js_url),
            HttpResponse(200, {"content-type": "application/javascript"}, js_body, {}),
            _gql_resp({"data": {"user": {"pk": "555", "username": "creator", "is_private": False}}}),
        ]
    )
    try:
        client = InstagramClient(_session(), transport=transport, discover_cdn_ops=True)
        await client.get_profile("creator")

        assert client._ops["PolarisProfilePostsQuery"] == "99999999999999999"
        assert client._providers["PolarisProfilePostsQuery"] == ["CustomFlag"]
        assert transport.calls[1]["cookies"] == {}

        transport2 = MockTransport(
            [
                _html_bootstrap(profile_id="555", js_url=js_url),
                _gql_resp({"data": {"user": {"pk": "555", "username": "creator", "is_private": False}}}),
            ]
        )
        client2 = InstagramClient(_session(), transport=transport2, discover_cdn_ops=True)
        await client2.get_profile("creator")
        assert client2._ops["PolarisProfilePostsQuery"] == "99999999999999999"
        assert client2._providers["PolarisProfilePostsQuery"] == ["CustomFlag"]
        assert len(transport2.calls) == 2
    finally:
        clear_cdn_ops_cache()


async def test_graphql_partial_null_errors_and_missing_connection_raise_abort() -> None:
    transport = MockTransport(
        [
            _html_bootstrap(profile_id=None),
            _gql_resp(
                {
                    "data": {"xdt_api__v1__feed__user_timeline_graphql_connection": None},
                    "errors": [{"message": "Transient GraphQL failure"}],
                }
            ),
            _gql_resp({"data": {"unexpected_field": {}}}),
            _gql_resp({"data": {"fetch__XDTUserDict": None}}),
        ]
    )
    client = InstagramClient(_session(), transport=transport)
    client.set_target_username("555", "creator")

    with pytest.raises(InstagramSafetyAbort) as exc_partial:
        await client.fetch_posts_page("555")
    assert exc_partial.value.code == AbortCode.NETWORK_ERROR
    assert "Transient GraphQL failure" in exc_partial.value.reason

    with pytest.raises(InstagramSafetyAbort) as exc_posts_missing:
        await client.fetch_posts_page("555")
    assert exc_posts_missing.value.code == AbortCode.NETWORK_ERROR

    with pytest.raises(InstagramSafetyAbort) as exc_reels_missing:
        await client.fetch_reels_page("555")
    assert exc_reels_missing.value.code == AbortCode.NETWORK_ERROR


async def test_missing_lsd_or_dtsg_tokens_aborts_after_single_bootstrap() -> None:
    transport = MockTransport(
        [
            HttpResponse(
                200,
                {"content-type": "text/html; charset=utf-8"},
                '<html><script>["LSD",[],{"token":"only_lsd"}]</script></html>',
                {},
            ),
        ]
    )
    client = InstagramClient(_session(), transport=transport)
    client.set_target_username("555", "creator")

    with pytest.raises(InstagramSafetyAbort) as exc:
        await client.fetch_posts_page("555")
    assert exc.value.code == AbortCode.SESSION_EXPIRED
    assert len(transport.calls) == 1


async def test_aclose_clears_cookies_and_wraps_transport_errors() -> None:
    session = _session()
    transport = MockTransport([RuntimeError("TLS timeout")])
    client = InstagramClient(session, transport=transport)

    with pytest.raises(InstagramSafetyAbort) as exc:
        await client.get_profile("creator")
    assert exc.value.code == AbortCode.NETWORK_ERROR
    assert exc.value.retryable_read is False

    await client.aclose()
    assert transport.closed is True
    assert session.cookies["sessionid"] == "s1"  # caller object untouched


def test_default_client_uses_curl_cffi_transport() -> None:
    client = InstagramClient(_session())
    assert isinstance(client._transport, CurlCffiTransport)
