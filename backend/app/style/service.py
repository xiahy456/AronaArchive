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

"""共享只读快照；无法确认安全时继续使用基础人格。"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from ..logging_utils import log_style_event
from ..stance.stance_schema import STAGES
from .schema import EMPTY, PlannerSnapshot, StyleSnapshot
from .store import StyleStore

logger = logging.getLogger(__name__)
ERRORS = (OSError, ValueError, sqlite3.Error, TypeError)


class StyleService:
    def __init__(self, store: StyleStore | None = None, *, enabled=True, settings=None):
        self.store = store
        self.enabled = enabled
        self.settings = settings
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="style") if store else None
        self.pending = None
        self.lock = threading.Lock()
        self.history = None
        self.dirty = threading.Event()
        self.closed = False
        self.learner = None
        self.long_term = None
        self.anchor_worker = None
        self.anchors_ready = False
        self.stage = ""
        self.stage_epoch = 0

    @classmethod
    def open(cls, config, history, *, auto_create=False):
        settings = config.style
        if settings.enabled and settings.missing:
            logger.warning("Style 独立 API 未就绪：%s；保留已有资料，待处理不记作成功", ", ".join(settings.missing))
        path = config.style_abs_path
        owner = path.with_name("style-owner.json")
        parameters = dict(account=config.napcat.user_qq_id, db_id=history.db_id)
        try:
            if not path.exists() and not owner.exists():
                if not auto_create:
                    return cls(enabled=settings.enabled, settings=settings)
                try:
                    store = StyleStore(path, config.dialogue_abs_path, create=True, **parameters)
                except FileExistsError:
                    store = cls._open_existing(path, config.dialogue_abs_path, parameters)
            else:
                store = cls._open_existing(path, config.dialogue_abs_path, parameters)
        except ERRORS as exc:
            logger.warning("Style 资料不可用，保留原库并停用注入：%s", type(exc).__name__)
            return cls(enabled=False, settings=settings)
        service = cls(store, enabled=settings.enabled, settings=settings)
        service.history = history
        history.on_history_change = service.notify
        if auto_create and not settings.enabled and store:
            try:
                store.initialize_learning_scope(
                    history.high_water, history.changes, backfill_enabled=False
                )
                store.initialize_live_start(history.high_water, backfill_enabled=False)
                store.mark_disabled_period(history.high_water)
            except ERRORS as exc:
                logger.warning("Style 关闭区间记录失败：%s", type(exc).__name__)
        service.snapshot()
        return service

    @staticmethod
    def _open_existing(path, dialogue, parameters):
        # 并发建库时等候另一进程完成绑定；绝不覆盖半成品。
        for _ in range(4):
            try:
                return StyleStore(path, dialogue, **parameters)
            except (FileNotFoundError, json.JSONDecodeError):
                if not path.is_file():
                    raise
                time.sleep(0.05)
        return StyleStore(path, dialogue, **parameters)

    async def start(self):
        """在日志就绪后显式启动独立后台学习。旧测试构造不调用此入口。"""
        if self.learner is not None or self.store is None or self.history is None or self.settings is None:
            return
        if not self.enabled:
            return
        from .loop import StyleLearner

        self.learner = StyleLearner(self.store, self.history, self.settings)
        self.history.on_dialogue_commit = self.notify_learning
        try:
            await self.learner.start()
            from .long_term_loop import StyleLongTermWorker

            self.long_term = StyleLongTermWorker(self.store, self.history, self.settings)
            await self.long_term.start()
            if self.anchors_ready:
                from .anchor_loop import AnchorWorker

                self.anchor_worker = AnchorWorker(self.store, self.history, self.settings)
                self.anchor_worker.start()
            self.learner.wake()
        except BaseException:
            await self.stop()
            raise

    async def stop(self):
        if self.history is not None:
            self.history.on_dialogue_commit = None
        if self.anchor_worker is not None:
            await self.anchor_worker.stop()
            self.anchor_worker = None
        if self.learner is not None:
            await self.learner.stop()
            self.learner = None
        if self.long_term is not None:
            await self.long_term.stop()
            self.long_term = None

    def notify_learning(self):
        if self.learner is not None:
            self.learner.wake()
        if self.long_term is not None:
            self.long_term.wake()
        if self.anchor_worker is not None:
            self.anchor_worker.wake()

    def close(self):
        if self.worker:
            with self.lock:
                self.closed = True
            if self.history:
                self.history.on_history_change = None
                self.history.on_dialogue_commit = None
            self.worker.shutdown(wait=True)
            if self.store:
                self.store.close()

    def notify(self):
        # 对话提交线程只投递通知；批次重叠时合并，消费进度始终以 SQLite 为准。
        with self.lock:
            if self.closed or not self.worker:
                return
            self.dirty.set()
            if self.pending is None:
                self.pending = self.worker.submit(self._drain)

    def _drain(self):
        while True:
            self.dirty.clear()
            try:
                self.store.reconcile()
            except ERRORS as exc:
                log_style_event("reconcile", error=exc)
                logger.warning("Style 后台核对失败，下次读取将重试：%s", type(exc).__name__)
            with self.lock:
                if not self.dirty.is_set():
                    self.pending = None
                    return

    def snapshot(self) -> StyleSnapshot:
        if not self.store:
            return EMPTY
        start = time.time()
        try:
            if not self.store.reconcile(pages=1):
                logger.warning("Style 正在核对历史删除，暂时停用注入")
                self.notify()
                return EMPTY
            if not self.enabled:
                return EMPTY
            snap = self.store.snapshot()
            log_style_event(
                "snapshot", started=start, version=snap.version, habits=len(snap.contents), chars=len(snap.block)
            )
            return snap
        except ERRORS as exc:
            log_style_event("snapshot", started=start, error=exc)
            logger.warning("Style 核验失败，保留原库并回到基础人格：%s", type(exc).__name__)
            return EMPTY

    async def read(self):
        return await asyncio.to_thread(self.snapshot) if self.store else EMPTY

    def set_stage(self, stage):
        if stage != self.stage:
            self.stage = stage
            self.stage_epoch += 1
            if self.anchor_worker:
                self.anchor_worker.wake()

    async def initialize_anchors(self, stage):
        self.anchors_ready = False
        if not self.store or not self.enabled:
            return
        from ..stance.overlay_loader import read_seed_anchors

        self.set_stage(stage)
        started = time.time()
        try:
            if stage not in STAGES:
                raise ValueError("缺少可信的已提交关系")
            result = await asyncio.to_thread(self.store.initialize_anchors, stage, read_seed_anchors)
            if result is None:
                log_style_event("anchor_init", started=started, outcome="already_used", stage=stage)
            else:
                version, count = result
                log_style_event("anchor_init", started=started, outcome="seeded", stage=stage,
                                anchor_version=version, anchors=count)
            self.anchors_ready = True
            self.notify_learning()
        except ERRORS as exc:
            log_style_event("anchor_init", started=started, error=exc, stage=stage)
            logger.warning("语气锚定未就绪，本次启动仅使用习惯：%s", type(exc).__name__)

    def _planner_snapshot(self, stage):
        if not self.store.reconcile(pages=1):
            self.notify()
            return PlannerSnapshot()
        return self.store.planner_snapshot(stage)

    async def read_for_planner(self, stage):
        if not self.anchors_ready or not self.enabled or not self.store:
            return PlannerSnapshot(await self.read())
        if stage != self.stage:
            return PlannerSnapshot(await self.read())
        epoch = self.stage_epoch
        try:
            result = await asyncio.to_thread(self._planner_snapshot, stage)
            if epoch != self.stage_epoch:
                return PlannerSnapshot(result.habits)
            if result.anchors.guard:
                return replace(result, stage_epoch=epoch)
            return result
        except ERRORS as exc:
            log_style_event("anchor_snapshot", error=exc)
            return PlannerSnapshot(await self.read())

    async def valid(self, guard):
        if not guard:
            return True
        try:
            if guard.startswith("anchors:"):
                guard, _, epoch = guard.rpartition(":")
                if epoch != str(self.stage_epoch):
                    return False
                if not (self.enabled and self.anchors_ready and self.store):
                    return False
                current = await asyncio.to_thread(self.store.valid, guard)
                return current and self.enabled and self.anchors_ready and epoch == str(self.stage_epoch)
            return bool(self.enabled and self.store and await asyncio.to_thread(self.store.valid, guard))
        except ERRORS as exc:
            logger.warning("Style 无法确认在途版本有效：%s", type(exc).__name__)
            return False
