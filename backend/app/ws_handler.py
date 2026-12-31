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

"""WebSocket connection handler for Qt-compatible protocol."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from .computer_use import (
    AGENT_CANCELLED_REPLY,
    AGENT_SPEAK_FALLBACK,
    PROBE_DISABLED_REPLY,
    ComputerUseObservation,
    ComputerUseRouter,
    ProbeResult,
    SchemaError,
    VisionClient,
    build_computer_use_instruction,
    computer_use_history_content,
    is_denied_computer_use,
    is_probe_text,
    parse_observation,
    probe_actions,
    race_route_and_chat,
    run_probe,
    run_vision_agent,
    terminal_messages,
)
from .config import AppConfig
from .conversation import ConversationManager
from .image_input import (
    ImagePayload,
    parse_optional_image,
    redact_request_json,
    save_screenshot,
)
from .input_filter import (
    ASR_FALLBACK_EMOTION,
    ASR_FALLBACK_REPLY,
    is_unusable_user_text,
)
from .interact import parse_duration_ms, resolve_interact_action
from .life import (
    InnerState,
    LifeEngine,
    PresenceGate,
    WorldKind,
    apply_turn_action,
    note_teacher_turn,
    publish_presence,
    schedule_presence,
    world_event,
)
from .life.glance import apply_glance_refusal
from .life.hands import begin_hands, end_hands, teacher_turn_aborts_hands
from .logging_utils import begin_trace, format_interactive_log, preview, reset_trace
from .orchestrator import Orchestrator
from .proactive import ConnectionHub, ProactiveScheduler, WelcomeState
from .proactive.goal import wants_goal_mute
from .protocol import (
    CODE_BAD_REQUEST,
    CODE_INTERNAL,
    CODE_INVALID_JSON,
    TYPE_CHAT,
    TYPE_CHAT_RESPONSE,
    TYPE_CLEAR_SESSION,
    TYPE_COMPUTER_USE_OBSERVATION,
    TYPE_CONNECTED,
    TYPE_ERROR,
    TYPE_GET_STATS,
    TYPE_GLANCE_FRAME,
    TYPE_GLANCE_REFUSED,
    TYPE_INTERRUPT,
    TYPE_INTERACT,
    TYPE_LISTEN_STATE,
    TYPE_PING,
    TYPE_PONG,
    TYPE_TRANSCRIPT,
    msg_chat_response,
    msg_computer_use_done,
    msg_connected,
    msg_error,
    msg_pong,
    msg_result,
    msg_stats,
)
from .turntaking import (
    TurnBuffer,
    is_teacher_speaker,
    looks_incomplete,
)
from .turntaking.speaker import normalize_speaker
from .channel import QQ_SESSION_ID
from .style.inject import failure_code
from .ws_auth import reject_unauthorized

logger = logging.getLogger(__name__)


def _content_has_text(content: object) -> bool:
    """True when a chat_response content array carries at least one spoken line."""
    if not isinstance(content, list):
        return False
    return any(
        isinstance(element, dict) and str(element.get("text") or "").strip()
        for element in content
    )


def _wake_qq(state: AppState) -> None:
    inbox = state.qq_inbox
    if inbox is None:
        return
    wake = getattr(inbox, "on_client_idle", None) or getattr(inbox, "on_generation_idle", None)
    if wake is not None:
        wake()


def _mark_generation(state: AppState, session_id: str, kind: str | None) -> None:
    if kind:
        state.generation_kind = kind
        state.generation_owner = session_id
        if kind != "qq":
            _wake_qq(state)
        return
    if state.generation_owner == session_id:
        state.generation_kind = ""
        state.generation_owner = ""
        _wake_qq(state)


def _qq_busy(state: AppState) -> bool:
    if state.generation_kind == "qq":
        return True
    return state.hub.is_busy(QQ_SESSION_ID)


def _begin_memory_turn(orchestrator: Any, session_id: str) -> int:
    begin = getattr(orchestrator, "begin_dialogue_turn", None)
    if begin is None:
        return 0
    try:
        return int(begin(session_id) or 0)
    except Exception:
        logger.exception("begin dialogue turn failed session=%s", session_id)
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
        logger.exception("abandon dialogue turn failed turn=%s", turn_id)


class AppState:
    def __init__(
        self,
        config: AppConfig,
        orchestrator: Orchestrator,
        conversations: ConversationManager,
        welcome: WelcomeState | None = None,
        hub: ConnectionHub | None = None,
        scheduler: ProactiveScheduler | None = None,
        life: LifeEngine | None = None,
    ) -> None:
        self.config = config
        self.orchestrator = orchestrator
        self.conversations = conversations
        self.welcome = welcome or WelcomeState()
        self.hub = hub or ConnectionHub()
        self.scheduler = scheduler
        self.life = life
        self.presence = PresenceGate()
        self._listen_pending: set[str] = set()
        self.hub.set_on_all_idle(lambda: schedule_presence(self))
        self.generation_kind = ""
        self.generation_owner = ""
        self.generation_interrupts: dict[str, Any] = {}
        self.context_gate = asyncio.Lock()
        self.impulse_tasks: set[asyncio.Task] = set()
        self.context_resets: dict[str, Any] = {}
        self.napcat = None
        self.qq_inbox = None

    async def reset_context(self):
        async with self.context_gate:
            await self.conversations.write(self.conversations.clear)
            await self.cancel_impulses()
            await asyncio.gather(*(reset() for reset in tuple(self.context_resets.values())))
            if self.qq_inbox is not None:
                await self.qq_inbox.close()
            self.orchestrator.last_initiate_text = ""
            if self.life is not None:
                pending = self.life.state.pending_impulse
                if pending and (pending.from_thought or pending.kind == "thought"):
                    from .life.impulse import clear_impulse
                    clear_impulse(self.life)

    async def cancel_impulses(self):
        tasks = tuple(self.impulse_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def note_listen_pending(self, session_id: str, pending: bool) -> None:
        """Track a listen buffer that still holds an uncommitted utterance."""
        if pending:
            self._listen_pending.add(session_id)
        else:
            self._listen_pending.discard(session_id)

    @property
    def listen_uncommitted(self) -> bool:
        return bool(self._listen_pending)


async def websocket_endpoint(websocket: WebSocket, state: AppState) -> None:
    if await reject_unauthorized(websocket, state.config.server.token):
        return
    await websocket.accept()
    session_id = str(uuid.uuid4())
    client = getattr(websocket, "client", None)
    client_host = getattr(client, "host", None) if client else None
    client_port = getattr(client, "port", None) if client else None
    logger.info(
        "WS connected session=%s client=%s:%s",
        session_id,
        client_host,
        client_port,
    )

    chat_recv_at: float | None = None

    turn_buffer = TurnBuffer()

    def _sync_listen_pending() -> None:
        pending = turn_buffer.listening and len(turn_buffer) > 0
        state.note_listen_pending(session_id, pending)

    listen_cfg = state.config.listen
    generation_id = 0
    inflight_user: str | None = None
    cu_record = None
    commit_task: asyncio.Task[None] | None = None
    wait_extended = False
    listen_turn = 0

    async def send(payload: dict[str, Any]) -> None:
        msg_type = payload.get("type")
        if msg_type == TYPE_CHAT_RESPONSE:
            if _content_has_text(payload.get("content")):
                turn_buffer.note_arona_spoke()
            logger.info("%s", format_interactive_log(payload))
            reset_trace()
            logger.info(
                "WS send session=%s type=%s context=%s latency=%s",
                session_id,
                msg_type,
                payload.get("context_used"),
                payload.get("latency"),
            )
        elif msg_type == TYPE_ERROR:
            logger.info("WS send session=%s type=%s code=%s", session_id, msg_type, payload.get("code"))
        elif msg_type not in (TYPE_PONG, TYPE_CONNECTED):
            logger.info(
                "WS send session=%s type=%s payload=%s",
                session_id,
                msg_type,
                preview(json.dumps(payload, ensure_ascii=False), 240),
            )
        await websocket.send_text(json.dumps(payload, ensure_ascii=False))

    await send(msg_connected(session_id))
    state.hub.register(session_id, send)
    if state.scheduler is not None:
        state.scheduler.note_user_activity()

    def _note_life(kind: WorldKind) -> None:
        if state.life is None:
            return
        state.life.apply(world_event(kind, session_id=session_id))
        schedule_presence(state)

    def _note_teacher_turn(kind: WorldKind) -> InnerState | None:
        return note_teacher_turn(state, kind, session_id=session_id)

    def _on_life_action(action: str, emotion: str) -> None:
        apply_turn_action(state, action, emotion)

    _note_life("teacher_arrived")
    from .conversation import ARRIVE_TEXT
    from .life.thought.triggers import note_arrived

    await state.conversations.record(None, session_id, "event", ARRIVE_TEXT, kind="arrive")
    note_arrived(state, now=datetime.now())
    if state.life is not None:
        await publish_presence(state, force_session=session_id)

    chat_task: asyncio.Task[None] | None = None
    inflight_kind: str | None = None
    cu_observations: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    cu_run_id: str | None = None

    def _clear_inflight() -> None:
        nonlocal inflight_user
        inflight_user = None

    async def _cancel_commit() -> None:
        nonlocal commit_task
        task = commit_task
        commit_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _persist_screenshot(image: ImagePayload) -> None:
        try:
            await asyncio.to_thread(
                save_screenshot,
                state.config.logging_dir_abs_path,
                image,
            )
        except Exception:
            logger.warning("screenshot persist failed session=%s", session_id, exc_info=True)

    async def _accept_glance(data: dict[str, Any]) -> None:
        request_id = str(data.get("request_id") or "")
        pending = str(getattr(state, "glance_request_id", "") or "")
        if not request_id or request_id != pending:
            return
        state.glance_request_id = ""
        image = parse_optional_image(data)
        if image is None:
            return
        seen = await state.orchestrator.planner.describe_glance(image)
        if not seen:
            return
        journal = getattr(state, "journal", None)
        if journal is not None:
            journal.append("glance", seen)
        from .life.thought.triggers import note_glance

        note_glance(state, seen, now=datetime.now())

    async def _run_chat(
        content: str,
        options: dict[str, Any],
        request_json: str | None,
        started_at: float | None,
        abort_check: Any | None = None,
        image: ImagePayload | None = None,
        send_fn: Any | None = None,
        release_busy: bool = True,
        interrupt_ctx: InnerState | None = None,
        dialogue_turn: int = 0,
        input_record=None,
    ) -> None:
        nonlocal inflight_kind
        inflight_kind = "chat"
        _mark_generation(state, session_id, "chat")
        outbound = send_fn or send
        state.hub.set_busy(session_id, True)
        if state.scheduler is not None:
            if wants_goal_mute(content):
                muted = state.scheduler.mute_last_followup()
                if muted:
                    logger.info("followup muted by user key=%s", muted)
            else:
                acked = state.scheduler.ack_pending_followups()
                if acked:
                    logger.info("followup acked by user keys=%s", acked)
            state.scheduler.note_user_activity()
        try:
            chat_kwargs: dict[str, Any] = {
                "session_id": session_id,
                "content": content,
                "options": options,
                "send": outbound,
                "request_json": request_json,
                "started_at": started_at,
                "abort_check": abort_check,
                "on_committed": _clear_inflight,
                "image": image,
                "interrupt_ctx": interrupt_ctx,
                "on_life_action": _on_life_action,
            }
            if dialogue_turn:
                chat_kwargs["dialogue_turn"] = dialogue_turn
            if input_record is not None:
                chat_kwargs['input_record'] = input_record
            await state.orchestrator.handle_chat(**chat_kwargs)
            if inflight_user:
                turn_buffer.prepend(inflight_user)
                _sync_listen_pending()
                _clear_inflight()
            from .life.thought.triggers import note_finished_turn

            note_finished_turn(state, content, now=datetime.now())
        except asyncio.CancelledError:
            logger.info("chat cancelled session=%s", session_id)
            raise
        except Exception as exc:
            logger.error("Handler error session=%s reason=%s", session_id, failure_code(exc))
            try:
                await outbound(msg_error(CODE_INTERNAL, str(exc)))
            except Exception:
                pass
        finally:
            _abandon_memory_turn(state.orchestrator, dialogue_turn, "chat_uncommitted")
            inflight_kind = None
            _mark_generation(state, session_id, None)
            if release_busy:
                state.hub.set_busy(session_id, False)

    def _drain_cu_observations() -> None:
        while True:
            try:
                cu_observations.get_nowait()
            except asyncio.QueueEmpty:
                return

    async def _wait_cu_observation(
        run_id: str,
        step: int,
    ) -> ComputerUseObservation | None:
        timeout = max(0.1, float(state.config.computer_use.observation_timeout_sec))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                raw = await asyncio.wait_for(cu_observations.get(), timeout=remaining)
            except asyncio.TimeoutError:
                return None
            try:
                observation = parse_observation(raw)
            except SchemaError as exc:
                logger.info(
                    "computer_use observation dropped session=%s reason=%s",
                    session_id,
                    exc,
                )
                continue
            if observation.run_id != run_id:
                logger.info(
                    "computer_use observation dropped session=%s reason=run_id "
                    "want=%s got=%s",
                    session_id,
                    run_id,
                    observation.run_id,
                )
                continue
            if observation.step != step:
                logger.info(
                    "computer_use observation dropped session=%s reason=step "
                    "want=%s got=%s",
                    session_id,
                    step,
                    observation.step,
                )
                continue
            if observation.image is not None:
                asyncio.create_task(_persist_screenshot(observation.image))
            return observation

    async def _send_probe_terminal(result: ProbeResult) -> None:
        for payload in terminal_messages(result):
            await send(payload)

    async def _speak_computer_use_result(user_text: str, result: ProbeResult) -> bool:
        decision = None
        climate = None
        relationship = state.orchestrator.relationship
        if (
            relationship is not None
            and state.config.proactive.relationship.enabled
        ):
            _act, decision = relationship.on_user_act("instrumental")
            climate = decision.climate
        outcome = await state.orchestrator.handle_initiate(
            session_id=session_id,
            kind="computer_use",
            instruction=build_computer_use_instruction(
                user_text=user_text,
                summary=result.summary,
                ok=result.ok,
            ),
            history_marker=computer_use_history_content(user_text),
            input_record=cu_record,
            send=send,
            retrieve_memory=False,
            climate=climate,
            decision=decision,
            context_tags=["computer_use"],
        )
        return outcome == "sent"

    async def _send_agent_terminal(
        result: ProbeResult,
        *,
        user_text: str,
        speak: bool,
    ) -> None:
        await send(
            msg_computer_use_done(
                result.run_id,
                ok=result.ok,
                summary=result.summary,
            )
        )
        if not speak:
            await send(
                msg_chat_response(
                    AGENT_CANCELLED_REPLY
                    if result.reason == "cancelled"
                    else AGENT_SPEAK_FALLBACK,
                    context_used="computer_use",
                )
            )
            return
        spoken = False
        try:
            spoken = await _speak_computer_use_result(user_text, result)
        except Exception as exc:
            logger.error("computer_use initiate failed session=%s reason=%s", session_id, failure_code(exc))
        if not spoken:
            await send(
                msg_chat_response(
                    AGENT_SPEAK_FALLBACK,
                    context_used="computer_use",
                )
            )

    async def _run_computer_use_session(
        *,
        mode: str,
        user_text: str = "",
    ) -> None:
        nonlocal inflight_kind, cu_run_id
        inflight_kind = "computer_use"
        _mark_generation(state, session_id, "computer_use")
        state.hub.set_busy(session_id, True)
        begin_hands(state)
        if state.scheduler is not None:
            state.scheduler.note_user_activity()
        cfg = state.config.computer_use
        sent_terminal = False
        cu_run_id = str(uuid.uuid4())
        cu_generation = generation_id
        _drain_cu_observations()
        cancelled = ProbeResult(
            ok=False,
            summary="cancelled",
            run_id=cu_run_id,
            steps_completed=0,
            reason="cancelled",
        )
        failed = ProbeResult(
            ok=False,
            summary="internal_error",
            run_id=cu_run_id,
            steps_completed=0,
            reason="observation_failed",
        )
        try:
            if mode == "probe":
                if not cfg.enabled or not cfg.probe_enabled:
                    logger.info(
                        "computer_use probe rejected session=%s enabled=%s probe=%s",
                        session_id,
                        cfg.enabled,
                        cfg.probe_enabled,
                    )
                    await send(
                        msg_chat_response(
                            PROBE_DISABLED_REPLY,
                            context_used="computer_use",
                        )
                    )
                    sent_terminal = True
                    return
                result = await run_probe(
                    send=send,
                    wait_observation=_wait_cu_observation,
                    abort_check=lambda: generation_id != cu_generation,
                    run_id=cu_run_id,
                    max_steps=len(probe_actions()),
                )
                await _send_probe_terminal(result)
                sent_terminal = True
                return
            result = await run_vision_agent(
                send=send,
                wait_observation=_wait_cu_observation,
                client=VisionClient(state.config.planner, cfg),
                user_text=user_text,
                abort_check=lambda: generation_id != cu_generation,
                run_id=cu_run_id,
                max_steps=max(1, int(cfg.max_steps or 8)),
            )
            await _send_agent_terminal(
                result,
                user_text=user_text,
                speak=result.reason != "cancelled",
            )
            sent_terminal = True
        except asyncio.CancelledError:
            logger.info("computer_use cancelled session=%s mode=%s", session_id, mode)
            if not sent_terminal:
                try:
                    if mode == "probe":
                        await _send_probe_terminal(cancelled)
                    else:
                        await _send_agent_terminal(
                            cancelled,
                            user_text=user_text,
                            speak=False,
                        )
                except Exception:
                    logger.exception(
                        "computer_use cancel notify failed session=%s",
                        session_id,
                    )
            raise
        except Exception:
            logger.exception("computer_use error session=%s mode=%s", session_id, mode)
            if not sent_terminal:
                try:
                    if mode == "probe":
                        await _send_probe_terminal(failed)
                    else:
                        await _send_agent_terminal(
                            failed,
                            user_text=user_text,
                            speak=True,
                        )
                except Exception:
                    pass
        finally:
            end_hands(state, stopped=generation_id != cu_generation)
            inflight_kind = None
            _mark_generation(state, session_id, None)
            cu_run_id = None
            _drain_cu_observations()
            state.hub.set_busy(session_id, False)

    async def _run_computer_use_probe() -> None:
        await _run_computer_use_session(mode="probe")

    async def _run_computer_use_agent(user_text: str) -> None:
        await _run_computer_use_session(mode="agent", user_text=user_text)

    async def _run_routed_user_turn(
        content: str,
        options: dict[str, Any],
        request_json: str,
        started_at: float,
        abort_check,
        image: ImagePayload | None,
        interrupt_ctx: InnerState | None = None,
        dialogue_turn: int = 0,
    ) -> None:
        nonlocal inflight_user, cu_record
        cfg = state.config.computer_use
        if not cfg.enabled or is_denied_computer_use(content):
            await _run_chat(
                content,
                options,
                request_json,
                started_at,
                abort_check,
                image,
                interrupt_ctx=interrupt_ctx,
                dialogue_turn=dialogue_turn,
            )
            return

        operated = False
        record = state.conversations.new_round()
        state.hub.set_busy(session_id, True)
        try:
            if abort_check is None:
                await state.conversations.record(record, session_id, 'user', content)
            router = ComputerUseRouter(state.config.planner, cfg)
            history = await asyncio.to_thread(state.conversations.get_history, session_id, exclude=(record.id,))

            async def route() -> bool:
                return await router.should_operate(content, history=history)

            async def run_chat(gated_send) -> None:
                await _run_chat(
                    content,
                    options,
                    request_json,
                    started_at,
                    abort_check,
                    image,
                    send_fn=gated_send,
                    release_busy=False,
                    input_record=record,
                    interrupt_ctx=interrupt_ctx,
                    dialogue_turn=dialogue_turn,
                )

            async def run_cu() -> None:
                nonlocal inflight_user, cu_record
                inflight_user = None
                if not record.seqs:
                    await state.conversations.record(record, session_id, 'user', content)
                if record.epoch != state.conversations.epoch:
                    return
                cu_record = record
                logger.info(
                    "computer_use agent start session=%s text=%r",
                    session_id,
                    content,
                )
                await _run_computer_use_agent(content)

            operated = await race_route_and_chat(
                route=route,
                run_chat=run_chat,
                run_cu=run_cu,
                send=send,
            )
        finally:
            cu_record = None
            state.conversations.finish_round(record)
            if not operated:
                state.hub.set_busy(session_id, False)
            _abandon_memory_turn(state.orchestrator, dialogue_turn, "turn_not_chat")

    async def _interrupt_generation(*, restore_inflight: bool) -> None:
        nonlocal chat_task, generation_id, inflight_user
        generation_id += 1
        if restore_inflight and inflight_user:
            turn_buffer.prepend(inflight_user)
            _sync_listen_pending()
            inflight_user = None
        if chat_task is not None and not chat_task.done():
            chat_task.cancel()
            try:
                await chat_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception(
                    "Error while interrupting chat task session=%s", session_id
                )

    async def _interrupt_for_qq() -> None:
        await _interrupt_generation(restore_inflight=False)

    state.generation_interrupts[session_id] = _interrupt_for_qq

    async def _reset_context() -> None:
        nonlocal listen_turn, turn_buffer, wait_extended
        await _cancel_commit()
        _clear_inflight()
        await _interrupt_generation(restore_inflight=False)
        _abandon_memory_turn(state.orchestrator, listen_turn, "context_reset")
        listen_turn = 0
        wait_extended = False
        listening = turn_buffer.listening
        turn_buffer = TurnBuffer()
        turn_buffer.set_listening(listening)
        _sync_listen_pending()
        _drain_cu_observations()

    state.context_resets[session_id] = _reset_context

    async def _commit_turn(*, force: bool = False) -> None:
        nonlocal commit_task, chat_task, inflight_user, wait_extended, generation_id
        nonlocal listen_turn
        commit_task = None
        try:
            if not force and not turn_buffer.listening:
                return
            image = turn_buffer.pop_image()
            drained = turn_buffer.drain()
            if not drained or is_unusable_user_text(drained):
                _abandon_memory_turn(state.orchestrator, listen_turn, "empty_voice")
                listen_turn = 0
                logger.info(
                    "listen commit skipped session=%s reason=unusable text=%r",
                    session_id,
                    drained,
                )
                return
            if _qq_busy(state):
                if image is not None:
                    turn_buffer.latest_image = image
                turn_buffer.prepend(drained)
                logger.info(
                    "listen commit deferred session=%s reason=qq_busy",
                    session_id,
                )
                return
            wait_extended = False
            logger.info(
                "listen commit session=%s has_image=%s text=%r",
                session_id,
                image is not None,
                drained,
            )
            if chat_task is not None and not chat_task.done():
                await _interrupt_generation(restore_inflight=True)
            if is_probe_text(drained, state.config.computer_use.probe_token):
                logger.info("listen commit computer_use probe session=%s", session_id)
                _abandon_memory_turn(state.orchestrator, listen_turn, "computer_use_probe")
                listen_turn = 0
                inflight_user = None
                chat_task = asyncio.create_task(_run_computer_use_probe())
                return
            dialogue_turn = listen_turn
            listen_turn = 0
            if not dialogue_turn:
                dialogue_turn = _begin_memory_turn(state.orchestrator, session_id)
            transcript_ctx = _note_teacher_turn("teacher_transcript")
            my_id = generation_id
            inflight_user = drained
            started = time.perf_counter()
            request_json = json.dumps(
                {
                    "type": "transcript",
                    "content": drained,
                    "has_image": image is not None,
                },
                ensure_ascii=False,
            )
            chat_task = asyncio.create_task(
                _run_routed_user_turn(
                    drained,
                    {},
                    request_json,
                    started,
                    lambda: generation_id != my_id,
                    image,
                    interrupt_ctx=transcript_ctx,
                    dialogue_turn=dialogue_turn,
                )
            )
        finally:
            _sync_listen_pending()

    async def _commit_after(delay_sec: float) -> None:
        try:
            await asyncio.sleep(delay_sec)
            await _commit_turn()
        except asyncio.CancelledError:
            raise

    def _schedule_commit() -> None:
        nonlocal commit_task, wait_extended
        wait_extended = False
        if commit_task is not None and not commit_task.done():
            commit_task.cancel()
        delay_ms = listen_cfg.silence_commit_ms
        if looks_incomplete(turn_buffer.last_text()):
            delay_ms = listen_cfg.incomplete_commit_ms
            wait_extended = True
        commit_task = asyncio.create_task(_commit_after(max(0.05, delay_ms / 1000.0)))

    async def _run_interact(action: str, duration_ms: int) -> None:
        nonlocal inflight_kind
        inflight_kind = "interact"
        _mark_generation(state, session_id, "interact")
        state.hub.set_busy(session_id, True)
        if state.scheduler is not None:
            state.scheduler.note_user_activity()
        interact_ctx = _note_teacher_turn("teacher_touched")
        try:
            await state.orchestrator.handle_interact(
                session_id=session_id,
                action=action,
                duration_ms=duration_ms,
                send=send,
                interrupt_ctx=interact_ctx,
                on_life_action=_on_life_action,
            )
        except asyncio.CancelledError:
            logger.info("interact cancelled session=%s action=%s", session_id, action)
            raise
        except Exception as exc:
            logger.error("interact error session=%s action=%s reason=%s", session_id, action, failure_code(exc))
            try:
                await send(msg_error(CODE_INTERNAL, str(exc)))
            except Exception:
                pass
        finally:
            inflight_kind = None
            _mark_generation(state, session_id, None)
            state.hub.set_busy(session_id, False)

    thought_cfg = getattr(getattr(state.config, "life", None), "thought", None)
    if getattr(thought_cfg, "enabled", False):
        from .life.thought.loop import greet_on_connect

        async def _run_arrival_thought() -> None:
            nonlocal inflight_kind
            inflight_kind = "welcome"
            _mark_generation(state, session_id, "welcome")
            try:
                await greet_on_connect(state, session_id=session_id)
            except asyncio.CancelledError:
                logger.info("welcome cancelled session=%s", session_id)
                raise
            except Exception:
                logger.exception("welcome error session=%s", session_id)
            finally:
                inflight_kind = None
                _mark_generation(state, session_id, None)

        chat_task = asyncio.create_task(_run_arrival_thought())
    else:
        logger.info("welcome skipped session=%s reason=thought_disabled", session_id)

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning(
                    "WS invalid JSON session=%s raw=%s",
                    session_id,
                    preview(raw, 200),
                )
                await send(msg_error(CODE_INVALID_JSON, "Invalid JSON"))
                continue

            if not isinstance(data, dict):
                logger.warning("WS non-object message session=%s", session_id)
                await send(msg_error(CODE_BAD_REQUEST, "Message must be a JSON object"))
                continue

            msg_type = data.get("type")
            if state.context_gate.locked():
                async with state.context_gate:
                    pass
            try:
                if msg_type == TYPE_PING:
                    logger.debug("WS ping session=%s", session_id)
                    await send(msg_pong())
                elif msg_type == TYPE_CLEAR_SESSION:
                    logger.info("WS clear_session session=%s", session_id)
                    await state.reset_context()
                    await send(msg_result(True, "session cleared"))
                elif msg_type == TYPE_GET_STATS:
                    logger.info("WS get_stats session=%s", session_id)
                    await send(
                        msg_stats(
                            {
                                "session_id": session_id,
                                "memory_count": state.orchestrator.memory_store.count(),
                                **state.orchestrator.stats,
                            }
                        )
                    )
                elif msg_type == TYPE_CHAT:
                    qq_busy = _qq_busy(state)
                    busy = (
                        (chat_task is not None and not chat_task.done())
                        or state.hub.is_busy(session_id)
                        or qq_busy
                    )
                    if busy:
                        if (not qq_busy) and (
                            inflight_kind == "interact"
                            or teacher_turn_aborts_hands(inflight_kind)
                        ):
                            logger.info(
                                "WS chat preempts %s session=%s",
                                inflight_kind,
                                session_id,
                            )
                            await _interrupt_generation(restore_inflight=False)
                        else:
                            logger.warning(
                                "WS chat rejected session=%s reason=in_progress",
                                session_id,
                            )
                            await send(
                                msg_error(
                                    CODE_BAD_REQUEST,
                                    "A chat request is already in progress",
                                )
                            )
                            continue
                    chat_recv_at = time.perf_counter()
                    content = data.get("content", "")
                    options = data.get("options") or {}
                    if not isinstance(options, dict):
                        options = {}
                    image = parse_optional_image(data)
                    logger.info(
                        "WS chat recv session=%s options=%s has_image=%s bytes=%s "
                        "content=%r",
                        session_id,
                        options,
                        image is not None,
                        len(image.data) if image is not None else 0,
                        content,
                    )
                    if is_unusable_user_text(str(content)):
                        logger.warning(
                            "WS chat dropped session=%s reason=unusable_user_text "
                            "content=%r",
                            session_id,
                            content,
                        )
                        begin_trace(
                            started_at=chat_recv_at,
                            request_json=redact_request_json(raw),
                        )
                        await send(
                            msg_chat_response(
                                ASR_FALLBACK_REPLY,
                                context_used="asr_filter",
                                latency=0.0,
                                emotion=ASR_FALLBACK_EMOTION,
                            )
                        )
                        continue
                    if image is not None:
                        asyncio.create_task(_persist_screenshot(image))
                    if is_probe_text(
                        str(content),
                        state.config.computer_use.probe_token,
                    ):
                        logger.info("WS computer_use probe session=%s", session_id)
                        chat_task = asyncio.create_task(_run_computer_use_probe())
                        continue
                    dialogue_turn = _begin_memory_turn(state.orchestrator, session_id)
                    spoke_ctx = _note_teacher_turn("teacher_spoke")
                    chat_task = asyncio.create_task(
                        _run_routed_user_turn(
                            str(content),
                            options,
                            redact_request_json(raw),
                            chat_recv_at,
                            None,
                            image,
                            interrupt_ctx=spoke_ctx,
                            dialogue_turn=dialogue_turn,
                        )
                    )
                elif msg_type == TYPE_COMPUTER_USE_OBSERVATION:
                    logger.info(
                        "WS computer_use observation session=%s payload=%s",
                        session_id,
                        preview(redact_request_json(raw) or "", 240),
                    )
                    if inflight_kind != "computer_use":
                        logger.info(
                            "WS computer_use observation dropped session=%s "
                            "reason=not_in_probe",
                            session_id,
                        )
                        continue
                    await cu_observations.put(data)
                elif msg_type == TYPE_INTERACT:
                    if not state.config.interact.enabled:
                        logger.info(
                            "WS interact rejected session=%s reason=disabled",
                            session_id,
                        )
                        await send(msg_error(CODE_BAD_REQUEST, "Interact is disabled"))
                        continue
                    spec = resolve_interact_action(data.get("action"))
                    if spec is None:
                        logger.warning(
                            "WS interact rejected session=%s reason=unknown_action action=%r",
                            session_id,
                            data.get("action"),
                        )
                        await send(
                            msg_error(CODE_BAD_REQUEST, "Unknown interact action")
                        )
                        continue
                    if (chat_task is not None and not chat_task.done()) or state.hub.is_busy(
                        session_id
                    ):
                        logger.info(
                            "WS interact dropped session=%s reason=busy kind=%s action=%s",
                            session_id,
                            inflight_kind,
                            spec.action,
                        )
                        continue
                    duration_ms = parse_duration_ms(data.get("duration_ms"))
                    logger.info(
                        "WS interact recv session=%s action=%s duration_ms=%s",
                        session_id,
                        spec.action,
                        duration_ms,
                    )
                    chat_task = asyncio.create_task(
                        _run_interact(spec.action, duration_ms)
                    )
                elif msg_type == TYPE_LISTEN_STATE:
                    raw_state = data.get("state") or data.get("listening")
                    if isinstance(raw_state, bool):
                        listening = raw_state
                    else:
                        listening = str(raw_state or "").strip().lower() in {
                            "on",
                            "true",
                            "1",
                            "start",
                        }
                    logger.info(
                        "WS listen_state session=%s listening=%s",
                        session_id,
                        listening,
                    )
                    await _cancel_commit()
                    wait_extended = False
                    if listening:
                        _abandon_memory_turn(
                            state.orchestrator, listen_turn, "listen_restarted"
                        )
                        listen_turn = 0
                        turn_buffer.set_listening(True)
                        _sync_listen_pending()
                        state.hub.set_listening(session_id, True)
                        _note_life("listen_on")
                    else:
                        logger.info(
                            "WS listen stop flush session=%s pending=%r",
                            session_id,
                            turn_buffer.joined(),
                        )
                        await _commit_turn(force=True)
                        turn_buffer.set_listening(False)
                        _sync_listen_pending()
                        state.hub.set_listening(session_id, False)
                        _note_life("listen_off")
                elif msg_type == TYPE_TRANSCRIPT:
                    text = str(data.get("content") or data.get("text") or "")
                    speaker = normalize_speaker(data.get("speaker"))
                    is_final = bool(data.get("is_final", True))
                    silence_ms = int(data.get("silence_ms") or 0)
                    segment_id = str(data.get("segment_id") or "")
                    image = parse_optional_image(data)
                    logger.info(
                        "WS transcript session=%s final=%s speaker=%s silence_ms=%s "
                        "segment=%s has_image=%s bytes=%s content=%r",
                        session_id,
                        is_final,
                        speaker,
                        silence_ms,
                        segment_id,
                        image is not None,
                        len(image.data) if image is not None else 0,
                        text,
                    )
                    if not turn_buffer.listening:
                        logger.info(
                            "WS transcript ignored session=%s reason=not_listening",
                            session_id,
                        )
                        continue
                    if not is_final:
                        continue
                    if not is_teacher_speaker(speaker):
                        logger.info(
                            "WS transcript dropped session=%s reason=non_teacher speaker=%s",
                            session_id,
                            speaker,
                        )
                        continue
                    if is_unusable_user_text(text):
                        logger.info(
                            "WS transcript dropped session=%s reason=unusable content=%r",
                            session_id,
                            text,
                        )
                        continue
                    if state.scheduler is not None:
                        state.scheduler.note_user_activity()
                    _abandon_memory_turn(
                        state.orchestrator, listen_turn, "new_voice_segment"
                    )
                    listen_turn = _begin_memory_turn(state.orchestrator, session_id)
                    turn_buffer.push(
                        text=text,
                        speaker=speaker,
                        segment_id=segment_id,
                        silence_ms=silence_ms,
                        image=image,
                    )
                    _sync_listen_pending()
                    if image is not None:
                        asyncio.create_task(_persist_screenshot(image))
                    _schedule_commit()
                elif msg_type == TYPE_GLANCE_FRAME:
                    asyncio.create_task(_accept_glance(data))
                elif msg_type == TYPE_GLANCE_REFUSED:
                    request_id = str(data.get("request_id") or "")
                    accepted = apply_glance_refusal(state, request_id)
                    logger.info(
                        "WS glance_refused session=%s request_id=%s accepted=%s",
                        session_id,
                        request_id,
                        accepted,
                    )
                elif msg_type == TYPE_INTERRUPT:
                    logger.info("WS interrupt session=%s", session_id)
                    if teacher_turn_aborts_hands(inflight_kind):
                        await _interrupt_generation(restore_inflight=True)
                        _note_teacher_turn("teacher_interrupt")
                    else:
                        _note_teacher_turn("teacher_interrupt")
                        await _interrupt_generation(restore_inflight=True)
                    if state.scheduler is not None:
                        state.scheduler.note_user_activity()
                else:
                    logger.warning(
                        "WS unknown type session=%s type=%r",
                        session_id,
                        msg_type,
                    )
                    await send(msg_error(CODE_BAD_REQUEST, f"Unknown type: {msg_type}"))
            except Exception as exc:
                logger.exception("Handler error session=%s", session_id)
                await send(msg_error(CODE_INTERNAL, str(exc)))
    except WebSocketDisconnect:
        logger.info("WS disconnected session=%s", session_id)
    finally:
        if commit_task is not None and not commit_task.done():
            commit_task.cancel()
            try:
                await commit_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception(
                    "Error while cancelling listen commit session=%s", session_id
                )
        if chat_task is not None and not chat_task.done():
            chat_task.cancel()
            try:
                await chat_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Error while cancelling chat task session=%s", session_id)
        _abandon_memory_turn(state.orchestrator, listen_turn, "disconnected")
        listen_turn = 0
        state.generation_interrupts.pop(session_id, None)
        state.context_resets.pop(session_id, None)
        state.hub.unregister(session_id)
        state.note_listen_pending(session_id, False)
        from .conversation import LEAVE_TEXT
        from .life.thought.triggers import note_left

        try:
            await state.conversations.record(None, session_id, "event", LEAVE_TEXT, kind="leave")
        finally:
            state.conversations.drop(session_id)
            _note_life("teacher_left")
        note_left(state, now=datetime.now())
