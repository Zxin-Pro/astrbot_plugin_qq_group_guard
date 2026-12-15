"""Acceptance: QQ API token cache/refresh, HTTP 200 error code, retry and adapter fallback."""
from __future__ import annotations

import asyncio

import pytest

from astrbot_plugin_qq_group_guard.qq_api import (
    API_BASE,
    TOKEN_URL,
    QQAPIError,
    QQGroupAPI,
    TokenManager,
)

GROUP = "G12345678"


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def request(self, method, url, headers=None, params=None, json_body=None):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers or {}),
                "params": params,
                "json_body": json_body,
            }
        )
        if not self.responses:
            raise AssertionError("FakeTransport 没有预设响应")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class NoopLimiter:
    async def acquire(self, key):
        return None


async def _no_sleep(_seconds):
    return None


class _BrokenAdapter:
    def __init__(self):
        import types

        self.client = types.SimpleNamespace()  # 没有 client.api._http


def _make_api(responses, *, sleeps=None, adapter_resolver=None):
    transport = FakeTransport(responses)
    sleeps = sleeps if sleeps is not None else []

    async def sleep_fn(seconds):
        sleeps.append(seconds)

    api = QQGroupAPI(
        adapter_resolver=adapter_resolver or (lambda gid: None),
        appid_getter=lambda: "appid",
        secret_getter=lambda: "secret",
        transport=transport,
        sleep_fn=sleep_fn,
        rate_limiter=NoopLimiter(),
    )
    return api, transport, sleeps


def _token_calls(transport):
    return [call for call in transport.calls if call["url"] == TOKEN_URL]


def _group_calls(transport, suffix):
    return [call for call in transport.calls if call["url"].endswith(suffix)]


@pytest.mark.asyncio
async def test_token_cached_and_early_refresh_120_seconds():
    clock = [1000.0]
    transport = FakeTransport(
        [
            (200, {"access_token": "tok-1", "expires_in": 7200}),
            (200, {"access_token": "tok-2", "expires_in": 7200}),
        ]
    )
    manager = TokenManager(
        lambda: "appid",
        lambda: "secret",
        transport,
        now_fn=lambda: clock[0],
        rate_limiter=NoopLimiter(),
    )
    assert await manager.get_token() == "tok-1"
    assert await manager.get_token() == "tok-1"
    assert len(transport.calls) == 1  # 缓存命中只申请一次
    clock[0] = 1000.0 + 7200 - 120 - 1  # 仍早于提前刷新边界
    assert await manager.get_token() == "tok-1"
    assert len(transport.calls) == 1
    clock[0] = 1000.0 + 7200 - 120  # 进入提前 120 秒范围，必须刷新
    assert await manager.get_token() == "tok-2"
    assert len(transport.calls) == 2


@pytest.mark.asyncio
async def test_concurrent_token_requests_share_one_fetch():
    transport = FakeTransport([(200, {"access_token": "tok", "expires_in": 7200})])
    manager = TokenManager(
        lambda: "appid",
        lambda: "secret",
        transport,
        now_fn=lambda: 1000.0,
        rate_limiter=NoopLimiter(),
    )
    tokens = await asyncio.gather(*[manager.get_token() for _ in range(8)])
    assert tokens == ["tok"] * 8
    assert len(transport.calls) == 1


@pytest.mark.asyncio
async def test_token_http_200_with_error_code_raises():
    transport = FakeTransport([(200, {"code": 100016, "message": "invalid appid or secret"})])
    manager = TokenManager(
        lambda: "appid",
        lambda: "secret",
        transport,
        rate_limiter=NoopLimiter(),
    )
    with pytest.raises(QQAPIError) as info:
        await manager.get_token()
    assert info.value.code == 100016
    assert info.value.http_status == 200
    assert info.value.endpoint == "token"


@pytest.mark.asyncio
async def test_token_5xx_is_marked_retriable():
    transport = FakeTransport([(500, {"code": 500, "message": "server error"})])
    manager = TokenManager(
        lambda: "appid",
        lambda: "secret",
        transport,
        rate_limiter=NoopLimiter(),
    )
    with pytest.raises(QQAPIError) as info:
        await manager.get_token()
    assert info.value.retriable is True
    assert info.value.http_status == 500


@pytest.mark.asyncio
async def test_group_request_uses_cache_and_bearer_header():
    payload = {"recv_msg_setting": "all", "member_role": "admin"}
    api, transport, _ = _make_api(
        [
            (200, {"access_token": "tok", "expires_in": 7200}),
            (200, payload),
            (200, payload),
        ]
    )
    assert await api.get_bot_state(GROUP) == payload
    assert await api.get_bot_state(GROUP) == payload
    assert len(_token_calls(transport)) == 1
    calls = _group_calls(transport, "/bot_state")
    assert len(calls) == 2
    assert calls[0]["headers"]["Authorization"] == "QQBot tok"
    assert calls[0]["url"] == API_BASE + "/v2/groups/" + GROUP + "/bot_state"


@pytest.mark.asyncio
async def test_http_200_with_business_error_code_raises_qq_api_error():
    api, transport, _ = _make_api(
        [
            (200, {"access_token": "tok", "expires_in": 7200}),
            (200, {"code": 11253, "message": "permission denied"}),
        ]
    )
    with pytest.raises(QQAPIError) as info:
        await api.get_bot_state(GROUP)
    assert info.value.code == 11253
    assert info.value.http_status == 200
    assert info.value.endpoint == "bot_state"
    assert len(_group_calls(transport, "/bot_state")) == 1


@pytest.mark.asyncio
async def test_429_retries_with_exponential_wait_then_succeeds():
    payload = {"ok": True}
    api, transport, sleeps = _make_api(
        [
            (200, {"access_token": "tok", "expires_in": 7200}),
            (429, {"code": 22009, "message": "rate limited"}),
            (200, payload),
        ]
    )
    assert await api.get_bot_state(GROUP) == payload
    assert len(_group_calls(transport, "/bot_state")) == 2
    assert sleeps == [0.5]


@pytest.mark.asyncio
async def test_5xx_retries_at_most_twice_then_raises():
    api, transport, sleeps = _make_api(
        [
            (200, {"access_token": "tok", "expires_in": 7200}),
            (500, {"message": "server error"}),
            (502, {"message": "bad gateway"}),
            (503, {"message": "unavailable"}),
        ]
    )
    with pytest.raises(QQAPIError) as info:
        await api.get_bot_state(GROUP)
    assert info.value.retriable is True
    assert len(_group_calls(transport, "/bot_state")) == 3
    assert sleeps == [0.5, 1.0]


@pytest.mark.asyncio
async def test_401_refreshes_token_once_and_retries_request():
    payload = {"recv_msg_setting": "all"}
    api, transport, _ = _make_api(
        [
            (200, {"access_token": "tok-old", "expires_in": 7200}),
            (401, {"code": 11244, "message": "token expired"}),
            (200, {"access_token": "tok-new", "expires_in": 7200}),
            (200, payload),
        ]
    )
    assert await api.get_bot_state(GROUP) == payload
    assert len(_token_calls(transport)) == 2
    group_calls = _group_calls(transport, "/bot_state")
    assert len(group_calls) == 2
    assert group_calls[0]["headers"]["Authorization"] == "QQBot tok-old"
    assert group_calls[1]["headers"]["Authorization"] == "QQBot tok-new"


@pytest.mark.asyncio
async def test_adapter_without_http_client_falls_back_to_plugin_http():
    payload = {"recv_msg_setting": "only_mention"}
    api, transport, _ = _make_api(
        [(200, {"access_token": "tok", "expires_in": 7200}), (200, payload)],
        adapter_resolver=lambda gid: _BrokenAdapter(),
    )
    assert await api.get_bot_state(GROUP) == payload
    assert len(_group_calls(transport, "/bot_state")) == 1
