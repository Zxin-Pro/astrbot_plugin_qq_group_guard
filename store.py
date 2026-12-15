"""磁盘持久化：群注册表、违规计数、幂等记录与审计记录。"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import tempfile
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .defaults import PLUGIN_NAME

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover - 仅在非 AstrBot 环境
    logger = logging.getLogger("astrbot_plugin_qq_group_guard")


def resolve_timezone(name: str | None):
    text = str(name or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(text)
    except Exception:
        if text in ("Asia/Shanghai", "Asia/Chongqing", "Asia/Harbin", "PRC", "UTC+8"):
            return timezone(timedelta(hours=8), name="Asia/Shanghai")
        return timezone.utc


def format_rfc3339(ts: float | int | None, tz) -> str:
    value = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(value, tz).isoformat(timespec="seconds")


def parse_timestamp(value: Any, default: float | None = None) -> float:
    """Parse epoch numbers / RFC3339 strings into an epoch timestamp."""
    fallback = time.time() if default is None else default
    if value is None or value == "":
        return fallback
    if isinstance(value, bool):
        return fallback
    if isinstance(value, (int, float)):
        # QQ 的毫秒时间戳容错
        number = float(value)
        if number > 1_000_000_000_000:
            number /= 1000.0
        return number
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    text = str(value).strip()
    if not text:
        return fallback
    try:
        return float(text)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return fallback


def day_key_for(ts: float | int, tz, reset_hour: int = 0) -> str:
    """Date key with an optional daily reset hour (e.g. 4am counts as previous day)."""
    dt = datetime.fromtimestamp(float(ts), tz)
    hour = max(0, min(23, int(reset_hour or 0)))
    if hour and dt.hour < hour:
        dt = dt - timedelta(days=1)
    return dt.date().isoformat()


def get_data_dir(plugin_name: str = PLUGIN_NAME) -> Path:
    """Resolve AstrBot plugin_data directory, with a stable fallback."""
    name = str(plugin_name or "").strip() or PLUGIN_NAME
    try:
        from astrbot.api.util import get_astrbot_data_path

        base = Path(get_astrbot_data_path()) / "plugin_data" / name
    except Exception:
        base = Path("data") / "plugin_data" / name
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning(f"[QQGroupGuard] 无法创建数据目录 {base}: {exc}")
    return base


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    finally:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass


def _read_json(path: Path, default: Any) -> Any:
    try:
        if not path.is_file():
            return copy.deepcopy(default)
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if data is not None else copy.deepcopy(default)
    except Exception as exc:
        logger.warning(f"[QQGroupGuard] 读取 {path.name} 失败，使用默认值: {exc}")
        return copy.deepcopy(default)


def _append_jsonl_sync(path: Path, lines: list[dict]) -> None:
    if not lines:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for line in lines:
            fh.write(json.dumps(line, ensure_ascii=False, default=str))
            fh.write("\n")
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass


class GroupRegistry:
    """Registry of known groups + cached permission check state."""

    def __init__(self, data_dir: Path, tz):
        self.path = Path(data_dir) / "groups.json"
        self.tz = tz
        self._groups: dict[str, dict] = {}
        self._dirty = False
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def load_sync(self) -> None:
        raw = _read_json(self.path, {"groups": {}})
        groups = raw.get("groups") if isinstance(raw, dict) else None
        if not isinstance(groups, dict):
            groups = {}
        self._groups = {
            str(gid): self._normalize_record(str(gid), rec)
            for gid, rec in groups.items()
            if isinstance(rec, dict)
        }
        self._dirty = False

    async def load(self) -> None:
        await asyncio.to_thread(self.load_sync)

    def _normalize_record(self, gid: str, raw: dict) -> dict:
        rec = self._new_record(gid, str(raw.get("platform_id") or ""), str(raw.get("registered_at") or ""))
        rec.update({k: v for k, v in raw.items() if k in rec})
        rec["group_openid"] = gid
        perms = raw.get("admin_permissions")
        if isinstance(perms, dict):
            rec["admin_permissions"] = {
                "recall_others_message": bool(perms.get("recall_others_message")),
                "remove_member": bool(perms.get("remove_member")),
                "at_all_members": bool(perms.get("at_all_members")),
            }
        else:
            rec["admin_permissions"] = {
                "recall_others_message": False,
                "remove_member": False,
                "at_all_members": False,
            }
        rec["allow_proactive_msg"] = bool(rec.get("allow_proactive_msg"))
        for key in ("all_message_permission", "proactive_permission", "is_group_admin", "kick_disabled"):
            rec[key] = bool(rec.get(key))
        return rec

    def _new_record(self, gid: str, platform_id: str = "", registered_at: str = "") -> dict:
        now = registered_at or format_rfc3339(time.time(), self.tz)
        return {
            "group_openid": gid,
            "platform_id": platform_id,
            "group_name": "",
            "registered_at": now,
            "member_role": "",
            "recv_msg_setting": "",
            "allow_proactive_msg": False,
            "all_message_permission": False,
            "proactive_permission": False,
            "is_group_admin": False,
            "admin_permissions": {
                "recall_others_message": False,
                "remove_member": False,
                "at_all_members": False,
            },
            "status": "unknown",
            "kick_disabled": False,
            "checked_at": "",
            "backoff_until": 0.0,
            "last_error": "",
        }

    def ensure_group(self, gid: str, platform_id: str = "") -> tuple[dict, bool]:
        gid = str(gid or "").strip()
        if not gid:
            raise ValueError("group_openid 不能为空")
        if gid not in self._groups:
            self._groups[gid] = self._new_record(gid, platform_id=platform_id)
            self._dirty = True
            return self._groups[gid], True
        rec = self._groups[gid]
        if platform_id and not rec.get("platform_id"):
            rec["platform_id"] = platform_id
            self._dirty = True
        return rec, False

    def get(self, gid: str) -> dict | None:
        return self._groups.get(str(gid or ""))

    def all(self) -> list[dict]:
        return list(self._groups.values())

    def update(self, gid: str, fields: dict[str, Any]) -> dict | None:
        rec = self._groups.get(str(gid or ""))
        if rec is None:
            return None
        for key, value in fields.items():
            if key == "group_openid":
                continue
            rec[key] = value
        self._dirty = True
        return rec

    def mark_dirty(self) -> None:
        self._dirty = True

    def save_sync(self) -> None:
        _atomic_write_json(self.path, {"version": 1, "groups": self._groups})
        self._dirty = False

    async def save(self, *, force: bool = False) -> None:
        if not self._dirty and not force:
            return
        async with self._get_lock():
            await asyncio.to_thread(self.save_sync)


class ViolationCounter:
    """Daily violation counts per group/user, kept separately for dry-run mode."""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "counts.json"
        self._data: dict[str, dict[str, dict[str, dict[str, int]]]] = {"real": {}, "dry_run": {}}
        self._dirty = False
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def load_sync(self) -> None:
        raw = _read_json(self.path, {"real": {}, "dry_run": {}})
        data: dict[str, dict] = {"real": {}, "dry_run": {}}
        if isinstance(raw, dict):
            for mode in ("real", "dry_run"):
                source = raw.get(mode)
                if isinstance(source, dict):
                    clean: dict[str, dict[str, dict[str, int]]] = {}
                    for gid, users in source.items():
                        if not isinstance(users, dict):
                            continue
                        clean_users: dict[str, dict[str, int]] = {}
                        for uid, days in users.items():
                            if not isinstance(days, dict):
                                continue
                            clean_days: dict[str, int] = {}
                            for day, count in days.items():
                                try:
                                    value = int(count)
                                except (TypeError, ValueError):
                                    continue
                                if value > 0:
                                    clean_days[str(day)] = value
                            if clean_days:
                                clean_users[str(uid)] = clean_days
                        if clean_users:
                            clean[str(gid)] = clean_users
                    data[mode] = clean
        self._data = data
        self._dirty = False

    async def load(self) -> None:
        await asyncio.to_thread(self.load_sync)

    def get_count(self, group_openid: str, user_openid: str, day: str, *, dry_run: bool = False) -> int:
        mode = "dry_run" if dry_run else "real"
        try:
            return int(self._data[mode][group_openid][user_openid][day])
        except (KeyError, TypeError, ValueError):
            return 0

    def increment(self, group_openid: str, user_openid: str, day: str, *, dry_run: bool = False) -> int:
        mode = "dry_run" if dry_run else "real"
        mode_data = self._data.setdefault(mode, {})
        group_data = mode_data.setdefault(group_openid, {})
        user_data = group_data.setdefault(user_openid, {})
        user_data[day] = int(user_data.get(day, 0)) + 1
        self._dirty = True
        return user_data[day]

    def prune(self, keep_days: int, today: date) -> None:
        cutoff = (today - timedelta(days=max(0, int(keep_days)))).isoformat()
        changed = False
        for mode_data in self._data.values():
            for gid in list(mode_data.keys()):
                for uid in list(mode_data[gid].keys()):
                    days = mode_data[gid][uid]
                    for day in list(days.keys()):
                        if day < cutoff:
                            del days[day]
                            changed = True
                    if not days:
                        del mode_data[gid][uid]
                if not mode_data[gid]:
                    del mode_data[gid]
        if changed:
            self._dirty = True

    def save_sync(self) -> None:
        _atomic_write_json(self.path, self._data)
        self._dirty = False

    async def save(self, *, force: bool = False) -> None:
        if not self._dirty and not force:
            return
        async with self._get_lock():
            await asyncio.to_thread(self.save_sync)


class ProcessedStore:
    """message_id idempotency set persisted to disk."""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "processed.json"
        self._ids: dict[str, float] = {}
        self._dirty = False
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def load_sync(self) -> None:
        raw = _read_json(self.path, {"ids": {}})
        ids = raw.get("ids") if isinstance(raw, dict) else None
        if not isinstance(ids, dict):
            ids = {}
        clean: dict[str, float] = {}
        for mid, ts in ids.items():
            try:
                clean[str(mid)] = float(ts)
            except (TypeError, ValueError):
                continue
        self._ids = clean
        self._dirty = False

    async def load(self) -> None:
        await asyncio.to_thread(self.load_sync)

    def contains(self, message_id: str) -> bool:
        return str(message_id or "") in self._ids

    def add(self, message_id: str, ts: float | None = None) -> None:
        mid = str(message_id or "")
        if not mid:
            return
        self._ids[mid] = float(ts if ts is not None else time.time())
        self._dirty = True

    def prune(self, now: float, keep_days: int) -> None:
        cutoff = float(now) - max(0, int(keep_days)) * 86400
        for mid in [m for m, t in self._ids.items() if t < cutoff]:
            del self._ids[mid]
            self._dirty = True

    def save_sync(self) -> None:
        _atomic_write_json(self.path, {"version": 1, "ids": self._ids})
        self._dirty = False

    async def save(self, *, force: bool = False) -> None:
        if not self._dirty and not force:
            return
        async with self._get_lock():
            await asyncio.to_thread(self.save_sync)


RECORD_MEMORY_LIMIT = 5000


class RecordStore:
    """Audit JSONL files + in-memory recent records (200 per group, 5000 total id index)."""

    def __init__(self, data_dir: Path, tz, *, retention_days: int = 30):
        self.data_dir = Path(data_dir)
        self.tz = tz
        self.retention_days = max(1, int(retention_days or 30))
        self._by_id: dict[str, dict] = {}
        self._per_group: dict[str, deque] = {}
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _file_for_day(self, day: str) -> Path:
        return self.data_dir / f"audit_{day}.jsonl"

    def load_sync(self, now: float | None = None) -> None:
        now_ts = time.time() if now is None else float(now)
        cutoff_day = (datetime.fromtimestamp(now_ts, self.tz).date() - timedelta(days=self.retention_days)).isoformat()
        records: dict[str, dict] = {}
        try:
            files = sorted(self.data_dir.glob("audit_*.jsonl"))
        except OSError:
            files = []
        for path in files:
            day_part = path.stem[len("audit_"):]
            if day_part and day_part < cutoff_day:
                continue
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
                        if not isinstance(item, dict):
                            continue
                        rid = str(item.get("record_id") or "")
                        if not rid:
                            continue
                        records[rid] = item
            except OSError as exc:
                logger.warning(f"[QQGroupGuard] 读取审计文件 {path.name} 失败: {exc}")
        ordered = sorted(records.values(), key=lambda rec: float(rec.get("ts_epoch") or 0.0))
        if len(ordered) > RECORD_MEMORY_LIMIT:
            ordered = ordered[-RECORD_MEMORY_LIMIT:]
        self._by_id = {}
        self._per_group = {}
        for rec in ordered:
            rid = str(rec.get("record_id") or "")
            if rid:
                self._by_id[rid] = rec
                gid = str(rec.get("group_openid") or "")
                self._per_group.setdefault(gid, deque(maxlen=200)).append(rec)

    async def load(self, now: float | None = None) -> None:
        await asyncio.to_thread(self.load_sync, now)

    def _trim_memory(self) -> None:
        if len(self._by_id) <= RECORD_MEMORY_LIMIT:
            return
        ordered = sorted(
            self._by_id.items(), key=lambda kv: float(kv[1].get("ts_epoch") or 0.0)
        )
        for rid, _ in ordered[: len(ordered) - RECORD_MEMORY_LIMIT]:
            self._by_id.pop(rid, None)

    def prune_sync(self, now: float | None = None) -> int:
        """Delete expired audit files and drop expired in-memory records."""
        now_ts = time.time() if now is None else float(now)
        cutoff_day = (
            datetime.fromtimestamp(now_ts, self.tz).date()
            - timedelta(days=self.retention_days)
        ).isoformat()
        removed = 0
        try:
            files = sorted(self.data_dir.glob("audit_*.jsonl"))
        except OSError:
            files = []
        for path in files:
            day_part = path.stem[len("audit_"):]
            if day_part and day_part < cutoff_day:
                try:
                    path.unlink()
                    removed += 1
                except OSError as exc:
                    logger.warning(
                        f"[QQGroupGuard] 删除过期审计文件 {path.name} 失败: {exc}"
                    )
        cutoff_ts = now_ts - self.retention_days * 86400.0
        for rid in [
            rid for rid, rec in self._by_id.items()
            if float(rec.get("ts_epoch") or 0.0) < cutoff_ts
        ]:
            self._by_id.pop(rid, None)
        for gid in list(self._per_group.keys()):
            dq = self._per_group[gid]
            kept = [
                rec for rec in dq
                if float(rec.get("ts_epoch") or 0.0) >= cutoff_ts
            ]
            if kept:
                self._per_group[gid] = deque(kept, maxlen=dq.maxlen or 200)
            else:
                self._per_group.pop(gid, None)
        return removed

    async def prune(self, now: float | None = None) -> int:
        return await asyncio.to_thread(self.prune_sync, now)

    def _append_async(self, record: dict, ts_epoch: float) -> asyncio.Task:
        day = day_key_for(ts_epoch, self.tz, 0)
        path = self._file_for_day(day)
        return asyncio.create_task(asyncio.to_thread(_append_jsonl_sync, path, [record]))

    async def add(self, record: dict) -> None:
        rid = str(record.get("record_id") or "").strip()
        if not rid:
            raise ValueError("record_id 不能为空")
        stored = copy.deepcopy(record)
        stored.setdefault("ts_epoch", parse_timestamp(stored.get("ts"), time.time()))
        stored.setdefault("record_type", "punish")
        stored.setdefault("revoked", False)
        gid = str(stored.get("group_openid") or "")
        self._by_id[rid] = stored
        dq = self._per_group.get(gid)
        if dq is None:
            dq = deque(maxlen=200)
            self._per_group[gid] = dq
        dq.append(stored)
        self._trim_memory()
        async with self._get_lock():
            task = self._append_async(stored, float(stored["ts_epoch"]))
            await task

    async def mark_revoked(self, record_id: str, *, revoked: bool = True) -> dict | None:
        rec = self._by_id.get(str(record_id))
        if rec is None:
            return None
        rec["revoked"] = bool(revoked)
        async with self._get_lock():
            task = self._append_async(rec, float(rec.get("ts_epoch") or time.time()))
            await task
        return rec

    def get(self, record_id: str) -> dict | None:
        return self._by_id.get(str(record_id or ""))

    def list_records(
        self,
        group_openid: str | None = None,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict], int]:
        if group_openid:
            source = list(self._per_group.get(str(group_openid), ()))
            source.sort(key=lambda rec: float(rec.get("ts_epoch") or 0.0), reverse=True)
            total = len(source)
            return source[offset : offset + limit], total
        all_records: list[dict] = []
        for dq in self._per_group.values():
            all_records.extend(dq)
        all_records.sort(key=lambda rec: float(rec.get("ts_epoch") or 0.0), reverse=True)
        total = len(all_records)
        return all_records[offset : offset + limit], total

    def all_ids(self) -> list[str]:
        return list(self._by_id.keys())


def make_record_id(ts: float | None = None) -> str:
    """Generate a short, URL-path-safe unique record id."""
    stamp = datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc)
    import secrets

    return f"rec_{stamp.strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(4)}"
