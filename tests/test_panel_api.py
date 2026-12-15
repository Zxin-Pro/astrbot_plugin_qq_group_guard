"""Acceptance: panel API auth, whitelist, bounds, save_config_async, revoke 404, export redaction."""
from __future__ import annotations

import json

import pytest

from _helpers import FakeRequest

GID = "G12345678"


def _data(response):
    assert response.status_code == 200, response.payload
    assert response.payload["ok"] is True
    return response.payload["data"]


def _error(response, status_code):
    assert response.status_code == status_code, response.payload
    assert response.payload["status"] == "error"
    return response.payload


async def _call(plugin, monkeypatch, handler_name, *, username="admin", query=None, body=None, **kwargs):
    import astrbot_plugin_qq_group_guard.main as main_mod

    request = FakeRequest(username=username, query=query or {}, json_body=body)
    monkeypatch.setattr(main_mod, "request", request)
    return await getattr(plugin, handler_name)(**kwargs)


@pytest.mark.asyncio
async def test_panel_write_requires_login_and_whitelist(plugin_factory, monkeypatch):
    plugin = plugin_factory({"panel_write_admin_users": ["alice"]})

    response = await _call(plugin, monkeypatch, "api_settings_save", username="", body={"dry_run": False})
    error = _error(response, 401)
    assert "未登录" in error["message"]
    assert plugin.config.save_calls == 0

    response = await _call(plugin, monkeypatch, "api_settings_save", username="bob", body={"dry_run": False})
    error = _error(response, 403)
    assert "写权限" in error["message"]
    assert plugin.config.save_calls == 0

    response = await _call(plugin, monkeypatch, "api_settings_save", username="alice", body={"dry_run": False})
    data = _data(response)
    assert data["saved"] is True and data["updated"] == ["dry_run"]
    assert plugin.config["dry_run"] is False
    assert plugin.config.save_calls == 1


@pytest.mark.asyncio
async def test_panel_settings_rejects_unknown_and_out_of_bounds(plugin_factory, monkeypatch):
    plugin = plugin_factory()

    response = await _call(plugin, monkeypatch, "api_settings_save", body={"secret": "leak"})
    error = _error(response, 400)
    assert "白名单" in error["message"]

    response = await _call(plugin, monkeypatch, "api_settings_save", body={"review_interval_seconds": 1})
    error = _error(response, 400)
    assert "不能小于" in error["message"]
    assert plugin.config["review_interval_seconds"] == 30
    assert plugin.config.save_calls == 0

    response = await _call(
        plugin, monkeypatch, "api_settings_save", body={"review_interval_seconds": 900, "dry_run": False}
    )
    data = _data(response)
    assert data["saved"] is True
    assert set(data["updated"]) == {"review_interval_seconds", "dry_run"}
    assert plugin.config["review_interval_seconds"] == 900
    assert plugin.config["dry_run"] is False
    assert plugin.config.save_calls == 1


@pytest.mark.asyncio
async def test_panel_settings_save_failure_rolls_back(plugin_factory, monkeypatch):
    plugin = plugin_factory()
    plugin.config.fail_saves = 1
    response = await _call(plugin, monkeypatch, "api_settings_save", body={"dry_run": False})
    error = _error(response, 500)
    assert "保存配置失败" in error["message"]
    assert plugin.config["dry_run"] is True  # 回滚
    assert plugin.config.save_calls == 1


@pytest.mark.asyncio
async def test_panel_settings_get_does_not_expose_secrets(plugin_factory, monkeypatch):
    plugin = plugin_factory({"appid": "APPID", "secret": "SECRET"})
    response = await _call(plugin, monkeypatch, "api_settings_get")
    data = _data(response)
    keys = {item["key"] for item in data["settings"]}
    assert "review_interval_seconds" in keys and "dry_run" in keys
    assert "secret" not in keys and "appid" not in keys
    assert "secret" not in data["whitelist"] and "appid" not in data["whitelist"]


@pytest.mark.asyncio
async def test_panel_group_toggle_writes_config_and_calls_save_async(plugin_factory, monkeypatch):
    plugin = plugin_factory()
    response = await _call(
        plugin, monkeypatch, "api_group_toggle", body={"enabled": False}, group_openid=GID
    )
    data = _data(response)
    assert data == {"group_openid": GID, "enabled": False}
    assert GID in plugin.config["groups_disabled"]
    assert plugin.config.save_calls == 1
    assert plugin.config.saved_snapshots[-1]["groups_disabled"] == [GID]

    response = await _call(
        plugin, monkeypatch, "api_group_toggle", body={"enabled": True}, group_openid=GID
    )
    data = _data(response)
    assert data["enabled"] is True
    assert GID not in plugin.config["groups_disabled"]
    assert plugin.config.save_calls == 2


@pytest.mark.asyncio
async def test_panel_revoke_missing_record_returns_404(plugin_factory, monkeypatch):
    plugin = plugin_factory()
    response = await _call(
        plugin, monkeypatch, "api_record_revoke", record_id="rec_missing_1"
    )
    error = _error(response, 404)
    assert "不存在" in error["message"]


@pytest.mark.asyncio
async def test_panel_test_judge_only_judges_and_never_punishes(plugin_factory, monkeypatch):
    plugin = plugin_factory()
    raw_rules = [dict(rule) for rule in plugin.config["rules"]]
    for rule in raw_rules:
        rule["enabled"] = rule["id"] == "insult"
    plugin.config["rules"] = raw_rules

    calls = []

    async def fake_judge_single(text, rules, config, *, nickname, role, timestamp=None):
        calls.append({"text": text, "rules": [r["id"] for r in rules], "nickname": nickname, "role": role})
        return {
            "text": text,
            "enabled_rules": [r["id"] for r in rules],
            "stage1": None,
            "stage2": None,
            "final": {
                "verdict": "normal",
                "stage1_verdict": "normal",
                "rule_id": None,
                "confidence": 0,
                "evidence": "",
                "reason": "normal",
                "reason_code": "normal",
                "is_violation": False,
            },
        }

    async def forbidden_punish(*args, **kwargs):
        raise AssertionError("test-judge must not call the punisher")

    monkeypatch.setattr(plugin.judge_engine, "judge_single", fake_judge_single)
    monkeypatch.setattr(plugin.punisher, "process_violations", forbidden_punish)
    response = await _call(
        plugin, monkeypatch, "api_test_judge", body={"text": "你是傻逼"}
    )
    data = _data(response)
    assert data["final"]["verdict"] == "normal"
    assert calls == [
        {"text": "你是傻逼", "rules": ["insult"], "nickname": "测试用户", "role": "member"}
    ]


@pytest.mark.asyncio
async def test_panel_test_judge_rejects_empty_text(plugin_factory, monkeypatch):
    plugin = plugin_factory()
    response = await _call(plugin, monkeypatch, "api_test_judge", body={"text": "   "})
    _error(response, 400)


@pytest.mark.asyncio
async def test_panel_rules_save_valid_and_invalid(plugin_factory, monkeypatch):
    plugin = plugin_factory()
    rules = [dict(rule) for rule in plugin.config["rules"]]
    rules[0]["enabled"] = True
    response = await _call(plugin, monkeypatch, "api_rules_save", body={"rules": rules})
    data = _data(response)
    assert data["saved"] is True and len(data["rules"]) == 11
    assert plugin.config["rules"][0]["enabled"] is True
    assert plugin.config.save_calls == 1

    old_rules = plugin.config["rules"]
    response = await _call(
        plugin,
        monkeypatch,
        "api_rules_save",
        body={"rules": [{"id": "bad rule id", "name": "", "description": ""}]},
    )
    error = _error(response, 400)
    assert error["status"] == "error"
    assert plugin.config["rules"] == old_rules
    assert plugin.config.save_calls == 1


@pytest.mark.asyncio
async def test_export_redacts_appid_and_secret(plugin_factory, monkeypatch):
    plugin = plugin_factory({"appid": "APPID_LEAK", "secret": "SECRET_LEAK"})
    response = await _call(plugin, monkeypatch, "api_export")
    data = _data(response)
    assert "exported_at" in data and "config" in data
    assert "appid" not in data["config"] and "secret" not in data["config"]
    dumped = json.dumps(data, ensure_ascii=False)
    assert "APPID_LEAK" not in dumped and "SECRET_LEAK" not in dumped


@pytest.mark.asyncio
async def test_panel_read_requires_login_and_overview_shape(plugin_factory, monkeypatch):
    plugin = plugin_factory()
    response = await _call(plugin, monkeypatch, "api_overview", username=None)
    error = _error(response, 401)
    assert "未登录" in error["message"]

    response = await _call(plugin, monkeypatch, "api_overview", username="admin")
    data = _data(response)
    for key in (
        "enabled",
        "dry_run",
        "review_interval_seconds",
        "pending_total",
        "rules_total",
        "rules_enabled",
        "today",
        "llm_available",
        "tasks_alive",
        "last_review_at",
        "next_review_in_seconds",
        "circuit",
        "fast_scan_enabled",
        "auto_refresh_seconds",
        "version",
    ):
        assert key in data
    assert data["review_interval_seconds"] == 30


@pytest.mark.asyncio
async def test_disabling_last_whitelisted_group_does_not_flip_to_all_enabled(
    plugin_factory, monkeypatch
):
    from astrbot_plugin_qq_group_guard.rules import is_group_enabled

    plugin = plugin_factory({"groups_enabled": [GID]})
    plugin.registry.ensure_group(GID, platform_id="qq_official")
    plugin.registry.ensure_group("G87654321", platform_id="qq_official")
    assert is_group_enabled(plugin.config, "G87654321") is False

    response = await _call(
        plugin, monkeypatch, "api_group_toggle", body={"enabled": False}, group_openid=GID
    )
    data = _data(response)
    assert data["enabled"] is False
    assert is_group_enabled(plugin.config, GID) is False
    assert is_group_enabled(plugin.config, "G87654321") is False
    assert "G87654321" in plugin.config["groups_disabled"]

    response = await _call(
        plugin, monkeypatch, "api_group_toggle", body={"enabled": True}, group_openid=GID
    )
    assert _data(response)["enabled"] is True
