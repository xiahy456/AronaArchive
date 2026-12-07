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

"""Chat orchestrator: retrieve -> (plan) -> prompt -> generate -> async memory extract."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal

AbortCheck = Callable[[], bool]
InitiateResult = Literal["sent", "declined", "failed", "deferred"]
ChatAction = Literal["empty", "speak", "silence", "refuse", "crisis", "failed"]

# Proactive mouth markers stay in the initiate instruction, not in teacher history.
PROACTIVE_HISTORY_MARKERS = frozenset(
    {
        "【上线】",
        "【搭话】",
        "【提醒】",
        "【回访】",
        "【心情回访】",
        "【节日】",
    }
)


def should_record_history_marker(marker: str) -> bool:
    text = (marker or "").strip()
    if text in PROACTIVE_HISTORY_MARKERS or is_thought_history_marker(text):
        return False
    return True

from .channel import format_channels, resolve_outbound_method
from .config import AppConfig
from .conversation import ConversationManager
from .draft import (
    DraftItem,
    delivers,
    has_text,
    join_texts,
    split_qq_clauses,
    stored_content,
    text_item,
)
from .image_input import ImagePayload
from .interact import HISTORY_PAT_HEAD_MARKER, resolve_interact_action
from .knowledge import KnowledgeRetriever
from .life.state import InnerState
from .life.thought.schema import is_thought_history_marker
from .life.turn import format_interrupt_block
from .logging_utils import (
    begin_trace,
    format_interactive_log,
    preview,
    preview_list,
    reset_trace,
    update_trace,
)
from .memory.extractor import MemoryExtractor
from .memory.filter import filter_entries
from .memory.gate import decide_gate
from .memory.prompts import ALL_EXTRACT_KINDS
from .memory.store import MemoryStore
from .memory.trigger import should_extract
from .model_loader import ModelLoader
from .planner import DEFAULT_EMOTION, IntentCard, PlannerClient
from .planner.prompts import TurnContext, fold_turn_context
from .planner.schema import resolve_life_action
from .proactive import (
    HISTORY_USER_MARKER,
    WELCOME_CLOSING_QUESTION,
    ResolvedSlot,
    build_welcome_instruction,
    care_planner_declined,
    pick_welcome_closing_hint,
)
from .proactive.goal import history_follows_proactive_marker
from .proactive.followup import (
    HISTORY_CONTINUE_MARKER,
    build_continue_instruction,
    should_skip_continue,
    too_similar,
)
from .prompt import (
    build_messages,
    build_renderer_messages,
    clip_knowledge_for_inject,
    format_memory_inject,
    format_state_block,
    format_summary_block,
    memory_inject_char_budget,
    memory_state_char_budget,
)
from .protocol import CODE_INTERNAL, msg_chat_response, msg_error
from .query_time import build_time_aware_query
from .relationship import (
    Decision,
    RelationshipEngine,
    crisis_planner_climate_block,
    local_system_hint,
    planner_climate_block,
)
from .relationship.classify import classify_user_act
from .safety import (
    CRISIS_FALLBACK_EMOTION,
    crisis_fallback_reply,
    is_crisis_text,
)
from .taxonomy import CRISIS_USER_ACT

logger = logging.getLogger(__name__)

SendFn = Callable[[dict[str, Any]], Awaitable[None]]
LifeActionFn = Callable[[str, str], None]


@dataclass
class ChatPlan:
    """One prepared reply. Nothing here has been stored or sent yet."""

    session_id: str
    user_text: str
    action: ChatAction
    items: list[DraftItem] = field(default_factory=list)
    emotion: str = DEFAULT_EMOTION
    method: str = ""
    context_used: str = "none"
    latency: float = 0.0
    intent: IntentCard | None = None
    decision: Decision | None = None
    inbound_method: str = "direct"
    client_online: bool = True
    started_at: float = 0.0
    skip_reason: str = ""

    @property
    def text(self) -> str:
        """Dialogue-log form of the items on the outbound method."""
        return stored_content(self.items, method=self.method or self.inbound_method or "direct")


class Orchestrator:
    def __init__(
        self,
        config: AppConfig,
        *,
        model: ModelLoader,
        conversations: ConversationManager,
        memory_store: MemoryStore | None = None,
        extractor: MemoryExtractor | None = None,
        memory_v2: Any = None,
        knowledge: KnowledgeRetriever,
        planner: PlannerClient | None = None,
        relationship: RelationshipEngine | None = None,
    ) -> None:
        self.config = config
        self.model = model
        self.conversations = conversations
        self.memory_store = memory_store
        self.extractor = extractor
        self.memory_v2 = memory_v2
        self.knowledge = knowledge
        self.planner = planner or PlannerClient(
            config.planner, renderer_enabled=config.model.enabled
        )
        self.relationship = relationship
        self.stance = None
        self.life: Any = None
        self.life_journal: Any = None
        self.arona_memory: Any = None
        self.state_store: Any = None
        self.commitment_store: Any = None
        self.summary_store: Any = None
        self.last_initiate_text = ""
        self.last_outbound_method = ""
        self.napcat: Any = None
        self.stats: dict[str, Any] = {
            "chat_count": 0,
            "welcome_count": 0,
            "idle_count": 0,
            "care_count": 0,
            "goal_count": 0,
            "continue_count": 0,
            "festival_count": 0,
            "mood_followup_count": 0,
            "interact_count": 0,
            "silence_count": 0,
            "refuse_count": 0,
            "planner_hits": 0,
            "planner_fallbacks": 0,
            "local_route_count": 0,
            "dual_route_count": 0,
        }

    def _pack_memory_inject(
        self,
        entries: list[dict[str, Any]] | None = None,
        *,
        extra_contents: list[str] | None = None,
        mark: bool = True,
    ) -> tuple[list[str], str]:
        injected = format_memory_inject(
            entries,
            extra_contents=extra_contents,
            arona_lines=self._arona_lines(),
            max_chars=memory_inject_char_budget(self.config),
        )
        if mark and injected.keys and self.memory_store is not None:
            self.memory_store.mark_injected(injected.keys)
        return injected.contents, injected.block

    async def _filter_memory_entries(self, query: str, entries: list[Any]) -> list[Any]:
        cfg = self.config.memory
        if not cfg.llm_filter_enabled or len(entries) <= 1:
            return entries
        return await filter_entries(
            memory_config=cfg,
            extractor_config=cfg.extractor,
            query=query,
            entries=entries,
        )

    def _state_block(self) -> str:
        store = self.state_store
        if store is None or not self.config.memory.state_enabled:
            return ""
        try:
            texts = list(store.texts())
        except Exception:
            logger.exception("state block failed")
            return ""
        return format_state_block(
            texts,
            max_chars=memory_state_char_budget(self.config),
        )

    def _summary_block(self) -> str:
        store = self.summary_store
        if store is None or not self.config.memory.summary_enabled:
            return ""
        try:
            content = str(store.latest_content() or "")
        except Exception:
            logger.exception("summary block failed")
            return ""
        return format_summary_block(content)

    def _resident_state_block(self) -> str:
        """v2 states use their own formatter. v1 still goes through _state_block."""
        memory_v2 = self.memory_v2
        if memory_v2 is not None:
            try:
                return str(memory_v2.state_block() or "")
            except Exception:
                logger.exception("memory_v2 state block failed")
                return ""
        return self._state_block()

    async def _recall_events(self, query: str) -> tuple[list[str], str]:
        memory_v2 = self.memory_v2
        if memory_v2 is None:
            return [], ""
        try:
            return await asyncio.to_thread(memory_v2.event_block, query)
        except Exception:
            logger.exception("memory_v2 event retrieve failed")
            return [], ""

    def _planner_history_hours(self) -> float:
        raw = getattr(self.conversations, "planner_history_hours", None)
        try:
            return float(raw) if raw is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _life_block(self, interrupt_ctx: InnerState | None) -> str:
        if interrupt_ctx is None:
            return ""
        from .life.impulse import without_stale_care

        fresh = without_stale_care(interrupt_ctx, datetime.now())
        return format_interrupt_block(fresh)

    def _day_block(self) -> str:
        journal = self.life_journal
        if journal is None:
            return ""
        try:
            return str(journal.day_block() or "")
        except Exception:
            logger.exception("life day block failed")
            return ""

    def _arona_lines(self) -> list[str]:
        memory = self.arona_memory
        if memory is None:
            return []
        try:
            return list(memory.lines())
        except Exception:
            logger.exception("arona memory lines failed")
            return []

    def _record_initiate_user(self, session_id: str, marker: str) -> None:
        if should_record_history_marker(marker):
            text = (marker or "").strip()
            if text == HISTORY_PAT_HEAD_MARKER:
                self.conversations.append(
                    session_id, "user", text, kind="touch", action="pat_head"
                )
            elif text:
                self.conversations.append(session_id, "user", text)

    def _note_teacher_journal(self, user_text: str) -> None:
        journal = self.life_journal
        if journal is None:
            return
        journal.note_teacher_opened(user_text)

    def note_teacher_spoke(self, user_text: str = "") -> None:
        """Record one teacher opening. Callers that retry a draft must not call this again."""
        self._note_teacher_journal(user_text)

    def _drop_teacher_journal(self) -> None:
        journal = self.life_journal
        if journal is None:
            return
        journal.drop_last("teacher_interrupt", "老师开口")

    def _emit_life_action(
        self,
        on_life_action: LifeActionFn | None,
        action: str,
        emotion: str = DEFAULT_EMOTION,
    ) -> None:
        if on_life_action is None:
            return
        try:
            on_life_action(action, emotion)
        except Exception:
            logger.exception("life turn action callback failed action=%s", action)

    def _note_life_spoke(self, method: str) -> None:
        """Stamp the life spoke clock of one channel after a delivered line."""
        engine = getattr(self, "life", None)
        if engine is None:
            return
        try:
            engine.note_arona_spoke(method)
        except Exception:
            logger.exception("life spoke stamp failed method=%s", method)

    def _qq_connected(self) -> bool:
        link = getattr(self, "napcat", None)
        return bool(link is not None and getattr(link, "connected", False))

    def _channels_block(self, *, client_online: bool) -> str:
        return format_channels(
            client_online=client_online,
            qq_connected=self._qq_connected(),
        )

    def _resolve_outbound(
        self,
        intent: IntentCard | None,
        *,
        inbound: str,
        proactive: bool,
        client_online: bool,
    ) -> str:
        raw = getattr(intent, "method", "") if intent is not None else ""
        method = resolve_outbound_method(
            raw,
            inbound=inbound,
            proactive=proactive,
            client_online=client_online,
        )
        self.last_outbound_method = method
        return method

    async def _deliver_spoken(
        self,
        *,
        items: list[DraftItem],
        emotion: str,
        method: str,
        send: SendFn,
        context_used: str,
        latency: float,
        on_life_action: LifeActionFn | None,
        client_online: bool,
        emit_emotion: bool,
    ) -> bool:
        """Push one spoken draft. False leaves the assistant line unstored."""
        payload = msg_chat_response(
            items,
            context_used=context_used,
            latency=round(latency, 4),
            emotion=emotion,
        )
        if method == "message":
            link = getattr(self, "napcat", None)
            ok = False
            if link is None or not getattr(link, "connected", False):
                logger.info("outbound undelivered method=message reason=napcat_down")
            elif not items:
                logger.info("outbound undelivered method=message reason=empty_items")
            else:
                outcome = await link.send_items(items)
                ok = outcome.completed
                if not ok:
                    logger.info(
                        "outbound undelivered method=message reason=send_failed"
                    )
            # QQ bypasses ws_handler.send; emit the same interactive block here.
            logger.info("%s", format_interactive_log(payload))
            reset_trace()
            if ok:
                self._note_life_spoke("message")
            return bool(ok)
        if not client_online:
            logger.info("outbound undelivered method=direct reason=client_offline")
            return False
        await send(payload)
        if emit_emotion:
            self._emit_life_action(on_life_action, "speak", emotion)
        self._note_life_spoke("direct")
        return True

    async def prepare_chat(
        self,
        *,
        session_id: str,
        content: str,
        options: dict[str, Any],
        image: ImagePayload | None = None,
        qq_images: list[str | ImagePayload] | None = None,
        inbound_method: str = "direct",
        client_online: bool = True,
        interrupt_ctx: InnerState | None = None,
        turn_context: TurnContext | None = None,
        note_journal: bool = True,
    ) -> ChatPlan:
        """Retrieve, plan, and draft one reply. Does not send, store, or apply relationship Δ."""
        user_text = (content or "").strip()
        photos = [item for item in (qq_images or []) if item]
        started = time.perf_counter()
        if not user_text and not photos:
            return self._chat_plan(
                session_id=session_id,
                user_text=user_text,
                action="empty",
                started_at=started,
                inbound_method=inbound_method,
                client_online=client_online,
            )
        if is_crisis_text(user_text):
            return await self._plan_crisis(
                session_id=session_id,
                user_text=user_text,
                started_at=started,
                image=image,
                qq_images=photos,
                interrupt_ctx=interrupt_ctx,
                inbound_method=inbound_method,
                client_online=client_online,
                turn_context=turn_context,
            )

        noted = False
        if note_journal:
            self._note_teacher_journal(user_text)
            noted = True
        use_rag = bool(options.get("use_rag", self.config.knowledge.enabled))
        use_memory = bool(options.get("use_memory", True))
        start = time.perf_counter()
        context_parts: list[str] = []
        intent: IntentCard | None = None
        decision = self._preview_user_relationship(user_text)
        if decision is not None:
            context_parts.append("climate")
        if decision is not None and decision.action in {"silence", "refuse"}:
            return self._chat_plan(
                session_id=session_id,
                user_text=user_text,
                action=decision.action,
                started_at=start,
                inbound_method=inbound_method,
                client_online=client_online,
                decision=decision,
                context_used=decision.action,
                latency=time.perf_counter() - start,
            )

        logger.info(
            "chat start session=%s use_rag=%s use_memory=%s request=%r",
            session_id,
            use_rag,
            use_memory,
            user_text,
        )
        if photos:
            logger.info(
                "planner input 包含文本与QQ图片 session=%s count=%d",
                session_id,
                len(photos),
            )
        elif image is not None:
            logger.info(
                "planner input 包含文本与图片 session=%s bytes=%d mime=%s",
                session_id,
                len(image.data),
                image.mime,
            )
        else:
            logger.info("planner input 只含文本 session=%s", session_id)

        need_rag = use_rag and self.knowledge.enabled
        query_embedding: list[float] | None = None
        time_query_embedding: list[float] | None = None
        retrieve_now = datetime.now()
        time_query = build_time_aware_query(user_text, retrieve_now)
        if (use_memory or need_rag) and self.memory_store is not None:
            t0 = time.perf_counter()
            try:
                embeddings = await asyncio.to_thread(
                    self.memory_store.encode_queries, [user_text, time_query]
                )
                query_embedding = embeddings[0]
                time_query_embedding = embeddings[1]
                logger.info(
                    "query embedding session=%s latency=%.3fs dim=%d time_query=%r",
                    session_id,
                    time.perf_counter() - t0,
                    len(query_embedding),
                    time_query,
                )
            except Exception:
                logger.exception(
                    "query embedding failed session=%s; retrieve will encode itself",
                    session_id,
                )
                query_embedding = None
                time_query_embedding = None

        memories: list[str] = []
        memory_block = ""
        if use_memory and self.memory_v2 is not None:
            t0 = time.perf_counter()
            memories, memory_block = await self._recall_events(user_text)
            logger.info(
                "memory_v2 retrieve session=%s hits=%d latency=%.3fs items=%s",
                session_id,
                len(memories),
                time.perf_counter() - t0,
                preview_list(memories),
            )
            if memories:
                context_parts.append("memory")
        elif use_memory and self.memory_store is not None:
            t0 = time.perf_counter()
            cand_k = max(1, int(self.config.memory.candidate_top_k))
            entries = await asyncio.to_thread(
                self.memory_store.retrieve_entries,
                user_text,
                cand_k,
                query_embedding,
                apply_inject_cooldown=True,
                include_time=True,
                time_query=time_query,
                time_query_embedding=time_query_embedding,
                now=retrieve_now,
            )
            entries = await self._filter_memory_entries(user_text, entries)
            memories, memory_block = self._pack_memory_inject(entries)
            logger.info(
                "memory retrieve session=%s hits=%d latency=%.3fs items=%s",
                session_id,
                len(memories),
                time.perf_counter() - t0,
                preview_list(memories),
            )
            if memories:
                context_parts.append("memory")
        else:
            logger.info("memory retrieve skipped session=%s", session_id)

        knowledge_chunks: list[str] = []
        if use_rag:
            t0 = time.perf_counter()
            knowledge_chunks = await asyncio.to_thread(
                self.knowledge.retrieve,
                user_text,
                self.config.knowledge.retrieve_top_k,
                query_embedding,
                include_time=True,
                time_query=time_query,
                time_query_embedding=time_query_embedding,
                now=retrieve_now,
            )
            logger.info(
                "rag retrieve session=%s hits=%d latency=%.3fs items=%s",
                session_id,
                len(knowledge_chunks),
                time.perf_counter() - t0,
                preview_list(knowledge_chunks),
            )
            if knowledge_chunks:
                context_parts.append("rag")
            before_clip = len(knowledge_chunks)
            knowledge_chunks = clip_knowledge_for_inject(self.config, knowledge_chunks)
            if len(knowledge_chunks) < before_clip:
                logger.info(
                    "rag inject clipped session=%s before=%d after=%d",
                    session_id,
                    before_clip,
                    len(knowledge_chunks),
                )
        else:
            logger.info("rag retrieve skipped session=%s", session_id)

        history = self.conversations.get_history(session_id)
        planner_history = self.conversations.get_planner_history(session_id)
        if history or planner_history:
            context_parts.append("history")
        logger.info(
            "history session=%s turns=%d",
            session_id,
            len(history),
        )
        logger.info(
            "planner_history session=%s within_hours=%.1f count=%d",
            session_id,
            self._planner_history_hours(),
            len(planner_history),
        )

        use_dual = self.planner.enabled
        if use_dual:
            self.stats["dual_route_count"] += 1
        else:
            self.stats["local_route_count"] += 1

        emotion = DEFAULT_EMOTION
        if use_dual:
            context_parts.append("planner")
            t0 = time.perf_counter()
            intent = await self.planner.plan(
                user_text=user_text,
                history=planner_history,
                memories=memories,
                knowledge=knowledge_chunks,
                climate_block=self._climate_block(decision),
                image=image,
                qq_images=photos,
                memory_block=memory_block,
                state_block=self._resident_state_block(),
                summary_block=self._summary_block(),
                life_block=self._life_block(interrupt_ctx),
                day_block=self._day_block(),
                teacher_method=inbound_method,
                channels_block=self._channels_block(client_online=client_online),
                turn_context=turn_context,
                **self._stance_args(),
            )
            logger.info(
                "planner session=%s ok=%s latency=%.3fs",
                session_id,
                intent is not None,
                time.perf_counter() - t0,
            )
            if intent is None:
                self.stats["planner_fallbacks"] += 1
                logger.info("planner fallback to local path session=%s", session_id)
            else:
                self.stats["planner_hits"] += 1
                if intent.user_act == CRISIS_USER_ACT:
                    logger.info(
                        "planner marked crisis; discard daily draft session=%s",
                        session_id,
                    )
                    if noted:
                        self._drop_teacher_journal()
                    return await self._plan_crisis(
                        session_id=session_id,
                        user_text=user_text,
                        started_at=start,
                        memories=memories,
                        memory_block=memory_block,
                        image=image,
                        qq_images=photos,
                        interrupt_ctx=interrupt_ctx,
                        inbound_method=inbound_method,
                        client_online=client_online,
                        turn_context=turn_context,
                    )
                emotion = intent.emotion
                self._merge_decision_into_intent(intent, decision)
                # Silence is per-channel: message can deliver a lone QQ
                # sticker, direct cannot say anything without a spoken line.
                outbound_preview = resolve_outbound_method(
                    intent.method,
                    inbound=inbound_method,
                    proactive=False,
                    client_online=client_online,
                )
                if not delivers(intent.items, method=outbound_preview):
                    reason = "emotion_only" if intent.items else "empty_draft"
                    return self._chat_plan(
                        session_id=session_id,
                        user_text=user_text,
                        action="silence",
                        emotion=emotion,
                        started_at=start,
                        inbound_method=inbound_method,
                        client_online=client_online,
                        intent=intent,
                        decision=decision,
                        context_used="silence",
                        latency=time.perf_counter() - start,
                        skip_reason=reason,
                    )

        items, context_used = await self._compose_reply(
            session_id=session_id,
            intent=intent,
            user_text=user_text,
            history=history,
            memories=memories,
            knowledge=knowledge_chunks,
            context_parts=context_parts,
            extra_system=self._local_hint(decision),
            emotion=emotion,
            memory_block=memory_block,
            inbound_method=inbound_method,
            turn_context=turn_context,
        )
        latency = time.perf_counter() - start
        if items is None:
            logger.warning(
                "chat cannot generate session=%s reason=renderer_disabled_planner_miss",
                session_id,
            )
            return self._chat_plan(
                session_id=session_id,
                user_text=user_text,
                action="failed",
                emotion=emotion,
                started_at=start,
                inbound_method=inbound_method,
                client_online=client_online,
                intent=intent,
                decision=decision,
                context_used=context_used,
                latency=latency,
            )
        method = self._resolve_outbound(
            intent,
            inbound=inbound_method,
            proactive=False,
            client_online=client_online,
        )
        return self._chat_plan(
            session_id=session_id,
            user_text=user_text,
            action="speak",
            items=items,
            emotion=emotion,
            method=method,
            started_at=start,
            inbound_method=inbound_method,
            client_online=client_online,
            intent=intent,
            decision=decision,
            context_used=context_used,
            latency=latency,
        )

    async def _plan_crisis(
        self,
        *,
        session_id: str,
        user_text: str,
        started_at: float,
        memories: list[str] | None = None,
        memory_block: str = "",
        image: ImagePayload | None = None,
        qq_images: list[str | ImagePayload] | None = None,
        interrupt_ctx: InnerState | None = None,
        inbound_method: str = "direct",
        client_online: bool = True,
        turn_context: TurnContext | None = None,
    ) -> ChatPlan:
        """Crisis draft only. The caller sends and stores it."""
        history = self.conversations.get_history(session_id)
        planner_history = self.conversations.get_planner_history(session_id)
        logger.info(
            "planner_history session=%s within_hours=%.1f count=%d kind=crisis",
            session_id,
            self._planner_history_hours(),
            len(planner_history),
        )
        intent: IntentCard | None = None
        if self.planner.enabled:
            t0 = time.perf_counter()
            intent = await self.planner.plan(
                user_text=user_text,
                history=planner_history,
                memories=list(memories or []),
                knowledge=[],
                climate_block=crisis_planner_climate_block(),
                image=image,
                qq_images=qq_images,
                crisis=True,
                memory_block=memory_block,
                state_block=self._resident_state_block(),
                summary_block=self._summary_block(),
                life_block=self._life_block(interrupt_ctx),
                day_block=self._day_block(),
                teacher_method=inbound_method,
                channels_block=self._channels_block(client_online=client_online),
                turn_context=turn_context,
            )
            logger.info(
                "crisis planner session=%s ok=%s latency=%.3fs",
                session_id,
                intent is not None,
                time.perf_counter() - t0,
            )

        items: list[DraftItem] = []
        emotion = CRISIS_FALLBACK_EMOTION
        context_used = "crisis_fallback"
        if intent is not None and intent.speaks:
            items = list(intent.items)
            emotion = intent.emotion
            context_used = "crisis_planner"
        if not items:
            items = [
                text_item(clause) for clause in split_qq_clauses(crisis_fallback_reply())
            ]
            emotion = CRISIS_FALLBACK_EMOTION
            context_used = "crisis_fallback"
        method = self._resolve_outbound(
            intent,
            inbound=inbound_method,
            proactive=False,
            client_online=client_online,
        )
        return self._chat_plan(
            session_id=session_id,
            user_text=user_text,
            action="crisis",
            items=items,
            emotion=emotion,
            method=method,
            context_used=context_used,
            latency=time.perf_counter() - started_at,
            intent=intent,
            inbound_method=inbound_method,
            client_online=client_online,
            started_at=started_at,
        )

    def _chat_plan(
        self,
        *,
        session_id: str,
        user_text: str,
        action: ChatAction,
        started_at: float,
        inbound_method: str,
        client_online: bool,
        items: list[DraftItem] | None = None,
        emotion: str = DEFAULT_EMOTION,
        method: str = "",
        context_used: str = "none",
        latency: float = 0.0,
        intent: IntentCard | None = None,
        decision: Decision | None = None,
        skip_reason: str = "",
    ) -> ChatPlan:
        return ChatPlan(
            session_id=session_id,
            user_text=user_text,
            action=action,
            items=list(items or []),
            emotion=emotion,
            method=method,
            context_used=context_used,
            latency=latency,
            intent=intent,
            decision=decision,
            inbound_method=inbound_method,
            client_online=client_online,
            started_at=started_at,
            skip_reason=skip_reason,
        )

    async def handle_chat(
        self,
        *,
        session_id: str,
        content: str,
        options: dict[str, Any],
        send: SendFn,
        request_json: str | None = None,
        started_at: float | None = None,
        abort_check: AbortCheck | None = None,
        on_committed: Callable[[], None] | None = None,
        on_reply_ready: Callable[[], None] | None = None,
        image: ImagePayload | None = None,
        qq_images: list[str | ImagePayload] | None = None,
        qq_parts: list[dict[str, str]] | None = None,
        interrupt_ctx: InnerState | None = None,
        on_life_action: LifeActionFn | None = None,
        inbound_method: str = "direct",
        client_online: bool = True,
    ) -> bool:
        sealed = False

        def _aborted() -> bool:
            return abort_check is not None and abort_check()

        def _seal() -> None:
            nonlocal sealed
            if sealed:
                return
            sealed = True
            if on_reply_ready is not None:
                on_reply_ready()

        def _discard_aborted() -> bool:
            """True when abort wins before a sealed reply. Rolls journal back."""
            if not _aborted():
                return False
            if not sealed:
                self._drop_teacher_journal()
            reset_trace()
            return True

        def _committed() -> None:
            if on_committed is not None:
                on_committed()

        begin_trace(started_at=started_at, request_json=request_json)
        user_text = (content or "").strip()
        photos = [item for item in (qq_images or []) if item]
        if not user_text and not photos:
            logger.info("chat empty content session=%s", session_id)
            await send(
                msg_chat_response(
                    "",
                    context_used="none",
                    latency=0.0,
                    emotion=DEFAULT_EMOTION,
                )
            )
            return True

        try:
            plan = await self.prepare_chat(
                session_id=session_id,
                content=user_text,
                options=options,
                image=image,
                qq_images=photos,
                inbound_method=inbound_method,
                client_online=client_online,
                interrupt_ctx=interrupt_ctx,
                note_journal=True,
            )
            if plan.action == "empty":
                await send(
                    msg_chat_response(
                        "",
                        context_used="none",
                        latency=0.0,
                        emotion=DEFAULT_EMOTION,
                    )
                )
                return True
            if plan.action == "failed":
                _seal()
                reset_trace()
                await send(
                    msg_error(
                        CODE_INTERNAL,
                        "Planner failed and local renderer is disabled",
                    )
                )
                _committed()
                return True
            if plan.action in {"silence", "refuse"}:
                if inbound_method != "message":
                    if plan.intent is not None and not plan.intent.speaks:
                        life_action = resolve_life_action(plan.intent)
                    else:
                        life_action = "continue_activity"
                    self._emit_life_action(on_life_action, life_action, plan.emotion)
                _seal()
                await self._skip_generation(
                    session_id=plan.session_id,
                    user_text=plan.user_text,
                    decision=plan.decision,
                    send=send,
                    reason=plan.skip_reason or None,
                    latency=plan.latency,
                    emotion=plan.emotion,
                    inbound_method=plan.inbound_method,
                    client_online=plan.client_online,
                    qq_parts=qq_parts,
                    intent=plan.intent,
                )
                _committed()
                return True
            # Abort before seal, with no await between the check and the seal.
            if _discard_aborted():
                if plan.action == "crisis":
                    logger.info("crisis aborted before send session=%s", session_id)
                else:
                    logger.info("chat aborted before send session=%s", session_id)
                return False
            _seal()
            delivered = await self._deliver_spoken(
                items=plan.items,
                emotion=plan.emotion,
                method=plan.method,
                send=send,
                context_used=plan.context_used,
                latency=plan.latency,
                on_life_action=on_life_action,
                client_online=client_online,
                emit_emotion=True,
            )
            decision = await self.commit_chat(
                plan,
                spoken=plan.text if delivered else "",
                delivered=delivered,
                qq_parts=qq_parts,
                on_stored=_committed,
            )
            if delivered and plan.action == "speak":
                used = decision if decision is not None else plan.decision
                await self._maybe_continue(
                    session_id=session_id,
                    intent=plan.intent,
                    previous=plan.text,
                    send=send,
                    climate=used.climate if used is not None else None,
                    decision=used,
                    abort_check=abort_check,
                    interrupt_ctx=interrupt_ctx,
                    on_life_action=on_life_action,
                    client_online=client_online,
                    inbound_method=inbound_method,
                )
            return True
        except asyncio.CancelledError:
            if not sealed:
                self._drop_teacher_journal()
                reset_trace()
            raise

    async def _emit_unspoken(self, send: SendFn, plan: ChatPlan) -> None:
        """Empty chat_response for silence or refuse. QQ logs it here; the client send does not."""
        payload = msg_chat_response(
            "",
            context_used=plan.action,
            latency=round(plan.latency, 4),
            emotion=plan.emotion,
        )
        if plan.inbound_method != "message" and plan.client_online:
            await send(payload)
        elif plan.inbound_method == "message":
            logger.info("%s", format_interactive_log(payload))
            reset_trace()

    def _apply_user_relationship(
        self, user_text: str, intent: IntentCard | None
    ) -> Decision | None:
        """Persist the user Δ once a reply is actually kept. Returns the applied decision."""
        applied = self._note_user_relationship(user_text)
        decision = applied
        if intent is not None:
            backfilled_act = self._note_planner_user_act(intent.user_act)
            if backfilled_act is not None and decision is not None:
                decision = replace(decision, user_act=backfilled_act)
        return decision

    def _append_user(
        self,
        plan: ChatPlan,
        qq_parts: list[dict[str, str]] | None,
    ) -> None:
        extra: dict[str, Any] = {}
        if qq_parts:
            extra["qq_parts"] = qq_parts
        self.conversations.append(
            plan.session_id,
            "user",
            plan.user_text,
            method=plan.inbound_method,
            **extra,
        )

    def _append_assistant(self, plan: ChatPlan, spoken: str) -> None:
        text = (spoken or "").strip()
        if not text:
            return
        self.conversations.append(
            plan.session_id,
            "assistant",
            text,
            method=plan.method or plan.inbound_method,
        )

    async def commit_chat(
        self,
        plan: ChatPlan,
        *,
        spoken: str,
        delivered: bool,
        qq_parts: list[dict[str, str]] | None = None,
        on_stored: Callable[[], None] | None = None,
        apply_relationship: bool = True,
    ) -> Decision | None:
        """Store one finished round. Speak/crisis store Arona only when something was delivered."""

        def _stored() -> None:
            if on_stored is not None:
                on_stored()

        if plan.action == "crisis":
            self._commit_crisis_relationship()
            self._append_user(plan, qq_parts)
            if delivered:
                self._append_assistant(plan, spoken or plan.text)
            _stored()
            self.conversations.advance_extract_cursor(keep_pending=True)
            if delivered:
                self.stats["chat_count"] += 1
            logger.info(
                "chat crisis session=%s context=%s emotion=%s method=%s delivered=%s "
                "latency=%.3fs request=%r response=%r",
                plan.session_id,
                plan.context_used,
                plan.emotion,
                plan.method,
                delivered,
                time.perf_counter() - plan.started_at if plan.started_at else plan.latency,
                plan.user_text,
                spoken or plan.text,
            )
            return None

        if plan.action in {"silence", "refuse"}:
            decision = plan.decision
            if apply_relationship:
                applied = self._apply_user_relationship(plan.user_text, plan.intent)
                if applied is not None:
                    decision = applied
            key = "silence_count" if plan.action == "silence" else "refuse_count"
            self.stats[key] = int(self.stats.get(key, 0)) + 1
            self._append_user(plan, qq_parts)
            if decision is not None:
                self._note_arona_relationship(decision, plan.action)
            logger.info(
                "chat skipped session=%s action=%s climate=%s user_act=%s reason=%s request=%r",
                plan.session_id,
                plan.action,
                decision.climate if decision is not None else None,
                decision.user_act if decision is not None else None,
                plan.skip_reason or plan.action,
                plan.user_text,
            )
            await self._maybe_extract(plan.session_id, plan.user_text)
            _stored()
            return decision

        if plan.action == "failed":
            self._append_user(plan, qq_parts)
            _stored()
            await self._maybe_extract(plan.session_id, plan.user_text)
            logger.info(
                "chat failed stored user only session=%s request=%r",
                plan.session_id,
                plan.user_text,
            )
            return None

        if not delivered:
            self._append_user(plan, qq_parts)
            _stored()
            logger.info(
                "chat undelivered session=%s method=%s request=%r",
                plan.session_id,
                plan.method,
                plan.user_text,
            )
            await self._maybe_extract(plan.session_id, plan.user_text)
            return None

        decision = plan.decision
        if apply_relationship:
            applied = self._apply_user_relationship(plan.user_text, plan.intent)
            if applied is not None:
                decision = applied
        self._append_user(plan, qq_parts)
        self._append_assistant(plan, spoken or plan.text)
        _stored()
        await self._maybe_extract(plan.session_id, plan.user_text)
        self._note_arona_relationship(decision, "speak")
        self.stats["chat_count"] += 1
        logger.info(
            "chat done session=%s context=%s emotion=%s method=%s latency=%.3fs "
            "request=%r response=%r",
            plan.session_id,
            plan.context_used,
            plan.emotion,
            plan.method,
            time.perf_counter() - plan.started_at if plan.started_at else plan.latency,
            plan.user_text,
            spoken or plan.text,
        )
        return decision

    def _commit_crisis_relationship(self) -> None:
        if self.relationship is None or not self.config.proactive.relationship.enabled:
            return
        self.relationship.on_user_act(CRISIS_USER_ACT)

    async def handle_welcome(
        self,
        *,
        session_id: str,
        slot: ResolvedSlot,
        first_in_slot: bool,
        send: SendFn,
    ) -> bool:
        """Generate and push an online welcome greeting. Returns True on success."""
        climate = None
        if self.relationship is not None and self.config.proactive.relationship.enabled:
            climate = self.relationship.peek_climate()
        closing_hint = pick_welcome_closing_hint()
        result = await self.handle_initiate(
            session_id=session_id,
            kind="welcome",
            instruction=build_welcome_instruction(
                slot,
                first_in_slot=first_in_slot,
                climate=climate,
                closing_hint=closing_hint,
            ),
            history_marker=HISTORY_USER_MARKER,
            send=send,
            retrieve_memory=False,
            climate_block=self._welcome_climate_block(
                climate, closing_hint=closing_hint
            ),
            climate=climate,
        )
        return result == "sent"

    async def handle_interact(
        self,
        *,
        session_id: str,
        action: str,
        duration_ms: int = 0,
        send: SendFn,
        interrupt_ctx: InnerState | None = None,
        on_life_action: LifeActionFn | None = None,
    ) -> bool:
        """React to a client gesture. Unknown actions must be rejected by the WS layer."""
        spec = resolve_interact_action(action)
        if spec is None:
            logger.warning(
                "interact unknown action session=%s action=%r",
                session_id,
                action,
            )
            return False

        decision: Decision | None = None
        climate: str | None = None
        if self.relationship is not None and self.config.proactive.relationship.enabled:
            _act, decision = self.relationship.on_user_act(spec.user_act)
            climate = decision.climate

        result = await self.handle_initiate(
            session_id=session_id,
            kind="interact",
            instruction=spec.build_instruction(duration_ms),
            history_marker=spec.history_marker,
            send=send,
            retrieve_memory=False,
            climate_block=self._climate_block(decision),
            climate=climate,
            decision=decision,
            context_tags=["interact", spec.action],
            interrupt_ctx=interrupt_ctx,
            on_life_action=on_life_action,
        )
        return result == "sent"

    async def handle_initiate(
        self,
        *,
        session_id: str,
        kind: str,
        instruction: str,
        history_marker: str,
        send: SendFn,
        retrieve_memory: bool = False,
        memory_query: str = "",
        extra_memories: list[str] | tuple[str, ...] | None = None,
        climate_block: str = "",
        climate: str | None = None,
        decision: Decision | None = None,
        continue_previous: str | None = None,
        context_tags: list[str] | None = None,
        interrupt_ctx: InnerState | None = None,
        on_life_action: LifeActionFn | None = None,
        client_online: bool = True,
        inbound_method: str = "",
        motive_block: str = "",
    ) -> InitiateResult:
        """Generate a system-event line (welcome / idle / care / goal / continue / interact).

        sent: a line was pushed (including silent interact with empty content).
        declined: care Planner refused (no fallback).
        failed: generate miss; caller may retry.
        deferred: the chosen channel could not take the line. The impulse stays.
        """
        self.last_initiate_text = ""
        motive = (motive_block or "").strip()
        user_text = instruction
        start = time.perf_counter()
        begin_trace(started_at=start)
        context_parts: list[str] = list(context_tags) if context_tags else [kind]
        if climate or decision is not None:
            context_parts.append("climate")

        logger.info(
            "initiate start session=%s kind=%s instruction=%r",
            session_id,
            kind,
            user_text,
        )

        memories: list[str] = []
        memory_block = ""
        injected = [
            item.strip()
            for item in (extra_memories or ())
            if (item or "").strip()
        ]
        if injected:
            memories, memory_block = self._pack_memory_inject(
                extra_contents=injected,
                mark=False,
            )
            context_parts.append("memory")
            logger.info(
                "initiate memory injected session=%s kind=%s hits=%d",
                session_id,
                kind,
                len(memories),
            )
        elif retrieve_memory and memory_query and self.memory_v2 is not None:
            t0 = time.perf_counter()
            memories, memory_block = await self._recall_events(memory_query)
            logger.info(
                "memory_v2 initiate retrieve session=%s kind=%s hits=%d latency=%.3fs",
                session_id,
                kind,
                len(memories),
                time.perf_counter() - t0,
            )
            if memories:
                context_parts.append("memory")
        elif retrieve_memory and memory_query and self.memory_store is not None:
            t0 = time.perf_counter()
            cand_k = max(1, int(self.config.memory.candidate_top_k))
            entries = await asyncio.to_thread(
                self.memory_store.retrieve_entries,
                memory_query,
                cand_k,
                apply_inject_cooldown=True,
            )
            entries = await self._filter_memory_entries(memory_query, entries)
            memories, memory_block = self._pack_memory_inject(entries)
            logger.info(
                "initiate memory retrieve session=%s kind=%s hits=%d latency=%.3fs",
                session_id,
                kind,
                len(memories),
                time.perf_counter() - t0,
            )
            if memories:
                context_parts.append("memory")
        else:
            logger.info(
                "initiate memory retrieve skipped session=%s kind=%s",
                session_id,
                kind,
            )

        history = self.conversations.get_history(session_id)
        planner_history = self.conversations.get_planner_history(session_id)
        if history or planner_history:
            context_parts.append("history")
        logger.info(
            "planner_history session=%s within_hours=%.1f count=%d kind=%s",
            session_id,
            self._planner_history_hours(),
            len(planner_history),
            kind,
        )

        use_dual = self.planner.enabled
        if use_dual:
            self.stats["dual_route_count"] += 1
        else:
            self.stats["local_route_count"] += 1

        emotion = DEFAULT_EMOTION
        intent: IntentCard | None = None
        block = climate_block or self._climate_block(decision)
        if use_dual:
            context_parts.append("planner")
            t0 = time.perf_counter()
            intent = await self.planner.plan(
                user_text="" if motive else user_text,
                history=planner_history,
                memories=memories,
                knowledge=[],
                climate_block=block,
                memory_block=memory_block,
                state_block=self._resident_state_block(),
                summary_block=self._summary_block(),
                life_block=self._life_block(interrupt_ctx),
                day_block=self._day_block(),
                channels_block=self._channels_block(client_online=client_online),
                motive_block=motive,
                **self._stance_args(),
            )
            logger.info(
                "initiate planner session=%s kind=%s ok=%s latency=%.3fs",
                session_id,
                kind,
                intent is not None,
                time.perf_counter() - t0,
            )
            if intent is not None and (
                care_planner_declined(kind, spoke=intent.speaks)
                or (kind == "thought" and not intent.speaks)
            ):
                self.stats["planner_hits"] += 1
                logger.info(
                    "initiate declined session=%s kind=%s reason=empty_draft",
                    session_id,
                    kind,
                )
                reset_trace()
                return "declined"
            if (
                kind == "interact"
                and intent is not None
                and not intent.speaks
            ):
                self.stats["planner_hits"] += 1
                emotion = intent.emotion
                action = resolve_life_action(intent)
                self._emit_life_action(on_life_action, action, emotion)
                if not client_online:
                    self.last_outbound_method = "direct"
                    reset_trace()
                    return "deferred"
                latency = time.perf_counter() - start
                context_used = "+".join([*context_parts, "silence"])
                await send(
                    msg_chat_response(
                        "",
                        context_used=context_used,
                        latency=round(latency, 4),
                        emotion=emotion,
                    )
                )
                self._record_initiate_user(session_id, history_marker)
                self.stats["silence_count"] = int(self.stats.get("silence_count", 0)) + 1
                self.stats["interact_count"] = int(self.stats.get("interact_count", 0)) + 1
                logger.info(
                    "initiate silent session=%s kind=%s context=%s emotion=%s "
                    "latency=%.3fs",
                    session_id,
                    kind,
                    context_used,
                    emotion,
                    latency,
                )
                reset_trace()
                return "sent"
            if intent is not None:
                # Same per-channel silence rule as prepare_chat: a lone
                # sticker still delivers on message, never on direct.
                outbound_preview = resolve_outbound_method(
                    intent.method,
                    inbound=inbound_method,
                    proactive=True,
                    client_online=client_online,
                )
                if not delivers(intent.items, method=outbound_preview):
                    logger.info(
                        "initiate empty draft treated as miss session=%s kind=%s",
                        session_id,
                        kind,
                    )
                    intent = None
            if intent is None:
                self.stats["planner_fallbacks"] += 1
                logger.info(
                    "initiate planner fallback session=%s kind=%s", session_id, kind
                )
            else:
                self.stats["planner_hits"] += 1
                emotion = intent.emotion
                self._merge_decision_into_intent(intent, decision)

        items, context_used = await self._compose_reply(
            session_id=session_id,
            intent=intent,
            user_text=motive if motive else user_text,
            history=history,
            memories=memories,
            knowledge=[],
            context_parts=context_parts,
            extra_system=self._local_hint(decision) if decision is not None else None,
            emotion=emotion,
            kind=kind,
            memory_block=memory_block,
        )
        latency = time.perf_counter() - start
        if not items:
            logger.warning(
                "initiate empty response session=%s kind=%s", session_id, kind
            )
            reset_trace()
            return "failed"

        spoken_line = join_texts(items)
        if kind == "continue" and too_similar(continue_previous or "", spoken_line):
            logger.info(
                "continue discarded session=%s reason=too_similar previous=%r cont=%r",
                session_id,
                continue_previous,
                spoken_line,
            )
            reset_trace()
            return "failed"

        method = self._resolve_outbound(
            intent,
            inbound=inbound_method,
            proactive=True,
            client_online=client_online,
        )
        delivered = await self._deliver_spoken(
            items=items,
            emotion=emotion,
            method=method,
            send=send,
            context_used=context_used,
            latency=latency,
            on_life_action=on_life_action,
            client_online=client_online,
            emit_emotion=kind == "interact",
        )
        if not delivered:
            logger.info(
                "initiate deferred session=%s kind=%s method=%s",
                session_id,
                kind,
                method,
            )
            reset_trace()
            return "deferred"

        self._record_initiate_user(session_id, history_marker)
        stored = stored_content(items, method=method)
        self.conversations.append(session_id, "assistant", stored, method=method)
        self.last_initiate_text = stored

        if self.relationship is not None and self.config.proactive.relationship.enabled:
            used_climate = (
                decision.climate if decision is not None else climate
            ) or "steady"
            if kind == "interact":
                user_act = decision.user_act if decision is not None else "touch"
                self.relationship.on_arona_action("speak", used_climate, user_act)
            elif kind == "computer_use":
                user_act = (
                    decision.user_act if decision is not None else "instrumental"
                )
                self.relationship.on_arona_action("speak", used_climate, user_act)
            elif kind == "continue":
                self.relationship.on_arona_action("continue", used_climate)
            else:
                motive = None if kind == "welcome" else kind
                self.relationship.on_arona_action(
                    "initiate", used_climate, motive_kind=motive
                )
        stat_key = {
            "welcome": "welcome_count",
            "idle": "idle_count",
            "goal": "goal_count",
            "continue": "continue_count",
            "festival": "festival_count",
            "mood_followup": "mood_followup_count",
            "interact": "interact_count",
        }.get(kind, "care_count")
        self.stats[stat_key] = int(self.stats.get(stat_key, 0)) + 1
        self.stats["chat_count"] += 1
        logger.info(
            "initiate done session=%s kind=%s context=%s emotion=%s latency=%.3fs response=%r",
            session_id,
            kind,
            context_used,
            emotion,
            time.perf_counter() - start,
            stored,
        )
        return "sent"

    async def _compose_reply(
        self,
        *,
        session_id: str,
        intent: IntentCard | None,
        user_text: str,
        history: list[dict[str, str]],
        memories: list[str],
        knowledge: list[str],
        context_parts: list[str],
        extra_system: str | None = None,
        emotion: str = DEFAULT_EMOTION,
        kind: str | None = None,
        memory_block: str = "",
        inbound_method: str = "direct",
        turn_context: TurnContext | None = None,
    ) -> tuple[list[DraftItem] | None, str]:
        """Build the spoken items: renderer per sentence, local GGUF, or planner draft.

        Returns (items, context_used). items is None when the renderer is off
        and the planner produced no intent.
        """
        parts = list(context_parts)
        renderer_on = self.config.model.enabled
        label = "initiate" if kind is not None else "chat"
        kind_suffix = f" kind={kind}" if kind is not None else ""

        if not renderer_on:
            context_used = "+".join(parts) if parts else "none"
            if intent is None:
                logger.warning(
                    "%s renderer disabled and planner unavailable session=%s%s",
                    label,
                    session_id,
                    kind_suffix,
                )
                return None, context_used
            items = list(intent.items)
            if kind is None:
                logger.info(
                    "prompt built session=%s mode=draft items=%d "
                    "context=%s emotion=%s",
                    session_id,
                    len(items),
                    context_used,
                    emotion,
                )
            else:
                logger.info(
                    "initiate prompt built session=%s kind=%s mode=draft "
                    "items=%d context=%s emotion=%s",
                    session_id,
                    kind,
                    len(items),
                    context_used,
                    emotion,
                )
            return items, context_used

        if intent is not None:
            items = list(intent.items)
            if has_text(items):
                items = await self._render_draft_items(session_id, items)
                parts.append("renderer")
                mode = "renderer"
            else:
                # A lone sticker / face-only draft has nothing to rewrite.
                mode = "draft"
            context_used = "+".join(parts) if parts else "none"
            sentences = sum(1 for item in items if item.kind == "text")
            if kind is None:
                logger.info(
                    "prompt built session=%s mode=%s sentences=%d "
                    "context=%s emotion=%s",
                    session_id,
                    mode,
                    sentences,
                    context_used,
                    emotion,
                )
            else:
                logger.info(
                    "initiate prompt built session=%s kind=%s mode=%s "
                    "sentences=%d context=%s emotion=%s",
                    session_id,
                    kind,
                    mode,
                    sentences,
                    context_used,
                    emotion,
                )
            return items, context_used

        messages = build_messages(
            self.config,
            user_text=fold_turn_context(user_text, turn_context),
            history=history,
            memories=memories,
            knowledge=knowledge,
            extra_system=extra_system,
            memory_block=memory_block,
            state_block=self._resident_state_block(),
            summary_block=self._summary_block(),
            teacher_method=None if kind is not None else inbound_method,
        )
        update_trace(renderer_prompt=messages)
        context_used = "+".join(parts) if parts else "none"
        system_chars = len(messages[0]["content"]) if messages else 0
        if kind is None:
            logger.info(
                "prompt built session=%s mode=local messages=%d system_chars=%d "
                "context=%s emotion=%s",
                session_id,
                len(messages),
                system_chars,
                context_used,
                emotion,
            )
            logger.info("llm generate start session=%s mode=sync", session_id)
        else:
            logger.info(
                "initiate prompt built session=%s kind=%s mode=local context=%s emotion=%s",
                session_id,
                kind,
                context_used,
                emotion,
            )

        t0 = time.perf_counter()
        full = await asyncio.to_thread(self.model.generate, messages, self.config)
        generate_latency = time.perf_counter() - t0
        if kind is None:
            logger.info(
                "llm generate done session=%s mode=sync latency=%.3fs chars=%d response=%r",
                session_id,
                generate_latency,
                len(full),
                full,
            )
        else:
            logger.info(
                "initiate llm done session=%s kind=%s latency=%.3fs chars=%d response=%r",
                session_id,
                kind,
                generate_latency,
                len(full),
                full,
            )
        update_trace(renderer_text=full)
        items = [text_item(clause) for clause in split_qq_clauses(full)]
        return items, context_used

    async def _render_draft_items(
        self,
        session_id: str,
        source: list[DraftItem],
    ) -> list[DraftItem]:
        """Rewrite every spoken sentence through the renderer; faces pass through."""
        out: list[DraftItem] = []
        prompts: list[list[dict[str, str]]] = []
        rewritten: list[str] = []
        t0 = time.perf_counter()
        for item in source:
            if item.kind != "text":
                out.append(item)
                continue
            messages = build_renderer_messages(self.config, draft=item.value)
            prompts.append(messages)
            text = (
                await asyncio.to_thread(self.model.generate, messages, self.config)
            ).strip()
            if not text:
                logger.warning(
                    "renderer empty sentence session=%s draft=%r; keeping draft",
                    session_id,
                    item.value,
                )
                text = item.value
            out.append(text_item(text))
            rewritten.append(out[-1].value)
        update_trace(renderer_prompt=prompts, renderer_text="\n".join(rewritten))
        logger.info(
            "llm generate done session=%s mode=renderer sentences=%d latency=%.3fs",
            session_id,
            len(rewritten),
            time.perf_counter() - t0,
        )
        return out

    def _preview_user_relationship(self, user_text: str) -> Decision | None:
        if self.relationship is None or not self.config.proactive.relationship.enabled:
            return None
        _act, decision = self.relationship.preview_user_text(user_text)
        return decision

    def _note_user_relationship(self, user_text: str) -> Decision | None:
        if self.relationship is None or not self.config.proactive.relationship.enabled:
            return None
        _act, decision = self.relationship.on_user_text(user_text)
        return decision

    def _note_planner_user_act(self, act: str) -> str | None:
        """Return the Planner act only when a user Δ was backfilled."""
        if self.relationship is None or not self.config.proactive.relationship.enabled:
            return None
        normalized, backfilled = self.relationship.note_planner_user_act(act)
        return normalized if backfilled else None

    def _note_arona_relationship(
        self, decision: Decision | None, action: str
    ) -> None:
        if self.relationship is None or not self.config.proactive.relationship.enabled:
            return
        climate = decision.climate if decision is not None else "steady"
        user_act = decision.user_act if decision is not None else "other"
        self.relationship.on_arona_action(action, climate, user_act)  # type: ignore[arg-type]

    async def _maybe_continue(
        self,
        *,
        session_id: str,
        intent: IntentCard | None,
        previous: str,
        send: SendFn,
        climate: str | None,
        decision: Decision | None,
        abort_check: AbortCheck | None = None,
        interrupt_ctx: InnerState | None = None,
        on_life_action: LifeActionFn | None = None,
        client_online: bool = True,
        inbound_method: str = "",
    ) -> None:
        if intent is None or not intent.followup_ok:
            return
        if not self.config.proactive.continue_line.enabled:
            return
        if not (previous or "").strip():
            return
        if should_skip_continue(previous):
            logger.info(
                "continue skipped session=%s reason=already_two_sentences",
                session_id,
            )
            return
        delay = float(self.config.proactive.continue_line.delay_sec or 0)
        if delay > 0:
            logger.info("continue delay session=%s sec=%s", session_id, delay)
            await asyncio.sleep(delay)
        if abort_check is not None and abort_check():
            logger.info("continue aborted session=%s", session_id)
            return
        logger.info("continue start session=%s", session_id)
        await self.handle_initiate(
            session_id=session_id,
            kind="continue",
            instruction=build_continue_instruction(previous),
            history_marker=HISTORY_CONTINUE_MARKER,
            send=send,
            retrieve_memory=False,
            climate=climate,
            decision=decision,
            continue_previous=previous.strip(),
            interrupt_ctx=interrupt_ctx,
            on_life_action=on_life_action,
            client_online=client_online,
            inbound_method=inbound_method,
        )

    def _stance_args(self) -> dict[str, str]:
        stance = getattr(self, "stance", None)
        if stance is None:
            return {}
        return {
            "stage": str(getattr(stance, "committed_stage", "") or ""),
            "patch": str(getattr(stance, "personal_patch", "") or ""),
        }

    def _climate_block(self, decision: Decision | None) -> str:
        if decision is None:
            return ""
        return planner_climate_block(decision)

    def _local_hint(self, decision: Decision | None) -> str | None:
        if decision is None:
            return None
        return local_system_hint(decision)

    def _welcome_climate_block(
        self, climate: str | None, *, closing_hint: str
    ) -> str:
        if not climate:
            return ""
        from .relationship.policy import CLIMATE_LABELS

        label = CLIMATE_LABELS.get(climate, climate)
        if closing_hint == WELCOME_CLOSING_QUESTION:
            draft_note = "draft 以问候为主，允许一句轻问。"
        else:
            draft_note = "draft 以问候为主，使用陈述句收尾。"
        return (
            f"【关系气候】{label}\n"
            f"【建议姿态】简短迎接；{closing_hint}\n"
            "【本轮禁区】把问题抛回老师；\n"
            f"{draft_note}不要提及关系数值、信任度、依赖度或张力。"
        )

    def _merge_decision_into_intent(
        self, intent: IntentCard, decision: Decision | None
    ) -> None:
        """Relationship climate already reaches Planner via climate_block.

        V2.5: do not mutate the draft items from Decision card fields.
        """
        _ = intent, decision
        return

    async def _skip_generation(
        self,
        *,
        session_id: str,
        user_text: str,
        decision: Decision | None,
        send: SendFn,
        reason: str | None = None,
        latency: float = 0.0,
        emotion: str = DEFAULT_EMOTION,
        on_sent: Callable[[], None] | None = None,
        inbound_method: str = "direct",
        client_online: bool = True,
        qq_parts: list[dict[str, str]] | None = None,
        intent: IntentCard | None = None,
    ) -> None:
        action = "silence" if reason in {"empty_draft", "emotion_only"} else (
            decision.action if decision is not None else "silence"
        )
        if action not in {"silence", "refuse"}:
            action = "silence"
        plan = ChatPlan(
            session_id=session_id,
            user_text=user_text,
            action=action,
            emotion=emotion,
            context_used=action,
            latency=latency,
            intent=intent,
            decision=decision,
            inbound_method=inbound_method,
            client_online=client_online,
            skip_reason=reason or "",
        )
        await self._emit_unspoken(send, plan)
        if on_sent is not None:
            on_sent()
        await self.commit_chat(
            plan,
            spoken="",
            delivered=False,
            qq_parts=qq_parts,
            apply_relationship=on_sent is None,
        )

    async def _enqueue_v2_window(self, session_id: str, user_text: str) -> None:
        memory_v2 = self.memory_v2
        if memory_v2 is None:
            return
        if is_crisis_text(user_text):
            logger.info("memory_v2 extract skipped session=%s reason=crisis", session_id)
            self.conversations.advance_extract_cursor(keep_pending=True)
            return
        by_seq = {entry.seq: entry for entry in self.conversations.entries()}
        window: list[dict[str, Any]] = []
        for row in self.conversations.pending_extract_entries():
            content = str(row.get("content") or "")
            if is_crisis_text(content):
                continue
            seq = int(row.get("seq") or 0)
            entry = by_seq.get(seq)
            window.append(
                {
                    "role": row.get("role"),
                    "content": content,
                    "method": str(row.get("method") or ""),
                    "time": entry.time if entry is not None else str(row.get("time") or ""),
                    "seq": seq,
                }
            )
        if not window:
            logger.info("memory_v2 extract skipped session=%s reason=empty_window", session_id)
            return
        high = self.conversations.pending_extract_high_water()
        memory_v2.enqueue_window(window)
        self.conversations.advance_extract_cursor(through_seq=high)
        logger.info(
            "memory_v2 extract enqueue session=%s lines=%d",
            session_id,
            len(window),
        )

    async def _maybe_extract(self, session_id: str, user_text: str) -> None:
        if self.memory_v2 is not None:
            await self._enqueue_v2_window(session_id, user_text)
            return
        if self.extractor is None:
            return
        # The window is whatever the dialogue log has not consumed yet, so silent
        # turns and proactive lines are included without re-deriving a pair.
        history = self.conversations.get_history(session_id)
        ext = self.config.memory.extractor
        turn_count = self.conversations.turn_count(session_id)
        window_turns = self.conversations.extract_window_turn_count()
        if is_crisis_text(user_text):
            logger.info("memory extract skipped session=%s reason=crisis", session_id)
            self.conversations.advance_extract_cursor(keep_pending=True)
            return
        disclose = classify_user_act(user_text) == "self_disclose"
        follows_followup = history_follows_proactive_marker(history)
        kinds = await self._extract_kinds(
            user_text,
            turn_count=turn_count,
            buffer_turns=window_turns,
            disclose=disclose,
            follows_followup=follows_followup,
        )
        if not kinds:
            logger.info(
                "memory extract skipped session=%s turns=%d window_turns=%d",
                session_id,
                turn_count,
                window_turns,
            )
            return

        window_high = self.conversations.pending_extract_high_water()
        transcript = self.conversations.extract_window_transcript()
        if not transcript:
            logger.info("memory extract skipped session=%s reason=empty_window", session_id)
            return
        logger.info(
            "memory extract enqueue session=%s turns=%d window_turns=%d kinds=%s transcript=%s",
            session_id,
            turn_count,
            window_turns,
            kinds,
            preview(transcript, 300),
        )
        user_turns = self.conversations.extract_window_user_texts()
        await self.extractor.enqueue(
            transcript=transcript,
            user_text=user_text,
            user_turns=user_turns,
            kinds=kinds,
        )
        self.conversations.advance_extract_cursor(through_seq=window_high)

    async def _extract_kinds(
        self,
        user_text: str,
        *,
        turn_count: int,
        buffer_turns: int,
        disclose: bool,
        follows_followup: bool,
    ) -> list[str]:
        ext = self.config.memory.extractor
        all_kinds = list(ALL_EXTRACT_KINDS)
        if disclose or follows_followup:
            return all_kinds
        key = (ext.api_key or "").strip()
        gate_ready = bool(ext.gate_enabled and key and key != "YOUR_DEEPSEEK_API_KEY")
        if gate_ready:
            decision = await decide_gate(ext, user_text)
            if decision.failed:
                logger.warning("memory gate failed; extracting every kind")
                return all_kinds
            if decision.kinds:
                return list(decision.kinds)
            if ext.extract_buffer_turns > 0 and buffer_turns >= ext.extract_buffer_turns:
                return all_kinds
            return []
        if should_extract(
            user_text,
            turn_count=turn_count,
            every_n_turns=ext.every_n_turns,
            buffer_turns=buffer_turns,
            extract_buffer_turns=ext.extract_buffer_turns,
        ):
            return all_kinds
        return []
