# AronaArchive - 自循环 AI
# Copyright (C) 2026 xia_hy456
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
# SPDX-License-Identifier: GPL-3.0-or-later

"""长期学习消费者：独立推进首次回填、每日观察、周/月复核和撤回重审。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import date, datetime, timedelta

from ..logging_utils import log_style_event
from .client import StyleClient
from .long_term import (
    SAMPLE_SEED,
    check_sources_period,
    induce_period,
    observe_period_paged,
    period_window,
    review_recalled_job,
    revise_period,
)

logger = logging.getLogger(__name__)


class StyleLongTermWorker:
    def __init__(self, store, history, settings, *, client=None, clock=None):
        self.store = store
        self.history = history
        self.settings = settings
        self.client = client or StyleClient(settings)
        self.clock = clock or datetime.now
        self.task: asyncio.Task | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.wakeup: asyncio.Event | None = None
        self.stopped = False

    def _now(self) -> datetime:
        value = self.clock()
        if isinstance(value, datetime):
            return value
        raise TypeError("长期学习时钟必须返回 datetime")

    def _period_keys(self, kind: str, now: datetime, scope: dict) -> list[str]:
        """列出从上次成功周期到当前应补做的自然周期。"""
        stream = {"daily": "observe", "weekly": "weekly", "monthly": "monthly"}[kind]
        progress = self.store.learning_progress(stream)
        last = progress.get("last_success_period") if progress else None
        created = datetime.fromtimestamp(float(scope["created"]), now.tzinfo).date()
        try:
            last_day = date.fromisoformat(last) if last else None
        except ValueError:
            last_day = None
        today = now.date()
        if kind == "daily":
            # 日任务的 key 是窗口终点：今天的 key 覆盖刚结束的完整自然日。
            first_end = (last_day or created) + timedelta(days=1)
            last_key = today
            if first_end > last_key:
                return []
            return [
                (first_end + timedelta(days=index)).isoformat()
                for index in range((last_key - first_end).days + 1)
            ]
        first = last_day + timedelta(days=1) if last_day else created
        if kind == "weekly":
            day = first + timedelta(days=(-first.weekday()) % 7)
            if day > today:
                return []
            return [
                (day + timedelta(days=7 * index)).isoformat()
                for index in range(((today - day).days // 7) + 1)
            ]
        day = first.replace(day=1)
        if day < first:
            month = day.month + 1
            year = day.year + (month - 1) // 12
            day = date(year, (month - 1) % 12 + 1, 1)
        result = []
        while day <= today:
            result.append(day.isoformat())
            month = day.month + 1
            year = day.year + (month - 1) // 12
            day = date(year, (month - 1) % 12 + 1, 1)
        return result

    async def start(self):
        if self.task is not None:
            return
        await asyncio.to_thread(self.store.reconcile)
        boundary = await asyncio.to_thread(self.store.status)
        await asyncio.to_thread(
            self.store.initialize_learning_scope,
            boundary["high"],
            boundary["change_id"],
            backfill_enabled=self.settings.backfill_enabled,
            now=self._now().timestamp(),
        )
        await asyncio.to_thread(self.store.finish_disabled_period, boundary["high"])
        await asyncio.to_thread(self.store.ensure_learning_streams)
        await asyncio.to_thread(self.store.recover_learning_jobs)
        self.loop = asyncio.get_running_loop()
        self.wakeup = asyncio.Event()
        self.stopped = False
        self.task = asyncio.create_task(self._run_loop())

    def wake(self):
        loop, event = self.loop, self.wakeup
        if loop is None or event is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass

    async def stop(self):
        self.stopped = True
        if self.wakeup is not None:
            self.wakeup.set()
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None
        self.loop = None
        self.wakeup = None

    async def _run_loop(self):
        while not self.stopped:
            try:
                processed = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("style long-term loop failed")
                processed = False
            if self.stopped or self.wakeup is None:
                return
            if processed:
                await asyncio.sleep(0)
                self.wakeup.set()
                continue
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=30.0)
            except asyncio.TimeoutError:
                pass
            self.wakeup.clear()

    async def run_once(self) -> bool:
        if self.store is None or not self.settings.api_ready:
            return False
        await asyncio.to_thread(self.store.reconcile)
        status = await asyncio.to_thread(self.store.status)
        high, change_id = status["high"], status["change_id"]
        await asyncio.to_thread(self.store.finish_disabled_period, high)
        scope = await asyncio.to_thread(
            self.store.initialize_learning_scope,
            high,
            change_id,
            backfill_enabled=self.settings.backfill_enabled,
            now=self._now().timestamp(),
        )
        await asyncio.to_thread(self.store.ensure_learning_streams)
        if status["paused"]:
            return False

        recall_job = await asyncio.to_thread(self.store.claim_learning_job_kind, "recall")
        if recall_job is not None:
            await review_recalled_job(self.store, self.history, self.client, recall_job)
            return True

        if scope["backfill_state"] == "pending":
            if not self.settings.backfill_enabled:
                await asyncio.to_thread(self.store.stop_learning_backfill)
                return False
            completed = await self._run_backfill(scope)
            if not completed:
                return False
            return True

        now = self._now()
        for kind in ("daily", "weekly", "monthly"):
            period_keys = await asyncio.to_thread(self._period_keys, kind, now, scope)
            if not period_keys:
                continue
            period_key = period_keys[0]
            end_day = date.fromisoformat(period_key)
            start, end = period_window(kind, end_day, tz=now.tzinfo)
            sample_stream = {
                "weekly": "weekly_sample",
                "monthly": "monthly_review",
            }.get(kind)
            existing = await asyncio.to_thread(
                self.store.ensure_learning_run,
                kind=kind, period_key=period_key, high=high,
                change_id=change_id, window_start=start, window_end=end, prompt_version="observe-v2",
            )
            high = int(existing["high"])
            if existing["state"] == "done":
                # 旧库可能在完成 run 和写入上次成功周期之间停机。
                streams = ("observe",) if kind == "daily" else (kind, sample_stream)
                with self.store._transaction(True):
                    for stream in streams:
                        self.store.update_learning_progress(stream, completed=high, discovered=high, target_high=high,
                                                            state="done", last_success_period=period_key)
                return True
            sample_run = None
            if sample_stream is not None:
                await asyncio.to_thread(
                    self.store.ensure_learning_progress_stream,
                    sample_stream,
                    target_high=high,
                )
                sample_run = await asyncio.to_thread(
                    self.store.ensure_learning_run,
                    kind=sample_stream, period_key=period_key, high=high,
                    change_id=change_id, window_start=start, window_end=end,
                    prompt_version="observe-v2",
                    random_seed=SAMPLE_SEED if sample_stream == "weekly_sample" else None,
                )
                if sample_run["state"] != "done":
                    sample_result = await observe_period_paged(
                        self.store, self.history, self.client, kind=sample_stream,
                        period_key=period_key, start=start, end=end, high=high,
                        change_id=change_id, stream=sample_stream,
                        batch=f"{kind}-sample:{period_key}", exclude_streams=(),
                    )
                    if sample_result.get("pending"):
                        return False
            if kind == "daily":
                result = await observe_period_paged(
                    self.store, self.history, self.client, kind=kind, period_key=period_key,
                    start=start, end=end, high=high, change_id=change_id,
                    stream="observe", batch=f"daily:{period_key}",
                )
                if result.get("pending"):
                    return False
            else:
                result = await induce_period(
                    self.store, self.history, self.client, period_key=period_key,
                    start=start, end=end, high=high, change_id=change_id,
                    mode=kind, batch=f"{kind}:{period_key}",
                    observation_ids=None,
                )
                if result.get("pending"):
                    return False
                source_result = await check_sources_period(
                    self.store, self.history, self.client, period_key=period_key,
                    start=start, end=end, high=high, change_id=change_id,
                    finding_run_id=result["run"], batch=f"{kind}:{period_key}", mode=kind,
                )
                if source_result.get("pending"):
                    return False
                revised = await revise_period(
                    self.store, self.history, self.client, mode=kind, period_key=period_key,
                    start=start, end=end, high=high, change_id=change_id,
                    finding_run_id=result.get("run"), batch=f"{kind}:{period_key}",
                    review_observation_run_id=(
                        sample_run["id"] if kind == "monthly" and sample_run else None
                    ),
                )
                if revised.get("pending"):
                    return False
                with self.store._transaction(True):
                    self.store.update_learning_run(existing["id"], state="done", cursor=str(high), coverage=json.dumps(
                        {"findings": result.get("findings", 0), "changed": revised.get("changed", 0)}
                    ))
                    for stream in (kind, sample_stream):
                        self.store.update_learning_progress(stream, completed=high, discovered=high, target_high=high,
                                                            state="done", last_success_period=period_key)
            return True
        return False

    async def _run_backfill(self, scope):
        high = int(scope["started_high"])
        # 首次范围只由 seq<=H0 限定，无日期的旧发言同样属于回填。
        start = end = None
        period_key = f"generation-{scope['generation']}-initial"
        result = await observe_period_paged(
            self.store, self.history, self.client, kind="backfill", period_key=period_key,
            start=start, end=end, high=high, change_id=int(scope["started_change"]),
            stream="backfill", batch=period_key,
        )
        if result.get("pending"):
            return False
        induced = await induce_period(
            self.store, self.history, self.client, period_key=period_key,
            start=start, end=end, high=high, change_id=int(scope["started_change"]),
            mode="initial", batch=period_key,
        )
        if induced.get("pending"):
            return False
        source_result = await check_sources_period(
            self.store, self.history, self.client, period_key=period_key,
            start=start, end=end, high=high, change_id=int(scope["started_change"]),
            finding_run_id=induced["run"], batch=period_key, mode="initial",
        )
        if source_result.get("pending"):
            return False
        revised = await revise_period(
            self.store, self.history, self.client, mode="initial", period_key=period_key,
            start=start, end=end, high=high, change_id=int(scope["started_change"]),
            finding_run_id=induced.get("run"), batch=period_key,
        )
        if revised.get("pending"):
            return False
        # 回填没有处理 H0 之后的来讯。日历从首次建范围的日期接续，
        # 不能把停机/重启之间的自然日标成已完成。
        with self.store._transaction(True) as meta:
            if meta["generation"] != scope["generation"]:
                return False
            now = time.time()
            self.store.update_learning_run(induced["run"], state="done", cursor=str(high), coverage=json.dumps(
                {"findings": induced["findings"], "changed": revised["changed"]}
            ))
            self.store.db.execute("UPDATE learning_scope SET backfill_state='done',updated=? WHERE generation=?",
                                  (now, scope["generation"]))
            self.store.update_learning_progress("backfill", discovered=high, completed=high, target_high=high,
                                                state="done", last_success_period=period_key, now=now)
            start_day = datetime.fromtimestamp(scope["started_at"], self._now().tzinfo).date().isoformat()
            self.store.db.execute(
                """UPDATE learning_progress SET state='done',last_success_period=?,updated=? WHERE generation=?
                   AND stream IN ('observe','weekly','monthly') AND last_success_period IS NULL""",
                (start_day, now, scope["generation"]),
            )
        log_style_event("backfill", progress=high, observations=result["observations"])
        return True

