"""每群消息缓冲、事件提取、快审标记与 JSONL 持久化。"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .store import (
    _append_jsonl_sync,
    format_rfc3339,
    parse_timestamp,
    resolve_timezone,
)

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover - 仅在非 AstrBot 环境
    logger = logging.getLogger("astrbot_plugin_qq_group_guard")

MAX_ATTACHMENTS = 10
MAX_MENTIONS = 50


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False)
        return copy.deepcopy(value)
    except (TypeError, ValueError):
        if isinstance(value, dict):
            return {str(k): _json_safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_json_safe(v) for v in value]
        return str(value)


def _get_attr(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if obj is None:
            continue
        try:
            if isinstance(obj, dict):
                if name in obj and obj[name] is not None:
                    return obj[name]
            else:
                value = getattr(obj, name, None)
                if value is not None:
                    return value
        except Exception:
            continue
    return default


def _extract_mentions(raw_data: dict, raw: Any) -> list[dict]:
    mentions = raw_data.get("mentions") if isinstance(raw_data, dict) else None
    if mentions is None:
        mentions = _get_attr(raw, "mentions", default=[])
    if not isinstance(mentions, (list, tuple)):
        return []
    result: list[dict] = []
    for item in mentions[:MAX_MENTIONS]:
        if isinstance(item, dict):
            data = {
                "id": str(item.get("id") or item.get("member_openid") or ""),
                "member_openid": str(item.get("member_openid") or item.get("id") or ""),
                "username": str(item.get("username") or item.get("nickname") or ""),
                "nickname": str(item.get("nickname") or item.get("username") or ""),
                "is_you": bool(item.get("is_you")),
                "bot": bool(item.get("bot")),
            }
        else:
            data = {
                "id": str(_get_attr(item, "id", "member_openid", default="")),
                "member_openid": str(_get_attr(item, "member_openid", "id", default="")),
                "username": str(_get_attr(item, "username", "nickname", default="")),
                "nickname": str(_get_attr(item, "nickname", "username", default="")),
                "is_you": bool(_get_attr(item, "is_you", default=False)),
                "bot": bool(_get_attr(item, "bot", default=False)),
            }
        result.append(data)
    return result


def _mention_name_map(mentions: list[dict]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for mention in mentions:
        name = mention.get("nickname") or mention.get("username") or ""
        for key in (mention.get("id"), mention.get("member_openid")):
            if key:
                mapping[str(key)] = name or str(key)
    return mapping


def clean_mentions(text: str, mentions: list[dict]) -> str:
    mapping = _mention_name_map(mentions)
    if not mapping:
        return text

    def repl_old(match: re.Match) -> str:
        ident = str(match.group(1)).lstrip("!")
        return "@" + mapping.get(ident, ident)

    def repl_new(match: re.Match) -> str:
        ident = str(match.group(1))
        return "@" + mapping.get(ident, ident)

    text = re.sub(r"<@!?([^>]+)>", repl_old, text)
    text = re.sub(r'<qqbot-at-user\s+id="([^"]+)"\s*/?>', repl_new, text)
    return text


def _extract_quote(raw_data: dict, raw: Any, message_obj: Any) -> tuple[str, str]:
    quote_idx = ""
    scene = raw_data.get("message_scene") if isinstance(raw_data, dict) else None
    if not isinstance(scene, dict):
        scene = _get_attr(raw, "message_scene", default=None)
    ext = scene.get("ext") if isinstance(scene, dict) else None
    if isinstance(ext, (list, tuple)):
        for item in ext:
            text = str(item or "")
            if text.startswith("msg_idx="):
                quote_idx = text[len("msg_idx=") :].strip()
                break
    if not quote_idx:
        message_reference = _get_attr(raw, "message_reference", default=None)
        ref_id = _get_attr(message_reference, "message_id", default="") if message_reference else ""
        if ref_id:
            quote_idx = str(ref_id)

    quote_text = ""
    components = _get_attr(message_obj, "message", default=None)
    if isinstance(components, (list, tuple)):
        for comp in components:
            if type(comp).__name__ == "Reply":
                text = _get_attr(comp, "message_str", "text", default="")
                if text:
                    quote_text = str(text)
                    break
    if not quote_text:
        msg_elements = raw_data.get("msg_elements") if isinstance(raw_data, dict) else None
        if isinstance(msg_elements, list) and msg_elements and isinstance(msg_elements[0], dict):
            content = msg_elements[0].get("content")
            if content and _safe_int(raw_data.get("message_type"), 0) == 103:
                quote_text = str(content)
    return quote_idx, quote_text[:2000]


def _extract_attachments(raw_data: dict, raw: Any) -> list[Any]:
    attachments = raw_data.get("attachments") if isinstance(raw_data, dict) else None
    if attachments is None:
        attachments = _get_attr(raw, "attachments", default=[])
    if not isinstance(attachments, (list, tuple)):
        return []
    result: list[Any] = []
    for item in list(attachments)[:MAX_ATTACHMENTS]:
        if isinstance(item, dict):
            result.append(_json_safe(item))
        else:
            result.append(
                {
                    "url": str(_get_attr(item, "url", default="") or ""),
                    "filename": str(_get_attr(item, "filename", default="") or ""),
                    "content_type": str(_get_attr(item, "content_type", default="") or ""),
                }
            )
    return result


def _non_text_placeholder(attachments: list[Any]) -> str:
    if not attachments:
        return ""
    kinds: list[str] = []
    for item in attachments[:3]:
        if isinstance(item, dict):
            ctype = str(item.get("content_type") or "").lower()
            filename = str(item.get("filename") or "").lower()
            if "image" in ctype or filename.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")):
                kinds.append("图片")
            elif "video" in ctype or filename.endswith((".mp4", ".mov")):
                kinds.append("视频")
            elif "audio" in ctype or filename.endswith((".mp3", ".wav", ".amr")):
                kinds.append("语音")
            else:
                kinds.append("附件")
        else:
            kinds.append("附件")
    label = "、".join(dict.fromkeys(kinds)) or "附件"
    return f"[非文本消息：{label}]"


def extract_message(
    event: Any,
    *,
    timezone_name: str = "Asia/Shanghai",
    max_text_length: int = 2000,
    judge_non_text: bool = True,
    now_fn: Callable[[], float] = time.time,
) -> "MessageRecord | None":
    """Extract a normalized record from an AstrBot message event (tolerant to missing fields)."""
    try:
        message_obj = getattr(event, "message_obj", None)
        raw = getattr(message_obj, "raw_message", None) if message_obj is not None else None
        raw_data = getattr(raw, "raw_data", None)
        if not isinstance(raw_data, dict):
            raw_data = {}
        author = raw_data.get("author")
        if not isinstance(author, dict):
            author_obj = getattr(raw, "author", None)
            author = {
                "member_openid": _get_attr(author_obj, "member_openid", default=None),
                "username": _get_attr(author_obj, "username", default=None),
                "member_nickname": _get_attr(author_obj, "member_nickname", default=None),
                "member_role": _get_attr(author_obj, "member_role", default=None),
                "bot": _get_attr(author_obj, "bot", default=None),
                "id": _get_attr(author_obj, "id", default=None),
            }
        author_obj = getattr(raw, "author", None)
        bot_flag = author.get("bot")
        if bot_flag is None:
            bot_flag = _get_attr(author_obj, "bot", default=False)
        if bool(bot_flag):
            return None
        # 有些适配器把机器人的用户标记为 id 等于 self_id，但通常 bot 字段已覆盖。

        group_openid = str(
            raw_data.get("group_openid")
            or _get_attr(raw, "group_openid", default="")
            or (event.get_group_id() if hasattr(event, "get_group_id") else "")
            or ""
        )
        if not group_openid:
            return None
        message_id = str(
            raw_data.get("id")
            or _get_attr(raw, "id", default="")
            or _get_attr(message_obj, "message_id", default="")
            or ""
        )
        if not message_id:
            return None
        sender_openid = str(
            author.get("member_openid")
            or author.get("id")
            or _get_attr(author_obj, "member_openid", default="")
            or (event.get_sender_id() if hasattr(event, "get_sender_id") else "")
            or ""
        )
        nickname = str(
            author.get("member_nickname")
            or author.get("username")
            or _get_attr(author_obj, "username", default="")
            or _get_attr(author_obj, "nickname", default="")
            or ""
        )
        if not nickname:
            if hasattr(event, "get_sender_group_nickname"):
                try:
                    nickname = str(event.get_sender_group_nickname() or "")
                except Exception:
                    nickname = ""
            if not nickname and hasattr(event, "get_sender_name"):
                try:
                    nickname = str(event.get_sender_name() or "")
                except Exception:
                    nickname = ""
        if not nickname:
            nickname = sender_openid[:12] or "未知成员"
        role = str(author.get("member_role") or _get_attr(event, "role", default="") or "member").lower()
        if role not in ("owner", "admin", "member"):
            role = "member"

        mentions = _extract_mentions(raw_data, raw)
        raw_text = ""
        try:
            raw_text = str(getattr(event, "message_str", "") or "")
        except Exception:
            raw_text = ""
        if not raw_text:
            raw_text = str(raw_data.get("content") or _get_attr(raw, "content", default="") or "")
        text = clean_mentions(raw_text, mentions).strip()
        attachments = _extract_attachments(raw_data, raw)
        if not text:
            if not judge_non_text:
                return None
            placeholder = _non_text_placeholder(attachments)
            if not placeholder:
                ark_data = raw_data.get("ark_data") if isinstance(raw_data, dict) else None
                if isinstance(ark_data, dict) and ark_data:
                    parts: list[str] = []
                    kv = ark_data.get("kv")
                    if isinstance(kv, list):
                        for pair in kv[:8]:
                            if isinstance(pair, dict) and pair.get("key") in (
                                "title",
                                "desc",
                                "prompt",
                                "link",
                            ):
                                parts.append(f"{pair.get('key')}={pair.get('value')}")
                    detail = "; ".join(parts)[:300]
                    placeholder = "[非文本消息：卡片]" + (f" {detail}" if detail else "")
                else:
                    elements = raw_data.get("msg_elements") if isinstance(raw_data, dict) else None
                    if isinstance(elements, list) and elements:
                        placeholder = "[非文本消息：卡片/元素]"
            if not placeholder:
                return None
            text = placeholder
        max_len = max(1, _safe_int(max_text_length, 2000))
        text = text[:max_len]

        quote_idx, quote_text = _extract_quote(raw_data, raw, message_obj)
        received_at = float(now_fn())
        raw_ts = raw_data.get("timestamp")
        if raw_ts is None:
            raw_ts = _get_attr(raw, "timestamp", default=None)
        epoch = parse_timestamp(raw_ts, received_at)
        tz = resolve_timezone(timezone_name)
        return MessageRecord(
            message_id=message_id,
            group_openid=group_openid,
            sender_openid=sender_openid,
            nickname=nickname,
            role=role,
            text=text,
            attachments=attachments,
            mentions=mentions,
            quote_msg_idx=quote_idx,
            quote_text=quote_text,
            message_type=_safe_int(
                raw_data.get("message_type", _get_attr(raw, "message_type", default=0)), 0
            ),
            is_at_bot=any(bool(m.get("is_you")) for m in mentions),
            timestamp=format_rfc3339(epoch, tz),
            received_at=received_at,
        )
    except Exception as exc:
        logger.warning(f"[QQGroupGuard] 提取群消息失败，已忽略该事件: {exc}")
        return None


@dataclass
class MessageRecord:
    message_id: str
    group_openid: str
    sender_openid: str
    nickname: str
    role: str
    text: str
    attachments: list[Any] = field(default_factory=list)
    mentions: list[Any] = field(default_factory=list)
    quote_msg_idx: str = ""
    quote_text: str = ""
    message_type: int = 0
    is_at_bot: bool = False
    timestamp: str = ""
    received_at: float = 0.0
    status: str = "pending"  # pending | processing | reviewed
    review_failures: int = 0
    fast_scan: bool = False
    verdict: str = ""
    review_reason: str = ""

    def message_epoch(self) -> float:
        return parse_timestamp(self.timestamp, self.received_at or 0.0)

    def to_dict(self) -> dict:
        return {
            "message_id": self.message_id,
            "group_openid": self.group_openid,
            "sender_openid": self.sender_openid,
            "nickname": self.nickname,
            "role": self.role,
            "text": self.text,
            "attachments": self.attachments,
            "mentions": self.mentions,
            "quote_msg_idx": self.quote_msg_idx,
            "quote_text": self.quote_text,
            "message_type": self.message_type,
            "is_at_bot": self.is_at_bot,
            "timestamp": self.timestamp,
            "received_at": self.received_at,
            "status": self.status,
            "review_failures": self.review_failures,
            "fast_scan": self.fast_scan,
            "verdict": self.verdict,
            "review_reason": self.review_reason,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "MessageRecord":
        status = str(data.get("status") or "pending")
        if status not in ("pending", "processing", "reviewed"):
            status = "pending"
        return cls(
            message_id=str(data.get("message_id") or ""),
            group_openid=str(data.get("group_openid") or ""),
            sender_openid=str(data.get("sender_openid") or ""),
            nickname=str(data.get("nickname") or ""),
            role=str(data.get("role") or "member"),
            text=str(data.get("text") or ""),
            attachments=_json_safe(data.get("attachments") or []),
            mentions=_json_safe(data.get("mentions") or []),
            quote_msg_idx=str(data.get("quote_msg_idx") or ""),
            quote_text=str(data.get("quote_text") or ""),
            message_type=_safe_int(data.get("message_type"), 0),
            is_at_bot=bool(data.get("is_at_bot")),
            timestamp=str(data.get("timestamp") or ""),
            received_at=float(data.get("received_at") or 0.0),
            status=status,
            review_failures=_safe_int(data.get("review_failures"), 0),
            fast_scan=bool(data.get("fast_scan")),
            verdict=str(data.get("verdict") or ""),
            review_reason=str(data.get("review_reason") or ""),
        )

    def public_dict(self) -> dict:
        return {
            "message_id": self.message_id,
            "group_openid": self.group_openid,
            "sender_openid": self.sender_openid,
            "nickname": self.nickname,
            "role": self.role,
            "text": self.text,
            "timestamp": self.timestamp,
            "received_at": self.received_at,
            "fast_scan": self.fast_scan,
            "is_at_bot": self.is_at_bot,
        }


def match_fast_patterns(text: str, patterns: Iterable[str] | None) -> bool:
    if not patterns:
        return False
    if isinstance(patterns, str):
        patterns = [patterns]
    for pattern in patterns:
        try:
            if re.search(str(pattern), text):
                return True
        except re.error:
            continue
    return False


class GroupBuffer:
    """Bounded ring buffer for one group, with a journal for JSONL persistence."""

    def __init__(self, group_openid: str, *, max_size: int = 1000, file_path: Path | None = None):
        self.group_openid = group_openid
        self.max_size = max(1, int(max_size))
        self.file_path = file_path
        self._records: deque[MessageRecord] = deque(maxlen=self.max_size)
        self._by_id: dict[str, MessageRecord] = {}
        self._journal: dict[str, dict] = {}

    def set_max_size(self, max_size: int) -> None:
        size = max(1, int(max_size))
        if size == self.max_size:
            return
        self.max_size = size
        new_deque: deque[MessageRecord] = deque(self._records, maxlen=size)
        self._records = new_deque
        self._by_id = {rec.message_id: rec for rec in self._records}

    def _journalize(self, rec: MessageRecord) -> None:
        self._journal[rec.message_id] = rec.to_dict()

    def add(self, record: MessageRecord) -> bool:
        if record.message_id in self._by_id:
            return False
        if len(self._records) >= self.max_size:
            oldest = self._records[0] if self._records else None
            if oldest is not None:
                self._by_id.pop(oldest.message_id, None)
        self._records.append(record)
        self._by_id[record.message_id] = record
        self._journalize(record)
        return True

    def get(self, message_id: str) -> MessageRecord | None:
        return self._by_id.get(str(message_id or ""))

    def all_records(self) -> list[MessageRecord]:
        return list(self._records)

    def pending_records(self) -> list[MessageRecord]:
        return [rec for rec in self._records if rec.status == "pending"]

    def not_reviewed_records(self) -> list[MessageRecord]:
        return [rec for rec in self._records if rec.status != "reviewed"]

    def eligible_pending(
        self,
        *,
        min_text_length: int = 2,
        fast_only: bool = False,
        limit: int | None = None,
        predicate: Callable[[MessageRecord], bool] | None = None,
    ) -> list[MessageRecord]:
        result: list[MessageRecord] = []
        min_len = max(0, int(min_text_length))
        for rec in self._records:
            if rec.status != "pending":
                continue
            if fast_only and not rec.fast_scan:
                continue
            if len(rec.text.strip()) < min_len:
                continue
            if predicate is not None:
                try:
                    if not predicate(rec):
                        continue
                except Exception:
                    logger.warning("[QQGroupGuard] 待审过滤条件异常，跳过该消息", exc_info=True)
                    continue
            result.append(rec)
            if limit is not None and limit > 0 and len(result) >= limit:
                break
        return result

    def claim(self, message_ids: Iterable[str]) -> list[MessageRecord]:
        ids = {str(mid) for mid in message_ids}
        claimed: list[MessageRecord] = []
        for rec in self._records:
            if rec.message_id in ids and rec.status == "pending":
                rec.status = "processing"
                self._journalize(rec)
                claimed.append(rec)
        return claimed

    def release(
        self, message_ids: Iterable[str], *, max_rounds: int = 3, reason: str = ""
    ) -> list[str]:
        ids = {str(mid) for mid in message_ids}
        dropped: list[str] = []
        for rec in self._records:
            if rec.message_id not in ids or rec.status != "processing":
                continue
            rec.review_failures += 1
            if rec.review_failures >= max(1, int(max_rounds)):
                rec.status = "reviewed"
                rec.verdict = "dropped"
                rec.review_reason = reason or "dropped_after_max_rounds"
                dropped.append(rec.message_id)
            else:
                rec.status = "pending"
            self._journalize(rec)
        return dropped

    def mark_reviewed(
        self,
        message_ids: Iterable[str],
        *,
        verdict: str = "",
        reason: str = "",
    ) -> list[str]:
        ids = {str(mid) for mid in message_ids}
        marked: list[str] = []
        for rec in self._records:
            if rec.message_id not in ids:
                continue
            rec.status = "reviewed"
            rec.verdict = verdict
            rec.review_reason = reason
            self._journalize(rec)
            marked.append(rec.message_id)
        return marked

    def context_for(
        self, message_ids: Iterable[str], context_size: int = 5
    ) -> list[MessageRecord]:
        ids = {str(mid) for mid in message_ids}
        if not ids:
            return []
        records = list(self._records)
        indices = [i for i, rec in enumerate(records) if rec.message_id in ids]
        if not indices:
            return []
        size = max(0, int(context_size))
        start = max(0, indices[0] - size)
        end = min(len(records), indices[-1] + size + 1)
        return [rec for rec in records[start:end] if rec.message_id not in ids]

    def peek_journal(self) -> list[dict]:
        return list(self._journal.values())

    def take_journal(self) -> list[dict]:
        entries = list(self._journal.values())
        self._journal = {}
        return entries

    def restore_journal(self, entries: list[dict]) -> None:
        for entry in entries:
            mid = str(entry.get("message_id") or "")
            if mid and mid not in self._journal:
                self._journal[mid] = entry

    def load_snapshots(self, snapshots: Iterable[dict]) -> None:
        """Restore from JSONL snapshots (later entries for a message_id win)."""
        by_id: dict[str, dict] = {}
        for snap in snapshots:
            if not isinstance(snap, dict):
                continue
            mid = str(snap.get("message_id") or "")
            if not mid:
                continue
            by_id[mid] = snap
        records = [MessageRecord.from_dict(snap) for snap in by_id.values()]
        records = records[-self.max_size :]
        self._records = deque(records, maxlen=self.max_size)
        self._by_id = {}
        for rec in self._records:
            if rec.status == "processing":
                rec.status = "pending"
            if rec.group_openid == "":
                rec.group_openid = self.group_openid
            self._by_id[rec.message_id] = rec


def _buffer_filename(data_dir: Path, group_openid: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", group_openid)[:80] or "group"
    return Path(data_dir) / f"buffer_{safe}.jsonl"


class BufferManager:
    def __init__(self, data_dir: Path, config_getter: Callable[[], dict]):
        self.data_dir = Path(data_dir)
        self._config_getter = config_getter
        self._buffers: dict[str, GroupBuffer] = {}
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _config(self) -> dict:
        try:
            cfg = self._config_getter()
            return cfg if isinstance(cfg, dict) else {}
        except Exception:
            return {}

    def load_all_sync(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            files = sorted(self.data_dir.glob("buffer_*.jsonl"))
        except OSError:
            files = []
        for path in files:
            snapshots: list[dict] = []
            group_openid = ""
            try:
                with path.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            item = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(item, dict):
                            snapshots.append(item)
                            if not group_openid:
                                group_openid = str(item.get("group_openid") or "")
            except OSError as exc:
                logger.warning(f"[QQGroupGuard] 读取缓冲文件 {path.name} 失败: {exc}")
                continue
            if not group_openid:
                continue
            buf = self._buffers.get(group_openid)
            if buf is None:
                cfg = self._config()
                buf = GroupBuffer(
                    group_openid,
                    max_size=max(1, int(cfg.get("buffer_size_per_group") or 1000)),
                    file_path=_buffer_filename(self.data_dir, group_openid),
                )
                self._buffers[group_openid] = buf
            buf.load_snapshots(snapshots)
        logger.info(f"[QQGroupGuard] 已恢复 {len(self._buffers)} 个群的缓冲区")

    async def load_all(self) -> None:
        await asyncio.to_thread(self.load_all_sync)

    def _current_max_size(self) -> int:
        try:
            return max(1, int(self._config().get("buffer_size_per_group") or 1000))
        except (TypeError, ValueError):
            return 1000

    def get_buffer(self, group_openid: str, *, create: bool = True) -> GroupBuffer | None:
        gid = str(group_openid or "").strip()
        if not gid:
            return None
        buf = self._buffers.get(gid)
        if buf is None and create:
            buf = GroupBuffer(
                gid,
                max_size=self._current_max_size(),
                file_path=_buffer_filename(self.data_dir, gid),
            )
            self._buffers[gid] = buf
        if buf is not None:
            buf.set_max_size(self._current_max_size())
        return buf

    def groups(self) -> list[str]:
        return list(self._buffers.keys())

    def add_message(
        self,
        record: MessageRecord,
        *,
        fast_scan_enabled: bool = False,
        fast_scan_patterns: Iterable[str] | None = None,
    ) -> bool:
        buf = self.get_buffer(record.group_openid)
        if buf is None:
            return False
        if fast_scan_enabled and match_fast_patterns(record.text, fast_scan_patterns):
            record.fast_scan = True
        return buf.add(record)

    def pending_count(self, group_openid: str | None = None) -> int:
        if group_openid:
            buf = self._buffers.get(group_openid)
            return len(buf.pending_records()) if buf else 0
        return sum(len(buf.pending_records()) for buf in self._buffers.values())

    def all_pending(self, *, limit: int | None = None) -> list[MessageRecord]:
        result: list[MessageRecord] = []
        for buf in self._buffers.values():
            result.extend(buf.pending_records())
        result.sort(key=lambda rec: rec.received_at or 0.0)
        if limit is not None and limit > 0:
            return result[:limit]
        return result

    def queue_view(self, group_openid: str | None = None, limit: int = 50) -> tuple[list[dict], int]:
        records: list[MessageRecord] = []
        if group_openid:
            buf = self._buffers.get(group_openid)
            if buf:
                records = buf.not_reviewed_records()
        else:
            for buf in self._buffers.values():
                records.extend(buf.not_reviewed_records())
        records.sort(key=lambda rec: rec.received_at or 0.0)
        total = len(records)
        return [rec.public_dict() for rec in records[: max(1, int(limit))]], total

    async def flush_group(self, group_openid: str) -> bool:
        buf = self._buffers.get(group_openid)
        if buf is None or buf.file_path is None:
            return False
        entries = buf.take_journal()
        if not entries:
            return False
        try:
            async with self._get_lock():
                await asyncio.to_thread(_append_jsonl_sync, buf.file_path, entries)
            return True
        except Exception as exc:
            buf.restore_journal(entries)
            logger.warning(f"[QQGroupGuard] 缓冲区落盘失败（{group_openid}）: {exc}")
            return False

    async def flush_all(self) -> int:
        count = 0
        for gid in list(self._buffers.keys()):
            try:
                if await self.flush_group(gid):
                    count += 1
            except Exception as exc:
                logger.warning(f"[QQGroupGuard] flush 群 {gid} 异常: {exc}")
        return count
