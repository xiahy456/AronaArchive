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

"""明确反馈的后台消费与原子发布。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from ..logging_utils import log_style_event
from .client import STYLE_EXTRACT_MAX_TOKENS, StyleCallStatus, StyleClient
from .feedback import (
    ProposalError,
    build_feedback_material,
    proposal_for_verify,
    validate_proposal,
    validate_verify,
)
from .prompts import FEEDBACK_SYSTEM, VERIFY_SYSTEM, feedback_user, verify_user
from .schema import Change, ChangeSet, EvidenceRef

logger = logging.getLogger(__name__)


class StyleLearner:
    def __init__(self, store, history, settings, *, client: StyleClient | None = None):
        self.store = store
        self.history = history
        self.settings = settings
        self.client = client or StyleClient(settings)
        self.task: asyncio.Task | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.wakeup: asyncio.Event | None = None
        self.stopped = False

    def _high_water(self) -> int:
        value = self.history.high_water
        return int(value() if callable(value) else value)

    async def start(self):
        if self.task is not None:
            return
        await asyncio.to_thread(self.store.reconcile)
        boundary = await asyncio.to_thread(self.store.status)
        high, change_id = boundary["high"], boundary["change_id"]
        await asyncio.to_thread(
            self.store.initialize_learning_scope,
            high,
            change_id,
            backfill_enabled=self.settings.backfill_enabled,
        )
        await asyncio.to_thread(
            self.store.initialize_live_start, high, backfill_enabled=self.settings.backfill_enabled
        )
        await asyncio.to_thread(self.store.finish_disabled_period, high)
        await asyncio.to_thread(self.store.recover_feedback_jobs)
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
                logger.exception("style feedback loop failed")
                processed = False
            if self.stopped or self.wakeup is None:
                return
            if processed:
                # 持续补做已就绪批次，但要给前台让出事件循环。
                await asyncio.sleep(0)
                self.wakeup.set()
                continue
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                pass
            self.wakeup.clear()

    async def run_once(self) -> bool:
        if self.store is None:
            return False
        await asyncio.to_thread(self.store.reconcile)
        high = await asyncio.to_thread(self._high_water)
        scope = await asyncio.to_thread(self.store.learning_scope)
        if scope and scope["backfill_state"] == "pending" and not self.settings.backfill_enabled:
            scope = await asyncio.to_thread(self.store.stop_learning_backfill)
        if scope and scope["backfill_state"] in {"pending", "done"} and self.settings.backfill_enabled:
            for _ in range(10):
                more, _added = await asyncio.to_thread(self.store.discover_backfill_feedback, limit=200)
                if not more:
                    break
        await asyncio.to_thread(self.store.initialize_live_start, high,
                                backfill_enabled=self.settings.backfill_enabled)
        for _ in range(10):
            more, _added = await asyncio.to_thread(self.store.discover_feedback, high, limit=200)
            if not more:
                break
        if not self.settings.api_ready:
            return False
        m = await asyncio.to_thread(self.store.status)
        if m["paused"]:
            return False
        await asyncio.to_thread(self.store.queue_feedback_jobs, high)
        job = await asyncio.to_thread(self.store.claim_feedback_job)
        if job is None:
            return False
        await self.process_job(job)
        return True

    async def run_until_idle(self, *, max_jobs: int = 50) -> int:
        count = 0
        while count < max_jobs:
            if not await self.run_once():
                break
            count += 1
        return count

    async def process_job(self, job: dict[str, Any]):
        job_id = int(job["id"])
        batch_id = f"f{job_id}-{int(job.get('attempts') or 1)}"
        try:
            inputs = await asyncio.to_thread(self.store.feedback_inputs_for_job, job_id)
            inputs = [row for row in inputs if row.get("state") == "pending" and row.get("job_id") == job_id]
            if not inputs:
                await asyncio.to_thread(self.store.complete_feedback_noop, job_id, "skipped", code="source_changed")
                return
            material = await asyncio.to_thread(
                build_feedback_material, self.store, self.history, inputs=inputs, job_id=job_id
            )
            if material["generation"] != int(job["generation"]):
                await asyncio.to_thread(self.store.complete_feedback_noop, job_id, "skipped", code="stale_generation")
                return
            system = FEEDBACK_SYSTEM
            user = feedback_user(
                base_version=material["base_version"],
                targets=material["targets"],
                messages=material["messages"],
                habits=material["habits"],
                decisions=material["decisions"],
                review=None,
            )
            result = await self.client.complete(
                task="explicit_feedback",
                system=system,
                user=user,
                max_tokens=STYLE_EXTRACT_MAX_TOKENS,
                batch=batch_id,
                validate=lambda parsed: validate_proposal(parsed, material),
            )
            if not result.ok:
                code = "invalid_proposal" if result.status in {
                    StyleCallStatus.VALIDATION_FAILED,
                    StyleCallStatus.INVALID_BUSINESS_JSON,
                    StyleCallStatus.INVALID_BUSINESS_OBJECT,
                } else result.status.value
                await self._failed(job_id, code, permanent=result.status in {
                    StyleCallStatus.DISABLED,
                    StyleCallStatus.MISSING_CONFIG,
                })
                return
            resolved = validate_proposal(result.value, material)
            if not resolved["changes"] and not resolved["candidates"]:
                await asyncio.to_thread(self.store.complete_feedback_noop, job_id, "no_change", source_change=material["change_id"])
                return
            await asyncio.to_thread(self.store.check_source_change, material["change_id"])
            extra_system = ""
            proposal = proposal_for_verify(resolved)
            verify_payload = verify_user(
                base_version=material["base_version"],
                targets=material["targets"],
                messages=material["messages"],
                habits=material["habits"],
                decisions=material["decisions"],
                review=None,
                proposal=proposal,
                migration=None,
            )
            checked = await self.client.complete(
                task="explicit_verify",
                system=VERIFY_SYSTEM + extra_system,
                user=verify_payload,
                max_tokens=1024,
                batch=batch_id,
                validate=lambda parsed: validate_verify(parsed, change_count=len(resolved["changes"])),
            )
            if not checked.ok:
                code = "invalid_verify" if checked.status in {
                    StyleCallStatus.VALIDATION_FAILED,
                    StyleCallStatus.INVALID_BUSINESS_JSON,
                    StyleCallStatus.INVALID_BUSINESS_OBJECT,
                } else checked.status.value
                await self._failed(job_id, code, permanent=False)
                return
            decision = validate_verify(checked.value, change_count=len(resolved["changes"]))
            if not decision["accepted"]:
                await asyncio.to_thread(
                    self.store.complete_feedback_noop, job_id, "rejected", code=decision["code"]
                )
                log_style_event("feedback", started=time.time(), batch=batch_id, outcome="rejected")
                return
            if not resolved["changes"]:
                candidates = [self._candidate_payload(c) for c in resolved["candidates"]]
                await asyncio.to_thread(
                    self.store.complete_feedback_noop, job_id, "candidate", candidates=candidates,
                    source_change=material["change_id"],
                )
                return
            await self._publish(job, material, resolved, decision["summaries"], batch_id)
        except asyncio.CancelledError:
            raise
        except ProposalError as exc:
            # 结构或证据在提交前已失效：保留原版，记录拒绝原因。
            try:
                await asyncio.to_thread(
                    self.store.complete_feedback_noop, job_id, "rejected", code=f"invalid_{exc.code[:32]}"
                )
            except Exception:
                logger.exception("style feedback reject bookkeeping failed job=%s", job_id)
        except Exception:
            logger.exception("style feedback job failed job=%s", job_id)
            try:
                await asyncio.to_thread(self.store.fail_feedback_job, job_id, "internal_error")
            except Exception:
                logger.exception("style feedback failure bookkeeping failed job=%s", job_id)

    async def _failed(self, job_id: int, code: str, *, permanent: bool):
        safe = "".join(ch for ch in str(code or "failed") if ch.isalnum() or ch == "_")[:40] or "failed"
        if permanent:
            # 配置未就绪不是任务失败；保留待处理，稍后检查配置变化需重启。
            await asyncio.to_thread(self.store.fail_feedback_job, job_id, safe, now=time.time() + 900)
        else:
            await asyncio.to_thread(self.store.fail_feedback_job, job_id, safe)

    def _retain_refs(self, retain_item: dict[str, Any]) -> list[EvidenceRef]:
        habit_id = int(retain_item["id"])
        revision = int(retain_item["revision"])
        wanted = {(int(r["seq"]), int(r["revision"])) for r in retain_item["refs"]}
        found = set()
        refs = []
        with self.store._transaction():
            for row in self.store.db.execute(
                """SELECT seq,source_revision,message_id FROM evidence_refs
                   WHERE habit_id=? AND revision=? AND invalid IS NULL""",
                (habit_id, revision),
            ):
                key = (int(row["seq"]), int(row["source_revision"]))
                if key in wanted:
                    found.add(key)
                    refs.append(
                        EvidenceRef(self.store.db_id, int(row["seq"]), int(row["source_revision"]),
                                    str(row["message_id"] or ""))
                    )
        if found != wanted:
            raise ProposalError("retain")
        return refs

    @staticmethod
    def _candidate_payload(candidate: dict[str, Any]) -> dict[str, Any]:
        return {
            "kind": candidate["kind"],
            "use": candidate["use"],
            "evidence": [
                {
                    "seq": e["seq"],
                    "revision": e["revision"],
                    "part": e["part"],
                    "kind": e["kind"],
                    "for_seq": e["for_seq"],
                    "start": e["start_offset"],
                    "end": e["end_offset"],
                }
                for e in candidate["evidence"]
            ],
            "status": "candidate",
        }

    async def _publish(self, job, material, resolved, summaries, batch_id):
        changes = []
        add_index = 0
        links = []
        decision_items = []
        change_refs = []
        for index, item in enumerate(resolved["changes"]):
            evidence_refs = []
            seen_refs = set()
            for ev in item["evidence"]:
                if ev["kind"] != "support":
                    continue
                ref = EvidenceRef(
                    self.store.db_id, ev["seq"], ev["revision"], ev["message_id"] or "", opposing=False
                )
                if (ref.seq, ref.revision, ref.message_id) not in seen_refs:
                    seen_refs.add((ref.seq, ref.revision, ref.message_id))
                    evidence_refs.append(ref)
            for retain in item["retain"]:
                for ref in self._retain_refs(retain):
                    if (ref.seq, ref.revision, ref.message_id) not in seen_refs:
                        seen_refs.add((ref.seq, ref.revision, ref.message_id))
                        evidence_refs.append(ref)
            op_map = {"add": "add", "update": "edit", "disable": "disable", "merge": "merge"}
            summary_flag = False if item["op"] == "disable" else bool(summaries[index] if summaries else False)
            explicit_seq = max(ev["seq"] for ev in item["evidence"] if ev["kind"] == "support")
            changes.append(
                Change(
                    op=op_map[item["op"]],
                    target_id=item["target_id"],
                    content=item["content"],
                    source="explicit",
                    status="active",
                    evidence=tuple(evidence_refs),
                    merged_ids=tuple(item["merged_ids"]),
                    summary=summary_flag,
                    explicit_seq=explicit_seq,
                )
            )
            new_idx = add_index if item["target_id"] is None else None
            if new_idx is not None:
                add_index += 1
            for ev in item["evidence"]:
                links.append(
                    {
                        "habit_id": item["target_id"],
                        "new_index": new_idx,
                        "seq": ev["seq"],
                        "source_revision": ev["revision"],
                        "part_index": ev["part_index"],
                        "purpose": ev["kind"],
                        "start_offset": ev["start_offset"],
                        "end_offset": ev["end_offset"],
                        "role": ev["role"],
                        "message_id": ev["message_id"],
                    }
                )
            source_seqs = sorted({ev["seq"] for ev in item["evidence"] if ev["kind"] in {"support", "object"}})
            decision_items.append(
                {
                    "habit_id": item["target_id"],
                    "new_index": new_idx,
                    "op": item["op"],
                    "source_seqs": source_seqs,
                    "superseded_by": item["merged_ids"],
                    "through_seq": explicit_seq,
                }
            )
            change_refs.append((item, new_idx, source_seqs, explicit_seq))
        decision_high = max(
            [ev["seq"] for item in resolved["changes"] for ev in item["evidence"] if ev["kind"] == "support"] or [0]
        )
        for entry, new_idx, source_seqs, explicit_seq in change_refs:
            for merged in entry["merged_ids"]:
                decision_items.append(
                    {
                        "habit_id": merged,
                        "op": "disable",
                        "source_seqs": source_seqs,
                        "superseded_by": None if entry["target_id"] is None else [entry["target_id"]],
                        "new_target_index": new_idx,
                        "through_seq": explicit_seq,
                    }
                )
        candidates = [self._candidate_payload(c) for c in resolved["candidates"]]
        decision_payload = [dict(item, habit_id=item.get("habit_id")) for item in decision_items]
        batch = ChangeSet(
            base_version=material["base_version"],
            generation=material["generation"],
            reason=f"自动明确反馈 #{int(job['id'])}",
            changes=tuple(changes),
            automatic=True,
            operation_id=f"fb:{material['generation']}:{int(job['id'])}",
            decision_high=decision_high,
        )
        await asyncio.to_thread(
            self.store.commit_feedback,
            int(job["id"]),
            batch,
            links=links,
            candidates=candidates,
            decisions=decision_payload,
            source_change=material["change_id"],
        )
        log_style_event(
            "feedback", started=time.time(), batch=batch_id, changed=len(changes), version=material["base_version"] + 1
        )
