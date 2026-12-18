"""Acceptance: ladder, dry-run safety, downgrades, idempotency, merge/cooldown, circuit breaker."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from astrbot_plugin_qq_group_guard.defaults import default_config
from astrbot_plugin_qq_group_guard.permission import map_bot_state
from astrbot_plugin_qq_group_guard.punish import CircuitBreaker, Punisher
from astrbot_plugin_qq_group_guard.qq_api import QQAPIError
from astrbot_plugin_qq_group_guard.rules import (
    ActionPlan,
    compose_action_plan,
    default_ladder,
    normalize_ladder,
    normalize_rules,
    plan_from_ladder_item,
    plan_from_rule,
    select_ladder_item,
)
from astrbot_plugin_qq_group_guard.stats import StatsManager
from astrbot_plugin_qq_group_guard.store import (
    GroupRegistry,
    ProcessedStore,
    RecordStore,
    ViolationCounter,
    day_key_for,
    format_rfc3339,
    resolve_timezone,
)

TZ = resolve_timezone("Asia/Shanghai")
GID = "G12345678"
NOW = datetime(2026, 5, 1, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()

RULE = {
    "id": "insult",
    "name": "人身攻击/辱骂",
    "description": "使用侮辱性词汇攻击群成员",
    "include_examples": [],
    "exclude_examples": [],
    "keywords": [],
    "severity": "high",
    "enabled": True,
    "actions": {"warn": True, "recall": False, "mute_minutes": 0, "kick": False},
}


class FakeApi:
    def __init__(self, *, fail_remove=False):
        self.calls = []
        self.fail_remove = fail_remove

    async def post_group_message(self, group_openid, payload):
        self.calls.append(("post_message", group_openid, payload))
        return {"id": "sent"}

    async def set_mute(self, group_openid, member_openid, mute_expire_at):
        self.calls.append(("set_mute", group_openid, member_openid, mute_expire_at))
        return {}

    async def unmute_member(self, group_openid, member_openid):
        self.calls.append(("unmute_member", group_openid, member_openid))
        return {}

    async def recall_message(self, group_openid, message_id):
        self.calls.append(("recall_message", group_openid, message_id))
        return {}

    async def remove_members(self, group_openid, member_openids):
        self.calls.append(("remove_members", group_openid, list(member_openids)))
        if self.fail_remove:
            raise QQAPIError("移除成员未授权", code=40103011, endpoint="batch_remove")
        return {}


class FakePermissions:
    def __init__(self, *, admin=True, recall=True, remove=True):
        self.record = {
            "status": "ok",
            "checked_at": format_rfc3339(NOW, TZ),
            "is_group_admin": admin,
            "all_message_permission": True,
            "proactive_permission": True,
            "admin_permissions": {
                "recall_others_message": recall,
                "remove_member": remove,
                "at_all_members": True,
            },
        }
        self.calls = []

    async def prepare_for_action(self, group_openid, action, *, config=None):
        self.calls.append((group_openid, action))
        return dict(self.record)


def _violation(mid, uid, now=NOW, **overrides):
    data = {
        "message_id": mid,
        "sender_openid": uid,
        "nickname": "测试成员",
        "role": "member",
        "text": "你是傻逼",
        "timestamp": format_rfc3339(now, TZ),
        "received_at": now,
        "rule_id": "insult",
        "rule_name": "人身攻击/辱骂",
        "rule_severity": "high",
        "confidence": 98.0,
        "stage1": {"verdict": "violation", "rule_id": "insult", "confidence": 98},
        "stage2": {"uphold": True, "confidence": 98},
        "evidence": "傻逼",
        "reason": "人身攻击",
    }
    data.update(overrides)
    return data


def _punisher(tmp_path, *, overrides=None, api=None, permissions=None, clock=None, notify=None):
    clock = clock if clock is not None else [NOW]
    cfg = default_config()
    cfg.update(
        {
            "timezone": "Asia/Shanghai",
            "dry_run": False,
            "enable_warn": True,
            "enable_recall": False,
            "enable_mute": True,
            "enable_kick": True,
            "warn_mention_user": True,
            "allow_warn_passive": True,
            "allow_warn_proactive": False,
            "user_cooldown_seconds": 0,
            "merge_window_seconds": 0,
            "max_punishments_per_10min": 100,
            "recheck_before_punish": True,
            "rules": [RULE],
            "ladder": default_ladder(),
        }
    )
    if overrides:
        cfg.update(overrides)
    api = api or FakeApi()
    permissions = permissions or FakePermissions()
    registry = GroupRegistry(tmp_path, TZ)
    registry.ensure_group(GID, platform_id="qq_official")
    stats = StatsManager(tmp_path, TZ, now_fn=lambda: clock[0])
    notifies = []

    async def _notify(text):
        notifies.append(text)

    punisher = Punisher(
        api,
        permissions,
        ViolationCounter(tmp_path),
        ProcessedStore(tmp_path),
        RecordStore(tmp_path, TZ),
        stats,
        lambda group_openid: cfg,  # noqa: ARG005
        registry=registry,
        notify=notify if notify is not None else _notify,
        now_fn=lambda: clock[0],
    )
    return punisher, api, permissions, cfg, registry, clock, notifies


# ---------------------------------------------------------------- pure rules


def test_select_ladder_item_walks_steps_and_reuses_last():
    ladder = normalize_ladder(default_ladder())
    assert [select_ladder_item(ladder, n)["action"] for n in (1, 2, 3, 4, 5, 99)] == [
        "warn",
        "mute",
        "mute",
        "kick",
        "kick",
        "kick",
    ]
    assert select_ladder_item(ladder, 2)["mute_minutes"] == 10
    assert select_ladder_item(ladder, 3)["mute_minutes"] == 60


def test_ladder_modes_composition():
    cfg = default_config()
    ladder_item = {"violation_index": 2, "action": "mute", "mute_minutes": 10, "also_warn": True}
    rule = {
        "id": "rule1",
        "actions": {"warn": False, "recall": True, "mute_minutes": 20, "kick": True},
    }
    rule_only_recall = {
        "id": "rule2",
        "actions": {"warn": False, "recall": True, "mute_minutes": 0, "kick": False},
    }
    untouched_rule = {"id": "rule3", "actions": {"warn": False, "recall": False, "mute_minutes": 0, "kick": False}}

    cfg["ladder_mode"] = "ladder_only"
    plan = compose_action_plan(cfg, ladder_item, rule, violation_index=2)
    assert plan.mute_minutes == 10 and plan.warn and not plan.recall and not plan.kick

    cfg["ladder_mode"] = "rule_first"
    plan = compose_action_plan(cfg, ladder_item, rule_only_recall, violation_index=2)
    assert plan.recall and plan.mute_minutes == 0 and not plan.warn and not plan.kick
    # 规则没有动作时回退到阶梯
    plan = compose_action_plan(cfg, ladder_item, untouched_rule, violation_index=2)
    assert plan.mute_minutes == 10 and plan.warn

    cfg["ladder_mode"] = "max"
    plan = compose_action_plan(cfg, ladder_item, rule, violation_index=2)
    assert plan.recall and plan.kick and plan.mute_minutes == 20 and plan.warn


def test_plan_helpers_and_mute_clamp():
    cfg = default_config()
    warn_plan = plan_from_ladder_item({"action": "warn"}, cfg)
    assert warn_plan.warn and warn_plan.has_any()
    rule_plan = plan_from_rule({"id": "x", "actions": {"warn": True, "recall": True, "mute_minutes": 5, "kick": False}}, cfg)
    assert rule_plan.recall and rule_plan.warn and rule_plan.mute_minutes == 5
    empty = plan_from_rule({"id": "y", "actions": {}}, cfg)
    assert empty.has_any() is False
    assert plan_from_rule(None, cfg).has_any() is False


def test_finalize_plan_confidence_ceiling_and_kick_gate(tmp_path):
    punisher, *_ = _punisher(tmp_path)
    cfg = default_config()
    plan, reasons = punisher._finalize_plan(ActionPlan(kick=True), cfg, 75)
    assert plan.warn and not plan.kick and plan.mute_minutes == 0 and "confidence_warn_only" in reasons
    plan, reasons = punisher._finalize_plan(ActionPlan(kick=True), cfg, 85)
    assert not plan.kick and plan.warn and plan.mute_minutes == 1440 and "kick_confidence_downgrade" in reasons
    plan, reasons = punisher._finalize_plan(ActionPlan(kick=True), cfg, 90)
    assert not plan.kick and plan.mute_minutes == 1440
    plan, reasons = punisher._finalize_plan(ActionPlan(kick=True), cfg, 92)
    assert not plan.kick and plan.mute_minutes == 1440 and "kick_downgrade" in reasons
    plan, reasons = punisher._finalize_plan(ActionPlan(kick=True), cfg, 95)
    assert plan.kick and not plan.warn and plan.mute_minutes == 0
    disabled = {**cfg, "enable_kick": False}
    plan, reasons = punisher._finalize_plan(ActionPlan(kick=True), disabled, 99)
    assert not plan.kick and plan.mute_minutes == 1440 and plan.warn and "kick_downgrade" in reasons
    no_mute = {**cfg, "enable_mute": False}
    plan, reasons = punisher._finalize_plan(ActionPlan(kick=True), no_mute, 85)
    assert not plan.kick and plan.mute_minutes == 0 and plan.warn


# ----------------------------------------------------------- punisher flow


@pytest.mark.asyncio
async def test_ladder_warn_mute_mute_kick_and_next_day_reset(tmp_path):
    clock = [NOW]
    punisher, api, _perms, _cfg, _registry, _clock, _notes = _punisher(tmp_path, clock=clock)
    warned = await punisher.process_violations(GID, [_violation("m1", "u1", confidence=98)])
    rec = warned[0]
    assert rec["violation_index"] == 1 and rec["results"]["warn"] == "ok"
    assert rec["actions"] == {"warn": True, "recall": False, "mute_minutes": 0, "kick": False}

    rec = (await punisher.process_violations(GID, [_violation("m2", "u1")]))[0]
    assert rec["violation_index"] == 2 and rec["actions"]["mute_minutes"] == 10
    assert rec["results"]["mute"] == "ok" and rec["results"]["warn"] == "ok"

    rec = (await punisher.process_violations(GID, [_violation("m3", "u1")]))[0]
    assert rec["violation_index"] == 3 and rec["actions"]["mute_minutes"] == 60

    rec = (await punisher.process_violations(GID, [_violation("m4", "u1")]))[0]
    assert rec["violation_index"] == 4 and rec["results"]["kick"] == "ok"
    assert rec["actions"]["kick"] is True and rec["actions"]["mute_minutes"] == 0
    assert [c[0] for c in api.calls].count("remove_members") == 1

    # 次日同一用户重新从第 1 档开始
    clock[0] = NOW + 86400
    rec = (await punisher.process_violations(GID, [_violation("m5", "u1", now=clock[0])]))[0]
    assert rec["violation_index"] == 1 and rec["actions"]["warn"] is True
    assert rec["actions"]["mute_minutes"] == 0 and rec["actions"]["kick"] is False


@pytest.mark.asyncio
async def test_warning_uses_new_qqbot_at_user_markdown_mention(tmp_path):
    punisher, api, *_ = _punisher(tmp_path)
    await punisher.process_violations(GID, [_violation("m1", "u1", confidence=90)])
    warning_calls = [call for call in api.calls if call[0] == "post_message"]
    assert len(warning_calls) == 1
    payload = warning_calls[0][2]
    assert payload["msg_type"] == 2
    assert payload["msg_id"] == "m1" and payload["msg_seq"] >= 1
    assert '<qqbot-at-user id="u1" />' in payload["markdown"]["content"]
    assert "<@" not in payload["markdown"]["content"]


@pytest.mark.asyncio
async def test_dry_run_never_calls_any_write_api(tmp_path):
    ladder = [{"violation_index": 1, "action": "kick", "mute_minutes": 0, "also_warn": False}]
    punisher, api, _perms, _cfg, _registry, _clock, _notes = _punisher(
        tmp_path,
        overrides={"dry_run": True, "enable_recall": True, "ladder": ladder},
    )
    rec = (await punisher.process_violations(GID, [_violation("m1", "u1", confidence=99)]))[0]
    assert rec["dry_run"] is True
    assert rec["results"]["recall"] == "dry_run"
    assert rec["results"]["kick"] == "dry_run"
    assert rec["revocable"] is False
    assert api.calls == []
    assert rec["record_type"] == "punish"
    assert rec["text"] == "你是傻逼"


@pytest.mark.asyncio
async def test_recall_runs_when_within_window_with_default_ladder(tmp_path):
    punisher, api, _perms, _cfg, _registry, _clock, _notes = _punisher(
        tmp_path,
        overrides={"enable_recall": True, "dry_run": False},
    )
    rec = (await punisher.process_violations(GID, [_violation("m1", "u1", confidence=95)]))[0]
    assert rec["results"]["recall"] == "ok"
    assert ("recall_message", GID, "m1") in api.calls
    assert rec["violation_index"] == 1 and rec["actions"]["warn"] is True


@pytest.mark.asyncio
async def test_recall_too_old_skips_api_and_counts_expired(tmp_path):
    clock = [NOW + 200]
    punisher, api, _perms, _cfg, _registry, _clock, _notes = _punisher(
        tmp_path,
        overrides={"enable_recall": True, "ladder": [{"violation_index": 1, "action": "warn", "mute_minutes": 0, "also_warn": False}]},
        clock=clock,
    )
    rec = (await punisher.process_violations(GID, [_violation("m1", "u1", now=NOW, confidence=95)]))[0]
    assert rec["results"]["recall"] == "skipped_too_old"
    assert all(call[0] != "recall_message" for call in api.calls)
    assert punisher.stats.today(NOW + 200)["skipped_expired"] == 1


@pytest.mark.asyncio
async def test_no_admin_permission_degrades_mute_to_warning(tmp_path):
    ladder = [{"violation_index": 1, "action": "mute", "mute_minutes": 10, "also_warn": False}]
    punisher, api, permissions, _cfg, _registry, _clock, _notes = _punisher(
        tmp_path,
        overrides={"ladder": ladder},
        permissions=FakePermissions(admin=False),
    )
    rec = (await punisher.process_violations(GID, [_violation("m1", "u1")]))[0]
    assert rec["results"]["mute"] == "skipped_no_permission"
    assert rec["results"]["warn"] == "ok"
    assert all(call[0] != "set_mute" for call in api.calls)
    assert any(call[0] == "post_message" for call in api.calls)


@pytest.mark.asyncio
async def test_kick_failure_40103011_degrades_to_1440_mute_and_warning(tmp_path):
    ladder = [{"violation_index": 1, "action": "kick", "mute_minutes": 0, "also_warn": False}]
    punisher, api, _perms, _cfg, registry, _clock, _notes = _punisher(
        tmp_path,
        overrides={"ladder": ladder},
        api=FakeApi(fail_remove=True),
    )
    rec = (await punisher.process_violations(GID, [_violation("m1", "u1", confidence=99)]))[0]
    assert "40103011" in rec["results"]["kick"]
    assert rec["results"]["mute"] == "ok"
    assert rec["actions"]["mute_minutes"] == 1440 and rec["actions"]["warn"] is True
    assert rec["actions"]["kick"] is False
    assert registry.get(GID)["kick_disabled"] is True
    assert any(call[0] == "set_mute" for call in api.calls)
    assert any(call[0] == "post_message" for call in api.calls)


@pytest.mark.asyncio
async def test_same_message_id_is_punished_only_once(tmp_path):
    punisher, api, *_ = _punisher(tmp_path)
    first = await punisher.process_violations(GID, [_violation("m-same", "u1", confidence=92)])
    assert len(first) == 1
    second = await punisher.process_violations(GID, [_violation("m-same", "u1", confidence=92)])
    assert second == []
    assert [c[0] for c in api.calls].count("post_message") == 1
    assert punisher.violation_store.get_count(GID, "u1", "2026-05-01") == 1


@pytest.mark.asyncio
async def test_sixth_punishment_within_ten_minutes_opens_circuit_and_skips(tmp_path):
    punisher, api, _perms, _cfg, _registry, _clock, notes = _punisher(
        tmp_path, overrides={"max_punishments_per_10min": 5}
    )
    records = []
    for i in range(6):
        records.extend(
            await punisher.process_violations(
                GID, [_violation(f"c{i}", f"cu{i}", confidence=92)]
            )
        )
    assert len(records) == 6
    assert all(rec["verdict"] != "skipped" for rec in records[:5])
    assert records[5]["verdict"] == "skipped"
    assert records[5]["reason_code"] == "circuit_break"
    assert records[5]["results"] == {"punish": "skipped_circuit"}
    assert punisher.circuit.is_open(GID) is True
    assert punisher.circuit.reason(GID) == "punishment_rate"
    assert [c[0] for c in api.calls].count("post_message") == 5
    assert any("触发熔断" in text for text in notes)


@pytest.mark.asyncio
async def test_merged_messages_get_one_punishment(tmp_path):
    punisher, api, _perms, cfg, _registry, clock, _notes = _punisher(
        tmp_path, overrides={"merge_window_seconds": 60, "user_cooldown_seconds": 0}
    )
    violations = [
        _violation("m1", "u1", now=NOW, confidence=92),
        _violation("m2", "u1", now=NOW + 10, confidence=92),
    ]
    records = await punisher.process_violations(GID, violations)
    assert len(records) == 1
    rec = records[0]
    assert rec["violation_index"] == 1
    assert set(rec["merged_message_ids"]) == {"m1", "m2"}
    assert [c[0] for c in api.calls].count("post_message") == 1


@pytest.mark.asyncio
async def test_user_cooldown_skips_second_punishment(tmp_path):
    punisher, api, _perms, cfg, _registry, clock, _notes = _punisher(
        tmp_path, overrides={"merge_window_seconds": 0, "user_cooldown_seconds": 300}
    )
    first = await punisher.process_violations(GID, [_violation("m1", "u1", now=NOW, confidence=92)])
    assert first and first[0]["verdict"] == "violation"
    clock[0] = NOW + 10
    second = await punisher.process_violations(
        GID, [_violation("m2", "u1", now=NOW + 10, confidence=92)]
    )
    assert second and second[0]["verdict"] == "skipped"
    assert second[0]["reason_code"] == "cooldown"
    assert [c[0] for c in api.calls].count("post_message") == 1


@pytest.mark.asyncio
async def test_kick_without_remove_permission_degrades_to_1440_mute(tmp_path):
    ladder = [{"violation_index": 1, "action": "kick", "mute_minutes": 0, "also_warn": False}]
    punisher, api, _perms, _cfg, _registry, _clock, _notes = _punisher(
        tmp_path,
        overrides={"ladder": ladder},
        permissions=FakePermissions(remove=False),
    )
    rec = (await punisher.process_violations(GID, [_violation("m1", "u1", confidence=99)]))[0]
    assert rec["results"]["kick"] == "skipped_no_permission"
    assert rec["results"]["mute"] == "ok"
    assert rec["actions"]["mute_minutes"] == 1440 and rec["actions"]["warn"] is True
    assert all(call[0] != "remove_members" for call in api.calls)


def test_violation_counter_survives_restart_and_dry_run_is_separate(tmp_path):
    counter = ViolationCounter(tmp_path)
    assert counter.increment(GID, "u1", "2026-05-01") == 1
    assert counter.increment(GID, "u1", "2026-05-01") == 2
    assert counter.increment(GID, "u1", "2026-05-01", dry_run=True) == 1
    counter.save_sync()

    loaded = ViolationCounter(tmp_path)
    loaded.load_sync()
    assert loaded.get_count(GID, "u1", "2026-05-01") == 2
    assert loaded.get_count(GID, "u1", "2026-05-01", dry_run=True) == 1
    assert loaded.increment(GID, "u1", "2026-05-01") == 3
    # 其他用户 / 其他群互不影响
    assert loaded.get_count(GID, "u2", "2026-05-01") == 0
    assert loaded.get_count("G87654321", "u1", "2026-05-01") == 0


def test_day_key_respects_daily_reset_hour():
    before_reset = datetime(2026, 5, 1, 3, 30, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    after_reset = datetime(2026, 5, 1, 5, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    assert day_key_for(before_reset, TZ, 0) == "2026-05-01"
    assert day_key_for(before_reset, TZ, 4) == "2026-04-30"
    assert day_key_for(after_reset, TZ, 4) == "2026-05-01"


def test_llm_failure_circuit_opens_after_three_consecutive_failures():
    clock = [NOW]
    cfg = default_config()
    cfg["llm_fail_circuit_threshold"] = 3
    cfg["circuit_break_minutes"] = 30
    breaker = CircuitBreaker(lambda group_openid: cfg, now_fn=lambda: clock[0])
    assert breaker.record_llm_result(GID, False) is False
    assert breaker.record_llm_result(GID, False) is False
    assert breaker.record_llm_result(GID, False) is True
    assert breaker.is_open(GID) is True
    assert breaker.reason(GID) == "llm_failure"
    assert 0 < breaker.remaining_seconds(GID) <= 30 * 60


@pytest.mark.asyncio
async def test_revoke_mute_calls_unmute_and_marks_record(tmp_path):
    ladder = [{"violation_index": 1, "action": "mute", "mute_minutes": 10, "also_warn": False}]
    punisher, api, *_ = _punisher(tmp_path, overrides={"ladder": ladder})
    rec = (await punisher.process_violations(GID, [_violation("m1", "u1", confidence=98)]))[0]
    assert rec["results"]["mute"] == "ok" and rec["revocable"] is True
    updated = await punisher.revoke_record(rec["record_id"])
    assert updated["revoked"] is True and updated["revocable"] is False
    unmute_calls = [c for c in api.calls if c[0] == "unmute_member"]
    assert unmute_calls and unmute_calls[0][1:] == (GID, "u1")

@pytest.mark.asyncio
async def test_recall_ladder_step_runs_below_tier_warn_confidence(tmp_path):
    ladder = [{"violation_index": 1, "action": "recall", "mute_minutes": 0, "also_warn": False}]
    punisher, api, _perms, _cfg, _registry, _clock, _notes = _punisher(
        tmp_path, overrides={"enable_recall": True, "dry_run": False, "ladder": ladder}
    )
    rec = (await punisher.process_violations(GID, [_violation("m1", "u1", confidence=88)]))[0]
    assert rec["results"]["recall"] == "ok"
    assert ("recall_message", GID, "m1") in api.calls
    assert rec["actions"]["recall"] is True


@pytest.mark.asyncio
async def test_record_store_prune_deletes_expired_files_and_records(tmp_path):
    store = RecordStore(tmp_path, TZ, retention_days=2)
    day_old = day_key_for(NOW - 5 * 86400, TZ, 0)
    old_file = tmp_path / f"audit_{day_old}.jsonl"
    old_file.write_text("{}\n", encoding="utf-8")
    await store.add(
        {
            "record_id": "rec_old_1",
            "record_type": "punish",
            "group_openid": GID,
            "ts_epoch": NOW - 5 * 86400,
        }
    )
    await store.add(
        {
            "record_id": "rec_new_1",
            "record_type": "punish",
            "group_openid": GID,
            "ts_epoch": NOW,
        }
    )
    removed = await store.prune(NOW)
    assert removed == 1
    assert not old_file.exists()
    assert store.get("rec_old_1") is None
    assert store.get("rec_new_1") is not None


@pytest.mark.asyncio
async def test_recall_runs_for_confirmed_violation_below_tier_warn(tmp_path):
    punisher, api, _perms, _cfg, _registry, _clock, _notes = _punisher(
        tmp_path, overrides={"enable_recall": True, "dry_run": False}
    )
    rec = (await punisher.process_violations(GID, [_violation("m1", "u1", confidence=70)]))[0]
    assert rec["results"]["recall"] == "ok"
    assert ("recall_message", GID, "m1") in api.calls
    assert rec["actions"]["recall"] is True
    assert rec["results"].get("degraded") == "confidence_warn_only"


def test_mute_minutes_capped_at_qq_platform_7_days():
    from astrbot_plugin_qq_group_guard.rules import MAX_MUTE_HARD_LIMIT, clamp_mute_minutes

    assert MAX_MUTE_HARD_LIMIT == 10080  # QQ 官方接口上限 7 天
    assert clamp_mute_minutes(30 * 24 * 60, {"max_mute_minutes": 0}) == 10080
    assert clamp_mute_minutes(99999999, {}) == 10080
    assert clamp_mute_minutes(20000, {"max_mute_minutes": 10080}) == 10080
    assert clamp_mute_minutes(600, {"max_mute_minutes": 10080}) == 600
