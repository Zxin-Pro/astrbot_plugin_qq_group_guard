"""Acceptance: configuration defaults and config schema."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from astrbot_plugin_qq_group_guard.defaults import (
    CONF_SCHEMA,
    DEFAULT_CONFIG,
    PLUGIN_VERSION,
    SETTINGS_SPEC,
    coerce_setting_value,
)
from astrbot_plugin_qq_group_guard.rules import builtin_rules, default_ladder, normalize_ladder, normalize_rules


def test_required_defaults_match_prompt():
    assert DEFAULT_CONFIG["dry_run"] is True
    assert DEFAULT_CONFIG["enable_kick"] is True
    assert DEFAULT_CONFIG["fast_scan_enabled"] is False
    assert DEFAULT_CONFIG["second_review"] is True
    assert DEFAULT_CONFIG["review_interval_seconds"] == 60
    assert DEFAULT_CONFIG["judge_non_text"] is True
    assert DEFAULT_CONFIG["review_images"] is True
    assert DEFAULT_CONFIG["ladder_mode"] == "ladder_only"
    assert DEFAULT_CONFIG["kick_min_confidence"] == 97
    assert DEFAULT_CONFIG["tier_warn_max_confidence"] == 92
    assert DEFAULT_CONFIG["tier_mute_max_confidence"] == 96
    assert PLUGIN_VERSION == "1.0.2"


def test_builtin_rules_default_disabled_and_six():
    rules = normalize_rules(builtin_rules())
    assert len(rules) == 11
    by_id = {rule["id"]: rule for rule in rules}
    assert by_id["relay_ad"]["enabled"] is True
    assert all(
        rule["enabled"] is False for rid, rule in by_id.items() if rid != "relay_ad"
    )
    assert set(by_id) == {
        "insult",
        "sexual",
        "ad",
        "spam",
        "privacy",
        "politics",
        "relay_ad",
        "scam",
        "gambling",
        "incitement",
        "harassment",
    }
    assert "rules" in CONF_SCHEMA and "ladder" in CONF_SCHEMA


def test_default_ladder_and_all_actions():
    ladder = normalize_ladder(default_ladder())
    assert [item["violation_index"] for item in ladder] == [1, 2, 3, 4]
    assert [item["action"] for item in ladder] == ["warn", "mute", "mute", "kick"]
    assert [item["mute_minutes"] for item in ladder] == [0, 10, 60, 0]
    assert ladder[1]["also_warn"] is True and ladder[2]["also_warn"] is True


def test_settings_whitelist_rejects_unknown_and_out_of_range():
    with pytest.raises(ValueError):
        coerce_setting_value("review_interval_seconds", 1)
    with pytest.raises(ValueError):
        coerce_setting_value("review_interval_seconds", 86401)
    with pytest.raises(ValueError):
        coerce_setting_value("secret", "leak")
    with pytest.raises(ValueError):
        coerce_setting_value("dry_run", "false")
    assert coerce_setting_value("review_interval_seconds", 1800) == 1800
    assert coerce_setting_value("judge_temperature", 0) == 0.0
    assert "secret" not in SETTINGS_SPEC and "appid" not in SETTINGS_SPEC


def test_config_schema_is_valid_json_and_sensitive_keys_not_in_whitelist():
    path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["dry_run"]["default"] is True
    assert "secret" not in SETTINGS_SPEC and "token" not in SETTINGS_SPEC
    for key in ("panel_write_admin_users", "rules", "ladder", "group_overrides", "exempt_member_openids"):
        assert key in raw
