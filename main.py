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
from .judge import CandidateResult, JudgeEngine
from .linkcheck import LinkPreviewer
from .logs import RingLogHandler, attach_ring_handler, detach_ring_handler
from .permission import (
    PermissionManager,
    build_permission_hint,
    has_review_permission,
    panel_permissions,
)
from .punish import Punisher
from .qq_api import QQAPIError, QQGroupAPI
from .rules import (
    builtin_rules,
    clamp_mute_minutes,
    effective_config,
    find_rule,
    get_enabled_rules,
    is_group_enabled,
    normalize_rules,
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
        self.link_previewer = LinkPreviewer()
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
            # 新群立即检测一次权限，不必等下一轮轮询（也不再需要手动点「立即检测」）
            self._spawn(self._check_permission_now(group_openid))
        return rec

    async def _check_permission_now(self, group_openid: str) -> None:
        try:
            await self.permissions.refresh_group(
                group_openid, force=True, ignore_backoff=True
            )
            await self.registry.save()
        except Exception as exc:
            logger.debug(f"[QQGroupGuard] 新群 {group_openid} 首次权限检测失败: {exc}")

    def _drop_pending(self, group_openid: str, reason: str) -> int:
        """把某群所有待审消息标记为已丢弃（如无审核权限时），待审队列不保留。"""
        buf = self.buffers.get_buffer(group_openid, create=False)
        if buf is None:
            return 0
        pending = buf.pending_records()
        if not pending:
            return 0
        buf.mark_reviewed(
            [rec.message_id for rec in pending], verdict="dropped", reason=reason
        )
        logger.info(
            f"[QQGroupGuard] 群 {group_openid} 无审核权限，已丢弃 {len(pending)} 条待审消息"
        )
        return len(pending)

    def _drop_unreviewable_pending(self) -> None:
        for rec in self.registry.all():
            gid = str(rec.get("group_openid") or "")
            if not gid or has_review_permission(rec):
                continue
            self._drop_pending(gid, "no_permission")

    def _close_unreviewable_pending(
        self,
        group_openid: str,
        buffer: Any,
        skip_reason_fn: Any,
        min_len: int,
    ) -> int:
        """把不参加审核的待审消息（豁免角色/白名单/过短文本）标记为已跳过。

        这些消息按规则永远不会被审核，若不处理会一直挂在「待审队列」里，
        让人误以为插件漏审。这里直接收尾为 reviewed/skipped，保留在缓冲区作为上下文。
        """
        grouped: dict[str, list[str]] = {}
        for rec in buffer.pending_records():
            try:
                reason = str(skip_reason_fn(rec) or "")
            except Exception:
                reason = ""
            if not reason and len((rec.text or "").strip()) < min_len:
                reason = "too_short"
            if reason:
                grouped.setdefault(reason, []).append(rec.message_id)
        total = 0
        for reason, ids in grouped.items():
            buffer.mark_reviewed(ids, verdict="skipped", reason=reason)
            total += len(ids)
        if total:
            detail = ", ".join(f"{k}={len(v)}" for k, v in grouped.items())
            logger.info(
                f"[QQGroupGuard] 群 {group_openid} 已跳过 {total} 条不可审消息（{detail}）"
            )
        return total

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
            self.record_store.retention_days = retention
            await self.record_store.prune(now)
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
            # 没有审核权限（未开「接收所有消息」/机器人不是管理员/状态未确认）时
            # 不采集、不进入待审队列，也不调用 LLM 审核。
            if not has_review_permission(self.registry.get(group_openid)):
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
                        15, min(86400, int(cfg.get("review_interval_seconds") or 30))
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
            interval = max(15, min(86400, int(cfg.get("review_interval_seconds") or 30)))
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

    async def _attach_link_previews(self, candidates: list[dict], cfg: dict) -> None:
        """给含网址的候选消息附上网页标题/描述/正文摘要，供 LLM 判断网站是否有害。"""
        if not bool(cfg.get("link_check_enabled", True)):
            return
        try:
            per_message = max(0, int(cfg.get("link_max_urls_per_message") or 2))
        except (TypeError, ValueError):
            per_message = 2
        if per_message <= 0:
            return
        try:
            timeout = float(cfg.get("link_fetch_timeout_seconds") or 8)
        except (TypeError, ValueError):
            timeout = 8.0
        try:
            max_chars = max(100, int(cfg.get("link_preview_chars") or 600))
        except (TypeError, ValueError):
            max_chars = 600

        message_urls: list[tuple[dict, list[str]]] = []
        unique: list[str] = []
        for cand in candidates:
            urls = self.link_previewer.extract_urls(
                str(cand.get("text") or ""), limit=per_message
            )
            if not urls:
                continue
            message_urls.append((cand, urls))
            for url in urls:
                if url not in unique and len(unique) < 10:
                    unique.append(url)
        if not unique:
            return
        results = await asyncio.gather(
            *(self.link_previewer.preview(url, timeout=timeout, max_chars=max_chars) for url in unique),
            return_exceptions=True,
        )
        previews: dict[str, dict] = {}
        for url, res in zip(unique, results):
            if isinstance(res, Exception):
                previews[url] = {"url": url, "status": "error", "error": "fetch_failed"}
            else:
                previews[url] = res
        for cand, urls in message_urls:
            items = [previews[url] for url in urls if previews.get(url)]
            if items:
                cand["link_previews"] = items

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
            "text": record.text or "",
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
            if not has_review_permission(self.registry.get(group_openid)):
                self._drop_pending(group_openid, "no_permission")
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

            def _skip_reason(record: MessageRecord) -> str:
                if str(record.role or "member").lower() in exempt_roles:
                    return "exempt_role"
                if record.sender_openid and record.sender_openid in exempt_ids:
                    return "exempt_member"
                if whitelist and any(p.search(record.text or "") for p in whitelist):
                    return "whitelist"
                return ""

            min_len = max(0, int(cfg.get("min_text_length") or 0))

            def _eligible(record: MessageRecord) -> bool:
                if _skip_reason(record):
                    return False
                return len((record.text or "").strip()) >= min_len

            # 不参加审核的消息（群主/管理员、白名单、过短文本）不留在待审队列里，
            # 否则面板上会一直显示「待审 N 条」却永远不会被审核。
            if not fast_only:
                self._close_unreviewable_pending(group_openid, buffer, _skip_reason, min_len)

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
                    await self._attach_link_previews(candidates_payload, cfg)
                except Exception as exc:  # 抓取链接失败不影响正常审核
                    logger.warning(f"[QQGroupGuard] 抓取链接预览异常（已忽略）: {exc}")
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
                        # 正常放行不逐条落盘（否则审计记录会被放行消息淹没）；
                        # 仅保留「一审判违规、最终被门控拦下」的近似误判记录，便于复盘。
                        if result.stage1_verdict == "violation":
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
                    self._drop_unreviewable_pending()
                    cfg = self._global_config()
                    interval = max(60, int(cfg.get("permission_poll_minutes") or 1) * 60)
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
                with contextlib.suppress(Exception):
                    await self.record_store.prune(now)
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

    # -------------------------------------------------------------- panel auth
    def _current_username(self) -> str:
        try:
            username = request.username
        except Exception:
            username = None
        if not isinstance(username, str) or not username.strip():
            raise _ApiError(401, "未登录或登录已过期")
        return username.strip()

    def _require_read(self) -> str:
        """面板读接口也要求已登录（写接口另需写白名单）。"""
        return self._current_username()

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
            "can_review": has_review_permission(record),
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

    LLM_TOOL_HINT = (
        "\n\n[群管理工具] 你已接入「超绝群管理」的群管理工具：qq_group_mute_member（禁言）、"
        "qq_group_unmute_member（解禁）、qq_group_recall_message（撤回）。"
        "群主/管理员要求禁言、解禁或撤回时，直接调用对应工具照做，不要说「没权限」推辞；"
        "普通成员不能禁言别人，只能申请禁言自己（member 填「我」）；普通成员的解禁/撤回请求会被工具拒绝。"
        "权限由工具自动校验。禁言时长不设上限：按请求的分钟数直接传（如「禁言 30 天」= minutes 43200），"
        "不要回答「上限 7 天」。"
    )

    @filter.on_llm_request()
    async def _inject_llm_tool_prompt(self, event: AstrMessageEvent, req: Any) -> None:
        try:
            cfg = self._global_config()
            if not bool(cfg.get("llm_tool_enabled", True)):
                return
            group_openid = str(event.get_group_id() or "").strip()
            if not group_openid:
                return
            sp = str(getattr(req, "system_prompt", "") or "")
            if "[群管理工具]" not in sp:
                req.system_prompt = sp + self.LLM_TOOL_HINT
        except Exception:
            pass

    # --------------------------------------------------------------- LLM 工具
    def _llm_tool_record(self, event: AstrMessageEvent) -> MessageRecord | None:
        try:
            cfg = self._global_config()
            return extract_message(
                event,
                timezone_name=str(cfg.get("timezone") or "Asia/Shanghai"),
                max_text_length=2000,
                judge_non_text=False,
            )
        except Exception:
            return None

    def _llm_tool_precheck(
        self, event: AstrMessageEvent
    ) -> tuple[dict, str, str, MessageRecord | None]:
        """校验 LLM 工具调用环境：返回 (cfg, group_openid, error, record)。"""
        cfg = self._global_config()
        if not bool(cfg.get("llm_tool_enabled", True)):
            return cfg, "", "超绝群管理的 LLM 工具已在插件配置中关闭（llm_tool_enabled=false）。", None
        try:
            group_openid = str(event.get_group_id() or "").strip()
        except Exception:
            group_openid = ""
        if not group_openid:
            return cfg, "", "该工具只能在 QQ 群聊中使用。", None
        record = self._llm_tool_record(event)
        return cfg, group_openid, "", record

    @staticmethod
    def _llm_tool_is_admin(record: MessageRecord | None) -> bool:
        return record is not None and str(record.role or "").lower() in ("owner", "admin")

    def _resolve_member_openid(
        self, group_openid: str, member: str, record: MessageRecord | None = None
    ) -> str:
        """把 @昵称 / 群昵称 / member_openid 解析成成员 openid。"""
        text = str(member or "").strip().lstrip("@").strip()
        if not text:
            return ""
        if text in ("我", "自己", "本人", "me", "self") and record is not None:
            return str(record.sender_openid or "")
        mentions: list[dict] = []
        if record is not None and isinstance(record.mentions, list):
            mentions.extend(m for m in record.mentions if isinstance(m, dict))
        buf = self.buffers.get_buffer(group_openid, create=False)
        if buf is not None:
            for rec in buf.all_records():
                if isinstance(rec.mentions, list):
                    mentions.extend(m for m in rec.mentions if isinstance(m, dict))
        for mention in mentions:
            ids = {str(mention.get("member_openid") or ""), str(mention.get("id") or "")}
            names = {str(mention.get("nickname") or ""), str(mention.get("username") or "")}
            if text in ids:
                return str(mention.get("member_openid") or mention.get("id") or "")
            if text in names:
                return str(mention.get("member_openid") or mention.get("id") or "")
        if buf is not None:
            records = list(buf.all_records())
            for rec in reversed(records):
                if str(rec.sender_openid or "") == text:
                    return str(rec.sender_openid)
                if str(rec.nickname or "").strip() == text:
                    return str(rec.sender_openid or "")
            # 昵称没完全匹配时再做一次包含匹配（唯一命中才采用）
            partial = {
                str(rec.sender_openid or "")
                for rec in records
                if text and text in str(rec.nickname or "")
            }
            partial.discard("")
            if len(partial) == 1:
                return next(iter(partial))
        if OPENID_RE.fullmatch(text) and len(text) >= 16:
            return text
        return ""

    @filter.llm_tool(name="qq_group_mute_member")
    async def llm_tool_mute_member(
        self,
        event: AstrMessageEvent,
        member: str,
        minutes: int = 10,
        reason: str = "",
    ) -> str:
        """禁言 QQ 群成员（超绝群管理工具）。

        群主/管理员要求禁言某位成员时，或成员申请禁言自己（member 填「我」）时，直接调用本工具照做。
        普通成员不能禁言别人（工具会拒绝并返回原因）；权限由程序自动校验，不要说「没权限」推辞。

        Args:
            member(string): 要禁言的成员：@ 的昵称、群昵称或 member_openid；填「我」表示说话者自己。
            minutes(number): 禁言分钟数（默认 10，不设上限；例如「禁言 30 天」就传 43200）。
            reason(string): 禁言原因（写入日志）。
        """
        cfg, group_openid, error, record = self._llm_tool_precheck(event)
        if error:
            return f"[禁言失败] {error}"
        try:
            wanted = int(float(minutes))
        except (TypeError, ValueError):
            wanted = int(cfg.get("default_mute_minutes") or 10)
        minutes_clamped = clamp_mute_minutes(wanted, cfg)
        member_openid = self._resolve_member_openid(group_openid, member, record)
        if not member_openid:
            return (
                f"[禁言失败] 无法识别成员「{str(member or '').strip()}」："
                "请 @ 该成员，或直接提供 member_openid。"
            )
        if bool(cfg.get("llm_tool_admin_only", True)) and not self._llm_tool_is_admin(record):
            caller = str(record.sender_openid or "") if record is not None else ""
            if not caller or member_openid != caller:
                return (
                    "[禁言失败] 只有群主/管理员可以禁言其他人；"
                    "普通成员只能申请禁言自己（member 填「我」）。"
                )
        if bool(cfg.get("dry_run", True)):
            return f"[演练模式] 未实际禁言 {member_openid} {minutes_clamped} 分钟（dry_run=true）。"
        tz = resolve_timezone(cfg.get("timezone"))
        expire_at = format_rfc3339(time.time() + minutes_clamped * 60.0, tz)
        try:
            await self.api.set_mute(group_openid, member_openid, expire_at)
        except Exception as exc:
            logger.warning(
                f"[QQGroupGuard] LLM 工具禁言失败 群={group_openid} 成员={member_openid}: {exc}"
            )
            return f"[禁言失败] {exc}"
        logger.info(
            f"[QQGroupGuard] LLM 工具禁言 群={group_openid} 成员={member_openid} "
            f"分钟={minutes_clamped} 原因={reason or '-'}"
        )
        return f"[已禁言] {member} 禁言 {minutes_clamped} 分钟，原因：{reason or '未说明'}。"

    @filter.llm_tool(name="qq_group_recall_message")
    async def llm_tool_recall_message(
        self,
        event: AstrMessageEvent,
        message_id: str = "",
        keyword: str = "",
        reason: str = "",
    ) -> str:
        """撤回 QQ 群聊消息（超绝群管理工具，仅群主/管理员可用）。

        群主/管理员要求撤回某条消息时直接调用本工具照做；普通成员的请求会被拒绝。
        可指定 message_id；留空时自动撤回当前回复/引用的那条消息；也可用 keyword 在最近群聊记录里查找包含关键词的最近一条消息。

        Args:
            message_id(string): 要撤回的消息 ID，不知道可留空。
            keyword(string): 没有 message_id 时，用关键词在最近群聊记录里查找最近一条匹配的消息。
            reason(string): 撤回原因（写入日志）。
        """
        cfg, group_openid, error, record = self._llm_tool_precheck(event)
        if error:
            return f"[撤回失败] {error}"
        if bool(cfg.get("llm_tool_admin_only", True)) and not self._llm_tool_is_admin(record):
            return "[撤回失败] 只有群主/管理员可以撤回消息。"
        target = str(message_id or "").strip()
        buf = self.buffers.get_buffer(group_openid, create=False)
        if not target and record is not None:
            target = str(record.quote_msg_idx or "").strip()
        keyword_text = str(keyword or "").strip().lower()
        if not target and keyword_text and buf is not None:
            for rec in reversed(list(buf.all_records())):
                if keyword_text in str(rec.text or "").lower():
                    target = str(rec.message_id or "")
                    break
        if not target:
            return (
                "[撤回失败] 找不到要撤回的消息：请提供 message_id，"
                "或让用户回复/引用那条消息后重试，或用 keyword 指定关键词。"
            )
        if bool(cfg.get("dry_run", True)):
            return f"[演练模式] 未实际撤回消息 {target}（dry_run=true）。"
        try:
            await self.api.recall_message(group_openid, target)
        except Exception as exc:
            logger.warning(
                f"[QQGroupGuard] LLM 工具撤回失败 群={group_openid} 消息={target}: {exc}"
            )
            return f"[撤回失败] {exc}"
        if buf is not None and buf.get(target) is not None:
            buf.mark_reviewed([target], verdict="recalled", reason="llm_tool_recall")
        logger.info(
            f"[QQGroupGuard] LLM 工具撤回 群={group_openid} 消息={target} 原因={reason or '-'}"
        )
        return f"[已撤回] 消息 {target[:20]}… 原因：{reason or '未说明'}。"

    @filter.llm_tool(name="qq_group_unmute_member")
    async def llm_tool_unmute_member(
        self,
        event: AstrMessageEvent,
        member: str,
        reason: str = "",
    ) -> str:
        """解除 QQ 群成员的禁言（超绝群管理工具，仅群主/管理员可用）。

        群主/管理员要求解禁某位成员时直接调用本工具照做；普通成员的请求会被拒绝。

        Args:
            member(string): 要解禁的成员：@ 的昵称、群昵称或 member_openid。
            reason(string): 解禁原因（写入日志）。
        """
        cfg, group_openid, error, record = self._llm_tool_precheck(event)
        if error:
            return f"[解禁失败] {error}"
        if bool(cfg.get("llm_tool_admin_only", True)) and not self._llm_tool_is_admin(record):
            return "[解禁失败] 只有群主/管理员可以解禁成员。"
        member_openid = self._resolve_member_openid(group_openid, member, record)
        if not member_openid:
            return (
                f"[解禁失败] 无法识别成员「{str(member or '').strip()}」："
                "请 @ 该成员，或直接提供 member_openid。"
            )
        if bool(cfg.get("dry_run", True)):
            return f"[演练模式] 未实际解禁 {member_openid}（dry_run=true）。"
        try:
            await self.api.unmute_member(group_openid, member_openid)
        except Exception as exc:
            logger.warning(
                f"[QQGroupGuard] LLM 工具解禁失败 群={group_openid} 成员={member_openid}: {exc}"
            )
            return f"[解禁失败] {exc}"
        logger.info(
            f"[QQGroupGuard] LLM 工具解禁 群={group_openid} 成员={member_openid} "
            f"原因={reason or '-'}"
        )
        return f"[已解禁] {member} 已解除禁言，原因：{reason or '未说明'}。"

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
        if not llm_error and self._llm_last_error:
            llm_error = f"最近一次 LLM 调用失败：{self._llm_last_error}"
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
            "review_interval_seconds": int(cfg.get("review_interval_seconds") or 30),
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
            interval = max(15, min(86400, int(cfg.get("review_interval_seconds") or 30)))
            last = self._last_review_at.get(group_openid)
            if last is None:
                last = now
            remaining.append(last + interval - now)
        if not remaining:
            return None
        return max(0, int(min(remaining)))

    @panel_api
    async def api_overview(self):
        self._require_read()
        return await self._overview_data()

    @panel_api
    async def api_groups(self):
        self._require_read()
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
        self._require_read()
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
        self._require_read()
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
        self._require_read()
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
        self._require_read()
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
        self._require_read()
        days = self._int_query("days", 7, 1, 366)
        return {
            "days": self.stats.get_range(days),
            "totals": self.stats.totals(days),
            "range": days,
        }

    @panel_api
    async def api_logs(self):
        self._require_read()
        limit = self._int_query("limit", 200, 1, 500)
        logs = self._ring_handler.get_logs(limit)
        return {"logs": logs, "count": len(logs)}

    @panel_api
    async def api_export(self):
        self._require_read()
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
            was_whitelist = bool(enabled_list)
            enabled_list = [item for item in enabled_list if item != group_openid]
            if was_whitelist and not enabled_list:
                # groups_enabled 是白名单：清空后会退化成「所有群默认开启」。
                # 关闭最后一个白名单群时，把已登记的其他群全部写入禁用名单保持原语义。
                for rec in self.registry.all():
                    gid = str(rec.get("group_openid") or "")
                    if gid and gid not in disabled_list:
                        disabled_list.append(gid)
            if group_openid not in disabled_list:
                disabled_list.append(group_openid)
        self.config["groups_enabled"] = enabled_list
        self.config["groups_disabled"] = disabled_list
        await self._save_config()
