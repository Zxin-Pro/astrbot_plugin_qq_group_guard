"""Acceptance: bot permission detection, mapping, cache and 11253 backoff."""
from __future__ import annotations

import pytest

from astrbot_plugin_qq_group_guard.defaults import default_config
from astrbot_plugin_qq_group_guard.permission import (
    PermissionManager,
    build_permission_hint,
    can_kick,
    can_mute,
    can_recall_others,
    has_review_permission,
    map_bot_state,
    panel_permissions,
)
from astrbot_plugin_qq_group_guard.qq_api import QQAPIError
from astrbot_plugin_qq_group_guard.store import GroupRegistry, resolve_timezone

GROUP = "G12345678"


def test_map_bot_state_all_messages_with_admin_permissions():
    mapped = map_bot_state(
        {
            "recv_msg_setting": "all",
            "member_role": "admin",
            "allow_proactive_msg": True,
            "admin_permissions": [
                {"permission": "recall_others_message", "group_authorized": True},
                {"permission": "remove_member", "group_authorized": False},
                {"permission": "at_all_members", "group_authorized": True},
            ],
        }
    )
    assert mapped["all_message_permission"] is True
    assert mapped["proactive_permission"] is True
    assert mapped["is_group_admin"] is True
    assert mapped["admin_permissions"] == {
        "recall_others_message": True,
        "remove_member": False,
        "at_all_members": True,
    }
    assert can_recall_others(mapped) is True
    assert can_mute(mapped) is True
    assert can_kick(mapped) is False


def test_map_bot_state_only_mention_member_has_no_admin_power():
    mapped = map_bot_state(
        {
            "recv_msg_setting": "only_mention",
            "member_role": "member",
            "allow_proactive_msg": False,
            "admin_permissions": [],
        }
    )
    assert mapped["all_message_permission"] is False
    assert mapped["proactive_permission"] is False
    assert mapped["is_group_admin"] is False
    assert can_recall_others(mapped) is False
    assert can_mute(mapped) is False
    assert can_kick(mapped) is False
    assert can_mute({**mapped, "status": "ok"}) is False
    # 状态未知（11253/error）时，即使缓存中像管理员也不能处罚
    blocked = {**mapped, "status": "no_permission_11253", "is_group_admin": True}
    assert can_mute(blocked) is False
    assert panel_permissions(blocked)["admin"] is True


def test_permission_hints_explain_missing_permissions():
    hint = build_permission_hint(
        {
            "status": "ok",
            "checked_at": "2026-01-01T00:00:00+08:00",
            "all_message_permission": False,
            "proactive_permission": False,
            "is_group_admin": True,
            "admin_permissions": {"recall_others_message": False, "remove_member": False, "at_all_members": True},
        }
    )
    assert "接收所有消息" in hint
    assert "主动消息" in hint
    assert "撤回他人消息" in hint
    assert "移除群成员" in hint
    hint_no_admin = build_permission_hint(
        {"status": "ok", "checked_at": "x", "all_message_permission": True, "proactive_permission": True, "is_group_admin": False}
    )
    assert "群管理员" in hint_no_admin


class _ApiFake:
    def __init__(self):
        self.calls = 0
        self.fail_11253 = True

    async def get_bot_state(self, group_openid):
        self.calls += 1
        if self.fail_11253:
            raise QQAPIError("该接口仅白名单可用", code=11253, endpoint="bot_state")
        return {
            "recv_msg_setting": "all",
            "member_role": "admin",
            "allow_proactive_msg": True,
            "admin_permissions": [
                {"permission": "recall_others_message", "group_authorized": True},
                {"permission": "remove_member", "group_authorized": True},
                {"permission": "at_all_members", "group_authorized": True},
            ],
        }

    async def get_group_info(self, group_openid):
        return {"group_name": "测试群"}


@pytest.mark.asyncio
async def test_permission_11253_backoff_and_success(tmp_path):
    tz = resolve_timezone("Asia/Shanghai")
    registry = GroupRegistry(tmp_path, tz)
    registry.ensure_group(GROUP)
    cfg = default_config()
    cfg["timezone"] = "Asia/Shanghai"
    cfg["permission_11253_backoff_hours"] = 6
    clock = [1000.0]
    api = _ApiFake()
    manager = PermissionManager(api, registry, lambda: cfg, now_fn=lambda: clock[0])

    rec = await manager.refresh_group(GROUP)
    assert rec["status"] == "no_permission_11253"
    assert rec["backoff_until"] == 1000.0 + 6 * 3600
    assert api.calls == 1
    # 退避期内不再调用接口
    await manager.refresh_group(GROUP)
    assert api.calls == 1
    # 超过退避期并成功：权限写入缓存
    clock[0] = 1000.0 + 6 * 3600 + 1
    api.fail_11253 = False
    rec = await manager.refresh_group(GROUP)
    assert api.calls == 2
    assert rec["status"] == "ok"
    assert rec["group_name"] == "测试群"
    assert rec["all_message_permission"] is True
    assert can_mute(rec) and can_kick(rec) and can_recall_others(rec)


def test_has_review_permission_requires_all_messages_and_admin():
    base = {"status": "ok", "all_message_permission": True, "is_group_admin": True}
    assert has_review_permission(base) is True
    assert has_review_permission({**base, "status": "unknown"}) is False
    assert has_review_permission({**base, "status": "no_permission_11253"}) is False
    assert has_review_permission({**base, "status": "error"}) is False
    assert has_review_permission({**base, "all_message_permission": False}) is False
    assert has_review_permission({**base, "is_group_admin": False}) is False
    assert has_review_permission(None) is False
