"""按天分桶的运行统计，持久化到 stats.json。"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .store import _atomic_write_json, _read_json, day_key_for, resolve_timezone

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover - 仅在非 AstrBot 环境
    logger = logging.getLogger("astrbot_plugin_qq_group_guard")

STAT_FIELDS = (
    "reviewed",
    "violations",
    "action_warn",
    "action_recall",
    "action_mute",
    "action_kick",
    "skipped_expired",
    "skipped_permission",
    "skipped_circuit",
    "llm_calls",
    "llm_failures",
)

ACTION_STAT_KEYS = {
    "warn": "action_warn",
    "recall": "action_recall",
    "mute": "action_mute",
    "kick": "action_kick",
}

SKIP_STAT_KEYS = {
    "expired": "skipped_expired",
    "too_old": "skipped_expired",
    "permission": "skipped_permission",
    "no_permission": "skipped_permission",
    "circuit": "skipped_circuit",
    "circuit_break": "skipped_circuit",
}


def _empty_bucket() -> dict[str, int]:
    return {field: 0 for field in STAT_FIELDS}


class StatsManager:
    def __init__(
        self,
        data_dir: Path,
        tz,
        *,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.path = Path(data_dir) / "stats.json"
        self.tz = tz
        self._now = now_fn
        self._days: dict[str, dict[str, int]] = {}
        self._lock: asyncio.Lock | None = None
        self._dirty = False

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def load_sync(self) -> None:
        raw = _read_json(self.path, {"days": {}})
        days = raw.get("days") if isinstance(raw, dict) else None
        clean: dict[str, dict[str, int]] = {}
        if isinstance(days, dict):
            for day, bucket in days.items():
                if not isinstance(bucket, dict):
                    continue
                item = _empty_bucket()
                for field in STAT_FIELDS:
                    try:
                        item[field] = max(0, int(bucket.get(field, 0)))
                    except (TypeError, ValueError):
                        item[field] = 0
                clean[str(day)] = item
        self._days = clean
        self._dirty = False

    async def load(self) -> None:
        await asyncio.to_thread(self.load_sync)

    def _today(self, now: float | None = None) -> str:
        return day_key_for(self._now() if now is None else now, self.tz, 0)

    def _bucket(self, now: float | None = None, *, create: bool = False) -> dict[str, int]:
        day = self._today(now)
        bucket = self._days.get(day)
        if bucket is None:
            bucket = _empty_bucket()
            if create:
                self._days[day] = bucket
            else:
                return bucket
        if create:
            self._dirty = True
        return bucket

    def inc(self, field: str, amount: int = 1) -> None:
        if field not in STAT_FIELDS:
            return
        bucket = self._bucket(create=True)
        bucket[field] = max(0, int(bucket.get(field, 0)) + int(amount))
        self._dirty = True

    def inc_reviewed(self, amount: int = 1) -> None:
        self.inc("reviewed", amount)

    def inc_violation(self, amount: int = 1) -> None:
        self.inc("violations", amount)

    def inc_action(self, action: str, amount: int = 1) -> None:
        key = ACTION_STAT_KEYS.get(str(action or "").lower())
        if key:
            self.inc(key, amount)

    def inc_llm_call(self, success: bool = True) -> None:
        self.inc("llm_calls", 1)
        if not success:
            self.inc("llm_failures", 1)

    def inc_skipped(self, reason: str, amount: int = 1) -> None:
        key = SKIP_STAT_KEYS.get(str(reason or "").lower())
        if key:
            self.inc(key, amount)

    def today(self, now: float | None = None) -> dict[str, int]:
        return copy.deepcopy(self._bucket(now, create=False))

    def get_range(self, days: int = 7, now: float | None = None) -> list[dict[str, Any]]:
        count = max(1, min(366, int(days or 1)))
        now_ts = self._now() if now is None else float(now)
        today_date = datetime.fromtimestamp(now_ts, self.tz).date()
        result: list[dict[str, Any]] = []
        for offset in range(count - 1, -1, -1):
            day = (today_date - timedelta(days=offset)).isoformat()
            bucket = self._days.get(day) or _empty_bucket()
            item: dict[str, Any] = {"date": day}
            item.update({field: int(bucket.get(field, 0)) for field in STAT_FIELDS})
            result.append(item)
        return result

    def totals(self, days: int = 7, now: float | None = None) -> dict[str, int]:
        total = _empty_bucket()
        for item in self.get_range(days, now):
            for field in STAT_FIELDS:
                total[field] += int(item.get(field, 0))
        return total

    def prune(self, retention_days: int, now: float | None = None) -> None:
        keep = max(1, int(retention_days or 30))
        now_ts = self._now() if now is None else float(now)
        cutoff = (datetime.fromtimestamp(now_ts, self.tz).date() - timedelta(days=keep)).isoformat()
        for day in [d for d in self._days if d < cutoff]:
            del self._days[day]
            self._dirty = True

    def save_sync(self) -> None:
        _atomic_write_json(self.path, {"version": 1, "days": self._days})
        self._dirty = False

    async def save(self, *, force: bool = False) -> None:
        if not self._dirty and not force:
            return
        async with self._get_lock():
            await asyncio.to_thread(self.save_sync)
