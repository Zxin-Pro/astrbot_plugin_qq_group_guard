"""规则、处罚阶梯与单群覆盖配置的规范化/选择逻辑。"""
from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable

from .defaults import CONF_SCHEMA, DEFAULT_CONFIG

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover - 仅在非 AstrBot 环境
    logger = logging.getLogger("astrbot_plugin_qq_group_guard")

RULE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SEVERITIES = ("low", "medium", "high")
SEVERITY_LABELS = {"low": "低", "medium": "中", "high": "高"}
SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}
RULE_MESSAGE_KINDS = ("text", "image", "file", "voice", "video", "card", "other")
LADDER_ACTIONS = ("warn", "recall", "mute", "kick")
LADDER_MODES = ("ladder_only", "max", "rule_first")
MAX_MUTE_HARD_LIMIT = 5256000  # 绝对保护上限（约 10 年）；max_mute_minutes=0 表示无上限


def builtin_rules() -> list[dict]:
    """Built-in rule templates (all disabled), deep-copied from the schema."""
    return copy.deepcopy(CONF_SCHEMA["rules"]["default"])


def default_ladder() -> list[dict]:
    return copy.deepcopy(CONF_SCHEMA["ladder"]["default"])


def default_group_overrides() -> list[dict]:
    return copy.deepcopy(CONF_SCHEMA["group_overrides"]["default"])


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on", "是", "启用"):
            return True
        if text in ("false", "0", "no", "off", "否", "关闭", ""):
            return False
    return default


def config_int(config: dict | None, key: str, default: int) -> int:
    """Read an int config value without treating 0 as missing."""
    if not isinstance(config, dict):
        return default
    value = config.get(key)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if isinstance(item, (str, int, float)) and str(item).strip()]


def clamp_mute_minutes(value: Any, config: dict | None = None, default: int | None = None) -> int:
    cfg = config or {}
    fallback = default if default is not None else _as_int(cfg.get("default_mute_minutes"), 10)
    minutes = _as_int(value, fallback)
    max_limit = _as_int(cfg.get("max_mute_minutes"), DEFAULT_CONFIG["max_mute_minutes"])
    if max_limit <= 0:
        # 0 = 无上限（只做绝对保护上限）
        max_limit = MAX_MUTE_HARD_LIMIT
    else:
        max_limit = max(1, min(max_limit, MAX_MUTE_HARD_LIMIT))
    return max(1, min(minutes, max_limit))


def normalize_rule(raw: Any, *, strict: bool = False, index: int = 0) -> dict:
    """Return a normalized rule dict.

    With strict=True invalid input raises ValueError (used by panel writes);
    with strict=False malformed fields are coerced to safe defaults.
    """
    if not isinstance(raw, dict):
        raise ValueError(f"第 {index + 1} 条规则必须是 JSON 对象")
    rid = str(raw.get("id") or "").strip()
    if strict and not RULE_ID_RE.fullmatch(rid):
        raise ValueError(f"第 {index + 1} 条规则 id 只能包含英文字母、数字、下划线和短横线（1-64 位）")
    if not rid:
        rid = f"rule_{index + 1}"

    name = str(raw.get("name") or "").strip()
    if strict and not name:
        raise ValueError(f"第 {index + 1} 条规则缺少名称")
    if not name:
        name = rid

    description = str(raw.get("description") or "").strip()
    if strict and not description:
        raise ValueError(f"第 {index + 1} 条规则缺少自然语言定义 description")

    include_examples = _str_list(raw.get("include_examples"))
    exclude_examples = _str_list(raw.get("exclude_examples"))
    keywords = _str_list(raw.get("keywords"))

    category = str(raw.get("category") or "").strip()[:64]
    extra_instruction = str(raw.get("extra_instruction") or "").strip()
    regex_patterns = _str_list(raw.get("regex_patterns"))
    if strict:
        for pattern in regex_patterns:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"第 {index + 1} 条规则 regex_patterns 含无效正则 {pattern!r}: {exc}"
                ) from exc
    min_conf_raw = raw.get("min_confidence", 0)
    if isinstance(min_conf_raw, bool):
        min_conf_raw = 0
    min_confidence = _as_int(min_conf_raw, 0)
    if strict and (min_confidence < 0 or min_confidence > 100):
        raise ValueError(f"第 {index + 1} 条规则 min_confidence 必须是 0-100 的整数")
    min_confidence = max(0, min(100, min_confidence))
    match_types: list[str] = []
    for kind in _str_list(raw.get("match_types")):
        k = str(kind).strip().lower()
        if k not in RULE_MESSAGE_KINDS:
            if strict:
                raise ValueError(
                    f"第 {index + 1} 条规则 match_types 含未知类型 {kind!r}，可选："
                    + ", ".join(RULE_MESSAGE_KINDS)
                )
            continue
        if k not in match_types:
            match_types.append(k)

    severity = str(raw.get("severity") or "medium").strip().lower()
    if severity not in SEVERITIES:
        if strict:
            raise ValueError(f"第 {index + 1} 条规则 severity 必须是 low/medium/high")
        severity = "medium"

    actions_in = raw.get("actions")
    if actions_in is None:
        actions_in = {}
    if not isinstance(actions_in, dict):
        if strict:
            raise ValueError(f"第 {index + 1} 条规则 actions 必须是对象")
        actions_in = {}

    if strict:
        for bool_key in ("warn", "recall", "kick"):
            if bool_key in actions_in and not isinstance(actions_in[bool_key], bool):
                raise ValueError(f"第 {index + 1} 条规则 actions.{bool_key} 必须是布尔值")
        if "mute_minutes" in actions_in:
            muted = actions_in["mute_minutes"]
            if isinstance(muted, bool) or not isinstance(muted, int) or muted < 0 or muted > MAX_MUTE_HARD_LIMIT:
                raise ValueError(f"第 {index + 1} 条规则 actions.mute_minutes 必须是 0-{MAX_MUTE_HARD_LIMIT} 的整数")

    if "enabled" in raw and strict and not isinstance(raw["enabled"], bool):
        raise ValueError(f"第 {index + 1} 条规则 enabled 必须是布尔值")

    actions = {
        "warn": _as_bool(actions_in.get("warn"), True),
        "recall": _as_bool(actions_in.get("recall"), False),
        "mute_minutes": max(0, min(MAX_MUTE_HARD_LIMIT, _as_int(actions_in.get("mute_minutes"), 0))),
        "kick": _as_bool(actions_in.get("kick"), False),
    }
    rule = {
        "id": rid,
        "name": name,
        "category": category,
        "description": description,
        "include_examples": include_examples,
        "exclude_examples": exclude_examples,
        "keywords": keywords,
        "regex_patterns": regex_patterns,
        "extra_instruction": extra_instruction,
        "min_confidence": min_confidence,
        "match_types": match_types,
        "severity": severity,
        "actions": actions,
        "enabled": _as_bool(raw.get("enabled"), False),
    }
    if "__template_key" in raw:
        rule["__template_key"] = str(raw.get("__template_key"))
    return rule


def normalize_rules(raw_rules: Any, *, strict: bool = False) -> list[dict]:
    if not isinstance(raw_rules, (list, tuple)):
        if strict:
            raise ValueError("rules 必须是数组")
        return []
    result: list[dict] = []
    seen: set[str] = set()
    for i, raw in enumerate(raw_rules):
        try:
            rule = normalize_rule(raw, strict=strict, index=i)
        except ValueError as exc:
            if strict:
                raise
            logger.warning(f"[QQGroupGuard] 忽略无效规则 #{i + 1}: {exc}")
            continue
        if rule["id"] in seen:
            if strict:
                raise ValueError(f"规则 id 重复：{rule['id']}")
            logger.warning(f"[QQGroupGuard] 忽略重复 id 的规则：{rule['id']}")
            continue
        seen.add(rule["id"])
        result.append(rule)
    return result


def get_enabled_rules(config: dict) -> list[dict]:
    rules = normalize_rules(config.get("rules"), strict=False)
    return [rule for rule in rules if rule.get("enabled")]


def find_rule(rules: Iterable[dict], rule_id: str | None) -> dict | None:
    if not rule_id:
        return None
    for rule in rules:
        if rule.get("id") == rule_id:
            return rule
    return None


def normalize_ladder(items: Any, *, strict: bool = False) -> list[dict]:
    if not isinstance(items, (list, tuple)):
        if strict:
            raise ValueError("ladder 必须是数组")
        return default_ladder()
    normalized: list[dict] = []
    for i, raw in enumerate(items):
        if not isinstance(raw, dict):
            if strict:
                raise ValueError(f"第 {i + 1} 个阶梯项必须是对象")
            continue
        idx = _as_int(raw.get("violation_index"), 0)
        if idx < 1:
            if strict:
                raise ValueError(f"第 {i + 1} 个阶梯项 violation_index 必须 >= 1")
            continue
        action = str(raw.get("action") or "warn").strip().lower()
        if action not in LADDER_ACTIONS:
            if strict:
                raise ValueError(f"第 {i + 1} 个阶梯项 action 必须是 {LADDER_ACTIONS} 之一")
            action = "warn"
        if strict:
            if "also_warn" in raw and not isinstance(raw["also_warn"], bool):
                raise ValueError(f"第 {i + 1} 个阶梯项 also_warn 必须是布尔值")
            muted = raw.get("mute_minutes", 0)
            if isinstance(muted, bool) or not isinstance(muted, int) or muted < 0 or muted > MAX_MUTE_HARD_LIMIT:
                raise ValueError(f"第 {i + 1} 个阶梯项 mute_minutes 必须是 0-{MAX_MUTE_HARD_LIMIT} 的整数")
        item = {
            "violation_index": idx,
            "action": action,
            "mute_minutes": max(0, min(MAX_MUTE_HARD_LIMIT, _as_int(raw.get("mute_minutes"), 0))),
            "also_warn": _as_bool(raw.get("also_warn"), False),
        }
        if "__template_key" in raw:
            item["__template_key"] = str(raw.get("__template_key"))
        normalized.append(item)
    if not normalized:
        return default_ladder() if not strict else []
    normalized.sort(key=lambda item: item["violation_index"])
    # 去重：同一 violation_index 保留后出现的项
    deduped: dict[int, dict] = {}
    for item in normalized:
        deduped[item["violation_index"]] = item
    return [deduped[key] for key in sorted(deduped)]


def select_ladder_item(ladder: list[dict], violation_index: int) -> dict:
    """Pick the applicable ladder item for the Nth violation of the day.

    The largest violation_index <= N applies; entries with larger indexes apply to
    every later violation (N > max index keeps using the max entry). If N is below
    the smallest configured index, the first entry applies.
    """
    items = normalize_ladder(ladder, strict=False)
    index = max(1, int(violation_index))
    applicable = [item for item in items if item["violation_index"] <= index]
    if applicable:
        return applicable[-1]
    return items[0]


@dataclass
class ActionPlan:
    warn: bool = False
    recall: bool = False
    mute_minutes: int = 0
    kick: bool = False
    source: str = ""
    rule_id: str = ""

    def has_any(self) -> bool:
        return bool(self.warn or self.recall or self.mute_minutes > 0 or self.kick)

    def severity_rank(self) -> int:
        if self.kick:
            return 4
        if self.mute_minutes > 0:
            return 3
        if self.recall:
            return 2
        if self.warn:
            return 1
        return 0


def plan_from_ladder_item(item: dict, config: dict, *, rule_id: str = "") -> ActionPlan:
    action = str(item.get("action") or "warn")
    plan = ActionPlan(source="ladder", rule_id=rule_id)
    if action == "warn":
        plan.warn = True
    elif action == "recall":
        plan.recall = True
    elif action == "mute":
        plan.mute_minutes = clamp_mute_minutes(item.get("mute_minutes"), config)
        plan.warn = bool(item.get("also_warn"))
    elif action == "kick":
        plan.kick = True
        plan.warn = bool(item.get("also_warn"))
    if item.get("also_warn"):
        plan.warn = True
    return plan


def plan_from_rule(rule: dict | None, config: dict) -> ActionPlan:
    plan = ActionPlan(source="rule")
    if not rule:
        return plan
    plan.rule_id = str(rule.get("id") or "")
    actions = rule.get("actions") or {}
    plan.warn = bool(actions.get("warn"))
    plan.recall = bool(actions.get("recall"))
    plan.kick = bool(actions.get("kick"))
    muted = _as_int(actions.get("mute_minutes"), 0)
    if muted > 0:
        plan.mute_minutes = clamp_mute_minutes(muted, config)
    return plan


def compose_action_plan(config: dict, ladder_item: dict, rule: dict | None, *, violation_index: int) -> ActionPlan:
    mode = str(config.get("ladder_mode") or "ladder_only").strip().lower()
    if mode not in LADDER_MODES:
        mode = "ladder_only"
    base = plan_from_ladder_item(ladder_item, config, rule_id=str((rule or {}).get("id") or ""))
    if mode == "ladder_only":
        return base
    rule_plan = plan_from_rule(rule, config)
    if mode == "rule_first":
        if rule_plan.has_any():
            return rule_plan
        return base
    # mode == "max": union of actions, keeping the larger mute duration.
    merged = ActionPlan(
        warn=base.warn or rule_plan.warn,
        recall=base.recall or rule_plan.recall,
        kick=base.kick or rule_plan.kick,
        source="max",
        rule_id=rule_plan.rule_id or base.rule_id,
    )
    if base.mute_minutes or rule_plan.mute_minutes:
        merged.mute_minutes = clamp_mute_minutes(
            max(base.mute_minutes, rule_plan.mute_minutes), config
        )
    return merged


def describe_action_plan(plan: ActionPlan, *, include_recall: bool = False) -> str:
    parts: list[str] = []
    if plan.warn:
        parts.append("警告")
    if plan.recall or include_recall:
        parts.append("撤回")
    if plan.mute_minutes > 0:
        parts.append(f"禁言 {plan.mute_minutes} 分钟")
    if plan.kick:
        parts.append("移出群聊")
    if not parts:
        return "不处罚"
    return " + ".join(parts)


def get_group_override(config: dict, group_openid: str) -> dict | None:
    overrides = config.get("group_overrides")
    if not isinstance(overrides, (list, tuple)):
        return None
    for raw in overrides:
        if isinstance(raw, dict) and str(raw.get("group_openid") or "").strip() == group_openid:
            return raw
    return None


def is_group_enabled(config: dict, group_openid: str) -> bool:
    if not _as_bool(config.get("enabled"), True):
        return False
    disabled = {str(x) for x in (config.get("groups_disabled") or [])}
    if group_openid in disabled:
        return False
    override = get_group_override(config, group_openid)
    if override is not None and isinstance(override.get("enabled"), bool) and override["enabled"] is True:
        return True
    enabled = {str(x) for x in (config.get("groups_enabled") or [])}
    if enabled and group_openid not in enabled:
        return False
    if override is not None and isinstance(override.get("enabled"), bool) and override["enabled"] is False:
        return False
    return True


def effective_config(config: dict, group_openid: str) -> dict:
    """Global config with per-group overrides applied for one group."""
    cfg = dict(config)
    cfg["enabled"] = is_group_enabled(config, group_openid)
    override = get_group_override(config, group_openid)
    if not isinstance(override, dict):
        return cfg

    if isinstance(override.get("dry_run"), bool):
        cfg["dry_run"] = override["dry_run"]
    interval = _as_int(override.get("review_interval_seconds"), 0)
    if interval > 0:
        cfg["review_interval_seconds"] = max(15, min(86400, interval))
    threshold = _as_int(override.get("review_threshold"), 0)
    if 0 < threshold <= 100:
        cfg["review_threshold"] = threshold
    for key in ("enable_recall", "enable_mute", "enable_kick"):
        if key in override and isinstance(override[key], bool):
            cfg[key] = override[key]
    return cfg


def with_defaults(config: Any) -> dict:
    """Merge a possibly partial config dict onto schema defaults."""
    merged = copy.deepcopy(DEFAULT_CONFIG)
    if isinstance(config, dict):
        for key, value in config.items():
            if value is not None:
                merged[key] = value
    return merged
