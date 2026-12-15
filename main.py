"""超绝群管理：AstrBot 插件主入口。

- 消息监听只负责采集，不回复、不阻塞；
- 审核循环、权限轮询、缓冲区落盘、快审通道均为独立后台任务；
- 处罚全部由 punish.py 自动完成，不存在人工审批。
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import inspect
import json
import re
import time
from datetime import datetime
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.platform import MessageType
from astrbot.api.star import Context, Star, register
from astrbot.api.web import error_response, json_response, request

from .buffer import BufferManager, MessageRecord, extract_message
from .defaults import (
    PLUGIN_DISPLAY_NAME,
    PLUGIN_NAME,
    PLUGIN_REPO,
    PLUGIN_VERSION,
    SETTINGS_CATEGORY_ORDER,
    SETTINGS_SPEC,
    coerce_setting_value,
    setting_description,
)
from .judge import CandidateResult, JudgeEngine, JudgeError
from .logs import RingLogHandler, attach_ring_handler, detach_ring_handler
from .permission import (
    PermissionManager,
    build_permission_hint,
    format_status,
    panel_permissions,
)
from .punish import Punisher
from .qq_api import QQAPIError, QQGroupAPI
from .rules import (
    builtin_rules,
    effective_config,
    find_rule,
    get_enabled_rules,
    is_group_enabled,
    normalize_rules,
    rule_action_summary,
    with_defaults,
)
from .stats import StatsManager
from .store import (
    GroupRegistry,
    ProcessedStore,
    RecordStore,
    ViolationCounter,
    format_rfc3339,
    get_data_dir,
    make_record_id,
    resolve_timezone,
)

OPENID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
RECORD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")
SENSITIVE_KEY_RE = re.compile(r"(secret|token|password|appid|api[_-]?key|access[_-]?key)", re.I)
PLUGIN_COMMANDS = (
    "群管状态",
    "群管检测",
    "群管规则",
    "群管测试",
    "群管开启",
    "群管关闭",
    "群管记录",
    "群管撤销",
    "群管演练",
    "群管快审",
)
_BOOL_ON = {"on", "true", "1", "yes", "enable", "开启", "开"}
_BOOL_OFF = {"off", "false", "0", "no", "disable", "关闭", "关"}


class _ApiError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.message = str(message)


def panel_api(func):
    """Panel API 统一响应信封与异常处理。"""

    @functools.wraps(func)
    async def wrapper(self, *args, **kwargs):
        try:
            data = await func(self, *args, **kwargs)
        except _ApiError as exc:
            return error_response(exc.message, status_code=exc.status_code)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"[QQGroupGuard] 面板接口 {func.__name__} 异常: {exc}", exc_info=True
            )
            return error_response("服务器内部错误，请稍后重试或查看日志", status_code=500)
        return json_response({"ok": True, "data": data})

    return wrapper


def _sanitize_config(value: Any) -> Any:
    if isinstance(value, dict):
        clean: dict[str, Any] = {}
        for key, item in value.items():
            if SENSITIVE_KEY_RE.search(str(key)):
                continue
            clean[key] = _sanitize_config(item)
        return clean
    if isinstance(value, list):
        return [_sanitize_config(item) for item in value]
    return copy.deepcopy(value)


@register(
    PLUGIN_NAME,
    "your-id",
    "超绝群管理：权限检测 + 定时审核 + 自动处罚",
    PLUGIN_VERSION,
    PLUGIN_REPO,
)
class QQGroupGuardPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self._data_dir = get_data_dir(PLUGIN_NAME)
        cfg = self._global_config()
        self._tz = resolve_timezone(cfg.get("timezone"))
        self.registry = GroupRegistry(self._data_dir, self._tz)
        self.violation_store = ViolationCounter(self._data_dir)
        self.processed_store = ProcessedStore(self._data_dir)
        self.record_store = RecordStore(
            self._data_dir,
            self._tz,
            retention_days=int(cfg.get("data_retention_days") or 30),
        )
        self.stats = StatsManager(self._data_dir, self._tz)
        self.buffers = BufferManager(self._data_dir, self._global_config)
        self._ring_handler = RingLogHandler(maxlen=300)
        self._ring_loggers: list[Any] = []
        self._tasks: list[asyncio.Task] = []
        self._ephemeral_tasks: set[asyncio.Task] = set()
        self._group_locks: dict[str, asyncio.Lock] = {}
        self._last_review_at: dict[str, float] = {}
        self._last_recheck: dict[str, float] = {}
        self._llm_last_error = ""
        self._wake_event = asyncio.Event()
        self._initialized = False

        self.api = QQGroupAPI(
            adapter_resolver=self._resolve_adapter,
            appid_getter=self._appid,
            secret_getter=self._secret,
        )
        self.permissions = PermissionManager(
            self.api,
            self.registry,
            self._global_config,
            on_change=self._on_permission_change,
        )
        self.judge_engine = JudgeEngine(
            self._llm_generate,
            on_llm_call=self._on_llm_call,
        )
        self.punisher = Punisher(
            self.api,
            self.permissions,
            self.violation_store,
            self.processed_store,
            self.record_store,
            self.stats,
            lambda group_openid: effective_config(self._global_config(), group_openid),
            registry=self.registry,
            notify=self._notify_audit,
        )
        self._register_web_apis()

    # ------------------------------------------------------------------ config
    def _global_config(self) -> dict:
        return with_defaults(self.config)

    def _group_cfg(self, group_openid: str) -> dict:
        return effective_config(self._global_config(), group_openid)

    async def _save_config(self) -> None:
        saver = getattr(self.config, "save_config_async", None)
        if callable(saver):
            await saver()
        else:
            saver = getattr(self.config, "save_config", None)
            if not callable(saver):
                raise RuntimeError("当前配置对象不支持保存")
            result = saver()
            if inspect.isawaitable(result):
                await result
        with contextlib.suppress(Exception):
            self._wake_event.set()

    # ------------------------------------------------------------- platform/auth
    def _platform_instances(self) -> list[Any]:
        manager = getattr(self.context, "platform_manager", None)
        insts = getattr(manager, "platform_insts", None) if manager is not None else None
        if not insts:
            return []
        try:
            return list(insts)
        except Exception:
            return []

    @staticmethod
    def _is_qq_adapter(inst: Any) -> bool:
        text = type(inst).__name__.lower()
        try:
            meta = inst.meta()
            text += " " + str(getattr(meta, "name", "") or "").lower()
        except Exception:
            pass
        return "qqofficial" in text or "qq_official" in text or "qq official" in text

    def _resolve_adapter(self, group_openid: str | None = None) -> Any | None:
        if group_openid:
            rec = self.registry.get(group_openid)
            platform_id = str((rec or {}).get("platform_id") or "")
            if platform_id:
                getter = getattr(self.context, "get_platform_inst", None)
                if callable(getter):
                    try:
                        inst = getter(platform_id)
                    except Exception:
                        inst = None
                    if inst is not None:
                        return inst
        for inst in self._platform_instances():
            if self._is_qq_adapter(inst):
                return inst
        return None

    def _appid(self) -> str:
        for inst in self._platform_instances():
            if self._is_qq_adapter(inst):
                value = getattr(inst, "appid", None)
                if value:
                    return str(value)
        return str(self._global_config().get("appid") or "")

    def _secret(self) -> str:
        for inst in self._platform_instances():
            if self._is_qq_adapter(inst):
                value = getattr(inst, "secret", None)
                if value:
                    return str(value)
        return str(self._global_config().get("secret") or "")

    # --------------------------------------------------------------------- LLM
    @staticmethod
    def _provider_id(prov: Any) -> str:
        if prov is None:
            return ""
        provider_config = getattr(prov, "provider_config", None)
        if isinstance(provider_config, dict) and provider_config.get("id"):
            return str(provider_config["id"])
        try:
            meta = prov.meta()
            pid = getattr(meta, "id", None)
            if pid:
                return str(pid)
        except Exception:
            pass
        return ""

    async def _get_default_provider(self) -> Any | None:
        getter = getattr(self.context, "get_using_provider_async", None)
        if callable(getter):
            try:
                result = getter()
                if inspect.isawaitable(result):
                    result = await result
                if result is not None:
                    return result
            except Exception:
                pass
        getter = getattr(self.context, "get_using_provider", None)
        if callable(getter):
            try:
                result = getter()
                if inspect.isawaitable(result):
                    result = await result
                return result
            except Exception:
                return None
        return None

    async def _llm_generate(
        self,
        provider_id: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        image_urls: list[str] | None = None,
    ) -> str:
        cfg = self._global_config()
        pid = str(provider_id or cfg.get("judge_provider_id") or "").strip()
        if pid:
            provider = None
            try:
                provider = self.context.get_provider_by_id(pid)
            except Exception:
                provider = None
            if provider is None:
                self._llm_last_error = f"未找到提供商：{pid}"
                raise RuntimeError(self._llm_last_error)
        else:
            provider = await self._get_default_provider()
            pid = self._provider_id(provider)
            if not pid:
                self._llm_last_error = "AstrBot 未配置可用的默认对话模型"
                raise RuntimeError(self._llm_last_error)
        try:
            response = await self.context.llm_generate(
                chat_provider_id=pid,
                prompt=user_prompt,
                system_prompt=system_prompt,
                temperature=float(temperature or 0.0),
                image_urls=list(image_urls) if image_urls else None,
            )
        except Exception as exc:
            self._llm_last_error = str(exc)
            raise
        self._llm_last_error = ""
        if isinstance(response, str):
            return response
        text = getattr(response, "completion_text", None)
        return "" if text is None else str(text)

    async def _llm_status(self) -> tuple[bool, str]:
        try:
            cfg = self._global_config()
            pid = str(cfg.get("judge_provider_id") or "").strip()
            if pid:
                provider = self.context.get_provider_by_id(pid)
                if provider is None:
                    return False, f"未找到配置的提供商：{pid}"
            else:
                provider = await self._get_default_provider()
                if provider is None:
                    return False, "AstrBot 未配置可用的默认对话模型"
            return True, ""
        except Exception as exc:
            return False, f"LLM 提供商检查失败：{exc}"

    def _on_llm_call(self, success: bool) -> None:
        try:
            self.stats.inc_llm_call(bool(success))
        except Exception:
            logger.debug("[QQGroupGuard] 记录 LLM 调用统计失败", exc_info=True)

    # ------------------------------------------------------------------ notify
    async def _notify_audit(self, text: str) -> None:
        cfg = self._global_config()
        group_openid = str(cfg.get("audit_group_openid") or "").strip()
        if not group_openid or not OPENID_RE.fullmatch(group_openid):
            return
        try:
            await self.api.post_group_message(
                group_openid, {"msg_type": 0, "content": str(text)[:2000]}
            )
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] 审计群通知发送失败（不影响主流程）: {exc}")

    async def _on_permission_change(self, group_openid: str, old: dict, new: dict) -> None:
        cfg = self._global_config()
        if not bool(cfg.get("notify_on_permission_change", True)):
            return
        labels = {
            "all_message_permission": "全部消息权限",
            "proactive_permission": "主动消息权限",
            "is_group_admin": "管理员身份",
        }
        changes: list[str] = []
        for key, label in labels.items():
            before, after = bool(old.get(key)), bool(new.get(key))
            if before != after:
                changes.append(f"{label}：{'✓' if before else '✗'} → {'✓' if after else '✗'}")
        old_perms = old.get("admin_permissions") or {}
        new_perms = new.get("admin_permissions") or {}
        perm_labels = {
            "recall_others_message": "撤回他人消息",
            "remove_member": "移除群成员",
            "at_all_members": "@全体成员",
        }
        for key, label in perm_labels.items():
            before, after = bool(old_perms.get(key)), bool(new_perms.get(key))
            if before != after:
                changes.append(f"{label}：{'已授权' if before else '未授权'} → {'已授权' if after else '未授权'}")
        if not changes:
            return
        rec = self.registry.get(group_openid) or {}
        name = rec.get("group_name") or group_openid
        await self._notify_audit(
            f"[QQGroupGuard] 群 {name} 权限变化：" + "；".join(changes)
        )

    # ------------------------------------------------------------------- tasks
    def _get_group_lock(self, group_openid: str) -> asyncio.Lock:
        lock = self._group_locks.get(group_openid)
        if lock is None:
            lock = asyncio.Lock()
            self._group_locks[group_openid] = lock
        return lock

    def _spawn(self, coro, *, track: bool = True) -> asyncio.Task | None:
        try:
            task = asyncio.create_task(coro)
        except RuntimeError:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            logger.warning("[QQGroupGuard] 没有运行中的事件循环，后台任务未启动")
            return None
        if track:
            self._ephemeral_tasks.add(task)

            def _done(t: asyncio.Task, bucket: set[asyncio.Task] = self._ephemeral_tasks) -> None:
                bucket.discard(t)

            task.add_done_callback(_done)
        return task

    def _schedule_registry_save(self) -> None:
        async def _save() -> None:
            try:
                await self.registry.save()
            except Exception as exc:
                logger.warning(f"[QQGroupGuard] 保存群注册表失败: {exc}")

        self._spawn(_save())

    def _ensure_group(self, group_openid: str, platform_id: str = "") -> dict:
        rec, created = self.registry.ensure_group(group_openid, platform_id=platform_id)
        if created:
            self._last_review_at.setdefault(group_openid, time.time())
            self._schedule_registry_save()
        return rec

    def _enabled_group_ids(self, cfg: dict | None = None) -> list[str]:
        global_cfg = cfg if cfg is not None else self._global_config()
        gids = {str(rec.get("group_openid") or "") for rec in self.registry.all()}
        gids.update(self.buffers.groups())
        gids.discard("")
        return [gid for gid in sorted(gids) if is_group_enabled(global_cfg, gid)]

    # --------------------------------------------------------------- lifecycle
    async def initialize(self) -> None:
        if self._initialized:
            return
        target_logger = getattr(self, "logger", None) or logger
        try:
            attach_ring_handler([target_logger], self._ring_handler)
            self._ring_loggers = [target_logger]
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] 挂载内存日志处理器失败: {exc}")
        now = time.time()
        loaders = (
            ("群注册表", self.registry.load()),
            ("违规计数", self.violation_store.load()),
            ("幂等记录", self.processed_store.load()),
            ("审计记录", self.record_store.load(now)),
            ("统计", self.stats.load()),
            ("消息缓冲区", self.buffers.load_all()),
        )
        for label, coro in loaders:
            try:
                await coro
            except Exception as exc:
                logger.warning(f"[QQGroupGuard] 加载{label}失败（将使用空数据继续）: {exc}")
        retention = max(1, int(self._global_config().get("data_retention_days") or 30))
        for gid in self.buffers.groups():
            self.registry.ensure_group(gid)
        for rec in self.registry.all():
            gid = str(rec.get("group_openid") or "")
            if gid:
                self._last_review_at.setdefault(gid, now)
        with contextlib.suppress(Exception):
            self.processed_store.prune(now, retention)
            self.stats.prune(retention, now)
            self.violation_store.prune(
                retention, datetime.fromtimestamp(now, self._tz).date()
            )
        self._tasks = [
            asyncio.create_task(self._review_loop(), name="qqgg-review"),
            asyncio.create_task(self._permission_loop(), name="qqgg-permission"),
            asyncio.create_task(self._flush_loop(), name="qqgg-flush"),
            asyncio.create_task(self._fast_scan_loop(), name="qqgg-fast-scan"),
        ]
        self._initialized = True
        logger.info(
            f"[QQGroupGuard] {PLUGIN_DISPLAY_NAME} 已启动："
            f"审核周期默认 {self._global_config().get('review_interval_seconds')} 秒，"
            f"dry_run={bool(self._global_config().get('dry_run', True))}，"
            f"已登记 {len(self.registry.all())} 个群"
        )

    async def terminate(self) -> None:
        tasks = list(self._tasks) + list(self._ephemeral_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception) and not isinstance(result, asyncio.CancelledError):
                    logger.warning(f"[QQGroupGuard] 后台任务退出异常: {result}")
        savers = (
            ("消息缓冲区", self.buffers.flush_all()),
            ("群注册表", self.registry.save()),
            ("违规计数", self.violation_store.save()),
            ("幂等记录", self.processed_store.save()),
            ("统计", self.stats.save()),
        )
        for label, coro in savers:
            try:
                await coro
            except Exception as exc:
                logger.warning(f"[QQGroupGuard] 退出时保存{label}失败: {exc}")
        with contextlib.suppress(Exception):
            await self.api.close()
        with contextlib.suppress(Exception):
            detach_ring_handler(self._ring_loggers, self._ring_handler)
        self._ring_loggers = []
        self._tasks = []
        self._ephemeral_tasks.clear()
        self._initialized = False
        logger.info("[QQGroupGuard] 插件已停止，缓冲区与计数已落盘")

    # ---------------------------------------------------------------- message
    def _is_plugin_command(self, event: AstrMessageEvent) -> bool:
        text = str(getattr(event, "message_str", "") or "").strip()
        text = re.sub(r"^[/／]\s*", "", text)
        for name in PLUGIN_COMMANDS:
            if text == name:
                return True
            for sep in (" ", "\t", "：", ":"):
                if text.startswith(name + sep):
                    return True
        return False

    @filter.event_message_type(filter.EventMessageType.ALL)
    @filter.platform_adapter_type(
        filter.PlatformAdapterType.QQOFFICIAL | filter.PlatformAdapterType.QQOFFICIAL_WEBHOOK
    )
    async def on_message(self, event: AstrMessageEvent) -> None:
        try:
            group_openid = str(event.get_group_id() or "").strip()
            if not group_openid:
                return
            try:
                if event.get_message_type() != MessageType.GROUP_MESSAGE:
                    return
            except Exception:
                return
            platform_id = ""
            try:
                platform_id = str(event.get_platform_id() or "")
            except Exception:
                platform_id = ""
            self._ensure_group(group_openid, platform_id)
            if self._is_plugin_command(event):
                return
            cfg = self._group_cfg(group_openid)
            record = extract_message(
                event,
                timezone_name=str(cfg.get("timezone") or "Asia/Shanghai"),
                max_text_length=max(1, int(cfg.get("max_text_length") or 2000)),
                judge_non_text=bool(cfg.get("judge_non_text", True)),
            )
            if record is None:
                return
            added = self.buffers.add_message(
                record,
                fast_scan_enabled=bool(cfg.get("fast_scan_enabled", False)),
                fast_scan_patterns=cfg.get("fast_scan_keywords") or [],
            )
            if added:
                logger.debug(
                    f"[QQGroupGuard] 采集消息 群={group_openid} 成员={record.sender_openid} "
                    f"id={record.message_id} fast={record.fast_scan}"
                )
        except Exception as exc:  # 事件监听绝不向 AstrBot 抛异常
            logger.warning(f"[QQGroupGuard] 处理群消息事件异常（已忽略）: {exc}", exc_info=True)

    # -------------------------------------------------------------- review loop
    async def _review_loop(self) -> None:
        while True:
            try:
                timeout = self._next_review_wait()
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    pass
                self._wake_event.clear()
                now = time.time()
                for group_openid in self._enabled_group_ids():
                    cfg = self._group_cfg(group_openid)
                    interval = max(
                        60, min(86400, int(cfg.get("review_interval_seconds") or 60))
                    )
                    last = self._last_review_at.setdefault(group_openid, now)
                    if now - last < interval:
                        continue
                    self._last_review_at[group_openid] = now
                    try:
                        await self.review_once(group_openid)
                    except Exception as exc:
                        logger.warning(
                            f"[QQGroupGuard] 审核群 {group_openid} 异常（继续下一群）: {exc}",
                            exc_info=True,
                        )
                await self.stats.save()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[QQGroupGuard] 审核循环异常（将继续运行）: {exc}", exc_info=True)
                await asyncio.sleep(5)

    def _next_review_wait(self) -> float:
        now = time.time()
        wait = 60.0
        for group_openid in self._enabled_group_ids():
            cfg = self._group_cfg(group_openid)
            interval = max(60, min(86400, int(cfg.get("review_interval_seconds") or 60)))
            last = self._last_review_at.setdefault(group_openid, now)
            remaining = last + interval - now
            if remaining < wait:
                wait = remaining
        return max(1.0, min(60.0, wait))

    def _context_item(self, record: MessageRecord) -> dict:
        return {
            "message_id": record.message_id,
            "nickname": record.nickname,
            "role": record.role,
            "text": record.text,
            "time": record.timestamp,
        }

    @staticmethod
    def _record_image_urls(record: MessageRecord) -> list[str]:
        urls: list[str] = []
        for att in record.attachments or []:
            if not isinstance(att, dict):
                continue
            url = str(att.get("url") or "")
            ctype = str(att.get("content_type") or "").lower()
            filename = str(att.get("filename") or "").lower()
            is_image = (
                "image" in ctype
                or filename.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"))
            )
            if is_image and url.startswith(("http://", "https://")) and url not in urls:
                urls.append(url)
        return urls

    def _candidate_item(self, record: MessageRecord, buffer: Any) -> dict:
        quote = record.quote_text or ""
        if not quote and record.quote_msg_idx and buffer is not None:
            quoted = buffer.get(record.quote_msg_idx)
            if quoted is not None:
                quote = quoted.text
        item = {
            "message_id": record.message_id,
            "nickname": record.nickname,
            "role": record.role,
            "text": record.text,
            "quote": quote,
            "time": record.timestamp,
        }
        if record.attachments:
            item["attachments"] = record.attachments
            item["image_urls"] = self._record_image_urls(record)
        return item

    async def _write_review_record(
        self,
        record: MessageRecord,
        result: CandidateResult,
        cfg: dict,
        rules: list[dict],
        now: float,
    ) -> None:
        tz = resolve_timezone(cfg.get("timezone"))
        rule = find_rule(rules, result.rule_id)
        item = {
            "record_id": make_record_id(now),
            "record_type": "review",
            "ts": format_rfc3339(now, tz),
            "ts_epoch": now,
            "group_openid": record.group_openid,
            "message_id": record.message_id,
            "sender_openid": record.sender_openid,
            "nickname": record.nickname,
            "rule_id": result.rule_id,
            "rule_name": str((rule or {}).get("name") or ""),
            "confidence": float(result.confidence or 0.0),
            "stage1_verdict": result.stage1_verdict,
            "stage1": result.stage1,
            "stage2": result.stage2,
            "evidence": result.evidence,
            "violation_index": 0,
            "actions": {},
            "results": {},
            "dry_run": bool(cfg.get("dry_run", True)),
            "revoked": False,
            "revocable": False,
            "mute_expire_at": "",
            "verdict": result.verdict or "normal",
            "reason": result.reason or result.reason_code or "",
            "reason_code": result.reason_code or "normal",
        }
        try:
            await self.record_store.add(item)
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] 写入放行审计记录失败: {exc}")

    async def _handle_llm_failure(
        self,
        group_openid: str,
        cfg: dict,
        buffer: Any,
        claimed_ids: list[str],
        exc: Exception,
        pending_max_rounds: int,
    ) -> None:
        reason = "llm_failure"
        dropped: list[str] = []
        with contextlib.suppress(Exception):
            dropped = buffer.release(
                claimed_ids, max_rounds=pending_max_rounds, reason=reason
            )
        logger.warning(
            f"[QQGroupGuard] 群 {group_openid} 审核失败，本批消息保留重试"
            f"（{len(claimed_ids)} 条，已丢弃 {len(dropped)} 条）: {exc}"
        )
        opened = self.punisher.circuit.record_llm_result(group_openid, False, time.time())
        if opened:
            await self.punisher.notify_circuit_break(group_openid, cfg)

    async def _review_group(self, group_openid: str, *, fast_only: bool = False) -> int:
        lock = self._get_group_lock(group_openid)
        async with lock:
            cfg = self._group_cfg(group_openid)
            if not bool(cfg.get("enabled", True)):
                return 0
            if fast_only and not bool(cfg.get("fast_scan_enabled", False)):
                return 0
            circuit = self.punisher.circuit.status(group_openid, time.time())
            if circuit.get("open") and circuit.get("reason") == "llm_failure":
                logger.debug(f"[QQGroupGuard] 群 {group_openid} LLM 熔断中，跳过审核")
                return 0
            rules = get_enabled_rules(cfg)
            if not rules:
                logger.debug(f"[QQGroupGuard] 群 {group_openid} 未启用规则，跳过审核")
                return 0
            buffer = self.buffers.get_buffer(group_openid, create=False)
            if buffer is None:
                return 0

            exempt_roles = {str(x).lower() for x in (cfg.get("exempt_roles") or [])}
            exempt_roles.update({"owner", "admin"})
            exempt_ids = {str(x) for x in (cfg.get("exempt_member_openids") or [])}
            whitelist: list[re.Pattern[str]] = []
            for pattern in cfg.get("whitelist_patterns") or []:
                try:
                    whitelist.append(re.compile(str(pattern)))
                except re.error as exc:
                    logger.warning(
                        f"[QQGroupGuard] 忽略无效白名单正则 {pattern!r}: {exc}"
                    )

            def _eligible(record: MessageRecord) -> bool:
                if str(record.role or "member").lower() in exempt_roles:
                    return False
                if record.sender_openid and record.sender_openid in exempt_ids:
                    return False
                if whitelist and any(p.search(record.text or "") for p in whitelist):
                    return False
                return True

            min_len = max(0, int(cfg.get("min_text_length") or 0))
            max_batch = max(1, int(cfg.get("max_batch_size") or 200))
            max_batches = max(0, int(cfg.get("max_batches_per_round") or 0))
            cap = max_batch * max_batches if max_batches > 0 else None
            eligible = buffer.eligible_pending(
                min_text_length=min_len,
                fast_only=fast_only,
                limit=cap,
                predicate=_eligible,
            )
            if not eligible:
                return 0
            context_size = max(0, int(cfg.get("context_size", 5)))
            pending_max_rounds = max(1, int(cfg.get("pending_max_rounds") or 3))
            violations: list[dict] = []
            reviewed_count = 0
            batch_count = 0

            for start in range(0, len(eligible), max_batch):
                if max_batches > 0 and batch_count >= max_batches:
                    break
                chunk = eligible[start : start + max_batch]
                if not chunk:
                    break
                claimed = buffer.claim([rec.message_id for rec in chunk])
                if not claimed:
                    continue
                batch_count += 1
                claimed_ids = [rec.message_id for rec in claimed]
                context_payload = [
                    self._context_item(rec)
                    for rec in buffer.context_for(claimed_ids, context_size)
                ]
                candidates_payload = [self._candidate_item(rec, buffer) for rec in claimed]
                try:
                    results = await self.judge_engine.evaluate_batch(
                        candidates_payload, context_payload, rules, cfg
                    )
                except Exception as exc:  # JudgeError 或任何未预期异常
                    await self._handle_llm_failure(
                        group_openid, cfg, buffer, claimed_ids, exc, pending_max_rounds
                    )
                    break

                self.punisher.circuit.record_llm_result(group_openid, True, time.time())
                now = time.time()
                reviewed_count += len(claimed)
                self.stats.inc_reviewed(len(claimed))
                for record in claimed:
                    result = results.get(record.message_id)
                    if result is None:
                        result = CandidateResult(
                            message_id=record.message_id,
                            verdict="normal",
                            reason="模型未返回该消息，按放行处理",
                            reason_code="missing_result",
                        )
                    if result.is_violation:
                        self.stats.inc_violation()
                        rule = find_rule(rules, result.rule_id)
                        violations.append(
                            {
                                "message_id": record.message_id,
                                "sender_openid": record.sender_openid,
                                "nickname": record.nickname,
                                "role": record.role,
                                "text": record.text,
                                "timestamp": record.timestamp,
                                "received_at": record.received_at,
                                "rule_id": result.rule_id,
                                "rule_name": str((rule or {}).get("name") or ""),
                                "rule_severity": str((rule or {}).get("severity") or "medium"),
                                "confidence": float(result.confidence or 0.0),
                                "stage1": result.stage1,
                                "stage2": result.stage2,
                                "evidence": result.evidence,
                                "reason": result.reason,
                                "reason_code": result.reason_code,
                            }
                        )
                    else:
                        buffer.mark_reviewed(
                            [record.message_id],
                            verdict="normal",
                            reason=result.reason_code or "normal",
                        )
                        await self._write_review_record(record, result, cfg, rules, now)

            if violations:
                violation_ids = [item["message_id"] for item in violations]
                try:
                    await self.punisher.process_violations(
                        group_openid, violations, trigger="fast_scan" if fast_only else "review"
                    )
                except Exception as exc:
                    logger.warning(
                        f"[QQGroupGuard] 群 {group_openid} 自动处罚异常（消息标记已审，避免重复）: {exc}",
                        exc_info=True,
                    )
                finally:
                    buffer.mark_reviewed(violation_ids, verdict="violation", reason="violation")
            return reviewed_count

    async def review_once(
        self, group_openid: str | None = None, *, fast_only: bool = False
    ) -> int:
        global_cfg = self._global_config()
        if not bool(global_cfg.get("enabled", True)):
            return 0
        if fast_only and not bool(global_cfg.get("fast_scan_enabled", False)):
            return 0
        if group_openid:
            gid = str(group_openid).strip()
            if not gid or not is_group_enabled(global_cfg, gid):
                return 0
            return await self._review_group(gid, fast_only=fast_only)
        total = 0
        for gid in self._enabled_group_ids(global_cfg):
            try:
                total += await self._review_group(gid, fast_only=fast_only)
            except Exception as exc:
                logger.warning(
                    f"[QQGroupGuard] 审核群 {gid} 异常: {exc}", exc_info=True
                )
        return total

    # ---------------------------------------------------------- other loops
    async def _permission_loop(self) -> None:
        next_run = time.time() + 5.0
        while True:
            try:
                now = time.time()
                if now >= next_run:
                    count = await self.permissions.poll_all()
                    await self.registry.save()
                    cfg = self._global_config()
                    interval = max(60, int(cfg.get("permission_poll_minutes") or 10) * 60)
                    next_run = time.time() + interval
                    logger.debug(f"[QQGroupGuard] 权限轮询完成 {count} 个群，下次约 {interval} 秒后")
                await asyncio.sleep(max(1.0, min(15.0, next_run - time.time())))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[QQGroupGuard] 权限轮询循环异常（将继续运行）: {exc}", exc_info=True)
                await asyncio.sleep(5)

    async def _flush_loop(self) -> None:
        while True:
            try:
                cfg = self._global_config()
                sleep_for = max(1, min(600, int(cfg.get("buffer_flush_seconds") or 10)))
                await asyncio.sleep(sleep_for)
                now = time.time()
                retention = max(1, int(cfg.get("data_retention_days") or 30))
                await self.buffers.flush_all()
                self.processed_store.prune(now, retention)
                self.stats.prune(retention, now)
                self.violation_store.prune(
                    retention, datetime.fromtimestamp(now, self._tz).date()
                )
                self.record_store.retention_days = retention
                savers = (
                    ("群注册表", self.registry.save()),
                    ("违规计数", self.violation_store.save()),
                    ("幂等记录", self.processed_store.save()),
                    ("统计", self.stats.save()),
                )
                for label, coro in savers:
                    try:
                        await coro
                    except Exception as exc:
                        logger.warning(f"[QQGroupGuard] 定时保存{label}失败: {exc}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[QQGroupGuard] 落盘循环异常（将继续运行）: {exc}", exc_info=True)
                await asyncio.sleep(5)

    async def _fast_scan_loop(self) -> None:
        while True:
            try:
                cfg = self._global_config()
                if not bool(cfg.get("fast_scan_enabled", False)):
                    await asyncio.sleep(2)
                    continue
                interval = max(5, min(3600, int(cfg.get("fast_scan_interval_seconds") or 20)))
                await asyncio.sleep(interval)
                if not bool(self._global_config().get("fast_scan_enabled", False)):
                    continue
                for group_openid in self._enabled_group_ids():
                    buffer = self.buffers.get_buffer(group_openid, create=False)
                    if buffer is None:
                        continue
                    probe_cfg = self._group_cfg(group_openid)
                    if not buffer.eligible_pending(
                        min_text_length=max(0, int(probe_cfg.get("min_text_length") or 0)),
                        fast_only=True,
                        limit=1,
                    ):
                        continue
                    try:
                        await self.review_once(group_openid, fast_only=True)
                    except Exception as exc:
                        logger.warning(
                            f"[QQGroupGuard] 快审群 {group_openid} 异常: {exc}", exc_info=True
                        )
                await self.stats.save()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[QQGroupGuard] 快审循环异常（将继续运行）: {exc}", exc_info=True)
                await asyncio.sleep(5)

    # -------------------------------------------------------------- commands
    def _command_arg(self, event: AstrMessageEvent, command: str) -> str:
        text = str(getattr(event, "message_str", "") or "").strip()
        text = re.sub(r"^[/／]\s*", "", text)
        if text.startswith(command):
            text = text[len(command) :].lstrip(" \t:：")
        return text.strip()

    def _event_group_id(self, event: AstrMessageEvent) -> str:
        try:
            group_openid = str(event.get_group_id() or "").strip()
        except Exception:
            group_openid = ""
        if not group_openid:
            raise ValueError("请在群聊中使用该指令")
        self._ensure_group(group_openid, str(getattr(event, "get_platform_id", lambda: "")() or ""))
        return group_openid

    def _event_is_admin(self, event: AstrMessageEvent) -> bool:
        try:
            if event.is_admin():
                return True
        except Exception:
            pass
        try:
            raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
            raw_data = getattr(raw, "raw_data", None)
            if isinstance(raw_data, dict):
                author = raw_data.get("author")
                if isinstance(author, dict) and str(author.get("member_role") or "").lower() in ("admin", "owner"):
                    return True
            author_obj = getattr(raw, "author", None)
            if str(getattr(author_obj, "member_role", "") or "").lower() in ("admin", "owner"):
                return True
        except Exception:
            pass
        return False

    def _parse_on_off(self, arg: str) -> bool | None:
        value = str(arg or "").strip().lower()
        if value in _BOOL_ON:
            return True
        if value in _BOOL_OFF:
            return False
        return None

    @filter.command("群管状态")
    async def cmd_status(self, event: AstrMessageEvent):
        try:
            group_openid = self._event_group_id(event)
            global_cfg = self._global_config()
            cfg = effective_config(global_cfg, group_openid)
            rec = self.registry.get(group_openid)
            rules_total = len(normalize_rules(global_cfg.get("rules"), strict=False))
            rules_enabled = len(get_enabled_rules(global_cfg))
            lines = [
                format_status(rec, group_openid),
                "",
                f"审核开关：{'开启' if bool(cfg.get('enabled')) else '关闭'}",
                f"演练模式（dry_run）：{'开启' if bool(cfg.get('dry_run', True)) else '关闭'}",
                f"待审消息：{self.buffers.pending_count(group_openid)} 条",
                f"启用规则：{rules_enabled} / {rules_total}",
                f"快审通道：{'开启' if bool(cfg.get('fast_scan_enabled')) else '关闭'}",
            ]
            text = "\n".join(lines)
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] /群管状态 执行失败: {exc}")
            text = f"执行失败：{exc}"
        yield event.plain_result(text)

    @filter.command("群管检测")
    async def cmd_check(self, event: AstrMessageEvent):
        try:
            group_openid = self._event_group_id(event)
            rec = await self.permissions.refresh_group(
                group_openid, force=True, ignore_backoff=True
            )
            await self.registry.save()
            text = format_status(rec, group_openid)
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] /群管检测 执行失败: {exc}")
            text = f"权限检测失败：{exc}"
        yield event.plain_result(text)

    @filter.command("群管规则")
    async def cmd_rules(self, event: AstrMessageEvent):
        try:
            rules = get_enabled_rules(self._global_config())
            if not rules:
                text = "当前没有启用的审核规则。请在插件配置或管理面板中启用/添加规则。"
            else:
                lines = [f"已启用规则（{len(rules)} 条）："]
                for index, rule in enumerate(rules, start=1):
                    lines.append(
                        f"{index}. {rule.get('name')}（{rule.get('id')}）— "
                        f"{rule_action_summary(rule)}"
                    )
                text = "\n".join(lines)
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] /群管规则 执行失败: {exc}")
            text = f"执行失败：{exc}"
        yield event.plain_result(text)

    def _format_judge_result(self, result: dict) -> str:
        final = result.get("final") or {}
        verdict = "违规" if final.get("is_violation") else (
            "不确定" if str(final.get("stage1_verdict") or "") == "uncertain" else "正常"
        )
        lines = [
            f"【测试判定】{verdict}（{final.get('reason_code') or 'normal'}）",
            f"置信度：{final.get('confidence', 0)}  规则：{final.get('rule_id') or '无'}",
            f"证据：{final.get('evidence') or '无'}",
            f"原因：{final.get('reason') or '无'}",
            "一审：" + json.dumps(result.get("stage1"), ensure_ascii=False),
            "二审：" + (
                json.dumps(result.get("stage2"), ensure_ascii=False)
                if result.get("stage2") is not None
                else "未进入二审或未开启"
            ),
        ]
        text = "\n".join(lines)
        return text[:3500]

    @filter.command("群管测试")
    async def cmd_test(self, event: AstrMessageEvent):
        try:
            group_openid = self._event_group_id(event)
            text_arg = self._command_arg(event, "群管测试")
            if not text_arg:
                reply = "用法：/群管测试 <文本>"
            else:
                rules = get_enabled_rules(self._global_config())
                if not rules:
                    reply = "尚未启用任何审核规则，无法测试。"
                else:
                    cfg = self._group_cfg(group_openid)
                    result = await self.judge_engine.judge_single(
                        text_arg,
                        rules,
                        cfg,
                        nickname=event.get_sender_name() or "测试用户",
                        role="member",
                    )
                    reply = self._format_judge_result(result)
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] /群管测试 执行失败: {exc}")
            reply = f"测试判定失败：{exc}"
        yield event.plain_result(reply)

    async def _command_set_group_enabled(self, event: AstrMessageEvent, enabled: bool) -> str:
        group_openid = self._event_group_id(event)
        if not self._event_is_admin(event):
            return "无权限：该指令需要群管理员/群主或 AstrBot 管理员权限。"
        await self._set_group_enabled(group_openid, enabled)
        global_cfg = self._global_config()
        effective = is_group_enabled(global_cfg, group_openid)
        if enabled:
            if effective:
                return "已开启本群审核。"
            return "已写入开启配置，但该群当前仍为关闭状态（受插件总开关或 group_overrides 覆盖影响），请检查配置。"
        return "已关闭本群审核。"

    @filter.command("群管开启")
    async def cmd_enable(self, event: AstrMessageEvent):
        try:
            text = await self._command_set_group_enabled(event, True)
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] /群管开启 执行失败: {exc}")
            text = f"执行失败：{exc}"
        yield event.plain_result(text)

    @filter.command("群管关闭")
    async def cmd_disable(self, event: AstrMessageEvent):
        try:
            text = await self._command_set_group_enabled(event, False)
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] /群管关闭 执行失败: {exc}")
            text = f"执行失败：{exc}"
        yield event.plain_result(text)

    def _record_summary(self, rec: dict) -> str:
        results = rec.get("results") or {}
        actions = rec.get("actions") or {}
        parts: list[str] = []
        if results.get("recall") in ("ok", "dry_run") or actions.get("recall"):
            parts.append("撤回")
        if results.get("mute") in ("ok", "dry_run") or int(actions.get("mute_minutes") or 0) > 0:
            minutes = int(actions.get("mute_minutes") or 0)
            parts.append(f"禁言 {minutes} 分钟" if minutes else "禁言")
        if results.get("kick") in ("ok", "dry_run") or actions.get("kick"):
            parts.append("移出群聊")
        if results.get("warn") in ("ok", "ok_text_fallback", "ok_proactive", "dry_run") or actions.get("warn"):
            parts.append("警告")
        if not parts:
            parts.append("未执行")
        summary = " + ".join(parts)
        if rec.get("dry_run"):
            summary = "演练：" + summary
        return summary

    @filter.command("群管记录")
    async def cmd_records(self, event: AstrMessageEvent):
        try:
            group_openid = self._event_group_id(event)
            arg = self._command_arg(event, "群管记录")
            try:
                count = int(arg) if arg else 10
            except ValueError:
                count = 10
            count = max(1, min(50, count))
            records, _ = self.record_store.list_records(group_openid, limit=200, offset=0)
            punish = [
                rec for rec in records
                if str(rec.get("record_type") or "punish") == "punish"
            ][:count]
            if not punish:
                text = "暂无处罚记录。"
            else:
                lines = [f"最近 {len(punish)} 条处罚记录："]
                for index, rec in enumerate(punish, start=1):
                    lines.append(
                        f"{index}. {rec.get('ts') or ''} | {rec.get('nickname') or rec.get('sender_openid')} | "
                        f"{rec.get('rule_name') or rec.get('rule_id') or '未命名规则'} | "
                        f"{self._record_summary(rec)} | 记录 {rec.get('record_id')}"
                    )
                text = "\n".join(lines)
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] /群管记录 执行失败: {exc}")
            text = f"执行失败：{exc}"
        yield event.plain_result(text)

    @filter.command("群管撤销")
    async def cmd_revoke(self, event: AstrMessageEvent):
        try:
            self._event_group_id(event)
            if not self._event_is_admin(event):
                text = "无权限：该指令需要群管理员/群主或 AstrBot 管理员权限。"
            else:
                record_id = self._command_arg(event, "群管撤销")
                if not record_id:
                    text = "用法：/群管撤销 <record_id>"
                elif not RECORD_ID_RE.fullmatch(record_id):
                    text = "record_id 格式不正确。"
                else:
                    try:
                        rec = await self.punisher.revoke_record(record_id)
                        text = (
                            "已标记撤销（该记录为演练记录，未实际禁言）。"
                            if rec.get("dry_run")
                            else f"已撤销禁言：{record_id}"
                        )
                    except LookupError as exc:
                        text = f"记录不存在：{record_id}"
                    except (ValueError, PermissionError) as exc:
                        text = f"撤销失败：{exc}"
                    except QQAPIError as exc:
                        text = f"撤销失败（QQ API）：{exc}"
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] /群管撤销 执行失败: {exc}")
            text = f"执行失败：{exc}"
        yield event.plain_result(text)

    async def _command_toggle_flag(self, event: AstrMessageEvent, command: str, key: str) -> str:
        self._event_group_id(event)
        if not self._event_is_admin(event):
            return "无权限：该指令需要群管理员/群主或 AstrBot 管理员权限。"
        arg = self._command_arg(event, command)
        value = self._parse_on_off(arg)
        if value is None:
            return f"用法：/{command} on|off"
        self.config[key] = value
        await self._save_config()
        label = "演练模式（dry_run）" if key == "dry_run" else "快审通道（fast_scan_enabled）"
        return f"{label}已{'开启' if value else '关闭'}。"

    @filter.command("群管演练")
    async def cmd_dry_run(self, event: AstrMessageEvent):
        try:
            text = await self._command_toggle_flag(event, "群管演练", "dry_run")
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] /群管演练 执行失败: {exc}")
            text = f"执行失败：{exc}"
        yield event.plain_result(text)

    @filter.command("群管快审")
    async def cmd_fast_scan(self, event: AstrMessageEvent):
        try:
            text = await self._command_toggle_flag(event, "群管快审", "fast_scan_enabled")
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] /群管快审 执行失败: {exc}")
            text = f"执行失败：{exc}"
        yield event.plain_result(text)

    # -------------------------------------------------------------- panel auth
    def _current_username(self) -> str:
        try:
            username = request.username
        except Exception:
            username = None
        if not isinstance(username, str) or not username.strip():
            raise _ApiError(401, "未登录或登录已过期")
        return username.strip()

    def _require_write(self) -> str:
        username = self._current_username()
        whitelist = self._global_config().get("panel_write_admin_users") or []
        if whitelist and username not in {str(item) for item in whitelist}:
            raise _ApiError(403, "当前用户没有面板写权限")
        return username

    async def _json_body(self) -> dict:
        try:
            body = await request.json(default={})
        except TypeError:
            body = await request.json()
        if body is None:
            body = {}
        if not isinstance(body, dict):
            raise _ApiError(400, "请求体必须是 JSON 对象")
        return body

    def _int_query(self, key: str, default: int, minimum: int, maximum: int) -> int:
        try:
            raw = request.query.get(key, default, type=int)
        except Exception:
            raw = request.query.get(key, default)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(maximum, value))

    @staticmethod
    def _validate_group_id(group_openid: str) -> str:
        value = str(group_openid or "").strip()
        if not OPENID_RE.fullmatch(value):
            raise _ApiError(400, "group_openid 格式不正确")
        return value

    def _group_payload(self, record: dict, cfg: dict | None = None) -> dict:
        global_cfg = cfg if cfg is not None else self._global_config()
        group_openid = str(record.get("group_openid") or "")
        return {
            "group_openid": group_openid,
            "group_name": str(record.get("group_name") or ""),
            "platform_id": str(record.get("platform_id") or ""),
            "enabled": is_group_enabled(global_cfg, group_openid),
            "pending": self.buffers.pending_count(group_openid),
            "status": str(record.get("status") or "unknown"),
            "checked_at": str(record.get("checked_at") or ""),
            "member_role": str(record.get("member_role") or ""),
            "permissions": panel_permissions(record),
            "hint": build_permission_hint(record),
            "kick_disabled": bool(record.get("kick_disabled")),
        }

    def _groups_data(self) -> dict:
        cfg = self._global_config()
        groups = [
            self._group_payload(rec, cfg)
            for rec in self.registry.all()
            if str(rec.get("group_openid") or "")
        ]
        groups.sort(key=lambda item: (item.get("group_name") or item["group_openid"]))
        return {"groups": groups}

    def _settings_payload(self) -> dict:
        cfg = self._global_config()
        keys = list(SETTINGS_SPEC.keys())
        items: list[dict] = []
        for order, key in enumerate(keys):
            spec = SETTINGS_SPEC[key]
            items.append(
                {
                    "key": key,
                    "value": cfg.get(key),
                    "type": spec.get("type", "string"),
                    "description": setting_description(key),
                    "category": spec.get("category", ""),
                    "min": spec.get("min"),
                    "max": spec.get("max"),
                    "options": spec.get("options", []),
                    "order": order,
                }
            )
        category_order = {name: idx for idx, name in enumerate(SETTINGS_CATEGORY_ORDER)}
        items.sort(key=lambda item: (category_order.get(item["category"], 99), item["order"]))
        for item in items:
            item.pop("order", None)
        return {
            "settings": items,
            "whitelist": keys,
            "auto_refresh_seconds": cfg.get("panel_auto_refresh_seconds", 10),
        }

    def _decorate_record(self, rec: dict) -> dict:
        item = copy.deepcopy(rec)
        results = item.get("results") or {}
        item["revocable"] = bool(
            item.get("revocable")
            and not item.get("revoked")
            and not item.get("dry_run")
            and results.get("mute") == "ok"
        )
        return item

    def _record_list(self, group_openid: str | None, limit: int, offset: int) -> dict:
        records, total = self.record_store.list_records(
            group_openid, limit=limit, offset=offset
        )
        return {
            "records": [self._decorate_record(rec) for rec in records],
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    # ---------------------------------------------------------------- panel API
    def _register_web_apis(self) -> None:
        prefix = f"/{PLUGIN_NAME}/panel"
        routes = (
            ("/overview", self.api_overview, ["GET"], "面板总览"),
            ("/groups", self.api_groups, ["GET"], "群权限列表"),
            ("/groups/<group_openid>/toggle", self.api_group_toggle, ["POST"], "切换本群审核开关"),
            ("/groups/<group_openid>/recheck", self.api_group_recheck, ["POST"], "立即检测群权限"),
            ("/queue", self.api_queue, ["GET"], "待审消息队列"),
            ("/run-now", self.api_run_now, ["POST"], "立即触发一轮审核"),
            ("/records", self.api_records, ["GET"], "处罚与审核记录"),
            ("/records/<record_id>/revoke", self.api_record_revoke, ["POST"], "撤销禁言"),
            ("/rules", self.api_rules_get, ["GET"], "读取审核规则"),
            ("/rules", self.api_rules_save, ["POST"], "保存审核规则"),
            ("/settings", self.api_settings_get, ["GET"], "读取可修改配置"),
            ("/settings", self.api_settings_save, ["POST"], "保存可修改配置"),
            ("/test-judge", self.api_test_judge, ["POST"], "测试判定"),
            ("/stats", self.api_stats, ["GET"], "按天统计"),
            ("/logs", self.api_logs, ["GET"], "最近内存日志"),
            ("/export", self.api_export, ["GET"], "导出脱敏数据"),
        )
        for subpath, handler, methods, desc in routes:
            try:
                self.context.register_web_api(prefix + subpath, handler, methods, desc)
            except Exception as exc:
                logger.warning(f"[QQGroupGuard] 注册面板接口 {subpath} 失败: {exc}")

    async def _overview_data(self) -> dict:
        cfg = self._global_config()
        now = time.time()
        rules = normalize_rules(cfg.get("rules"), strict=False)
        enabled_rules = [rule for rule in rules if rule.get("enabled")]
        llm_available, llm_error = await self._llm_status()
        last_review = max(self._last_review_at.values()) if self._last_review_at else 0.0
        next_review = self._next_review_in_seconds(now)
        statuses = self.punisher.circuit.all_open(now)
        circuit_groups = [
            {
                "group_openid": status.get("group_openid", ""),
                "reason": status.get("reason", ""),
                "until": format_rfc3339(status.get("until_epoch"), self._tz),
                "remaining_seconds": int(status.get("remaining_seconds") or 0),
            }
            for status in statuses
        ]
        circuit = {
            "open": bool(circuit_groups),
            "reason": circuit_groups[0]["reason"] if circuit_groups else "",
            "until": circuit_groups[0]["until"] if circuit_groups else "",
            "groups": circuit_groups,
        }
        tasks_alive = bool(self._tasks) and all(not task.done() for task in self._tasks)
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "dry_run": bool(cfg.get("dry_run", True)),
            "review_interval_seconds": int(cfg.get("review_interval_seconds") or 60),
            "pending_total": self.buffers.pending_count(),
            "rules_total": len(rules),
            "rules_enabled": len(enabled_rules),
            "today": self.stats.today(now),
            "llm_available": llm_available,
            "llm_error": llm_error,
            "tasks_alive": tasks_alive,
            "last_review_at": format_rfc3339(last_review, self._tz) if last_review else "",
            "next_review_in_seconds": next_review,
            "circuit": circuit,
            "fast_scan_enabled": bool(cfg.get("fast_scan_enabled", False)),
            "auto_refresh_seconds": int(cfg.get("panel_auto_refresh_seconds") or 0),
            "version": PLUGIN_VERSION,
        }

    def _next_review_in_seconds(self, now: float) -> int | None:
        remaining: list[float] = []
        for group_openid in self._enabled_group_ids():
            cfg = self._group_cfg(group_openid)
            interval = max(60, min(86400, int(cfg.get("review_interval_seconds") or 60)))
            last = self._last_review_at.get(group_openid)
            if last is None:
                last = now
            remaining.append(last + interval - now)
        if not remaining:
            return None
        return max(0, int(min(remaining)))

    @panel_api
    async def api_overview(self):
        return await self._overview_data()

    @panel_api
    async def api_groups(self):
        return self._groups_data()

    @panel_api
    async def api_group_toggle(self, group_openid: str):
        self._require_write()
        group_openid = self._validate_group_id(group_openid)
        body = await self._json_body()
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise _ApiError(400, "enabled 必须是布尔值")
        await self._set_group_enabled(group_openid, enabled)
        return {
            "group_openid": group_openid,
            "enabled": is_group_enabled(self._global_config(), group_openid),
        }

    @panel_api
    async def api_group_recheck(self, group_openid: str):
        self._require_write()
        group_openid = self._validate_group_id(group_openid)
        if self.registry.get(group_openid) is None:
            raise _ApiError(404, "该群尚未登记，无法检测权限")
        now = time.monotonic()
        last = self._last_recheck.get(group_openid)
        if last is not None and now - last < 2.0:
            raise _ApiError(400, "操作过于频繁，请 2 秒后再试")
        self._last_recheck[group_openid] = now
        rec = await self.permissions.refresh_group(
            group_openid, force=True, ignore_backoff=True
        )
        await self.registry.save()
        if rec is None:
            raise _ApiError(404, "该群尚未登记，无法检测权限")
        return self._group_payload(rec)

    @panel_api
    async def api_queue(self):
        group_openid = str(request.query.get("group_openid", "") or "").strip()
        if group_openid:
            group_openid = self._validate_group_id(group_openid)
        limit = self._int_query("limit", 50, 1, 500)
        messages, total = self.buffers.queue_view(group_openid or None, limit)
        return {
            "messages": messages,
            "total": total,
            "limit": limit,
            "group_openid": group_openid,
        }

    @panel_api
    async def api_run_now(self):
        self._require_write()
        body = await self._json_body()
        group_openid = str(body.get("group_openid") or "").strip()
        global_cfg = self._global_config()
        if not bool(global_cfg.get("enabled", True)):
            raise _ApiError(400, "插件总开关已关闭")
        if group_openid:
            group_openid = self._validate_group_id(group_openid)
            if not is_group_enabled(global_cfg, group_openid):
                raise _ApiError(400, "该群审核未启用")
        elif not self._enabled_group_ids(global_cfg):
            raise _ApiError(400, "当前没有启用审核的群")

        async def _job() -> None:
            try:
                now = time.time()
                targets = [group_openid] if group_openid else self._enabled_group_ids()
                for gid in targets:
                    self._last_review_at[gid] = now
                await self.review_once(group_openid or None)
                await self.stats.save()
            except Exception as exc:
                logger.warning(f"[QQGroupGuard] 手动审核任务异常: {exc}", exc_info=True)

        self._spawn(_job())
        return {"scheduled": True, "group_openid": group_openid}

    @panel_api
    async def api_records(self):
        group_openid = str(request.query.get("group_openid", "") or "").strip()
        if group_openid:
            group_openid = self._validate_group_id(group_openid)
        limit = self._int_query("limit", 50, 1, 500)
        offset = self._int_query("offset", 0, 0, 10_000_000)
        return self._record_list(group_openid or None, limit, offset)

    @panel_api
    async def api_record_revoke(self, record_id: str):
        self._require_write()
        record_id = str(record_id or "").strip()
        if not RECORD_ID_RE.fullmatch(record_id):
            raise _ApiError(400, "record_id 格式不正确")
        try:
            record = await self.punisher.revoke_record(record_id)
        except LookupError as exc:
            raise _ApiError(404, str(exc) or "处罚记录不存在") from exc
        except PermissionError as exc:
            raise _ApiError(403, str(exc) or "机器人权限不足，无法撤销") from exc
        except ValueError as exc:
            raise _ApiError(400, str(exc) or "该记录无法撤销") from exc
        except QQAPIError as exc:
            logger.warning(f"[QQGroupGuard] 撤销禁言失败 record={record_id}: {exc}")
            raise _ApiError(400, f"撤销失败：{exc}") from exc
        if record is None:
            raise _ApiError(404, "处罚记录不存在")
        return {"record": self._decorate_record(record)}

    @panel_api
    async def api_rules_get(self):
        cfg = self._global_config()
        return {
            "rules": normalize_rules(cfg.get("rules"), strict=False),
            "builtin_rules": normalize_rules(builtin_rules(), strict=False),
        }

    @panel_api
    async def api_rules_save(self):
        self._require_write()
        body = await self._json_body()
        raw_rules = body.get("rules")
        if not isinstance(raw_rules, list):
            raise _ApiError(400, "rules 必须是数组")
        if len(raw_rules) > 200:
            raise _ApiError(400, "规则数量不能超过 200 条")
        try:
            normalized = normalize_rules(raw_rules, strict=True)
        except ValueError as exc:
            raise _ApiError(400, str(exc)) from exc
        old_rules = copy.deepcopy(self.config.get("rules"))
        self.config["rules"] = normalized
        try:
            await self._save_config()
        except Exception as exc:
            self.config["rules"] = old_rules
            logger.warning(f"[QQGroupGuard] 保存规则失败: {exc}")
            raise _ApiError(500, "保存规则失败，请检查配置文件权限") from exc
        return {"rules": normalized, "saved": True}

    @panel_api
    async def api_settings_get(self):
        return self._settings_payload()

    @panel_api
    async def api_settings_save(self):
        self._require_write()
        body = await self._json_body()
        if not body:
            raise _ApiError(400, "没有需要保存的配置项")
        unknown = [key for key in body if key not in SETTINGS_SPEC]
        if unknown:
            raise _ApiError(400, f"配置项不在可修改白名单中：{unknown[0]}")
        normalized: dict[str, Any] = {}
        for key, value in body.items():
            try:
                normalized[key] = coerce_setting_value(key, value)
            except ValueError as exc:
                raise _ApiError(400, str(exc)) from exc
        old_values = {key: self.config.get(key) for key in normalized}
        for key, value in normalized.items():
            self.config[key] = value
        try:
            await self._save_config()
        except Exception as exc:
            for key, value in old_values.items():
                if value is None:
                    with contextlib.suppress(Exception):
                        self.config.pop(key, None)
                else:
                    self.config[key] = value
            logger.warning(f"[QQGroupGuard] 保存面板设置失败: {exc}")
            raise _ApiError(500, "保存配置失败，请检查配置文件权限") from exc
        payload = self._settings_payload()
        return {
            "saved": True,
            "updated": list(normalized.keys()),
            "settings": payload["settings"],
            "whitelist": payload["whitelist"],
        }

    @panel_api
    async def api_test_judge(self):
        self._require_write()
        body = await self._json_body()
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise _ApiError(400, "测试文本不能为空")
        group_openid = str(body.get("group_openid") or "").strip()
        global_cfg = self._global_config()
        if group_openid:
            group_openid = self._validate_group_id(group_openid)
            cfg = effective_config(global_cfg, group_openid)
        else:
            cfg = global_cfg
        rules = get_enabled_rules(cfg)
        if not rules:
            raise _ApiError(400, "尚未启用任何审核规则，无法测试判定")
        try:
            return await self.judge_engine.judge_single(
                text,
                rules,
                cfg,
                nickname="测试用户",
                role="member",
            )
        except ValueError as exc:
            raise _ApiError(400, str(exc)) from exc
        except Exception as exc:
            logger.warning(f"[QQGroupGuard] 面板测试判定失败: {exc}")
            raise _ApiError(500, f"测试判定失败：{exc}") from exc

    @panel_api
    async def api_stats(self):
        days = self._int_query("days", 7, 1, 366)
        return {
            "days": self.stats.get_range(days),
            "totals": self.stats.totals(days),
            "range": days,
        }

    @panel_api
    async def api_logs(self):
        limit = self._int_query("limit", 200, 1, 500)
        logs = self._ring_handler.get_logs(limit)
        return {"logs": logs, "count": len(logs)}

    @panel_api
    async def api_export(self):
        cfg = self._global_config()
        now = time.time()
        retention = max(1, min(366, int(cfg.get("data_retention_days") or 30)))
        records, _ = self.record_store.list_records(None, limit=200, offset=0)
        return {
            "exported_at": format_rfc3339(now, self._tz),
            "config": _sanitize_config(cfg),
            "rules": normalize_rules(cfg.get("rules"), strict=False),
            "groups": self._groups_data()["groups"],
            "records": [self._decorate_record(rec) for rec in records],
            "stats": {
                "days": self.stats.get_range(retention, now),
                "totals": self.stats.totals(retention, now),
            },
        }

    # ---------------------------------------------------------- group toggle
    async def _set_group_enabled(self, group_openid: str, enabled: bool) -> None:
        cfg = self._global_config()
        enabled_list = [str(item) for item in (cfg.get("groups_enabled") or [])]
        disabled_list = [str(item) for item in (cfg.get("groups_disabled") or [])]
        if enabled:
            disabled_list = [item for item in disabled_list if item != group_openid]
            if enabled_list and group_openid not in enabled_list:
                enabled_list.append(group_openid)
        else:
            enabled_list = [item for item in enabled_list if item != group_openid]
            if group_openid not in disabled_list:
                disabled_list.append(group_openid)
        self.config["groups_enabled"] = enabled_list
        self.config["groups_disabled"] = disabled_list
        await self._save_config()
