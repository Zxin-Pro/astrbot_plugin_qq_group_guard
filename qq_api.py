"""QQ 官方机器人 OpenAPI v2 封装：token 缓存、限流、重试与所有写接口。"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover - 仅在非 AstrBot 环境
    logger = logging.getLogger("astrbot_plugin_qq_group_guard")

API_BASE = "https://api.bot.qq.com"
TOKEN_URL = f"{API_BASE}/app/getAppAccessToken"
TOKEN_REFRESH_MARGIN_SECONDS = 120

# 接口级限流（依据 QQ 开放平台文档）
RATE_LIMIT_RULES: dict[str, dict[str, float]] = {
    "bot_state": {"qpm": 30},
    "group_info": {"qps": 30},
    "group_members": {"qpm": 60},
    "restrict_get": {"qpm": 30},
    "restrict_post": {"qpm": 60},
    "recall": {"qps": 10},
    "batch_remove": {"qpm": 30},
    "send_message": {"qps": 100},
    "token": {"qpm": 20},
}


class QQAPIError(Exception):
    """Unified QQ API error."""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        http_status: int | None = None,
        endpoint: str = "",
        retriable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = str(message)
        self.code = code
        self.http_status = http_status
        self.endpoint = endpoint
        self.retriable = retriable

    def __str__(self) -> str:
        parts = []
        if self.code is not None:
            parts.append(f"code={self.code}")
        if self.http_status is not None:
            parts.append(f"http={self.http_status}")
        prefix = (" ".join(parts) + " ") if parts else ""
        return f"{prefix}{self.message}"


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _extract_error(payload: Any) -> tuple[int | None, str]:
    if not isinstance(payload, dict):
        return None, ""
    code = _to_int(payload.get("code"))
    if code in (None, 0):
        code = _to_int(payload.get("err_code"))
    if code in (None, 0):
        code = _to_int(payload.get("error_code"))
    message = payload.get("message") or payload.get("msg") or payload.get("err_msg") or ""
    return code, str(message)


def _is_retriable_status(status: int | None) -> bool:
    return status in (429, 500, 502, 503, 504)


class RateLimiter:
    """Sliding-window per-endpoint limiter (QPS/QPM)."""

    def __init__(
        self,
        rules: dict[str, dict[str, float]] | None = None,
        *,
        now_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.rules = rules if rules is not None else RATE_LIMIT_RULES
        self._now = now_fn
        self._sleep = sleep_fn
        self._calls: dict[str, deque[float]] = {}

    async def acquire(self, key: str) -> None:
        rule = self.rules.get(key)
        if not rule:
            return
        qps = float(rule.get("qps") or 0)
        qpm = float(rule.get("qpm") or 0)
        if qps <= 0 and qpm <= 0:
            return
        calls = self._calls.setdefault(key, deque())
        while True:
            now = self._now()
            while calls and now - calls[0] >= 60.0:
                calls.popleft()
            last_second = sum(1 for ts in calls if now - ts < 1.0)
            ok_qps = qps <= 0 or last_second < qps
            ok_qpm = qpm <= 0 or len(calls) < qpm
            if ok_qps and ok_qpm:
                calls.append(now)
                return
            wait = 0.05
            if not ok_qps and calls:
                oldest_in_second = next((ts for ts in calls if now - ts < 1.0), now)
                wait = max(wait, oldest_in_second + 1.0 - now)
            if not ok_qpm and calls:
                wait = max(wait, calls[0] + 60.0 - now)
            await self._sleep(max(0.01, min(wait, 60.0)))


class AiohttpTransport:
    """Minimal aiohttp transport used when no botpy HTTP layer is available."""

    def __init__(self, timeout: float = 20.0) -> None:
        self._timeout = timeout
        self._session: Any = None

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> tuple[int, Any]:
        try:
            import aiohttp  # type: ignore
        except ImportError as exc:  # pragma: no cover - AstrBot always has aiohttp
            raise RuntimeError("缺少 aiohttp，无法直连 QQ 开放平台") from exc
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout)
            )
        async with self._session.request(
            method, url, headers=headers, params=params, json=json_body
        ) as resp:
            text = await resp.text()
            payload: Any
            try:
                payload = json.loads(text) if text else {}
            except json.JSONDecodeError:
                payload = {"message": text}
            return resp.status, payload

    async def close(self) -> None:
        if self._session is not None:
            session, self._session = self._session, None
            try:
                await session.close()
            except Exception:
                pass


class TokenManager:
    """App access token cache with early refresh (120s margin)."""

    def __init__(
        self,
        appid_getter: Callable[[], str],
        secret_getter: Callable[[], str],
        transport: Any,
        *,
        now_fn: Callable[[], float] = time.time,
        rate_limiter: RateLimiter | None = None,
        refresh_margin: int = TOKEN_REFRESH_MARGIN_SECONDS,
    ) -> None:
        self._appid_getter = appid_getter
        self._secret_getter = secret_getter
        self._transport = transport
        self._now = now_fn
        self._rate_limiter = rate_limiter
        self._refresh_margin = max(0, int(refresh_margin))
        self._token = ""
        self._expires_at = 0.0
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def invalidate(self) -> None:
        self._token = ""
        self._expires_at = 0.0

    def _is_valid(self, now: float) -> bool:
        return bool(self._token) and now < (self._expires_at - self._refresh_margin)

    async def get_token(self, *, force: bool = False) -> str:
        now = float(self._now())
        if not force and self._is_valid(now):
            return self._token
        async with self._get_lock():
            now = float(self._now())
            if not force and self._is_valid(now):
                return self._token
            appid = str(self._appid_getter() or "").strip()
            secret = str(self._secret_getter() or "").strip()
            if not appid or not secret:
                raise QQAPIError(
                    "缺少 QQ 机器人 appid/secret（请检查 qq_official 适配器或插件配置）",
                    endpoint="token",
                )
            if self._rate_limiter is not None:
                await self._rate_limiter.acquire("token")
            try:
                status, payload = await self._transport.request(
                    "POST", TOKEN_URL, json_body={"appId": appid, "clientSecret": secret}
                )
            except QQAPIError:
                raise
            except Exception as exc:
                raise QQAPIError(f"获取 access_token 网络失败：{exc}", endpoint="token") from exc
            data = payload if isinstance(payload, dict) else {}
            token = str(data.get("access_token") or "").strip()
            code, message = _extract_error(data)
            if not token:
                if status in (429, 500, 502, 503, 504):
                    raise QQAPIError(
                        message or "获取 access_token 失败",
                        code=code,
                        http_status=status,
                        endpoint="token",
                        retriable=True,
                    )
                raise QQAPIError(
                    message or f"获取 access_token 失败（HTTP {status}）",
                    code=code,
                    http_status=status,
                    endpoint="token",
                )
            try:
                expires_in = float(str(data.get("expires_in") or 7200))
            except (TypeError, ValueError):
                expires_in = 7200.0
            expires_in = max(60.0, expires_in)
            self._token = token
            self._expires_at = float(self._now()) + expires_in
            logger.info(f"[QQGroupGuard] 已获取 QQ access_token，有效期 {int(expires_in)} 秒")
            return token


def _endpoint_for_path(method: str, path: str) -> str:
    if path.endswith("/bot_state"):
        return "bot_state"
    if path.endswith("/info"):
        return "group_info"
    if path.endswith("/members"):
        return "group_members"
    if path.endswith("/restrict_chat_setting"):
        return "restrict_get" if method.upper() == "GET" else "restrict_post"
    if path.endswith("/batch_remove_members"):
        return "batch_remove"
    if path.endswith("/messages"):
        return "send_message"
    if "/messages/" in path:
        return "recall"
    return ""


class QQGroupAPI:
    """All QQ OpenAPI calls used by the plugin are encapsulated here.

    Adapter HTTP layer is preferred: adapter.client.api._http.request(Route(...)).
    When unavailable, a token manager + aiohttp transport is used.
    """

    def __init__(
        self,
        *,
        adapter_resolver: Callable[[str | None], Any] | None = None,
        appid_getter: Callable[[], str] | None = None,
        secret_getter: Callable[[], str] | None = None,
        transport: Any | None = None,
        now_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        self._adapter_resolver = adapter_resolver
        self._appid_getter = appid_getter or (lambda: "")
        self._secret_getter = secret_getter or (lambda: "")
        self._transport = transport or AiohttpTransport()
        self._own_transport = transport is None
        self._now = now_fn
        self._sleep = sleep_fn
        self._rate_limiter = rate_limiter or RateLimiter(sleep_fn=sleep_fn)
        self._token_manager = TokenManager(
            self._appid_getter,
            self._secret_getter,
            self._transport,
            now_fn=now_fn,
            rate_limiter=self._rate_limiter,
        )

    async def close(self) -> None:
        if self._own_transport and hasattr(self._transport, "close"):
            try:
                await self._transport.close()
            except Exception:
                logger.debug("[QQGroupGuard] 关闭 HTTP transport 失败", exc_info=True)

    def _resolve_adapter(self, group_openid: str | None) -> Any | None:
        if self._adapter_resolver is None:
            return None
        try:
            return self._adapter_resolver(group_openid)
        except Exception:
            logger.debug("[QQGroupGuard] 解析平台适配器失败", exc_info=True)
            return None

    async def _request_via_adapter(
        self,
        adapter: Any,
        method: str,
        path_template: str,
        path_params: dict[str, str],
        json_body: Any,
        query: dict[str, Any] | None,
        endpoint: str,
    ) -> Any:
        from botpy.http import Route  # type: ignore

        route = Route(method, path_template, **path_params)
        http = adapter.client.api._http
        kwargs: dict[str, Any] = {}
        if json_body is not None:
            kwargs["json"] = json_body
        if query:
            kwargs["params"] = query
        try:
            result = await http.request(route, **kwargs)
        except QQAPIError:
            raise
        except Exception as exc:
            raise self._convert_adapter_exception(exc, endpoint) from exc
        if isinstance(result, dict):
            code, message = _extract_error(result)
            if code not in (None, 0):
                raise QQAPIError(
                    message or "QQ API 返回错误",
                    code=code,
                    endpoint=endpoint,
                )
        return result

    def _convert_adapter_exception(self, exc: Exception, endpoint: str) -> QQAPIError:
        status = None
        for attr in ("status", "status_code", "http_status"):
            value = getattr(exc, attr, None)
            if isinstance(value, int):
                status = value
                break
        code = None
        for attr in ("code", "err_code", "error_code"):
            value = getattr(exc, attr, None)
            code = _to_int(value)
            if code is not None:
                break
        text = str(exc)
        if code is None:
            match = re.search(r'["\'](?:code|err_code|error_code)["\']\s*:\s*(\d+)', text)
            if match:
                code = int(match.group(1))
        message = text
        try:
            start = text.find("{")
            end = text.rfind("}")
            if start != -1 and end > start:
                payload = json.loads(text[start : end + 1])
                c2, m2 = _extract_error(payload)
                if c2 is not None:
                    code = c2
                if m2:
                    message = m2
        except Exception:
            pass
        retriable = _is_retriable_status(status)
        if not retriable and status is None:
            match = re.search(r"\b(429|500|502|503|504)\b", message)
            retriable = bool(match)
        return QQAPIError(
            message or "QQ API 请求失败",
            code=code,
            http_status=status,
            endpoint=endpoint,
            retriable=retriable,
        )

    async def _request_via_http(
        self,
        method: str,
        path_template: str,
        path_params: dict[str, str],
        json_body: Any,
        query: dict[str, Any] | None,
        endpoint: str,
    ) -> Any:
        quoted_params = {key: quote(str(value), safe="") for key, value in path_params.items()}
        try:
            url_path = path_template.format(**quoted_params)
        except (KeyError, IndexError, ValueError):
            url_path = path_template
        url = API_BASE + url_path

        refreshed = False
        while True:
            token = await self._token_manager.get_token(force=refreshed)
            headers = {"Authorization": f"QQBot {token}"}
            if json_body is not None:
                headers["Content-Type"] = "application/json"
            try:
                status, payload = await self._transport.request(
                    method,
                    url,
                    headers=headers,
                    params=query,
                    json_body=json_body,
                )
            except QQAPIError:
                raise
            except Exception as exc:
                raise QQAPIError(
                    f"QQ API 网络请求失败：{exc}",
                    endpoint=endpoint,
                ) from exc
            data = payload if isinstance(payload, dict) else {}
            code, message = _extract_error(data)
            if status == 401 and not refreshed:
                refreshed = True
                self._token_manager.invalidate()
                continue
            if status >= 400 or code not in (None, 0):
                raise QQAPIError(
                    message or f"QQ API 请求失败（HTTP {status}）",
                    code=code,
                    http_status=status,
                    endpoint=endpoint,
                    retriable=_is_retriable_status(status) or status == 429,
                )
            return payload

    async def request(
        self,
        method: str,
        path_template: str,
        *,
        path_params: dict[str, str] | None = None,
        json_body: Any = None,
        query: dict[str, Any] | None = None,
        endpoint: str | None = None,
        max_retries: int = 2,
    ) -> Any:
        method = method.upper()
        params = path_params or {}
        key = endpoint or _endpoint_for_path(method, path_template)
        if key:
            await self._rate_limiter.acquire(key)

        attempt = 0
        while True:
            try:
                adapter = self._resolve_adapter(params.get("group_openid"))
                adapter_http = None
                if adapter is not None:
                    adapter_http = getattr(
                        getattr(getattr(adapter, "client", None), "api", None),
                        "_http",
                        None,
                    )
                if adapter is not None and adapter_http is not None:
                    try:
                        return await self._request_via_adapter(
                            adapter, method, path_template, params, json_body, query, key
                        )
                    except ImportError:
                        logger.warning("[QQGroupGuard] botpy 不可用，回退到插件直连 HTTP")
                elif adapter is not None:
                    logger.debug("[QQGroupGuard] 适配器缺少 HTTP 客户端，回退到插件直连 HTTP")
                return await self._request_via_http(
                    method, path_template, params, json_body, query, key
                )
            except QQAPIError as exc:
                if exc.retriable and attempt < max_retries:
                    delay = 0.5 * (2**attempt)
                    attempt += 1
                    logger.warning(
                        f"[QQGroupGuard] QQ API {key or path_template} 失败（{exc}），"
                        f"{delay:.1f}s 后第 {attempt} 次重试"
                    )
                    await self._sleep(delay)
                    continue
                raise

    # ---- High level API ----

    async def get_bot_state(self, group_openid: str) -> dict:
        return await self.request(
            "GET",
            "/v2/groups/{group_openid}/bot_state",
            path_params={"group_openid": group_openid},
            endpoint="bot_state",
        )

    async def get_group_info(self, group_openid: str) -> dict:
        return await self.request(
            "GET",
            "/v2/groups/{group_openid}/info",
            path_params={"group_openid": group_openid},
            endpoint="group_info",
        )

    async def get_group_members(
        self, group_openid: str, cursor: str | None = None
    ) -> dict:
        query = {"cursor": cursor} if cursor else None
        return await self.request(
            "GET",
            "/v2/groups/{group_openid}/members",
            path_params={"group_openid": group_openid},
            query=query,
            endpoint="group_members",
        )

    async def get_restrict_chat_setting(self, group_openid: str) -> dict:
        return await self.request(
            "GET",
            "/v2/groups/{group_openid}/restrict_chat_setting",
            path_params={"group_openid": group_openid},
            endpoint="restrict_get",
        )

    async def set_mutes(self, group_openid: str, members: list[dict[str, Any]]) -> Any:
        """Batch mute/unmute up to 20 members in one request."""
        results: list[Any] = []
        for start in range(0, len(members), 20):
            chunk = members[start : start + 20]
            if not chunk:
                continue
            results.append(
                await self.request(
                    "POST",
                    "/v2/groups/{group_openid}/restrict_chat_setting",
                    path_params={"group_openid": group_openid},
                    json_body={"members": chunk},
                    endpoint="restrict_post",
                )
            )
        return results[0] if len(results) == 1 else results

    async def set_mute(
        self, group_openid: str, member_openid: str, mute_expire_at: str
    ) -> Any:
        return await self.set_mutes(
            group_openid,
            [
                {
                    "op": "add",
                    "member_openid": member_openid,
                    "mute_expire_at": mute_expire_at,
                }
            ],
        )

    async def unmute_member(self, group_openid: str, member_openid: str) -> Any:
        return await self.set_mutes(
            group_openid,
            [
                {
                    "op": "del",
                    "member_openid": member_openid,
                    "mute_expire_at": "",
                }
            ],
        )

    async def recall_message(self, group_openid: str, message_id: str) -> Any:
        return await self.request(
            "DELETE",
            "/v2/groups/{group_openid}/messages/{message_id}",
            path_params={"group_openid": group_openid, "message_id": message_id},
            endpoint="recall",
        )

    async def remove_members(self, group_openid: str, member_openids: list[str]) -> Any:
        ids = [str(mid) for mid in member_openids if str(mid or "").strip()]
        results: list[Any] = []
        for start in range(0, len(ids), 20):
            chunk = ids[start : start + 20]
            if not chunk:
                continue
            results.append(
                await self.request(
                    "POST",
                    "/v2/groups/{group_openid}/batch_remove_members",
                    path_params={"group_openid": group_openid},
                    json_body={"member_openids": chunk},
                    endpoint="batch_remove",
                )
            )
        return results[0] if len(results) == 1 else results

    async def post_group_message(self, group_openid: str, payload: dict) -> Any:
        return await self.request(
            "POST",
            "/v2/groups/{group_openid}/messages",
            path_params={"group_openid": group_openid},
            json_body=payload,
            endpoint="send_message",
        )
