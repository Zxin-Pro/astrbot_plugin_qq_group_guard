"""共享默认配置、schema 描述与面板可写设置白名单。

_conf_schema.json 是默认值的单一来源；本模块加载它，避免默认值在代码里重复维护。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

PLUGIN_NAME = "astrbot_plugin_qq_group_guard"
PLUGIN_DISPLAY_NAME = "超绝群管理"
PLUGIN_VERSION = "1.0.18"
PLUGIN_REPO = "https://github.com/Zxin-Pro/astrbot_plugin_qq_group_guard"

_SCHEMA_PATH = Path(__file__).with_name("_conf_schema.json")

with _SCHEMA_PATH.open("r", encoding="utf-8") as _fh:
    CONF_SCHEMA: dict[str, dict[str, Any]] = json.load(_fh)

DEFAULT_CONFIG: dict[str, Any] = {
    key: copy.deepcopy(node.get("default")) for key, node in CONF_SCHEMA.items()
}


def default_config() -> dict[str, Any]:
    """Return a fresh deep copy of the schema defaults."""
    return copy.deepcopy(DEFAULT_CONFIG)


def schema_description(key: str) -> str:
    node = CONF_SCHEMA.get(key) or {}
    return str(node.get("description") or key)


# 面板可在线修改的配置白名单（type/min/max/options/pattern/category）。
# 说明：仅包含非敏感、标量类型配置；规则、阶梯、群覆盖、豁免名单等复杂配置
# 走各自的接口与 AstrBot 配置页。
SETTINGS_SPEC: dict[str, dict[str, Any]] = {
    "enabled": {"type": "bool", "category": "运行"},
    "dry_run": {"type": "bool", "category": "运行"},
    "debug_log": {"type": "bool", "category": "运行"},
    "data_retention_days": {"type": "int", "min": 1, "max": 3650, "category": "运行"},

    "review_interval_seconds": {"type": "int", "min": 15, "max": 86400, "category": "审核调度"},
    "max_batch_size": {"type": "int", "min": 1, "max": 1000, "category": "审核调度"},
    "max_batches_per_round": {"type": "int", "min": 0, "max": 1000, "category": "审核调度"},
    "context_size": {"type": "int", "min": 0, "max": 50, "category": "审核调度"},
    "min_text_length": {"type": "int", "min": 0, "max": 100, "category": "审核调度"},
    "max_text_length": {"type": "int", "min": 10, "max": 10000, "category": "审核调度"},
    "buffer_size_per_group": {"type": "int", "min": 50, "max": 100000, "category": "审核调度"},
    "buffer_flush_seconds": {"type": "int", "min": 1, "max": 600, "category": "审核调度"},
    "pending_max_rounds": {"type": "int", "min": 1, "max": 100, "category": "审核调度"},
    "judge_timeout_seconds": {"type": "int", "min": 5, "max": 600, "category": "审核调度"},
    "max_llm_retries": {"type": "int", "min": 0, "max": 5, "category": "审核调度"},
    "self_consistency_votes": {"type": "int", "min": 1, "max": 3, "category": "审核调度"},
    "fast_scan_enabled": {"type": "bool", "category": "审核调度"},
    "fast_scan_interval_seconds": {"type": "int", "min": 5, "max": 3600, "category": "审核调度"},

    "permission_poll_minutes": {"type": "int", "min": 1, "max": 1440, "category": "权限检测"},
    "permission_cache_ttl_minutes": {"type": "int", "min": 1, "max": 1440, "category": "权限检测"},
    "recheck_before_punish": {"type": "bool", "category": "权限检测"},
    "permission_11253_backoff_hours": {"type": "int", "min": 1, "max": 168, "category": "权限检测"},

    "judge_provider_id": {"type": "string", "max_length": 200, "category": "LLM"},
    "second_review": {"type": "bool", "category": "LLM"},
    "second_review_provider_id": {"type": "string", "max_length": 200, "category": "LLM"},
    "review_threshold": {"type": "int", "min": 0, "max": 100, "category": "LLM"},
    "second_review_threshold": {"type": "int", "min": 0, "max": 100, "category": "LLM"},
    "judge_temperature": {"type": "float", "min": 0.0, "max": 2.0, "category": "LLM"},

    "link_check_enabled": {"type": "bool", "category": "链接检测"},
    "link_fetch_timeout_seconds": {"type": "int", "min": 2, "max": 60, "category": "链接检测"},
    "link_max_urls_per_message": {"type": "int", "min": 0, "max": 10, "category": "链接检测"},
    "link_preview_chars": {"type": "int", "min": 100, "max": 4000, "category": "链接检测"},

    "llm_tool_enabled": {"type": "bool", "category": "LLM 工具"},
    "llm_tool_admin_only": {"type": "bool", "category": "LLM 工具"},

    "tier_warn_max_confidence": {"type": "int", "min": 0, "max": 100, "category": "误判防护与熔断"},
    "tier_mute_max_confidence": {"type": "int", "min": 0, "max": 100, "category": "误判防护与熔断"},
    "kick_min_confidence": {"type": "int", "min": 0, "max": 100, "category": "误判防护与熔断"},
    "user_cooldown_seconds": {"type": "int", "min": 0, "max": 86400, "category": "误判防护与熔断"},
    "merge_window_seconds": {"type": "int", "min": 0, "max": 86400, "category": "误判防护与熔断"},
    "max_punishments_per_10min": {"type": "int", "min": 1, "max": 1000, "category": "误判防护与熔断"},
    "circuit_break_minutes": {"type": "int", "min": 1, "max": 1440, "category": "误判防护与熔断"},
    "llm_fail_circuit_threshold": {"type": "int", "min": 1, "max": 100, "category": "误判防护与熔断"},

    "enable_warn": {"type": "bool", "category": "处罚动作"},
    "warn_mention_user": {"type": "bool", "category": "处罚动作"},
    "allow_warn_passive": {"type": "bool", "category": "处罚动作"},
    "allow_warn_proactive": {"type": "bool", "category": "处罚动作"},
    "enable_recall": {"type": "bool", "category": "处罚动作"},
    "recall_max_age_seconds": {"type": "int", "min": 0, "max": 120, "category": "处罚动作"},
    "enable_mute": {"type": "bool", "category": "处罚动作"},
    "default_mute_minutes": {"type": "int", "min": 1, "max": 5256000, "category": "处罚动作"},
    "max_mute_minutes": {"type": "int", "min": 0, "max": 5256000, "category": "处罚动作"},
    "enable_kick": {"type": "bool", "category": "处罚动作"},
    "kick_requires_authorization": {"type": "bool", "category": "处罚动作"},
    "ladder_mode": {
        "type": "string",
        "options": ["ladder_only", "max", "rule_first"],
        "category": "处罚动作",
    },
    "daily_reset_hour": {"type": "int", "min": 0, "max": 23, "category": "处罚动作"},

    "audit_group_openid": {
        "type": "string",
        "max_length": 64,
        "pattern": r"^$|^[A-Za-z0-9_-]{8,64}$",
        "category": "群组与通知",
    },
    "notify_on_permission_change": {"type": "bool", "category": "群组与通知"},
    "notify_on_circuit_break": {"type": "bool", "category": "群组与通知"},

    "panel_auto_refresh_seconds": {"type": "int", "min": 0, "max": 3600, "category": "面板"},
    "panel_records_page_size": {"type": "int", "min": 1, "max": 500, "category": "面板"},
}

SETTINGS_CATEGORY_ORDER = [
    "运行",
    "审核调度",
    "权限检测",
    "LLM",
    "链接检测",
    "LLM 工具",
    "误判防护与熔断",
    "处罚动作",
    "群组与通知",
    "面板",
]


def setting_description(key: str) -> str:
    return schema_description(key)


def coerce_setting_value(key: str, value: Any) -> Any:
    """Validate and return a normalized whitelist setting value.

    Raises ValueError with a Chinese message when the value is not acceptable.
    """
    spec = SETTINGS_SPEC.get(key)
    if spec is None:
        raise ValueError(f"不支持的配置项：{key}")
    expected = spec["type"]
    if expected == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{key} 必须是布尔值")
        return value
    if expected == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key} 必须是整数")
        lo, hi = spec.get("min"), spec.get("max")
        if lo is not None and value < lo:
            raise ValueError(f"{key} 不能小于 {lo}")
        if hi is not None and value > hi:
            raise ValueError(f"{key} 不能大于 {hi}")
        return value
    if expected == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} 必须是数字")
        number = float(value)
        lo, hi = spec.get("min"), spec.get("max")
        if lo is not None and number < lo:
            raise ValueError(f"{key} 不能小于 {lo}")
        if hi is not None and number > hi:
            raise ValueError(f"{key} 不能大于 {hi}")
        return number
    if expected == "string":
        if not isinstance(value, str):
            raise ValueError(f"{key} 必须是字符串")
        if len(value) > int(spec.get("max_length", 500)):
            raise ValueError(f"{key} 长度超出限制")
        options = spec.get("options")
        if options and value not in options:
            raise ValueError(f"{key} 必须是 {options} 之一")
        pattern = spec.get("pattern")
        if pattern:
            import re

            if not re.fullmatch(pattern, value):
                raise ValueError(f"{key} 格式不正确")
        return value.strip() if key.endswith("_openid") or key.endswith("_id") else value
    raise ValueError(f"{key} 类型不受支持")
