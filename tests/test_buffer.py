"""Acceptance: buffer dedup/ring/persistence, mention cleanup and fast-scan safety."""
from __future__ import annotations

import types

import pytest

from astrbot_plugin_qq_group_guard.buffer import (
    BufferManager,
    GroupBuffer,
    MessageRecord,
    clean_mentions,
    extract_message,
    match_fast_patterns,
)
from astrbot_plugin_qq_group_guard.defaults import default_config

GID = "G12345678"
NOW = 1_800_000_000.0


def _record(mid, *, gid=GID, uid="u1", text="你好", status="pending", received_at=NOW):
    return MessageRecord(
        message_id=mid,
        group_openid=gid,
        sender_openid=uid,
        nickname="测试成员",
        role="member",
        text=text,
        timestamp="2026-05-01T12:00:00+08:00",
        received_at=received_at,
        status=status,
    )


def test_group_buffer_is_ring_and_deduplicates():
    buf = GroupBuffer(GID, max_size=3)
    for i in range(4):
        assert buf.add(_record(f"m{i}")) is True
    assert [rec.message_id for rec in buf.all_records()] == ["m1", "m2", "m3"]
    assert buf.get("m0") is None
    assert buf.add(_record("m3")) is False
    assert len(buf.all_records()) == 3


def test_clean_mentions_handles_old_and_new_syntax():
    mentions = [
        {"id": "bot1", "member_openid": "bot1", "username": "机器人", "is_you": True},
        {"id": "u2", "member_openid": "u2", "username": "小明", "is_you": False},
    ]
    text = '<qqbot-at-user id="bot1" /> 你好 <@!u2>'
    cleaned = clean_mentions(text, mentions)
    assert "@机器人" in cleaned and "@小明" in cleaned
    assert "<@" not in cleaned and "qqbot-at-user" not in cleaned


def test_extract_message_normalizes_group_message_and_mentions():
    raw_data = {
        "id": "msg-1",
        "group_openid": GID,
        "timestamp": "2026-05-01T12:00:00+08:00",
        "author": {"member_openid": "u1", "username": "张三", "member_role": "member"},
        "mentions": [
            {"id": "bot1", "username": "机器人", "is_you": True},
            {"member_openid": "u2", "username": "小明"},
        ],
    }
    raw = types.SimpleNamespace(raw_data=raw_data, author=None)
    event = types.SimpleNamespace(
        message_str='<qqbot-at-user id="bot1" /> 你好 <@!u2>',
        message_obj=types.SimpleNamespace(raw_message=raw, message_id="ignored"),
        role="member",
        get_group_id=lambda: GID,
        get_sender_id=lambda: "u1",
        get_sender_name=lambda: "张三",
    )
    rec = extract_message(event, timezone_name="Asia/Shanghai", max_text_length=2000)
    assert rec is not None
    assert rec.message_id == "msg-1" and rec.group_openid == GID
    assert rec.sender_openid == "u1" and rec.nickname == "张三" and rec.role == "member"
    assert rec.text == "@机器人 你好 @小明"
    assert rec.is_at_bot is True
    assert rec.timestamp == "2026-05-01T12:00:00+08:00"
    # 机器人自己发的消息、空消息都应被忽略
    bot_raw = types.SimpleNamespace(
        raw_data={**raw_data, "author": {**raw_data["author"], "bot": True}}, author=None
    )
    bot_event = types.SimpleNamespace(
        message_str="hi",
        message_obj=types.SimpleNamespace(raw_message=bot_raw, message_id="x"),
        get_group_id=lambda: GID,
        get_sender_id=lambda: "u1",
        get_sender_name=lambda: "bot",
    )
    assert extract_message(bot_event) is None
    empty_event = types.SimpleNamespace(
        message_str="",
        message_obj=types.SimpleNamespace(
            raw_message=types.SimpleNamespace(raw_data={**raw_data, "content": ""}, author=None),
            message_id="x",
        ),
        get_group_id=lambda: GID,
        get_sender_id=lambda: "u1",
        get_sender_name=lambda: "张三",
    )
    assert extract_message(empty_event, judge_non_text=False) is None


def test_match_fast_patterns_is_safe_with_invalid_regex():
    assert match_fast_patterns("你是傻逼", ["傻逼"]) is True
    assert match_fast_patterns("正常聊天", ["["]) is False
    assert match_fast_patterns("正常聊天", []) is False


@pytest.mark.asyncio
async def test_buffer_jsonl_persist_and_restore_processing_as_pending(tmp_path):
    cfg = default_config()
    manager = BufferManager(tmp_path, lambda: cfg)
    buf = manager.get_buffer(GID)
    assert buf is not None
    manager.add_message(_record("m1", received_at=NOW))
    manager.add_message(_record("m2", received_at=NOW + 1))
    assert len(buf.claim(["m1"])) == 1
    assert buf.get("m1").status == "processing"
    flushed = await manager.flush_all()
    assert flushed == 1
    files = list(tmp_path.glob("buffer_*.jsonl"))
    assert files and files[0].name.startswith("buffer_")

    # “重启”：新管理器从 JSONL 恢复，processing 重置为 pending，不丢消息
    restored = BufferManager(tmp_path, lambda: cfg)
    await restored.load_all()
    restored_buf = restored.get_buffer(GID)
    ids = {rec.message_id for rec in restored_buf.all_records()}
    assert ids == {"m1", "m2"}
    assert restored_buf.get("m1").status == "pending"
    assert restored.pending_count(GID) == 2
    view, total = restored.queue_view(GID, limit=10)
    assert total == 2 and len(view) == 2


def test_fast_scan_flag_only_set_when_enabled(tmp_path):
    cfg = default_config()
    manager = BufferManager(tmp_path, lambda: cfg)
    off = _record("off", gid="G12345678")
    manager.add_message(off, fast_scan_enabled=False, fast_scan_patterns=["傻逼"])
    assert off.fast_scan is False
    on = _record("on", gid="G12345678", text="你是傻逼")
    manager.add_message(on, fast_scan_enabled=True, fast_scan_patterns=["傻逼"])
    assert on.fast_scan is True
    unmatched = _record("nomatch", gid="G12345678", text="正常聊天")
    manager.add_message(unmatched, fast_scan_enabled=True, fast_scan_patterns=["傻逼"])
    assert unmatched.fast_scan is False


@pytest.mark.asyncio
async def test_fast_scan_disabled_triggers_zero_llm_calls(plugin, monkeypatch):
    async def boom(*args, **kwargs):
        raise AssertionError("fast scan disabled must not call LLM")

    monkeypatch.setattr(plugin.judge_engine, "evaluate_batch", boom)
    rec = _record("fast-off", gid="G87654321", text="你是傻逼")
    rec.fast_scan = True
    plugin.buffers.add_message(rec, fast_scan_enabled=True, fast_scan_patterns=["傻逼"])
    assert plugin.buffers.pending_count("G87654321") == 1
    assert plugin._global_config()["fast_scan_enabled"] is False
    assert await plugin.review_once("G87654321", fast_only=True) == 0
    assert await plugin.review_once(fast_only=True) == 0


@pytest.mark.asyncio
async def test_no_review_permission_skips_llm_and_drops_pending(plugin, monkeypatch):
    gid = "G87654321"
    plugin.registry.ensure_group(gid, platform_id="qq_official")
    plugin.registry.update(
        gid,
        {
            "status": "ok",
            "all_message_permission": True,
            "is_group_admin": False,
        },
    )

    async def boom(*args, **kwargs):
        raise AssertionError("must not call LLM without review permission")

    monkeypatch.setattr(plugin.judge_engine, "evaluate_batch", boom)
    plugin.buffers.add_message(_record("m-noperm", gid=gid, text="你是傻逼"))
    assert plugin.buffers.pending_count(gid) == 1
    assert await plugin.review_once(gid) == 0
    buf = plugin.buffers.get_buffer(gid, create=False)
    assert buf.pending_records() == []
    assert buf.get("m-noperm").verdict == "dropped"
    assert buf.get("m-noperm").review_reason == "no_permission"

@pytest.mark.asyncio
async def test_unreviewable_pending_is_closed_not_left_in_queue(plugin, monkeypatch):
    """群主/管理员、过短消息等不参与审核的消息不应一直挂在待审队列里。"""
    gid = "G87654321"
    plugin.registry.ensure_group(gid, platform_id="qq_official")
    plugin.registry.update(
        gid,
        {
            "status": "ok",
            "all_message_permission": True,
            "is_group_admin": True,
        },
    )
    admin_rec = _record("m-admin", gid=gid, text="管理员发言内容", uid="u-admin")
    admin_rec.role = "admin"
    short_rec = _record("m-short", gid=gid, text="哦", uid="u2")
    ok_rec = _record("m-ok", gid=gid, text="普通成员的消息", uid="u3")
    for rec in (admin_rec, short_rec, ok_rec):
        plugin.buffers.add_message(rec, fast_scan_enabled=False, fast_scan_patterns=[])

    async def fake_eval(candidates, context, rules, cfg):
        return {}

    monkeypatch.setattr(plugin.judge_engine, "evaluate_batch", fake_eval)

    assert await plugin.review_once(gid) == 1
    buf = plugin.buffers.get_buffer(gid, create=False)
    assert buf.get("m-admin").status == "reviewed"
    assert buf.get("m-admin").verdict == "skipped"
    assert buf.get("m-admin").review_reason == "exempt_role"
    assert buf.get("m-short").verdict == "skipped"
    assert buf.get("m-short").review_reason == "too_short"
    assert buf.get("m-ok").status == "reviewed"
    assert buf.pending_records() == []
    assert plugin.buffers.pending_count(gid) == 0


@pytest.mark.asyncio
async def test_review_record_includes_message_text(plugin):
    """审核记录需带被审核消息原文，方便面板记录页直接查看。"""
    from astrbot_plugin_qq_group_guard.judge import CandidateResult

    gid = "G87654321"
    rec = _record("m-text", gid=gid, text="这是一条被审核的消息")
    result = CandidateResult(
        message_id="m-text",
        verdict="normal",
        stage1_verdict="violation",
        rule_id="ad",
        confidence=62.0,
        reason="误判",
        reason_code="gate",
    )
    await plugin._write_review_record(
        rec, result, plugin._global_config(), plugin.config["rules"], 1_800_000_100.0
    )
    records, total = plugin.record_store.list_records(None, limit=10, offset=0)
    assert total == 1
    assert records[0]["record_type"] == "review"
    assert records[0]["text"] == "这是一条被审核的消息"
