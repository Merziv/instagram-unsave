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
    assert exc.value.retryable_read is True

    await client.aclose()
    assert transport.closed is True
    assert session.cookies["sessionid"] == "s1"  # caller object untouched


def test_default_client_uses_curl_cffi_transport() -> None:
    client = InstagramClient(_session())
    assert isinstance(client._transport, CurlCffiTransport)


async def test_fetch_saved_total_count_parses_all_media_auto_collection_and_tolerates_missing() -> None:
    transport = MockTransport(
        [
            _html_bootstrap(profile_id=None),
            _gql_resp(
                {
                    "data": {
                        "viewer": {
                            "collections_unified_with_auto_collections": {
                                "edges": [
                                    {
                                        "node": {
                                            "__typename": "IGAllMediaAutoCollection",
                                            "collection_name": "Wszystkie posty",
                                            "collection_media_count": 26946,
                                        }
                                    }
                                ]
                            }
                        }
                    }
                }
            ),
            _gql_resp(
                {
                    "data": {
                        "viewer": {
                            "collections_unified_with_auto_collections": {
                                "edges": []
                            }
                        }
                    }
                }
            ),
        ]
    )
    client = InstagramClient(_session(), transport=transport)

    count = await client.fetch_saved_total_count()
    assert count == 26946

    gql_call = transport.calls[1]
    assert gql_call["headers"]["X-FB-Friendly-Name"] == "PolarisProfileSavedTabContentQuery"
    assert gql_call["data"]["doc_id"] == DEFAULT_RELAY_OPS["PolarisProfileSavedTabContentQuery"]
    sent_vars = json.loads(gql_call["data"]["variables"])
    assert sent_vars["collection_types"] == ["ALL_MEDIA_AUTO_COLLECTION"]
    assert sent_vars["first"] == 1

    missing_count = await client.fetch_saved_total_count()
    assert missing_count is None


async def test_fetch_saved_posts_page_parses_authors_kinds_cursor_and_skips_tombstones() -> None:
    transport = MockTransport(
        [
            HttpResponse(
                200,
                {"content-type": "application/json; charset=utf-8"},
                json.dumps(
                    {
                        "items": [
                            {
                                "media": {
                                    "pk": "101",
                                    "code": "POST101",
                                    "product_type": "feed",
                                    "user": {"pk": "501", "username": "Creator_One"},
                                }
                            },
                            {
                                "media": {
                                    "pk": "102",
                                    "code": "REEL102",
                                    "product_type": "clips",
                                    "user": {"pk": "502", "username": "reel_maker"},
                                }
                            },
                            {"media": None},
                            {
                                "media": {
                                    "pk": "103",
                                    "code": "ORPHAN103",
                                    "product_type": "feed",
                                    "user": {"pk": "503"},
                                }
                            },
                        ],
                        "more_available": True,
                        "next_max_id": "AQHT_NEXT_CURSOR",
                        "status": "ok",
                    }
                ),
                {},
            )
        ]
    )
    client = InstagramClient(_session(), transport=transport)

    page = await client.fetch_saved_posts_page(max_id="AQHT_PREV", count=50)
    assert len(page.items) == 2
    assert page.items[0].media_pk == "101"
    assert page.items[0].code == "POST101"
    assert page.items[0].kind == MediaKind.POST
    assert page.items[0].author_username == "creator_one"
    assert page.items[0].author_user_id == "501"
    assert page.items[1].media_pk == "102"
    assert page.items[1].kind == MediaKind.REEL
    assert page.items[1].author_username == "reel_maker"
    assert page.next_max_id == "AQHT_NEXT_CURSOR"
    assert page.more_available is True

    call = transport.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://www.instagram.com/api/v1/feed/saved/posts/"
    assert call["params"] == {"count": "50", "max_id": "AQHT_PREV"}
    assert call["headers"]["X-IG-App-ID"] == InstagramClient.WEB_APP_ID
    assert call["headers"]["X-CSRFToken"] == "csrf1"


async def test_home_cdn_cache_does_not_block_profile_page_relay_op_discovery() -> None:
    clear_cdn_ops_cache()
    home_js = "https://static.cdninstagram.com/rsrc.php/v4/home_only.js"
    profile_js = "https://static.cdninstagram.com/rsrc.php/v4/profile_ops.js"
    profile_js_body = (
        '__d("PolarisProfilePostsQuery_instagramRelayOperation",[],(function(t,n,r,o,a,i){a.exports="88888888888888888"}),null);'
        '__d("PolarisAPIUnsavePostMutation_instagramRelayOperation",[],(function(t,n,r,o,a,i){a.exports="77777777777777777"}),null);'
    )
    profile_html = HttpResponse(
        200,
        {"content-type": "text/html; charset=utf-8"},
        (
            '<html><script>["LSD",[],{"token":"lsd_tok"}]'
            '["DTSGInitialData",[],{"token":"dtsg_tok"}]'
            '"profile_id":"555"'
            f'<script src="{home_js}"></script>'
            f'<script src="{profile_js}"></script></script></html>'
        ),
        {},
    )
    try:
        # Step 1: Startup verify_session hits "/" which only contains home_only.js (0 target ops).
        t1 = MockTransport(
            [
                _html_bootstrap(profile_id=None, js_url=home_js),
                HttpResponse(200, {"content-type": "application/javascript"}, "console.log('home');", {}),
                _gql_resp({"data": {"user": {"pk": "42", "username": "viewer"}}}),
            ]
        )
        c1 = InstagramClient(_session(), transport=t1, discover_cdn_ops=True)
        await c1.verify_session()

        # Step 2: Scan client opens /{username}/ containing home_only.js + profile_ops.js.
        # Only profile_ops.js is new, so only that file is fetched.
        t2 = MockTransport(
            [
                profile_html,
                HttpResponse(200, {"content-type": "application/javascript"}, profile_js_body, {}),
                _gql_resp({"data": {"user": {"pk": "555", "username": "creator", "is_private": False}}}),
            ]
        )
        c2 = InstagramClient(_session(), transport=t2, discover_cdn_ops=True)
        await c2.get_profile("creator")

        fetched_urls = [call["url"] for call in t2.calls]
        assert home_js not in fetched_urls
        assert profile_js in fetched_urls
        assert c2._ops["PolarisProfilePostsQuery"] == "88888888888888888"
        assert c2._ops["PolarisAPIUnsavePostMutation"] == "77777777777777777"
    finally:
        clear_cdn_ops_cache()


async def test_fetch_media_saved_status_rejects_non_boolean_has_viewer_saved() -> None:
    transport = MockTransport(
        [
            _html_bootstrap(profile_id=None),
            _gql_resp(
                {
                    "data": {
                        "xdt_api__v1__media__shortcode__web_info": {
                            "items": [{"pk": "900", "code": "R900", "has_viewer_saved": "true"}]
                        }
                    }
                }
            ),
        ]
    )
    client = InstagramClient(_session(), transport=transport)
    with pytest.raises(InstagramSafetyAbort) as exc:
        await client.fetch_media_saved_status("R900")
    assert exc.value.code == AbortCode.SCHEMA_MISSING_SAVED_FLAG


async def test_rate_limit_sent_as_401_for_a_page_is_recognised() -> None:
    body = {
        "message": "Please wait a few minutes before you try again.",
        "require_login": True,
        "status": "fail",
    }
    transport = MockTransport(
        [HttpResponse(401, {"content-type": "application/json"}, json.dumps(body), {})]
    )
    with pytest.raises(InstagramSafetyAbort) as exc:
        await InstagramClient(_session(), transport=transport).verify_session()
    assert exc.value.code == AbortCode.RATE_LIMITED


async def test_fetch_saved_posts_page_classifies_rate_limit_and_checkpoint_aborts() -> None:
    transport = MockTransport(
        [
            HttpResponse(
                429,
                {"content-type": "application/json"},
                json.dumps({"message": "Please wait a few minutes", "status": "fail"}),
                {},
            ),
            HttpResponse(
                400,
                {"content-type": "application/json"},
                json.dumps({"message": "checkpoint_required", "status": "fail"}),
                {},
            ),
        ]
    )
    client = InstagramClient(_session(), transport=transport)

    with pytest.raises(InstagramSafetyAbort) as exc1:
        await client.fetch_saved_posts_page()
    assert exc1.value.code == AbortCode.RATE_LIMITED

    with pytest.raises(InstagramSafetyAbort) as exc2:
        await client.fetch_saved_posts_page()
    assert exc2.value.code == AbortCode.CHECKPOINT_REQUIRED


@pytest.mark.parametrize("feed", ["posts", "reels"])
@pytest.mark.parametrize(
    ("connection", "missing"),
    [
        ({"edges": None, "page_info": {"has_next_page": False}}, "edges"),
        ({"edges": []}, "page_info"),
    ],
    ids=["no_edges", "no_page_info"],
)
async def test_incomplete_feed_page_aborts_instead_of_looking_like_the_end(
    feed: str, connection: dict[str, Any], missing: str
) -> None:
    data = (
        {"xdt_api__v1__feed__user_timeline_graphql_connection": connection}
        if feed == "posts"
        else {"fetch__XDTUserDict": {"clips_connection": connection}}
    )
    client = InstagramClient(
        _session(),
        transport=MockTransport([_html_bootstrap(profile_id=None), _gql_resp({"data": data})]),
    )
    client.set_target_username("555", "creator")
    fetch = client.fetch_posts_page if feed == "posts" else client.fetch_reels_page

    with pytest.raises(InstagramSafetyAbort) as exc:
        await fetch("555")
    assert exc.value.code == AbortCode.NETWORK_ERROR
    assert missing in exc.value.reason


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("timeout"),
        HttpResponse(502, {"content-type": "text/html"}, "<html>Bad Gateway</html>", {}),
        HttpResponse(500, {"content-type": "application/json"}, '{"message": "oops"}', {}),
    ],
    ids=["timeout", "html_502", "json_500"],
)
async def test_unsave_sends_no_second_mutation_when_the_first_may_have_worked(
    failure: HttpResponse | Exception,
) -> None:
    transport = MockTransport([_html_bootstrap(profile_id=None), failure])
    client = InstagramClient(_session(), transport=transport)

    with pytest.raises(InstagramSafetyAbort) as exc:
        await client.unsave_media("101")

    assert exc.value.code == AbortCode.NETWORK_ERROR
    assert len(transport.calls) == 2  # token page + one mutation


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("timeout"),
        HttpResponse(502, {"content-type": "text/html"}, "<html>Bad Gateway</html>", {}),
    ],
    ids=["timeout", "html_502"],
)
async def test_token_page_that_failed_once_is_fetched_again(
    failure: HttpResponse | Exception,
) -> None:
    transport = MockTransport(
        [
            failure,
            _html_bootstrap(profile_id=None),
            _gql_resp({"data": {"user": {"pk": "99", "username": "viewer"}}}),
        ]
    )
    client = InstagramClient(_session(), transport=transport)

    with pytest.raises(InstagramSafetyAbort) as exc:
        await client.verify_session()
    assert exc.value.code == AbortCode.NETWORK_ERROR
    assert exc.value.retryable_read is True

    assert await client.verify_session() == ("99", "viewer")


async def test_every_request_beyond_the_first_asks_the_limiter() -> None:
    transport = MockTransport(
        [
            _html_bootstrap(profile_id=None),
            _gql_resp({"errors": [{"message": "unknown doc_id"}], "data": None}),
            _gql_resp({"data": {"xig_media_unsave": {"media": {"id": "101_555"}}}}),
            _html_bootstrap(profile_id="555"),
            _gql_resp({"data": {"user": {"pk": "555", "username": "creator"}}}),
        ]
    )
    client = InstagramClient(_session(), transport=transport)
    asked: list[tuple[int, bool]] = []

    async def limiter(is_write: bool) -> None:
        asked.append((len(transport.calls), is_write))

    client.before_extra_request = limiter
    await client.unsave_media("101")
    await client.get_profile("creator")

    # Before the token page, the fallback mutation and the second request of get_profile.
    assert asked == [(0, False), (2, True), (4, False)]


def _js_url(name: str) -> str:
    return f"https://static.cdninstagram.com/rsrc.php/v4/{name}.js"


class PageTransport:
    """Serves one HTML page that lists *files*, and each file's body by its name."""

    def __init__(self, files: dict[str, str], *, cdn_down: bool = False) -> None:
        self.files = files
        self.cdn_down = cdn_down
        self.js_calls = 0

    async def request(self, method: str, url: str, **_kwargs: Any) -> HttpResponse:
        if url.endswith(".js"):
            self.js_calls += 1
            if self.cdn_down:
                raise RuntimeError("timeout")
            body = self.files[url.rsplit("/", 1)[1][: -len(".js")]]
            return HttpResponse(200, {"content-type": "application/javascript"}, body, {})
        scripts = "".join(f'<script src="{_js_url(name)}"></script>' for name in self.files)
        html = _html_bootstrap(profile_id=None).text + scripts
        return HttpResponse(200, {"content-type": "text/html"}, html, {})


def _op_js(doc_id: str) -> str:
    return (
        '__d("PolarisPostRootQuery_instagramRelayOperation",[],'
        f'(function(t,n,r,o,a,i){{a.exports="{doc_id}"}}),null);'
    )


async def test_client_with_old_defaults_does_not_overwrite_discovered_doc_ids() -> None:
    clear_cdn_ops_cache()
    try:
        older = InstagramClient(
            _session(), transport=PageTransport({"other": "x"}), discover_cdn_ops=True
        )
        newer = InstagramClient(
            _session(), transport=PageTransport({"ops": _op_js("123")}), discover_cdn_ops=True
        )
        await newer._bootstrap_html("/")
        await older._bootstrap_html("/")

        latest = InstagramClient(_session(), transport=PageTransport({}), discover_cdn_ops=True)
        assert older._ops["PolarisPostRootQuery"] == "123"
        assert latest._ops["PolarisPostRootQuery"] == "123"
    finally:
        clear_cdn_ops_cache()


async def test_reads_every_js_file_of_a_page_but_stops_when_the_cdn_is_down() -> None:
    clear_cdn_ops_cache()
    try:
        files = {f"f{n:03}": "x" for n in range(60)} | {"z_last": _op_js("456")}
        client = InstagramClient(
            _session(), transport=PageTransport(files), discover_cdn_ops=True
        )
        await client._bootstrap_html("/")
        assert client._ops["PolarisPostRootQuery"] == "456"

        clear_cdn_ops_cache()
        down = PageTransport(files, cdn_down=True)
        await InstagramClient(
            _session(), transport=down, discover_cdn_ops=True
        )._bootstrap_html("/")
        assert down.js_calls == 25
    finally:
        clear_cdn_ops_cache()


async def test_posts_page_takes_the_smallest_image_link_and_only_from_instagram_servers() -> None:
    def image(url: str, width: int) -> dict[str, Any]:
        return {"url": url, "width": width, "height": width}

    def node(pk: str, images: Any) -> dict[str, Any]:
        return {"node": {"pk": pk, "code": f"P{pk}", "has_viewer_saved": True, "image_versions2": images}}

    small = "https://scontent-waw1-1.xx.fbcdn.net/v/small.jpg?oe=1"
    other = "https://scontent.cdninstagram.com/v/one.jpg?oe=1"
    transport = MockTransport(
        [
            _html_bootstrap(profile_id="555"),
            _gql_resp({"data": {"user": {"pk": "555", "username": "creator"}}}),
            _gql_resp(
                {
                    "data": {
                        "xdt_api__v1__feed__user_timeline_graphql_connection": {
                            "edges": [
                                node("1", {"candidates": [image("https://a.fbcdn.net/big.jpg", 1216), image(small, 360)]}),
                                node("2", {"candidates": [image(other, 1080)]}),
                                node("3", {"candidates": [image("https://fbcdn.net.evil.example/x.jpg", 360)]}),
                                node("4", {"candidates": [image("http://a.fbcdn.net/x.jpg", 360)]}),
                                node("5", {"candidates": []}),
                                node("6", None),
                                node("7", {"candidates": [None, {"width": 360}, {"url": 5}]}),
                            ],
                            "page_info": {"end_cursor": None, "has_next_page": False},
                        }
                    }
                }
            ),
        ]
    )
    client = InstagramClient(_session(), transport=transport)
    await client.get_profile("creator")
    page = await client.fetch_posts_page("555")
    assert [i.thumbnail_url for i in page.items] == [small, other, None, None, None, None, None]


def _sized(url: str, width: int) -> dict[str, Any]:
    return {"url": url, "width": width, "height": width}


async def test_scan_keeps_the_largest_links_of_every_photo_and_video_of_a_post() -> None:
    cdn = "https://a.fbcdn.net/"
    photo = {"candidates": [_sized(cdn + "s.jpg", 1080), _sized(cdn + "l.jpg", 1216)]}
    video = [_sized(cdn + "s.mp4", 480), _sized(cdn + "l.mp4", 720), _sized("https://evil.example/x.mp4", 9000)]
    nodes = [
        {"image_versions2": photo, "media_type": 1, "user": {"username": "Other.Author"}},
        {"image_versions2": photo, "media_type": 2, "product_type": "clips", "video_versions": video},
        {
            "image_versions2": photo,
            "media_type": 8,
            "carousel_media": [
                {"image_versions2": photo, "media_type": 1},
                {"image_versions2": photo, "media_type": 2, "video_versions": video},
                {"image_versions2": photo, "media_type": 2},
            ],
        },
        {"image_versions2": None, "media_type": 1},
    ]
    edges = [
        {"node": {"pk": str(n), "code": f"P{n}", "has_viewer_saved": True, **node}}
        for n, node in enumerate(nodes)
    ]
    feed = {"edges": edges, "page_info": {"end_cursor": None, "has_next_page": False}}
    transport = MockTransport(
        [
            _html_bootstrap(profile_id="555"),
            _gql_resp({"data": {"user": {"pk": "555", "username": "creator"}}}),
            _gql_resp({"data": {"xdt_api__v1__feed__user_timeline_graphql_connection": feed}}),
            _gql_resp(
                {"data": {"xdt_api__v1__media__shortcode__web_info": {"items": [edges[1]["node"]]}}}
            ),
        ]
    )
    client = InstagramClient(_session(), transport=transport)
    await client.get_profile("creator")
    single, reel, carousel, empty = (await client.fetch_posts_page("555")).items

    image, clip = cdn + "l.jpg", cdn + "l.mp4"
    assert [m.model_dump() for m in single.media] == [{"image": image, "video": None, "is_video": False}]
    assert [m.model_dump() for m in reel.media] == [{"image": image, "video": clip, "is_video": True}]
    assert [(m.image, m.video, m.is_video) for m in carousel.media] == [
        (image, None, False),
        (image, clip, True),
        (image, None, True),
    ]
    assert empty.media == []
    assert (single.author_username, reel.author_username) == ("other.author", None)
    assert await client.fetch_media_details("P1") == (True, reel.media)
