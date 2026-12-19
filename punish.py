"""自动处罚：同日阶梯、置信度上限、权限降级、合并/冷却/幂等、熔断与撤销。"""
from __future__ import annotations

import asyncio
import copy
import logging
import re
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from .defaults import DEFAULT_CONFIG
from .permission import can_mute, can_recall_others
from .qq_api import QQAPIError
from .rules import (
    ActionPlan,
    SEVERITY_RANK,
    clamp_mute_minutes,
    config_int,
    compose_action_plan,
    find_rule,
    normalize_ladder,
    normalize_rules,
    select_ladder_item,
)
from .store import (
    day_key_for,
    format_rfc3339,
    make_record_id,
    parse_timestamp,
    resolve_timezone,
)

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover - 仅在非 AstrBot 环境
    logger = logging.getLogger("astrbot_plugin_qq_group_guard")

DEFAULT_WARN_TEMPLATE = (
    '<qqbot-at-user id="{member_openid}" />\n\n'
    "# ⚠️ 发言提醒\n\n"
    "**你的消息违规，请文明发言。**\n\n"
    "> 原因：{reason}\n\n"
    "***\n"
    "有异议请联系群主或管理员。"
)

# LLM 给出的原因/消息原文里可能带 markdown 符号，塞进模板前换成全角，避免排版被带歪
_MD_ESCAPE_MAP = str.maketrans(
    {
        "*": "＊",
        "_": "＿",
        "~": "～",
        "#": "＃",
        ">": "＞",
        "[": "［",
        "]": "］",
        "`": "＇",
    }
)


def _plain_field(value: Any, limit: int = 120) -> str:
    """把一段自由文本压成可安全放进 markdown 模板的一行。"""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return ""
    text = text.translate(_MD_ESCAPE_MAP)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _markdown_to_plain(markdown: str) -> str:
    """markdown 发送失败回退纯文本时，去掉 # ** > *** 这类符号。"""
    text = str(markdown or "")
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"^\s*>\s?", "", text, flags=re.M)
    text = re.sub(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$", "", text, flags=re.M)
    text = re.sub(r"^\s*[-*+]\s+", "· ", text, flags=re.M)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1（\2）", text)
    text = re.sub(r"\*\*\*([^*]+)\*\*\*", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", text)
    text = re.sub(r"(?<!_)_([^_\n]+)_(?!_)", r"\1", text)
    text = re.sub(r"~~([^~]+)~~", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()
PASSIVE_WINDOW_SECONDS = 3600
MAX_PASSIVE_REPLIES = 5
MSG_SEQ_CACHE_LIMIT = 5000


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _fmt_api_error(exc: Exception) -> str:
    if isinstance(exc, QQAPIError):
        if exc.code is not None:
            return f"error:{exc.code}"
        return f"error:{str(exc.message)[:80]}"
    return f"error:{str(exc)[:80]}"


def _to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off", ""):
            return False
    return default


class CircuitBreaker:
    """Per-group punishment-rate + consecutive LLM-failure circuit breaker."""

    PUNISH_WINDOW_SECONDS = 600.0

    def __init__(
        self,
        config_getter: Callable[[str], dict] | None = None,
        *,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self._config_getter = config_getter
        self._now = now_fn
        self._windows: dict[str, deque[float]] = {}
        self._open_until: dict[str, float] = {}
        self._open_reason: dict[str, str] = {}
        self._llm_failures: dict[str, int] = {}

    def _cfg(self, group_openid: str) -> dict:
        if self._config_getter is None:
            return {}
        try:
            cfg = self._config_getter(group_openid)
            return cfg if isinstance(cfg, dict) else {}
        except Exception:
            return {}

    def _clear_expired(self, group_openid: str, now: float) -> None:
        until = self._open_until.get(group_openid)
        if until is not None and now >= until:
            self._open_until.pop(group_openid, None)
            self._open_reason.pop(group_openid, None)
            self._windows.pop(group_openid, None)

    def is_open(self, group_openid: str, now: float | None = None) -> bool:
        current = float(self._now() if now is None else now)
        self._clear_expired(group_openid, current)
        return group_openid in self._open_until and float(self._open_until[group_openid]) > current

    def reason(self, group_openid: str, now: float | None = None) -> str:
        current = float(self._now() if now is None else now)
        self._clear_expired(group_openid, current)
        if self.is_open(group_openid, current):
            return self._open_reason.get(group_openid, "")
        return ""

    def remaining_seconds(self, group_openid: str, now: float | None = None) -> int:
        current = float(self._now() if now is None else now)
        if not self.is_open(group_openid, current):
            return 0
        return max(0, int(self._open_until[group_openid] - current))

    def open_breaker(
        self,
        group_openid: str,
        reason: str,
        *,
        minutes: int | None = None,
        now: float | None = None,
    ) -> float:
        current = float(self._now() if now is None else now)
        if minutes is None:
            cfg = self._cfg(group_openid)
            minutes = int(cfg.get("circuit_break_minutes") or 30)
        minutes = max(1, min(1440, int(minutes)))
        until = current + minutes * 60.0
        self._open_until[group_openid] = until
        self._open_reason[group_openid] = reason
        logger.warning(
            f"[QQGroupGuard] 群 {group_openid} 触发熔断（{reason}），"
            f"暂停 {minutes} 分钟至 {format_rfc3339(until, resolve_timezone(None))}"
        )
        return until

    def record_punishment(self, group_openid: str, now: float | None = None) -> bool:
        """Return True if allowed; return False and open breaker on threshold."""
        current = float(self._now() if now is None else now)
        if self.is_open(group_openid, current):
            return False
        cfg = self._cfg(group_openid)
        max_count = max(1, int(cfg.get("max_punishments_per_10min") or 5))
        window = self._windows.setdefault(group_openid, deque())
        while window and current - window[0] >= self.PUNISH_WINDOW_SECONDS:
            window.popleft()
        if len(window) >= max_count:
            self.open_breaker(group_openid, "punishment_rate", now=current)
            return False
        window.append(current)
        return True

    def record_llm_result(
        self, group_openid: str, success: bool, now: float | None = None
    ) -> bool:
        """Track consecutive LLM failures. Returns True if breaker just opened."""
        current = float(self._now() if now is None else now)
        if success:
            self._llm_failures[group_openid] = 0
            return False
        cfg = self._cfg(group_openid)
        threshold = max(1, int(cfg.get("llm_fail_circuit_threshold") or 3))
        count = int(self._llm_failures.get(group_openid, 0)) + 1
        self._llm_failures[group_openid] = count
        if count >= threshold:
            self._llm_failures[group_openid] = 0
            self.open_breaker(group_openid, "llm_failure", now=current)
            return True
        return False

    def status(self, group_openid: str, now: float | None = None) -> dict:
        current = float(self._now() if now is None else now)
        self._clear_expired(group_openid, current)
        if self.is_open(group_openid, current):
            until = float(self._open_until[group_openid])
            return {
                "open": True,
                "group_openid": group_openid,
                "reason": self._open_reason.get(group_openid, ""),
                "until_epoch": until,
                "remaining_seconds": max(0, int(until - current)),
            }
        return {
            "open": False,
            "group_openid": group_openid,
            "reason": "",
            "until_epoch": 0.0,
            "remaining_seconds": 0,
        }

    def all_open(self, now: float | None = None) -> list[dict]:
        current = float(self._now() if now is None else now)
        result: list[dict] = []
        for gid in list(self._open_until.keys()):
            status = self.status(gid, current)
            if status["open"]:
                result.append(status)
        return result


class Punisher:
    def __init__(
        self,
        api: Any,
        permissions: Any,
        violation_store: Any,
        processed_store: Any,
        record_store: Any,
        stats: Any,
        config_getter: Callable[[str], dict],
        *,
        registry: Any | None = None,
        notify: Callable[[str], Awaitable[Any]] | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.api = api
        self.permissions = permissions
        self.violation_store = violation_store
        self.processed_store = processed_store
        self.record_store = record_store
        self.stats = stats
        self._config_getter = config_getter
        self.registry = registry
        self._notify = notify
        self._now = now_fn
        self.circuit = CircuitBreaker(config_getter, now_fn=now_fn)
        self._last_punish_at: dict[tuple[bool, str, str], float] = {}
        self._msg_seq: dict[str, int] = {}
        self._circuit_notified: dict[tuple[str, float], bool] = {}

    # ---- config / misc helpers ----
    def _config(self, group_openid: str) -> dict:
        try:
            cfg = self._config_getter(group_openid)
            return cfg if isinstance(cfg, dict) else {}
        except Exception:
            return dict(DEFAULT_CONFIG)

    def _enabled_rules(self, cfg: dict) -> list[dict]:
        return [r for r in normalize_rules(cfg.get("rules"), strict=False) if r.get("enabled")]

    async def _notify_audit(self, text: str) -> None:
        if self._notify is None:
            return
        try:
            result = self._notify(text)
            if isinstance(result, Awaitable):
                await result
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] 审计通知发送失败（不影响主流程）: {exc}")

    async def notify_circuit_break(self, group_openid: str, cfg: dict | None = None) -> None:
        current = self._now()
        status = self.circuit.status(group_openid, current)
        if not status.get("open"):
            return
        cfg = cfg if isinstance(cfg, dict) else self._config(group_openid)
        if not bool(cfg.get("notify_on_circuit_break", True)):
            return
        key = (group_openid, float(status.get("until_epoch") or 0.0))
        if self._circuit_notified.get(key):
            return
        self._circuit_notified[key] = True
        reason_text = "连续 LLM 调用失败" if status.get("reason") == "llm_failure" else "处罚频率过高"
        await self._notify_audit(
            f"[QQGroupGuard] 群 {group_openid} 已触发熔断（{reason_text}），"
            f"暂停处罚约 {status.get('remaining_seconds', 0)} 秒"
        )

    def _peek_seq(self, message_id: str) -> int:
        return int(self._msg_seq.get(message_id, 0))

    def _next_seq(self, message_id: str) -> int:
        value = self._peek_seq(message_id) + 1
        self._msg_seq[message_id] = value
        if len(self._msg_seq) > MSG_SEQ_CACHE_LIMIT:
            for key in list(self._msg_seq.keys())[: max(1, MSG_SEQ_CACHE_LIMIT // 10)]:
                self._msg_seq.pop(key, None)
        return value

    def _mark_processed(self, message_ids: list[str], now: float) -> None:
        for mid in message_ids:
            if mid:
                self.processed_store.add(mid, now)

    def _kick_disabled(self, group_openid: str) -> bool:
        if self.registry is None:
            return False
        try:
            rec = self.registry.get(group_openid)
            return bool(rec and rec.get("kick_disabled"))
        except Exception:
            return False

    def _disable_kick(self, group_openid: str) -> None:
        if self.registry is None:
            return
        try:
            self.registry.update(group_openid, {"kick_disabled": True})
            self.registry.mark_dirty()
        except Exception:
            logger.debug("[QQGroupGuard] 标记 kick_disabled 失败", exc_info=True)

    @staticmethod
    def _exempt_reason(violation: dict, cfg: dict) -> str:
        role = str(violation.get("role") or "member").lower()
        exempt_roles = {str(x).lower() for x in (cfg.get("exempt_roles") or [])}
        if role in ("owner", "admin"):
            return f"role={role}"
        if role in exempt_roles:
            return f"role={role}"
        sender = str(violation.get("sender_openid") or "")
        exempt_ids = {str(x) for x in (cfg.get("exempt_member_openids") or [])}
        if sender and sender in exempt_ids:
            return "exempt_member_openid"
        return ""

    async def _write_skip_record(
        self,
        violation: dict,
        *,
        group_openid: str,
        cfg: dict,
        now: float,
        reason_code: str,
        results: dict,
        record_type: str = "review",
        violation_index: int = 0,
    ) -> dict:
        tz = resolve_timezone(cfg.get("timezone"))
        record = {
            "record_id": make_record_id(now),
            "record_type": record_type,
            "ts": format_rfc3339(now, tz),
            "ts_epoch": now,
            "group_openid": group_openid,
            "message_id": str(violation.get("message_id") or ""),
            "sender_openid": str(violation.get("sender_openid") or ""),
            "nickname": str(violation.get("nickname") or ""),
            "rule_id": violation.get("rule_id"),
            "rule_name": str(violation.get("rule_name") or ""),
            "confidence": float(violation.get("confidence") or 0.0),
            "stage1": violation.get("stage1"),
            "stage2": violation.get("stage2"),
            "evidence": str(violation.get("evidence") or ""),
            "violation_index": violation_index,
            "actions": {},
            "results": results,
            "dry_run": bool(cfg.get("dry_run", True)),
            "revoked": False,
            "revocable": False,
            "verdict": "skipped",
            "reason": str(violation.get("reason") or ""),
            "reason_code": reason_code,
            "mute_expire_at": "",
        }
        try:
            await self.record_store.add(record)
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] 写入审计记录失败: {exc}")
        return record

    def _cluster_violations(
        self, violations: list[dict], merge_window: float
    ) -> list[list[dict]]:
        ordered = sorted(
            violations,
            key=lambda v: parse_timestamp(
                v.get("timestamp"), float(v.get("received_at") or 0.0)
            ),
        )
        clusters: list[list[dict]] = []
        current: list[dict] = []
        current_ts = 0.0
        current_user = ""
        for violation in ordered:
            user = str(violation.get("sender_openid") or "")
            ts = parse_timestamp(
                violation.get("timestamp"), float(violation.get("received_at") or 0.0)
            )
            if (
                current
                and user == current_user
                and (ts - current_ts) <= merge_window
            ):
                current.append(violation)
                current_ts = ts
                continue
            if current:
                clusters.append(current)
            current = [violation]
            current_user = user
            current_ts = ts
        if current:
            clusters.append(current)
        return clusters

    @staticmethod
    def _representative(cluster: list[dict]) -> dict:
        def rank(item: dict) -> tuple:
            severity = str(item.get("rule_severity") or "medium").lower()
            return (
                SEVERITY_RANK.get(severity, 2),
                float(item.get("confidence") or 0.0),
                parse_timestamp(item.get("timestamp"), float(item.get("received_at") or 0.0)),
            )

        return max(cluster, key=rank)

    def _finalize_plan(
        self, plan: ActionPlan, cfg: dict, confidence: float
    ) -> tuple[ActionPlan, list[str]]:
        """Apply confidence → action ceiling and kick/enable gates."""
        reasons: list[str] = []
        tier_warn = config_int(cfg, "tier_warn_max_confidence", 75)
        tier_mute = config_int(cfg, "tier_mute_max_confidence", 90)
        kick_min = config_int(cfg, "kick_min_confidence", 95)
        if confidence <= tier_warn:
            # 置信度上限只削掉禁言/踢出；阶梯或规则显式指定的 recall 动作保留。
            plan = ActionPlan(
                warn=True,
                recall=plan.recall,
                mute_minutes=0,
                kick=False,
                source=plan.source,
                rule_id=plan.rule_id,
            )
            reasons.append("confidence_warn_only")
        else:
            if plan.kick and confidence <= tier_mute:
                plan.kick = False
                plan.mute_minutes = (
                    clamp_mute_minutes(1440, cfg) if _to_bool(cfg.get("enable_mute"), True) else 0
                )
                plan.warn = True
                reasons.append("kick_confidence_downgrade")
            if plan.kick and (
                not _to_bool(cfg.get("enable_kick"), True) or confidence < kick_min
            ):
                plan.kick = False
                plan.mute_minutes = (
                    clamp_mute_minutes(1440, cfg) if _to_bool(cfg.get("enable_mute"), True) else 0
                )
                plan.warn = True
                reasons.append("kick_downgrade")
        if plan.kick:
            plan.mute_minutes = 0
        if not _to_bool(cfg.get("enable_mute"), True) and plan.mute_minutes > 0:
            plan.mute_minutes = 0
            plan.warn = True if _to_bool(cfg.get("enable_warn"), True) else plan.warn
            reasons.append("mute_disabled")
        if plan.mute_minutes > 0:
            plan.mute_minutes = clamp_mute_minutes(plan.mute_minutes, cfg)
        return plan, reasons

    async def _get_permission(
        self,
        group_openid: str,
        action: str,
        cfg: dict,
        cache: dict[str, dict | None],
    ) -> dict | None:
        if action in cache:
            return cache[action]
        rec: dict | None = None
        try:
            rec = await self.permissions.prepare_for_action(
                group_openid, action, config=cfg
            )
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] 处罚前校验权限失败（{action}）: {exc}")
            rec = None
        cache[action] = rec
        return rec

    @staticmethod
    def _kick_permitted(rec: dict | None, cfg: dict) -> bool:
        if not isinstance(rec, dict):
            return False
        if str(rec.get("status") or "ok") in ("no_permission_11253", "error"):
            return False
        if not rec.get("is_group_admin"):
            return False
        if _to_bool(cfg.get("kick_requires_authorization"), True):
            perms = rec.get("admin_permissions") or {}
            if not perms.get("remove_member"):
                return False
        return True

    def _expire_at(self, minutes: int, now: float, tz) -> str:
        return format_rfc3339(now + max(1, int(minutes)) * 60.0, tz)

    async def _maybe_notify_circuit(self, group_openid: str, cfg: dict) -> None:
        status = self.circuit.status(group_openid, self._now())
        if status.get("open"):
            await self.notify_circuit_break(group_openid, cfg)

    async def _execute_cluster(
        self,
        *,
        group_openid: str,
        cluster: list[dict],
        rep: dict,
        cfg: dict,
        now: float,
        violation_index: int,
        dry_run: bool,
    ) -> dict:
        tz = resolve_timezone(cfg.get("timezone"))
        user = str(rep.get("sender_openid") or "")
        message_id = str(rep.get("message_id") or "")
        rule_id = rep.get("rule_id")
        rules = self._enabled_rules(cfg)
        rule = find_rule(rules, rule_id)
        rule_name = str(rep.get("rule_name") or (rule.get("name") if rule else "") or rule_id or "未命名规则")
        confidence = float(rep.get("confidence") or 0.0)
        ladder = normalize_ladder(cfg.get("ladder"), strict=False)
        ladder_item = select_ladder_item(ladder, violation_index)
        plan = compose_action_plan(cfg, ladder_item, rule, violation_index=violation_index)
        plan, degrade_reasons = self._finalize_plan(plan, cfg, confidence)

        results: dict[str, Any] = {}
        perm_cache: dict[str, dict | None] = {}
        enable_warn = _to_bool(cfg.get("enable_warn"), True)
        enable_mute = _to_bool(cfg.get("enable_mute"), True)
        enable_recall = _to_bool(cfg.get("enable_recall"), True)
        recall_max_age = max(0, config_int(cfg, "recall_max_age_seconds", 110))
        rep_ts = parse_timestamp(
            rep.get("timestamp"), float(rep.get("received_at") or now)
        )
        age = max(0.0, now - rep_ts)

        # 1) 撤回：只要最终判定违规（已通过阈值/二审/证据校验）且 enable_recall，
        #    就在 2 分钟平台窗口内撤回，不再受 tier_warn 置信度上限限制。
        #    仍受 recall_max_age_seconds 年龄护栏（过期预检不调用 API）。
        recall_considered = bool(enable_recall)
        if recall_considered:
            if age > recall_max_age:
                results["recall"] = "skipped_too_old"
                try:
                    self.stats.inc_skipped("expired")
                except Exception:
                    pass
            else:
                rec = await self._get_permission(group_openid, "recall", cfg, perm_cache)
                if not can_recall_others(rec):
                    results["recall"] = "skipped_no_permission"
                    try:
                        self.stats.inc_skipped("permission")
                    except Exception:
                        pass
                elif dry_run:
                    results["recall"] = "dry_run"
                else:
                    try:
                        await self.api.recall_message(group_openid, message_id)
                        results["recall"] = "ok"
                        try:
                            self.stats.inc_action("recall")
                        except Exception:
                            pass
                    except Exception as exc:
                        results["recall"] = _fmt_api_error(exc)
                        logger.warning(
                            f"[QQGroupGuard] 撤回失败 群={group_openid} msg={message_id}: {exc}"
                        )

        # 2) 禁言（踢出优先，互斥；失败/无权限降级警告）
        warn_needed = bool(plan.warn)
        executed_mute_minutes = 0
        mute_expire_at = ""
        if plan.mute_minutes > 0:
            if not enable_mute:
                results["mute"] = "disabled"
                warn_needed = warn_needed or enable_warn
            else:
                rec = await self._get_permission(group_openid, "mute", cfg, perm_cache)
                if not can_mute(rec):
                    results["mute"] = "skipped_no_permission"
                    try:
                        self.stats.inc_skipped("permission")
                    except Exception:
                        pass
                    warn_needed = True if enable_warn else warn_needed
                    degrade_reasons.append("mute_no_permission")
                elif dry_run:
                    results["mute"] = "dry_run"
                    executed_mute_minutes = plan.mute_minutes
                    warn_needed = warn_needed or bool(ladder_item.get("also_warn") and enable_warn)
                else:
                    mute_expire_at = self._expire_at(plan.mute_minutes, now, tz)
                    try:
                        await self.api.set_mute(group_openid, user, mute_expire_at)
                        results["mute"] = "ok"
                        executed_mute_minutes = plan.mute_minutes
                        try:
                            self.stats.inc_action("mute")
                        except Exception:
                            pass
                    except Exception as exc:
                        results["mute"] = _fmt_api_error(exc)
                        mute_expire_at = ""
                        logger.warning(
                            f"[QQGroupGuard] 禁言失败 群={group_openid} 成员={user}: {exc}"
                        )
                        warn_needed = True if enable_warn else warn_needed

        # 3) 踢出（失败/无权限 → 禁言 1440 分钟 + @警告）
        kick_ok = False
        if plan.kick and not dry_run:
            if self._kick_disabled(group_openid):
                results["kick"] = "skipped_disabled"
                plan.kick = False
                degrade_reasons.append("kick_disabled")
            else:
                rec = await self._get_permission(group_openid, "kick", cfg, perm_cache)
                if not self._kick_permitted(rec, cfg):
                    results["kick"] = "skipped_no_permission"
                    try:
                        self.stats.inc_skipped("permission")
                    except Exception:
                        pass
                    plan.kick = False
                    degrade_reasons.append("kick_no_permission")
                else:
                    try:
                        await self.api.remove_members(group_openid, [user])
                        results["kick"] = "ok"
                        kick_ok = True
                        try:
                            self.stats.inc_action("kick")
                        except Exception:
                            pass
                    except Exception as exc:
                        results["kick"] = _fmt_api_error(exc)
                        logger.warning(
                            f"[QQGroupGuard] 踢出失败 群={group_openid} 成员={user}: {exc}"
                        )
                        if isinstance(exc, QQAPIError) and exc.code in (40103011, 40103012):
                            self._disable_kick(group_openid)
                            logger.warning(
                                f"[QQGroupGuard] 群 {group_openid} 移除成员权限不可用"
                                f"（{exc.code}），已关闭该群 kick 避免重复失败"
                            )
                        plan.kick = False
                        degrade_reasons.append("kick_failed")
            if not kick_ok and not plan.kick:
                # 降级：禁言 1440 分钟 + 警告（若禁言不可用则只剩警告）
                if enable_mute:
                    minutes = clamp_mute_minutes(1440, cfg)
                    rec_mute = await self._get_permission(group_openid, "mute", cfg, perm_cache)
                    if not can_mute(rec_mute):
                        results["mute"] = "skipped_no_permission"
                        try:
                            self.stats.inc_skipped("permission")
                        except Exception:
                            pass
                        degrade_reasons.append("mute_no_permission")
                    else:
                        mute_expire_at = self._expire_at(minutes, now, tz)
                        try:
                            await self.api.set_mute(group_openid, user, mute_expire_at)
                            results["mute"] = "ok"
                            executed_mute_minutes = minutes
                            plan.mute_minutes = minutes
                            try:
                                self.stats.inc_action("mute")
                            except Exception:
                                pass
                        except Exception as exc:
                            results["mute"] = _fmt_api_error(exc)
                            mute_expire_at = ""
                            logger.warning(
                                f"[QQGroupGuard] 踢出降级禁言失败 群={group_openid} 成员={user}: {exc}"
                            )
                warn_needed = True if enable_warn else warn_needed
        elif plan.kick and dry_run:
            results["kick"] = "dry_run"

        # 4) @警告（除降级外，阶梯 also_warn / rule 动作也可要求警告）
        action_parts: list[str] = []
        if results.get("recall") in ("ok", "dry_run"):
            action_parts.append("撤回")
        if results.get("mute") in ("ok", "dry_run"):
            action_parts.append(f"禁言 {executed_mute_minutes or plan.mute_minutes} 分钟")
        if results.get("kick") in ("ok", "dry_run"):
            action_parts.append("移出群聊")
        if warn_needed and enable_warn:
            action_parts.append("警告")
        action_desc = " + ".join(action_parts) if action_parts else "不处罚"

        if warn_needed:
            if not enable_warn:
                results["warn"] = "disabled"
            elif dry_run:
                results["warn"] = "dry_run"
            else:
                warn_result = await self._send_warning(
                    group_openid=group_openid,
                    violation=rep,
                    cfg=cfg,
                    rule_name=rule_name,
                    action_desc=action_desc,
                    violation_index=violation_index,
                    mute_minutes=executed_mute_minutes or plan.mute_minutes,
                    now=now,
                )
                results["warn"] = warn_result
                if str(warn_result).startswith("ok"):
                    try:
                        self.stats.inc_action("warn")
                    except Exception:
                        pass
                else:
                    logger.warning(
                        f"[QQGroupGuard] 警告发送未成功 群={group_openid} 成员={user}: {warn_result}"
                    )

        actions_summary = {
            "warn": bool(warn_needed and enable_warn),
            "recall": bool(recall_considered),
            "mute_minutes": int(executed_mute_minutes or (plan.mute_minutes if results.get("mute") == "dry_run" else 0)),
            "kick": bool(plan.kick or results.get("kick") == "ok"),
        }
        if degrade_reasons:
            results["degraded"] = ",".join(degrade_reasons)
        record = {
            "record_id": make_record_id(now),
            "record_type": "punish",
            "ts": format_rfc3339(now, tz),
            "ts_epoch": now,
            "group_openid": group_openid,
            "message_id": message_id,
            "merged_message_ids": [str(v.get("message_id") or "") for v in cluster],
            "sender_openid": user,
            "nickname": str(rep.get("nickname") or ""),
            "text": str(rep.get("text") or ""),
            "merged_texts": [
                str(v.get("text") or "") for v in cluster if str(v.get("text") or "")
            ][:10],
            "rule_id": rule_id,
            "rule_name": rule_name,
            "confidence": confidence,
            "stage1": rep.get("stage1"),
            "stage2": rep.get("stage2"),
            "evidence": str(rep.get("evidence") or ""),
            "violation_index": violation_index,
            "actions": actions_summary,
            "results": results,
            "dry_run": dry_run,
            "revoked": False,
            "revocable": bool(
                (not dry_run)
                and results.get("mute") == "ok"
                and mute_expire_at
            ),
            "mute_expire_at": mute_expire_at,
            "verdict": "violation",
            "reason": str(rep.get("reason") or ""),
            "reason_code": "violation",
        }
        try:
            await self.record_store.add(record)
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] 写入处罚记录失败: {exc}")
        logger.info(
            f"[QQGroupGuard] 处罚 群={group_openid} 成员={user} 第 {violation_index} 次 "
            f"规则={rule_name} 置信度={confidence:g} 动作={action_desc} "
            f"结果={results} dry_run={dry_run}"
        )
        if not dry_run:
            await self._notify_audit(
                f"[QQGroupGuard] 处罚：群 {group_openid} 成员 {rep.get('nickname') or user} "
                f"第 {violation_index} 次违规（{rule_name}），处理：{action_desc}"
            )
        return record

    async def process_violations(
        self,
        group_openid: str,
        violations: list[dict],
        *,
        trigger: str = "review",
    ) -> list[dict]:
        cfg = self._config(group_openid)
        now = float(self._now())
        if not _to_bool(cfg.get("enabled"), True):
            for violation in violations:
                self.processed_store.add(str(violation.get("message_id") or ""), now)
            return []
        dry_run = _to_bool(cfg.get("dry_run"), True)
        merge_window = max(0, config_int(cfg, "merge_window_seconds", 60))
        cooldown = max(0, config_int(cfg, "user_cooldown_seconds", 0))

        fresh: list[dict] = []
        seen_ids: set[str] = set()
        for raw in violations:
            if not isinstance(raw, dict):
                continue
            violation = dict(raw)
            mid = str(violation.get("message_id") or "").strip()
            if not mid or mid in seen_ids:
                continue
            seen_ids.add(mid)
            if self.processed_store.contains(mid):
                logger.debug(f"[QQGroupGuard] 跳过已处理消息 {mid}")
                continue
            exempt = self._exempt_reason(violation, cfg)
            if exempt:
                self.processed_store.add(mid, now)
                logger.info(
                    f"[QQGroupGuard] 跳过豁免目标 群={group_openid} 成员={violation.get('sender_openid')} 原因={exempt}"
                )
                continue
            fresh.append(violation)
        if not fresh:
            return []

        clusters = self._cluster_violations(fresh, merge_window)
        records: list[dict] = []
        for cluster in clusters:
            rep = self._representative(cluster)
            message_ids = [str(v.get("message_id") or "") for v in cluster if v.get("message_id")]
            user = str(rep.get("sender_openid") or "")
            cooldown_key = (dry_run, group_openid, user)
            last = self._last_punish_at.get(cooldown_key)
            if last is not None and now - last < cooldown:
                self._mark_processed(message_ids, now)
                logger.info(
                    f"[QQGroupGuard] 冷却中跳过处罚 群={group_openid} 成员={user}"
                )
                record = await self._write_skip_record(
                    rep,
                    group_openid=group_openid,
                    cfg=cfg,
                    now=now,
                    reason_code="cooldown",
                    results={"punish": "skipped_cooldown"},
                )
                records.append(record)
                continue

            if not dry_run:
                if self.circuit.is_open(group_openid, now):
                    self._mark_processed(message_ids, now)
                    try:
                        self.stats.inc_skipped("circuit")
                    except Exception:
                        pass
                    record = await self._write_skip_record(
                        rep,
                        group_openid=group_openid,
                        cfg=cfg,
                        now=now,
                        reason_code="circuit_break",
                        results={"punish": "skipped_circuit"},
                    )
                    records.append(record)
                    await self._maybe_notify_circuit(group_openid, cfg)
                    continue
                if not self.circuit.record_punishment(group_openid, now):
                    self._mark_processed(message_ids, now)
                    try:
                        self.stats.inc_skipped("circuit")
                    except Exception:
                        pass
                    record = await self._write_skip_record(
                        rep,
                        group_openid=group_openid,
                        cfg=cfg,
                        now=now,
                        reason_code="circuit_break",
                        results={"punish": "skipped_circuit"},
                    )
                    records.append(record)
                    await self._maybe_notify_circuit(group_openid, cfg)
                    continue

            self._mark_processed(message_ids, now)
            tz = resolve_timezone(cfg.get("timezone"))
            reset_hour = int(cfg.get("daily_reset_hour") or 0)
            day = day_key_for(now, tz, reset_hour)
            violation_index = self.violation_store.increment(
                group_openid, user, day, dry_run=dry_run
            )
            try:
                record = await self._execute_cluster(
                    group_openid=group_openid,
                    cluster=cluster,
                    rep=rep,
                    cfg=cfg,
                    now=now,
                    violation_index=violation_index,
                    dry_run=dry_run,
                )
                records.append(record)
            except Exception as exc:
                logger.warning(
                    f"[QQGroupGuard] 执行处罚异常（群={group_openid} 成员={user}）: {exc}",
                    exc_info=True,
                )
                try:
                    self.stats.inc_skipped("permission")
                except Exception:
                    pass
            self._last_punish_at[cooldown_key] = now
        return records

    # ---- warning ----
    def _render_warning(
        self,
        violation: dict,
        cfg: dict,
        rule_name: str,
        action_desc: str,
        violation_index: int,
        mute_minutes: int,
    ) -> tuple[str, str]:
        template = str(cfg.get("warn_template") or DEFAULT_WARN_TEMPLATE)
        reason = _plain_field(violation.get("reason"), 120)
        if not reason:
            clean_rule = _plain_field(rule_name, 40)
            reason = f"消息内容涉及「{clean_rule}」" if clean_rule else "消息内容违反群规"
        values = _SafeFormatDict(
            nickname=str(violation.get("nickname") or ""),
            member_openid=str(violation.get("sender_openid") or ""),
            rule_name=rule_name,
            reason=reason,
            text=_plain_field(violation.get("text"), 80),
            evidence=_plain_field(violation.get("evidence"), 120),
            action_desc=action_desc,
            n=violation_index,
            mute_minutes=mute_minutes,
        )
        try:
            markdown_content = template.format_map(values)
        except Exception:
            try:
                markdown_content = DEFAULT_WARN_TEMPLATE.format_map(values)
            except Exception:
                markdown_content = (
                    f"@{values.get('nickname')} 你的消息违规，请文明发言。"
                )
        mention_tag = f'<qqbot-at-user id="{values["member_openid"]}" />'
        if bool(cfg.get("warn_mention_user", True)) and "<qqbot-at-user" not in markdown_content:
            markdown_content = mention_tag + " " + markdown_content
        text_content = re.sub(
            r'<qqbot-at-user\s+id="[^"]*"\s*/?>', f"@{values.get('nickname')}", markdown_content
        )
        text_content = _markdown_to_plain(text_content)
        if "@" not in text_content:
            text_content = f"@{values.get('nickname')} " + text_content
        return markdown_content[:2000], text_content[:2000]

    async def _send_warning(
        self,
        *,
        group_openid: str,
        violation: dict,
        cfg: dict,
        rule_name: str,
        action_desc: str,
        violation_index: int,
        mute_minutes: int,
        now: float,
    ) -> str:
        message_id = str(violation.get("message_id") or "")
        markdown_content, text_content = self._render_warning(
            violation, cfg, rule_name, action_desc, violation_index, mute_minutes
        )
        use_markdown = bool(cfg.get("warn_mention_user", True))
        allow_passive = bool(cfg.get("allow_warn_passive", True))
        msg_epoch = parse_timestamp(
            violation.get("timestamp"), float(violation.get("received_at") or now)
        )
        passive_fresh = (now - msg_epoch) <= PASSIVE_WINDOW_SECONDS
        proactive_allowed = bool(cfg.get("allow_warn_proactive", False))
        if proactive_allowed and self.registry is not None:
            try:
                rec = self.registry.get(group_openid)
                proactive_allowed = bool(rec and rec.get("proactive_permission"))
            except Exception:
                proactive_allowed = False

        last_error = "skipped_passive_unavailable"
        if allow_passive and message_id and passive_fresh and self._peek_seq(message_id) < MAX_PASSIVE_REPLIES:
            if use_markdown:
                seq = self._next_seq(message_id)
                payload = {
                    "msg_type": 2,
                    "markdown": {"content": markdown_content},
                    "msg_id": message_id,
                    "msg_seq": seq,
                }
                try:
                    await self.api.post_group_message(group_openid, payload)
                    return "ok"
                except Exception as exc:
                    last_error = _fmt_api_error(exc)
                    logger.warning(
                        f"[QQGroupGuard] markdown 警告失败，尝试纯文本回退 msg={message_id}: {exc}"
                    )
            if self._peek_seq(message_id) < MAX_PASSIVE_REPLIES:
                seq = self._next_seq(message_id)
                payload = {
                    "msg_type": 0,
                    "content": text_content,
                    "msg_id": message_id,
                    "msg_seq": seq,
                }
                try:
                    await self.api.post_group_message(group_openid, payload)
                    return "ok_text_fallback" if use_markdown else "ok"
                except Exception as exc:
                    last_error = _fmt_api_error(exc)
                    logger.warning(
                        f"[QQGroupGuard] 被动文本警告失败 msg={message_id}: {exc}"
                    )
        if proactive_allowed:
            payload = {"msg_type": 0, "content": text_content}
            try:
                await self.api.post_group_message(group_openid, payload)
                return "ok_proactive"
            except Exception as exc:
                last_error = _fmt_api_error(exc)
                logger.warning(f"[QQGroupGuard] 主动警告失败 群={group_openid}: {exc}")
        return last_error

    # ---- revoke ----
    async def revoke_record(self, record_id: str) -> dict:
        record = self.record_store.get(record_id)
        if record is None:
            raise LookupError("处罚记录不存在")
        if record.get("revoked"):
            return record
        if str(record.get("record_type") or "punish") != "punish":
            raise ValueError("该记录不是处罚记录，无法撤销")
        if record.get("dry_run"):
            updated = await self.record_store.mark_revoked(record_id, revoked=True)
            if updated is not None:
                updated["revocable"] = False
            return updated or record
        results = record.get("results") or {}
        if results.get("mute") != "ok":
            raise ValueError("该记录没有可撤销的禁言")
        group_openid = str(record.get("group_openid") or "")
        sender_openid = str(record.get("sender_openid") or "")
        cfg = self._config(group_openid)
        rec_perm = await self._get_permission(group_openid, "mute", cfg, {})
        if not can_mute(rec_perm):
            raise PermissionError("机器人当前没有禁言/解禁权限，无法撤销")
        await self.api.unmute_member(group_openid, sender_openid)
        updated = await self.record_store.mark_revoked(record_id, revoked=True)
        if updated is not None:
            updated["revocable"] = False
        logger.info(
            f"[QQGroupGuard] 已撤销禁言 record={record_id} 群={group_openid} 成员={sender_openid}"
        )
        return updated or record
