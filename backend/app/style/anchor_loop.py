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

"""独立于在线回合的锚定整理与核验。"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time

from ..logging_utils import log_style_event
from .anchors import SourceUnavailable, build_material, commit_result, validate_proposal, validate_verdict
from .client import StyleClient
from .feedback import ProposalError
from .prompts import ANCHOR_CURATE_SYSTEM, ANCHOR_VERIFY_SYSTEM, anchor_curate_user, anchor_verify_user

logger = logging.getLogger(__name__)


async def _storage_call(func, *args):
    """停服前等待短事务退出，防止线程仍持有即将关闭的连接。"""
    task = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class AnchorWorker:
    def __init__(self, store, history, settings, *, client=None):
        self.store = store
        self.history = history
        self.settings = settings
        self.client = client or StyleClient(settings)
        self.event = asyncio.Event()
        self.loop = None
        self.task = None

    def start(self):
        self.loop = asyncio.get_running_loop()
        self.task = self.loop.create_task(self._run())

    def wake(self):
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.event.set)

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def _run(self):
        while True:
            self.event.clear()
            try:
                if await self.run_once():
                    continue
            except (ValueError, OSError, sqlite3.Error, TypeError) as exc:
                logger.warning("锚定任务暂不可用：%s", type(exc).__name__)
            try:
                await asyncio.wait_for(self.event.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass

    async def run_once(self):
        if not self.settings.api_ready:
            return False
        claiming = asyncio.create_task(asyncio.to_thread(self.store.anchors.claim))
        try:
            job = await asyncio.shield(claiming)
        except asyncio.CancelledError:
            # 停机也可能恰逢 SQLite 领取成功，必须取回并归还凭据。
            (claimed,) = await asyncio.gather(claiming, return_exceptions=True)
            if isinstance(claimed, dict):
                await _storage_call(self.store.anchors.release_claim, claimed)
            raise
        if job is None:
            return False
        started = time.time()
        try:
            version = await self._process(job)
        except asyncio.CancelledError:
            await _storage_call(self.store.anchors.release_claim, job)
            raise
        except (SourceUnavailable, ProposalError):
            await _storage_call(self.store.anchors.source_unavailable, job)
        except (ValueError, OSError, sqlite3.Error, TypeError, KeyError) as exc:
            await _storage_call(self.store.anchors.fail, job, "source_conflict")
            log_style_event("anchor_job", started=started, error=exc, batch=f"a{job['id']}")
        else:
            if version is not None:
                log_style_event("anchor_job", started=started, batch=f"a{job['id']}-{job['attempts']}", anchor_version=version)
        return True

    async def _process(self, job):
        material, boundary, refs = await _storage_call(build_material, self.store, self.history, job)
        batch = f"a{job['id']}-{job['attempts']}"
        result = await self.client.complete(
            task="anchor_curate", system=ANCHOR_CURATE_SYSTEM, user=anchor_curate_user(material), max_tokens=3072,
            batch=batch, validate=lambda parsed: validate_proposal(parsed, material),
        )
        if not result.ok:
            await _storage_call(self.store.anchors.fail, job, result.status.value)
            log_style_event("anchor_job", error=result.status.value, batch=batch, reason=result.status.value)
            return
        proposal = result.value
        validate_proposal(proposal, material)
        await _storage_call(self.store.check_source_change, boundary["change_id"])
        checked = await self.client.complete(
            task="anchor_verify", system=ANCHOR_VERIFY_SYSTEM, user=anchor_verify_user(material, proposal), max_tokens=1536,
            batch=batch, validate=validate_verdict,
        )
        if not checked.ok:
            await _storage_call(self.store.anchors.fail, job, checked.status.value)
            log_style_event("anchor_job", error=checked.status.value, batch=batch, reason=checked.status.value)
            return
        validate_verdict(checked.value)
        return await _storage_call(commit_result, self.store, job, material, boundary, refs, proposal, checked.value)
