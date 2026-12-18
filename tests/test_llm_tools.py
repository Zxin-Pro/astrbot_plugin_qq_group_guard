"""Acceptance: LLM function tools for mute/recall (qq_group_mute_member / qq_group_recall_message)."""
from __future__ import annotations

import types

import pytest

from astrbot_plugin_qq_group_guard.buffer import MessageRecord

GID = "G12345678"


def _event(text, *, role="admin", sender="u-admin", mentions=None, quote_idx="", mid="m-call", nickname="管理员"):
    raw_data = {
        "id": mid,
        "group_openid": GID,
        "timestamp": "2026-05-01T12:00:00+08:00",
        "author": {"member_openid": sender, "username": nickname, "member_role": role},
        "mentions": mentions or [],
    }
    if quote_idx:
        raw_data["message_scene"] = {"ext": ["msg_idx=" + quote_idx]}
    raw = types.SimpleNamespace(raw_data=raw_data, author=None)
    return types.SimpleNamespace(
        message_str=text,
        message_obj=types.SimpleNamespace(raw_message=raw, message_id=mid),
        role=role,
        get_group_id=lambda: GID,
        get_sender_id=lambda: sender,
        get_sender_name=lambda: nickname,
    )


@pytest.mark.asyncio
async def test_llm_tool_mute_member_by_mention_name(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": False})
    calls = []

    async def fake_set_mute(group_openid, member_openid, expire_at):
        calls.append((group_openid, member_openid, expire_at))

    monkeypatch.setattr(plugin.api, "set_mute", fake_set_mute)
    event = _event(
        "@张三 把他禁言 10 分钟",
        mentions=[{"member_openid": "OPENID_ZHANGSAN_0001", "username": "张三"}],
    )
    out = await plugin.llm_tool_mute_member(event, "张三", 10, "测试原因")
    assert out.startswith("[已禁言]")
    assert calls and calls[0][0] == GID and calls[0][1] == "OPENID_ZHANGSAN_0001"
    assert "+08:00" in calls[0][2]


@pytest.mark.asyncio
async def test_llm_tool_mute_member_resolves_nickname_from_buffer(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": False})
    calls = []

    async def fake_set_mute(group_openid, member_openid, expire_at):
        calls.append((group_openid, member_openid))

    monkeypatch.setattr(plugin.api, "set_mute", fake_set_mute)
    plugin.buffers.add_message(
        MessageRecord(
            message_id="m-old",
            group_openid=GID,
            sender_openid="OPENID_SPAMMER_0002",
            nickname="广告哥",
            role="member",
            text="低价外挂",
            timestamp="2026-05-01T12:00:00+08:00",
            received_at=1.0,
        ),
        fast_scan_enabled=False,
        fast_scan_patterns=[],
    )
    event = _event("把广告哥禁言")
    out = await plugin.llm_tool_mute_member(event, "广告哥", 30)
    assert out.startswith("[已禁言]")
    assert calls == [(GID, "OPENID_SPAMMER_0002")]


@pytest.mark.asyncio
async def test_llm_tool_member_cannot_mute_others_by_default(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": False})
    called = {"n": 0}

    async def fake_set_mute(*args, **kwargs):
        called["n"] += 1

    monkeypatch.setattr(plugin.api, "set_mute", fake_set_mute)
    event = _event(
        "把路人禁言",
        role="member",
        sender="u-normal",
        mentions=[{"member_openid": "OPENID_OTHER_0011", "username": "路人"}],
    )
    out = await plugin.llm_tool_mute_member(event, "路人", 10)
    assert "只有群主/管理员" in out
    assert called["n"] == 0


@pytest.mark.asyncio
async def test_llm_tool_admin_can_mute_others_by_default(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": False})
    calls = []

    async def fake_set_mute(group_openid, member_openid, expire_at):
        calls.append((group_openid, member_openid))

    monkeypatch.setattr(plugin.api, "set_mute", fake_set_mute)
    event = _event(
        "把路人禁言",
        role="admin",
        sender="u-admin",
        mentions=[{"member_openid": "OPENID_OTHER_0011", "username": "路人"}],
    )
    out = await plugin.llm_tool_mute_member(event, "路人", 10)
    assert out.startswith("[已禁言]")
    assert calls == [(GID, "OPENID_OTHER_0011")]


@pytest.mark.asyncio
async def test_llm_tool_member_can_mute_self(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": False})
    calls = []

    async def fake_set_mute(group_openid, member_openid, expire_at):
        calls.append((group_openid, member_openid))

    monkeypatch.setattr(plugin.api, "set_mute", fake_set_mute)
    event = _event(
        "把我禁言 10 分钟",
        role="member",
        sender="OPENID_SELF_7777",
        nickname="小明",
        mentions=[{"id": "OPENID_SELF_7777", "username": "小明"}],
    )
    out = await plugin.llm_tool_mute_member(event, "我", 10)
    assert out.startswith("[已禁言]")
    assert calls == [(GID, "OPENID_SELF_7777")]


@pytest.mark.asyncio
async def test_llm_tool_member_cannot_unmute_or_recall_by_default(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": False})
    called = {"n": 0}

    async def fake(*args, **kwargs):
        called["n"] += 1

    monkeypatch.setattr(plugin.api, "unmute_member", fake)
    monkeypatch.setattr(plugin.api, "recall_message", fake)
    event = _event(
        "把他解禁，顺便把上面那条撤回",
        role="member",
        sender="u-normal",
        mentions=[{"member_openid": "OPENID_OTHER_0012", "username": "路人"}],
        quote_idx="ROBOT1.0_QUOTED_MSG_ID_123",
    )
    out1 = await plugin.llm_tool_unmute_member(event, "路人")
    out2 = await plugin.llm_tool_recall_message(event)
    assert "只有群主/管理员" in out1
    assert "只有群主/管理员" in out2
    assert called["n"] == 0


@pytest.mark.asyncio
async def test_llm_tool_mute_member_respects_dry_run(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": True})

    async def boom(*args, **kwargs):
        raise AssertionError("dry_run must not call set_mute")

    monkeypatch.setattr(plugin.api, "set_mute", boom)
    event = _event("禁言他", mentions=[{"member_openid": "OPENID_X_0003", "username": "李四"}])
    out = await plugin.llm_tool_mute_member(event, "李四", 10)
    assert "演练模式" in out


@pytest.mark.asyncio
async def test_llm_tool_recall_uses_quoted_message_id(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": False})
    calls = []

    async def fake_recall(group_openid, message_id):
        calls.append((group_openid, message_id))

    monkeypatch.setattr(plugin.api, "recall_message", fake_recall)
    event = _event("撤回他", quote_idx="ROBOT1.0_QUOTED_MSG_ID_123")
    out = await plugin.llm_tool_recall_message(event, reason="测试撤回")
    assert out.startswith("[已撤回]")
    assert calls == [(GID, "ROBOT1.0_QUOTED_MSG_ID_123")]


@pytest.mark.asyncio
async def test_llm_tool_recall_finds_message_by_keyword(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": False})
    calls = []

    async def fake_recall(group_openid, message_id):
        calls.append((group_openid, message_id))

    monkeypatch.setattr(plugin.api, "recall_message", fake_recall)
    plugin.buffers.add_message(
        MessageRecord(
            message_id="m-ad-1",
            group_openid=GID,
            sender_openid="u-spam",
            nickname="打广告的",
            role="member",
            text="出售低价外挂，加我私聊",
            timestamp="2026-05-01T12:00:00+08:00",
            received_at=2.0,
        ),
        fast_scan_enabled=False,
        fast_scan_patterns=[],
    )
    event = _event("撤回广告")
    out = await plugin.llm_tool_recall_message(event, keyword="外挂")
    assert out.startswith("[已撤回]")
    assert calls == [(GID, "m-ad-1")]
    buf = plugin.buffers.get_buffer(GID, create=False)
    assert buf.get("m-ad-1").status == "reviewed"
    assert buf.get("m-ad-1").verdict == "recalled"


@pytest.mark.asyncio
async def test_llm_tool_disabled_by_config(plugin_factory):
    plugin = plugin_factory({"llm_tool_enabled": False})
    event = _event("禁言他", mentions=[{"member_openid": "OPENID_X_0004", "username": "王五"}])
    out = await plugin.llm_tool_mute_member(event, "王五", 10)
    assert "关闭" in out


@pytest.mark.asyncio
async def test_llm_tool_unmute_member(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": False})
    calls = []

    async def fake_unmute(group_openid, member_openid):
        calls.append((group_openid, member_openid))

    monkeypatch.setattr(plugin.api, "unmute_member", fake_unmute)
    event = _event(
        "@张三 解禁了吧",
        mentions=[{"member_openid": "OPENID_ZS_0009", "username": "张三"}],
    )
    out = await plugin.llm_tool_unmute_member(event, "张三", "测试解禁")
    assert out.startswith("[已解禁]")
    assert calls == [(GID, "OPENID_ZS_0009")]


@pytest.mark.asyncio
async def test_llm_tool_normal_member_can_request_when_admin_only_off(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": False, "llm_tool_admin_only": False})
    calls = []

    async def fake_set_mute(group_openid, member_openid, expire_at):
        calls.append((group_openid, member_openid))

    monkeypatch.setattr(plugin.api, "set_mute", fake_set_mute)
    event = _event(
        "@小明 禁言他",
        role="member",
        sender="u-normal",
        mentions=[{"member_openid": "OPENID_XM_0010", "username": "小明"}],
    )
    out = await plugin.llm_tool_mute_member(event, "小明", 10)
    assert out.startswith("[已禁言]")
    assert calls == [(GID, "OPENID_XM_0010")]


@pytest.mark.asyncio
async def test_llm_tool_member_resolution_allows_partial_nickname(plugin_factory, monkeypatch):
    plugin = plugin_factory({"dry_run": False})
    calls = []

    async def fake_set_mute(group_openid, member_openid, expire_at):
        calls.append((group_openid, member_openid))

    monkeypatch.setattr(plugin.api, "set_mute", fake_set_mute)
    plugin.buffers.add_message(
        MessageRecord(
            message_id="m-p",
            group_openid=GID,
            sender_openid="OPENID_PARTIAL_0011",
            nickname="广告小王子",
            role="member",
            text="hi",
            timestamp="2026-05-01T12:00:00+08:00",
            received_at=1.0,
        ),
        fast_scan_enabled=False,
        fast_scan_patterns=[],
    )
    event = _event("把广告小王禁言")
    out = await plugin.llm_tool_mute_member(event, "广告小王", 10)
    assert out.startswith("[已禁言]")
    assert calls == [(GID, "OPENID_PARTIAL_0011")]


@pytest.mark.asyncio
async def test_llm_request_hint_injected_for_group_only_once(plugin_factory):
    plugin = plugin_factory()
    req = types.SimpleNamespace(system_prompt="基础提示")
    await plugin._inject_llm_tool_prompt(_event("hi"), req)
    assert "[群管理工具]" in req.system_prompt
    await plugin._inject_llm_tool_prompt(_event("hi"), req)
    assert req.system_prompt.count("[群管理工具]") == 1

    priv = types.SimpleNamespace(get_group_id=lambda: "")
    req2 = types.SimpleNamespace(system_prompt="x")
    await plugin._inject_llm_tool_prompt(priv, req2)
    assert "[群管理工具]" not in req2.system_prompt
