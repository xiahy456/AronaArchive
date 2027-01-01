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

"""QQ turns: buffer, draft after a short quiet, send draft items after a longer quiet."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Any

from ..channel import METHOD_MESSAGE, QQ_SESSION_ID
from ..draft import stored_content
from ..image_input import image_payload_from_napcat_file
from ..logging_utils import begin_trace, format_interactive_log, reset_trace
from ..orchestrator import ChatPlan
from ..planner.prompts import TurnContext
from ..proactive.goal import wants_goal_mute
from ..protocol import msg_chat_response
from .protocol import QqFileImage, QqUrlImage
from .turn import QqPiece, QqTurn
from .link import SegmentRecorder, SendOutcome

logger = logging.getLogger(__name__)

_INTERRUPT_KINDS = frozenset({"interact", "computer_use"})
_DESKTOP_KINDS = frozenset({"chat", "welcome"})
_UNSPOKEN = frozenset({"silence", "refuse", "failed", "empty"})


def _begin_memory_turn(orchestrator: Any, session_id: str) -> int:
    begin = getattr(orchestrator, "begin_dialogue_turn", None)
    if begin is None:
        return 0
    try:
        return int(begin(session_id) or 0)
    except Exception:
        logger.exception("qq begin dialogue turn failed session=%s", session_id)
        return 0


def _abandon_memory_turn(orchestrator: Any, turn_id: int, reason: str) -> None:
    if not turn_id:
        return
    abandon = getattr(orchestrator, "abandon_dialogue_turn", None)
    if abandon is None:
        return
    try:
        abandon(turn_id, reason)
    except Exception:
        logger.exception("qq abandon dialogue turn failed turn=%s", turn_id)


class QqPipeline:
    """One live round. New messages extend it instead of starting a parallel send."""

    def __init__(
        self,
        state: Any,
        napcat_config: Any = None,
        *,
        generate_sec: float | None = None,
        deliver_sec: float | None = None,
    ) -> None:
        self.state = state
        cfg = napcat_config
        if generate_sec is None:
            generate_sec = getattr(cfg, "idle_generate_sec", 4.0)
        if deliver_sec is None:
            deliver_sec = getattr(cfg, "idle_deliver_sec", 16.0)
        self._generate_sec = max(0.0, float(generate_sec))
        self._deliver_sec = max(self._generate_sec, float(deliver_sec))
        self._turn = QqTurn()
        self._lock = asyncio.Lock()
        self._changed = asyncio.Event()
        self._interrupt = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._revision = 0
        self._last_input_at = 0.0
        self._busy = False
        self._noted = False

    async def push(
        self,
        text: str,
        images: Any = None,
        *,
        message_id: str = "",
    ) -> None:
        cleaned = (text or "").strip()
        refs = tuple(images or ())
        if not cleaned and not refs:
            return
        orch = getattr(self.state, "orchestrator", None)
        dialogue_turn = _begin_memory_turn(orch, QQ_SESSION_ID) if orch is not None else 0
        mid = str(message_id or "").strip()
        self._interrupt.set()
        note = False
        previous_turn = 0
        async with self._lock:
            if self._turn.record is None:
                self._turn.record = orch.conversations.new_round()
            try:
                seq = await orch.conversations.record(
                    self._turn.record, QQ_SESSION_ID, "user", cleaned or "（图片）", method=METHOD_MESSAGE,
                    qq_parts=[dict(message_id=mid, text=cleaned or "（图片）")])
            except BaseException:
                _abandon_memory_turn(orch, dialogue_turn, "qq_push_failed")
                self._discard_turn_locked('qq_push_failed')
                raise
            piece = QqPiece(cleaned, refs, mid, seq)
            note = not self._noted and not self._turn.inputs and not self._turn.sent
            if dialogue_turn:
                previous_turn = self._turn.dialogue_turn
                self._turn.dialogue_turn = dialogue_turn
            self._turn.inputs.append(piece)
            self._last_input_at = time.monotonic()
            self._revision += 1
            if note:
                self._noted = True
            self._ensure_loop_locked()
        if previous_turn and previous_turn != dialogue_turn:
            _abandon_memory_turn(orch, previous_turn, "new_qq_input")
        await self._interrupt_hands()
        self._touch_scheduler(cleaned, activity_only=True)
        if note and orch is not None and hasattr(orch, "note_teacher_spoke"):
            orch.note_teacher_spoke(cleaned)
        self._interrupt.set()
        self._changed.set()

    async def recall(self, message_id: str) -> None:
        mid = str(message_id or "").strip()
        if not mid:
            return
        drop_note = False
        dropped_turn = 0
        orch = self.state.orchestrator
        async with self._lock:
            if any(piece.message_id == mid for piece in self._turn.inputs):
                self._interrupt.set()
            seq = await orch.conversations.write(orch.conversations.recall, mid)
            if seq is None:
                return
            before = len(self._turn.inputs)
            self._turn.inputs = [
                piece for piece in self._turn.inputs if piece.seq != seq
            ]
            if len(self._turn.inputs) == before:
                removed = False
            else:
                removed = True
                self._turn.invalidated += 1
                self._turn.draft = None
                self._turn.draft_covers = 0
                self._turn.carry.clear()
                if not self._turn.inputs and not self._turn.sent:
                    dropped_turn = self._turn.dialogue_turn
                    if self._turn.record:
                        orch.conversations.finish_round(self._turn.record)
                    self._turn = QqTurn()
                    drop_note = self._noted
                    self._noted = False
                    self._release_busy_locked()
                elif not self._turn.inputs:
                    self._turn.draft = ChatPlan(session_id=QQ_SESSION_ID,user_text='',action='speak',
                                               method=METHOD_MESSAGE, inbound_method=METHOD_MESSAGE,
                                               dialogue_turn=self._turn.dialogue_turn)
            if removed:
                self._revision += 1
                self._changed.set()
                self._interrupt.set()
                self._ensure_loop_locked()
        if drop_note:
            self._drop_journal()
        orch = getattr(self.state, "orchestrator", None)
        _abandon_memory_turn(orch, dropped_turn, "qq_recall")

    def on_client_idle(self) -> None:
        """Desktop generation ended, or another channel took the mouth. Wake the loop."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._changed.set()

    def on_generation_idle(self) -> None:
        self.on_client_idle()

    async def close(self) -> None:
        self._interrupt.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        async with self._lock:
            self._discard_turn_locked('qq_closed')

    def _discard_turn_locked(self, reason):
        orch = self.state.orchestrator
        if self._turn.record:
            orch.conversations.finish_round(self._turn.record)
        _abandon_memory_turn(orch, self._turn.dialogue_turn, reason)
        self._turn = QqTurn()
        self._revision += 1
        self._noted = False
        self._release_busy_locked()
        self._changed.set()

    def _ensure_loop_locked(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._turn_loop())

    def _retry_stale_locked(self, turn, revision):
        if self._turn is not turn or self._revision != revision:
            return
        if turn.stale_retry_revision == revision:
            self._discard_turn_locked("stale_context")
            return
        turn.stale_retry_revision = revision
        turn.draft = None
        turn.draft_covers = 0
        turn.carry.clear()
        turn.style_guard = ""

    async def _turn_loop(self) -> None:
        try:
            while True:
                async with self._lock:
                    pending = self._turn.pending()
                    has_sent = bool(self._turn.sent)
                    current = self._turn.draft_current()
                    action = self._turn.draft.action if self._turn.draft is not None else ""
                    revision = self._revision
                    deadline_generate = self._last_input_at + self._generate_sec
                    deadline_deliver = self._last_input_at + self._deliver_sec
                if not pending and not has_sent and not current:
                    seen = revision
                    self._changed.clear()
                    if self._revision != seen:
                        continue
                    await self._changed.wait()
                    continue
                if not pending and (has_sent or current):
                    await self._finish(revision)
                    continue
                if self._blocked():
                    seen = revision
                    self._changed.clear()
                    if self._revision != seen:
                        continue
                    await self._changed.wait()
                    continue
                if pending and not current:
                    if not await self._wait_quiet(deadline_generate, revision):
                        continue
                    if self._blocked():
                        continue
                    async with self._lock:
                        if self._turn.draft_current() or not self._turn.pending():
                            continue
                        if self._revision != revision:
                            continue
                    await self._generate()
                    continue
                if current and action == "speak":
                    if time.monotonic() < deadline_deliver:
                        if not await self._wait_quiet(deadline_deliver, revision):
                            continue
                        if self._blocked():
                            continue
                        async with self._lock:
                            if not self._turn.draft_current():
                                continue
                            if self._turn.draft is None or self._turn.draft.action != action:
                                continue
                            if self._revision != revision:
                                continue
                    await self._deliver()
                    continue
                if current and action in _UNSPOKEN:
                    await self._finish(revision)
                    continue
                seen = self._revision
                self._changed.clear()
                if self._revision != seen:
                    continue
                await self._changed.wait()
        except asyncio.CancelledError:
            raise
        except Exception:
            # 传输可能已成功，禁止以旧草稿重发。释放占用，下一条输入另起轮次。
            logger.exception('QQ 轮次异常终止，请核对已发送段与对话库')
            async with self._lock:
                self._discard_turn_locked('qq_round_failed')
            reset_trace()

    async def _wait_quiet(self, deadline: float, revision: int) -> bool:
        """True when the quiet deadline passed without a newer inbound message."""
        while True:
            if self._blocked():
                return False
            if self._revision != revision:
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._revision == revision and not self._blocked()
            self._changed.clear()
            if self._revision != revision or self._blocked():
                return False
            try:
                await asyncio.wait_for(self._changed.wait(), remaining)
            except asyncio.TimeoutError:
                return self._revision == revision and not self._blocked()
            return False

    async def _generate(self) -> None:
        orch = getattr(self.state, "orchestrator", None)
        if orch is None or not hasattr(orch, "prepare_chat"):
            logger.info("qq generate skipped reason=no_orchestrator")
            return
        self._acquire_busy()
        async with self._lock:
            pieces = list(self._turn.inputs)
            current_turn = self._turn
            invalidated = self._turn.invalidated
            version = orch.conversations.changes
            sent = list(self._turn.sent)
            carry = self._carry_for_prompt_locked()
            guard = self._turn.style_guard
            covered = len(pieces)
            revision = self._revision
            dialogue_turn = self._turn.dialogue_turn
        texts = [piece.text.strip() for piece in pieces if piece.text.strip()]
        turn_text = "\n".join(texts)
        raw_images = [image for piece in pieces for image in piece.images]
        try:
            images = await self._resolve_images(raw_images)
        except Exception:
            logger.exception("qq image resolve failed")
            images = []
        if current_turn is not self._turn or invalidated != current_turn.invalidated:
            return
        if not turn_text and not images:
            # 只收到图片但取图失败，仍按真实输入结束轮次。
            if self._revision != revision:
                return
            current_turn.draft = ChatPlan(session_id=QQ_SESSION_ID, user_text="（图片）", action="failed",
                                          inbound_method=METHOD_MESSAGE, dialogue_turn=dialogue_turn)
            await self._finish(revision)
            return
        self._touch_scheduler(turn_text, activity_only=False)
        context = TurnContext(
            inputs=tuple(texts),
            sent=stored_content(sent, method=METHOD_MESSAGE),
            carry=carry,
            carry_guard=guard if carry else "",
        )
        request_json = json.dumps(
            {
                "type": "qq",
                "content": turn_text,
                "image_count": len(images),
                "message_ids": [piece.message_id for piece in pieces],
            },
            ensure_ascii=False,
        )
        begin_trace(request_json=request_json)
        prepare_kwargs: dict[str, Any] = {
            "session_id": QQ_SESSION_ID,
            "content": turn_text,
            "options": {},
            "qq_images": images,
            "inbound_method": METHOD_MESSAGE,
            "client_online": self._client_online(),
            "turn_context": context,
            "record": current_turn.record,
            "note_journal": False,
        }
        if dialogue_turn:
            prepare_kwargs["dialogue_turn"] = dialogue_turn
        try:
            plan = await orch.prepare_chat(**prepare_kwargs)
        except asyncio.CancelledError:
            _abandon_memory_turn(orch, dialogue_turn, "qq_generate_cancelled")
            reset_trace()
            raise
        except Exception as exc:
            logger.error("qq prepare failed reason=%s", type(exc).__name__)
            plan = ChatPlan(
                session_id=QQ_SESSION_ID,
                user_text=turn_text,
                action="failed",
                inbound_method=METHOD_MESSAGE,
                client_online=self._client_online(),
                dialogue_turn=dialogue_turn,
            )
        if plan.style_guard and not await orch.style.valid(plan.style_guard):
            async with self._lock:
                self._retry_stale_locked(current_turn, revision)
            reset_trace()
            return
        async with self._lock:
            if (current_turn is not self._turn or invalidated != self._turn.invalidated
                    or version != orch.conversations.changes):
                reset_trace()
                return
            same_inputs = len(self._turn.inputs) == covered and self._revision == revision
            if not same_inputs:
                if plan.action == "speak" and plan.items:
                    self._turn.carry = list(plan.items)
                    self._turn.draft_version = version
                    self._turn.style_guard = plan.style_guard
                self._turn.draft = None
                self._turn.draft_covers = 0
                logger.info("qq draft discarded reason=input_changed generation=%s", revision)
                return
            self._turn.draft = plan
            self._turn.style_guard = plan.style_guard
            self._turn.draft_version = version
            self._turn.draft_covers = covered
            self._turn.carry = []
            logger.info(
                "qq draft ready action=%s items=%d covers=%d",
                plan.action,
                len(plan.items),
                covered,
            )

    async def _deliver(self) -> None:
        async with self._lock:
            plan = self._turn.draft
            revision = self._revision
            turn = self._turn
            invalidated = turn.invalidated
        if plan is None or plan.action != "speak":
            return
        items = list(plan.items)
        if not items:
            await self._finish(revision)
            return
        self._interrupt.clear()
        if self._revision != revision or self._blocked():
            self._interrupt.set()
            return
        history = self.state.orchestrator.conversations
        style = getattr(self.state.orchestrator, "style", None)
        recorder = SegmentRecorder(history, turn.record, QQ_SESSION_ID, turn.draft_version, style, plan.style_guard)
        ready = await recorder.ready()
        if self._revision != revision or self._turn is not turn or self._blocked():
            return
        if turn.record.epoch != history.epoch:
            async with self._lock:
                if self._turn is turn:
                    self._discard_turn_locked('stale_context')
            return
        if not ready:
            async with self._lock:
                self._retry_stale_locked(turn, revision)
            return
        if plan.method == "direct":
            targets = self.state.hub.idle_sessions()
            spoken = ""
            if targets:
                sid, send = targets[0]

                def still_current():
                    return (self._turn is turn and self._revision == revision and recorder.active()
                            and not self._interrupt.is_set() and not self._blocked())

                try:
                    spoken = await self.state.orchestrator._deliver_spoken(
                        items=items, emotion=plan.emotion, method="direct", send=send, context_used=plan.context_used,
                        latency=plan.latency, on_life_action=None, client_online=True, emit_emotion=False,
                        record=turn.record, session_id=sid, style_guard=plan.style_guard, still_current=still_current)
                except (ConnectionError, RuntimeError):
                    logger.exception('QQ 转桌面未送达')
            outcome = SendOutcome(tuple(items) if spoken else (), (), bool(spoken))
        else:
            link = getattr(self.state, "napcat", None)
            if link is None or not getattr(link, "connected", False):
                await self._finish(revision)
                return
            outcome = await link.send_items(items, interrupt=self._interrupt, recorder=recorder)
        finish = False
        style_valid = (outcome.completed or not plan.style_guard
                       or (style is not None and await style.valid(plan.style_guard)))
        async with self._lock:
            if turn is not self._turn:
                return
            self._turn.sent.extend(outcome.sent)
            changed = self._revision != revision
            if not style_valid and not changed:
                self._retry_stale_locked(turn, revision)
                return
            # A new message (or an explicit interrupt) rewrites the unsent tail.
            # A hard send failure commits whatever already went out, so a dead
            # socket cannot spin generate/deliver forever.
            if outcome.interrupted or changed:
                self._turn.carry = (list(outcome.remainder) if style_valid
                                    and invalidated == turn.invalidated and recorder.active() else [])
                self._turn.draft = None
                self._turn.draft_covers = 0
                logger.info(
                    "qq deliver paused sent=%d remainder=%d interrupted=%s changed=%s",
                    len(outcome.sent),
                    len(outcome.remainder),
                    outcome.interrupted,
                    changed,
                )
            else:
                finish = True
        if finish:
            await self._finish(revision)

    async def _finish(self, revision: int) -> None:
        orch = getattr(self.state, "orchestrator", None)
        async with self._lock:
            if revision != self._revision:
                return
            plan = self._turn.draft
            if plan is not None and plan.action in _UNSPOKEN and plan.style_guard:
                if not await orch.style.valid(plan.style_guard):
                    self._retry_stale_locked(self._turn, revision)
                    reset_trace()
                    return
            pieces = list(self._turn.inputs)
            sent_items = list(self._turn.sent)
            noted = self._noted
            dialogue_turn = self._turn.dialogue_turn
            record = self._turn.record
            self._turn = QqTurn()
            self._noted = False
        if record:
            orch.conversations.finish_round(record)
        if plan is None:
            _abandon_memory_turn(orch, dialogue_turn, "qq_empty_finish")
            self._release_busy()
            if noted and not pieces:
                self._drop_journal()
            reset_trace()
            return
        spoken = stored_content(sent_items, method=plan.method or METHOD_MESSAGE)
        delivered = bool(spoken.strip())
        if delivered and plan.method != "direct":
            self._note_life_spoke()
        qq_parts = self._qq_parts(pieces)
        self._log_round(plan, spoken if delivered else "")
        turn = plan.dialogue_turn or dialogue_turn
        if orch is not None and hasattr(orch, "commit_chat"):
            commit_kwargs: dict[str, Any] = {
                "spoken": spoken if delivered else "",
                "delivered": delivered,
                "qq_parts": qq_parts,
                "recorded": True,
            }
            if turn:
                commit_kwargs["dialogue_turn"] = turn
            try:
                await orch.commit_chat(plan, **commit_kwargs)
            except Exception:
                _abandon_memory_turn(orch, turn, "qq_commit_failed")
                logger.exception("qq commit failed")
        else:
            _abandon_memory_turn(orch, turn, "qq_missing_commit")
        user_text = "\n".join(piece.text.strip() for piece in pieces if piece.text.strip())
        try:
            from ..life.thought.triggers import note_finished_turn

            note_finished_turn(self.state, user_text, now=datetime.now())
        except Exception:
            logger.exception("qq finished-turn note failed")
        self._release_busy()

    def _note_life_spoke(self) -> None:
        """A QQ line that reached the teacher stamps the message spoke clock."""
        engine = getattr(self.state, "life", None)
        if engine is None:
            return
        try:
            engine.note_arona_spoke(METHOD_MESSAGE)
        except Exception:
            logger.exception("life spoke stamp failed after qq delivery")

    def _log_round(self, plan: ChatPlan, spoken: str) -> None:
        if plan.action in {"silence", "refuse"}:
            payload = msg_chat_response(
                "",
                context_used=plan.action,
                latency=round(plan.latency, 4),
                emotion=plan.emotion,
            )
        elif plan.action == "speak" and spoken.strip():
            payload = msg_chat_response(
                spoken,
                context_used=plan.context_used,
                latency=round(plan.latency, 4),
                emotion=plan.emotion,
            )
        else:
            reset_trace()
            return
        logger.info("%s", format_interactive_log(payload))
        reset_trace()

    def _carry_for_prompt_locked(self) -> str:
        if self._turn.draft_version != self.state.orchestrator.conversations.changes:
            self._turn.carry.clear()
            return ''
        if self._turn.carry:
            return stored_content(self._turn.carry, method=METHOD_MESSAGE)
        plan = self._turn.draft
        if plan is None or self._turn.draft_covers == len(self._turn.inputs):
            return ""
        if plan.action == "speak" and plan.items:
            return stored_content(plan.items, method=METHOD_MESSAGE)
        return ""

    def _blocked(self) -> bool:
        kind = str(getattr(self.state, "generation_kind", "") or "")
        if kind in _DESKTOP_KINDS:
            return True
        if not self._busy and kind == "qq":
            return True
        hub = getattr(self.state, "hub", None)
        if hub is not None and not self._busy and hub.is_busy(QQ_SESSION_ID):
            return True
        return False

    def _acquire_busy(self) -> None:
        if self._busy:
            return
        self._busy = True
        hub = getattr(self.state, "hub", None)
        if hub is not None:
            hub.set_busy(QQ_SESSION_ID, True)
        self.state.generation_kind = "qq"
        self.state.generation_owner = QQ_SESSION_ID

    def _release_busy(self) -> None:
        self._release_busy_locked()

    def _release_busy_locked(self) -> None:
        if not self._busy:
            return
        self._busy = False
        hub = getattr(self.state, "hub", None)
        if hub is not None:
            hub.set_busy(QQ_SESSION_ID, False)
        if getattr(self.state, "generation_owner", "") == QQ_SESSION_ID:
            self.state.generation_kind = ""
            self.state.generation_owner = ""

    async def _interrupt_hands(self) -> None:
        kind = str(getattr(self.state, "generation_kind", "") or "")
        if kind not in _INTERRUPT_KINDS:
            return
        interrupts = getattr(self.state, "generation_interrupts", None) or {}
        for fn in list(interrupts.values()):
            try:
                await fn()
            except Exception:
                logger.exception("qq interrupt failed")

    def _touch_scheduler(self, text: str, *, activity_only: bool) -> None:
        scheduler = getattr(self.state, "scheduler", None)
        if scheduler is None:
            return
        try:
            if not activity_only:
                if wants_goal_mute(text):
                    muted = scheduler.mute_last_followup()
                    if muted:
                        logger.info("followup muted by qq key=%s", muted)
                else:
                    acked = scheduler.ack_pending_followups()
                    if acked:
                        logger.info("followup acked by qq keys=%s", acked)
            scheduler.note_user_activity()
        except Exception:
            logger.exception("qq scheduler note failed")

    def _client_online(self) -> bool:
        hub = getattr(self.state, "hub", None)
        if hub is None:
            return False
        try:
            return bool(hub.all_sessions())
        except Exception:
            return False

    def _drop_journal(self) -> None:
        orch = getattr(self.state, "orchestrator", None)
        drop = getattr(orch, "_drop_teacher_journal", None)
        if drop is None:
            return
        try:
            drop()
        except Exception:
            logger.exception("qq journal drop failed")

    def _qq_parts(self, pieces: list[QqPiece]) -> list[dict[str, str]]:
        payload: list[dict[str, str]] = []
        for piece in pieces:
            mid = (piece.message_id or "").strip()
            text = (piece.text or "").strip()
            if not mid and not text:
                continue
            payload.append({"message_id": mid, "text": text})
        return payload

    async def _resolve_images(self, images: list[Any]) -> list[Any]:
        resolved: list[Any] = []
        link = getattr(self.state, "napcat", None)
        for image in images:
            if isinstance(image, QqUrlImage):
                if image.url:
                    resolved.append(image.url)
                continue
            if not isinstance(image, QqFileImage):
                if image:
                    resolved.append(image)
                continue
            if link is None or not getattr(link, "connected", False):
                logger.info("qq file image dropped reason=napcat_down")
                continue
            frame = await link.get_file(image.file_id, file=image.file)
            payload = image_payload_from_napcat_file(frame)
            if payload is None:
                logger.info("qq file image dropped file_id=%s", image.file_id or image.file)
                continue
            resolved.append(payload)
        return resolved
