"""群权限检测、缓存与权限判断。"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any, Awaitable, Callable

from .qq_api import QQAPIError
from .store import format_rfc3339, parse_timestamp, resolve_timezone

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover - 仅在非 AstrBot 环境
    logger = logging.getLogger("astrbot_plugin_qq_group_guard")

ADMIN_ROLES = ("admin", "owner")
ADMIN_PERMISSION_KEYS = ("recall_others_message", "remove_member", "at_all_members")
PERMISSION_SNAPSHOT_KEYS = (
    "all_message_permission",
    "proactive_permission",
    "is_group_admin",
    "admin_permissions",
)


def map_bot_state(data: dict) -> dict:
    """Map a QQ bot_state response to our cached permission fields."""
    data = data if isinstance(data, dict) else {}
    recv = str(data.get("recv_msg_setting") or "")
    role = str(data.get("member_role") or "member")
    allow_proactive = bool(data.get("allow_proactive_msg"))
    perms = {key: False for key in ADMIN_PERMISSION_KEYS}
    raw_perms = data.get("admin_permissions")
    if isinstance(raw_perms, list):
        for item in raw_perms:
            if not isinstance(item, dict):
                continue
            permission = str(item.get("permission") or "")
            if permission in perms:
                perms[permission] = bool(item.get("group_authorized"))
    return {
        "member_role": role,
        "recv_msg_setting": recv,
        "allow_proactive_msg": allow_proactive,
        "all_message_permission": recv == "all",
        "proactive_permission": allow_proactive,
        "is_group_admin": role in ADMIN_ROLES,
        "admin_permissions": perms,
    }


def _permission_known(group: dict | None) -> bool:
    if not isinstance(group, dict):
        return False
    return str(group.get("status") or "ok") not in ("no_permission_11253", "error")


def can_recall_others(group: dict | None) -> bool:
    if not _permission_known(group):
        return False
    assert isinstance(group, dict)
    perms = group.get("admin_permissions") or {}
    return bool(group.get("is_group_admin")) and bool(perms.get("recall_others_message"))


def can_mute(group: dict | None) -> bool:
    if not _permission_known(group):
        return False
    assert isinstance(group, dict)
    return bool(group.get("is_group_admin"))


def can_kick(group: dict | None) -> bool:
    if not _permission_known(group):
        return False
    assert isinstance(group, dict)
    perms = group.get("admin_permissions") or {}
    return bool(group.get("is_group_admin")) and bool(perms.get("remove_member"))


def snapshot_permissions(group: dict) -> dict:
    perms = group.get("admin_permissions") or {}
    return {
        "all_message_permission": bool(group.get("all_message_permission")),
        "proactive_permission": bool(group.get("proactive_permission")),
        "is_group_admin": bool(group.get("is_group_admin")),
        "admin_permissions": {
            key: bool(perms.get(key)) for key in ADMIN_PERMISSION_KEYS
        },
    }


def panel_permissions(group: dict) -> dict:
    perms = group.get("admin_permissions") or {}
    return {
        "all_message": bool(group.get("all_message_permission")),
        "proactive": bool(group.get("proactive_permission")),
        "admin": bool(group.get("is_group_admin")),
        "recall_others": bool(perms.get("recall_others_message")),
        "remove_member": bool(perms.get("remove_member")),
        "at_all_members": bool(perms.get("at_all_members")),
    }


def build_permission_hint(group: dict) -> str:
    """Human-readable repair hint for missing permissions."""
    status = str(group.get("status") or "")
    if status == "no_permission_11253":
        until = parse_timestamp(group.get("checked_at"), 0)
        return "bot_state 接口返回 11253：该接口仅白名单机器人可用，已按配置退避重试。"
    hints: list[str] = []
    if not group.get("all_message_permission"):
        hints.append("群主需在机器人资料页开启「接收所有消息」")
    if not group.get("proactive_permission"):
        hints.append("群主需在机器人资料页开启「主动消息」")
    if not group.get("is_group_admin"):
        hints.append("群主需将机器人设为群管理员")
    else:
        perms = group.get("admin_permissions") or {}
        if not perms.get("recall_others_message"):
            hints.append("开放平台需授权「撤回他人消息」")
        if not perms.get("remove_member"):
            hints.append("开放平台需授权「移除群成员」")
        if not perms.get("at_all_members"):
            hints.append("开放平台需授权「@全体成员」")
    if status == "error" and group.get("last_error"):
        hints.append(f"上次检测失败：{group.get('last_error')}")
    if not group.get("checked_at"):
        hints.append("尚未检测权限")
    return "；".join(hints)


class PermissionManager:
    def __init__(
        self,
        api: Any,
        registry: Any,
        config_getter: Callable[[], dict],
        *,
        now_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        on_change: Callable[[str, dict, dict], Any] | None = None,
    ) -> None:
        self.api = api
        self.registry = registry
        self._config_getter = config_getter
        self._now = now_fn
        self._sleep = sleep_fn
        self._on_change = on_change

    def _config(self) -> dict:
        try:
            cfg = self._config_getter()
            return cfg if isinstance(cfg, dict) else {}
        except Exception:
            return {}

    async def _notify_change(self, group_openid: str, old: dict, new: dict) -> None:
        if self._on_change is None:
            return
        try:
            result = self._on_change(group_openid, old, new)
            if isinstance(result, Awaitable):
                await result
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] 权限变化回调执行失败: {exc}")

    async def refresh_group(
        self,
        group_openid: str,
        *,
        force: bool = False,
        ignore_backoff: bool = False,
        fetch_info: bool = True,
    ) -> dict | None:
        """Call bot_state (and info if needed) for one group, update cache."""
        rec = self.registry.get(group_openid)
        if rec is None:
            rec, _ = self.registry.ensure_group(group_openid)
        now = float(self._now())
        cfg = self._config()
        backoff_seconds = max(1, int(cfg.get("permission_11253_backoff_hours") or 6)) * 3600
        if (
            not ignore_backoff
            and rec.get("status") == "no_permission_11253"
            and now < float(rec.get("backoff_until") or 0)
        ):
            return rec

        try:
            data = await self.api.get_bot_state(group_openid)
        except QQAPIError as exc:
            checked_at = format_rfc3339(now, resolve_timezone(cfg.get("timezone")))
            if exc.code == 11253:
                self.registry.update(
                    group_openid,
                    {
                        "status": "no_permission_11253",
                        "checked_at": checked_at,
                        "backoff_until": now + backoff_seconds,
                        "last_error": str(exc),
                    },
                )
                logger.warning(
                    f"[QQGroupGuard] 群 {group_openid} 权限检测返回 11253："
                    f"该接口仅白名单机器人可用，{int(backoff_seconds / 3600)} 小时后重试"
                )
            else:
                self.registry.update(
                    group_openid,
                    {
                        "status": "error",
                        "checked_at": checked_at,
                        "last_error": str(exc),
                    },
                )
                logger.warning(f"[QQGroupGuard] 群 {group_openid} 权限检测失败: {exc}")
            return self.registry.get(group_openid)
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] 群 {group_openid} 权限检测异常: {exc}")
            self.registry.update(
                group_openid,
                {
                    "status": "error",
                    "checked_at": format_rfc3339(now, resolve_timezone(cfg.get("timezone"))),
                    "last_error": str(exc),
                },
            )
            return self.registry.get(group_openid)

        mapped = map_bot_state(data if isinstance(data, dict) else {})
        old_snapshot = snapshot_permissions(rec)
        had_previous = rec.get("status") == "ok" and bool(rec.get("checked_at"))
        fields = dict(mapped)
        fields.update(
            {
                "status": "ok",
                "checked_at": format_rfc3339(now, resolve_timezone(cfg.get("timezone"))),
                "backoff_until": 0.0,
                "last_error": "",
            }
        )
        self.registry.update(group_openid, fields)
        rec = self.registry.get(group_openid) or rec

        if fetch_info and not rec.get("group_name"):
            try:
                info = await self.api.get_group_info(group_openid)
                if isinstance(info, dict) and info.get("group_name"):
                    self.registry.update(
                        group_openid, {"group_name": str(info.get("group_name") or "")}
                    )
            except QQAPIError as exc:
                logger.debug(
                    f"[QQGroupGuard] 群 {group_openid} 获取群信息失败（忽略）: {exc}"
                )
            except Exception as exc:
                logger.debug(
                    f"[QQGroupGuard] 群 {group_openid} 获取群信息异常（忽略）: {exc}"
                )

        new_snapshot = snapshot_permissions(rec)
        if had_previous and new_snapshot != old_snapshot:
            logger.info(
                f"[QQGroupGuard] 群 {group_openid} 权限变化: {old_snapshot} -> {new_snapshot}"
            )
            await self._notify_change(group_openid, old_snapshot, new_snapshot)
        return rec

    async def ensure_fresh(
        self,
        group_openid: str,
        *,
        force: bool = False,
        ignore_backoff: bool = False,
        fetch_info: bool = True,
    ) -> dict | None:
        rec = self.registry.get(group_openid)
        if rec is None:
            return None
        cfg = self._config()
        ttl_seconds = max(1, int(cfg.get("permission_cache_ttl_minutes") or 25)) * 60
        checked = parse_timestamp(rec.get("checked_at"), 0.0)
        age = float(self._now()) - checked
        need_refresh = force or rec.get("status") != "ok" or not rec.get("checked_at") or age > ttl_seconds
        if not need_refresh:
            return rec
        return await self.refresh_group(
            group_openid,
            force=True,
            ignore_backoff=ignore_backoff,
            fetch_info=fetch_info,
        )

    async def prepare_for_action(
        self, group_openid: str, action: str, *, config: dict | None = None
    ) -> dict | None:
        """Refresh permission cache before a punishment action when required."""
        cfg = config if config is not None else self._config()
        recheck = bool(cfg.get("recheck_before_punish", True))
        force = recheck and action in ("mute", "kick")
        return await self.ensure_fresh(group_openid, force=force)

    async def poll_all(self) -> int:
        """Serial polling with >=2s spacing between groups."""
        groups = self.registry.all()
        count = 0
        for idx, rec in enumerate(groups):
            gid = str(rec.get("group_openid") or "")
            if not gid:
                continue
            try:
                await self.refresh_group(gid, force=True)
                count += 1
            except Exception as exc:
                logger.warning(f"[QQGroupGuard] 轮询群 {gid} 权限异常: {exc}")
            if idx < len(groups) - 1:
                await self._sleep(2.0)
        await self.registry.save()
        return count


def format_status(group: dict | None, group_openid: str = "") -> str:
    """Chinese status text with required repair hints for /群管状态."""
    if not isinstance(group, dict):
        return "【群权限检测】\n尚未检测该群权限，请发送 /群管检测 或等待定时轮询。"
    lines = ["【群权限检测】"]
    stamp = group.get("checked_at") or "尚未检测"
    lines.append(f"检测时间：{stamp}")
    status = str(group.get("status") or "unknown")
    if status == "no_permission_11253":
        lines.append("⚠ 权限状态：该接口仅白名单机器人可用（11253），已按退避配置暂停查询")
    elif status == "error":
        lines.append(f"✗ 权限状态：检测失败（{group.get('last_error') or '未知错误'}）")
    elif status == "ok":
        lines.append("✓ 权限状态：正常")
    else:
        lines.append("? 权限状态：尚未检测")
    recv = group.get("recv_msg_setting") or "未知"
    lines.append(
        f"{'✓' if group.get('all_message_permission') else '✗'} 全部消息权限："
        f"{'已开启' if group.get('all_message_permission') else '未开启'}（recv_msg_setting={recv}）"
    )
    lines.append(
        f"{'✓' if group.get('proactive_permission') else '✗'} 主动消息权限："
        f"{'已开启' if group.get('proactive_permission') else '未开启'}"
        + (
            ""
            if group.get("proactive_permission")
            else "（提示：群主在机器人资料页开启）"
        )
    )
    role = group.get("member_role") or "未知"
    lines.append(
        f"{'✓' if group.get('is_group_admin') else '✗'} 管理员身份："
        f"{'是' if group.get('is_group_admin') else '否'}（{role}）"
    )
    perms = group.get("admin_permissions") or {}
    lines.append(
        f"{'✓' if perms.get('recall_others_message') else '✗'} 撤回他人消息："
        f"{'已授权' if perms.get('recall_others_message') else '未授权'}"
    )
    lines.append(
        f"{'✓' if perms.get('remove_member') else '✗'} 移除群成员："
        f"{'已授权' if perms.get('remove_member') else '未授权'}"
    )
    lines.append(
        f"{'✓' if perms.get('at_all_members') else '✗'} @全体成员："
        f"{'已授权' if perms.get('at_all_members') else '未授权'}"
    )
    hint = build_permission_hint(group)
    if hint:
        lines.append(f"提示：{hint}")
    if group.get("group_name"):
        lines.insert(1, f"群名：{group.get('group_name')}")
    if group_openid:
        lines.insert(1, f"群：{group_openid}")
    return "\n".join(lines)
