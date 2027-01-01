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

"""Thought beat. After the gate allows, one private result is written, with at most one second look."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from ..journal import TEACHER_OPENED_SUMMARY, journal_of
from ..policy import SIMMER_SEC, in_rest_hours
from ..state import InnerState
from .client import ThoughtClient, thought_style_stats
from .commit import commit_inner
from .context import gather_context
from ...style.inject import quote_material
from .gate import ThoughtClocks, ThoughtDecision, ThoughtGateFacts, decide_thought
from .prompt import build_thought_system, second_hop_system
from .schema import InnerThought, parse_inner
from .sources import SourceContext, fill_need, select_sources
from .speech import maybe_offer_thought
from .store import PendingTrigger, ThoughtLedger

if TYPE_CHECKING:
    from ...ws_handler import AppState

logger = logging.getLogger(__name__)

DEFAULT_TICK_SEC = 60.0


@dataclass
class SpontaneousGap:
    """One rolled wait. Re-rolled when the band, presence, or last thought time changes."""

    online: bool | None = None
    band: str = ""
    anchored_at: datetime | None = None
    gap_sec: float = 0.0
    rolled: bool = False


def format_gate_log(decision: ThoughtDecision) -> str:
    if decision.kind:
        return f"thought gate kind={decision.kind}"
    return f"thought gate skip={decision.skip_reason or 'not_due'}"


def thought_tick_sec(state: "AppState") -> float:
    cfg = getattr(getattr(state.config, "life", None), "thought", None)
    raw = getattr(cfg, "tick_sec", DEFAULT_TICK_SEC) if cfg is not None else DEFAULT_TICK_SEC
    return max(0.2, float(raw))


async def run_thought_loop(state: "AppState") -> None:
    while True:
        await asyncio.sleep(thought_tick_sec(state))
        try:
            await thought_tick_once(state)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("thought tick failed")


async def thought_tick_once(
    state: "AppState",
    now: datetime | None = None,
    *,
    complete=None,
    source_context=None,
) -> ThoughtDecision:
    """Log the gate, then think once when a kind is selected and sources are ready."""
    at = now or datetime.now()
    engine = getattr(state, "life", None)
    if engine is None:
        decision = ThoughtDecision(skip_reason="no_life")
        logger.info("%s", format_gate_log(decision))
        return decision
    inner = engine.state
    ledger = getattr(state, "thought", None)
    if not isinstance(ledger, ThoughtLedger):
        ledger = ThoughtLedger()
    cfg = state.config.life.thought
    online = bool(state.hub.all_sessions())
    facts = ThoughtGateFacts(
        teacher_online=online,
        qq_connected=_qq_connected(state),
        in_flight=bool(getattr(state, "thought_in_flight", False)),
        session_busy=bool(state.hub.any_busy()),
        listen_uncommitted=bool(getattr(state, "listen_uncommitted", False)),
        motive_pending=False,
        resting=_resting(at),
        consolidated_today=ledger.consolidated_day == at.date().isoformat(),
        teacher_just_spoke=_teacher_just_spoke(state, at),
        spontaneous_gap_sec=_gap_sec(
            state,
            now=at,
            online=online,
            last_thought_at=ledger.last_thought_at,
            cfg=cfg,
        ),
    )
    clocks = ThoughtClocks(
        revisit_after_sec=float(cfg.revisit_after_sec),
        refractory_sec=float(cfg.refractory_sec),
        simmer_sec=float(SIMMER_SEC),
    )
    decision = decide_thought(at, inner if isinstance(inner, InnerState) else InnerState(), ledger, facts, clocks)
    logger.info("%s", format_gate_log(decision))
    if not decision.kind:
        return decision
    state.thought_in_flight = True
    try:
        outcome = await _think(
            state,
            at,
            inner if isinstance(inner, InnerState) else InnerState(),
            ledger,
            decision,
            complete=complete,
            source_context=source_context,
            motive_pending=facts.motive_pending,
        )
        decision = replace(decision, outcome=outcome)
        if outcome == "failed":
            _defer_failed_trigger(state, at, decision)
    finally:
        state.thought_in_flight = False
    return decision


async def _think(
    state: "AppState",
    now: datetime,
    inner: InnerState,
    ledger: ThoughtLedger,
    decision: ThoughtDecision,
    *,
    complete,
    source_context,
    motive_pending: bool = False,
) -> str:
    trigger = decision.queued or PendingTrigger(
        kind=decision.kind, focus_id=decision.focus_id
    )
    conversation = getattr(getattr(state, "orchestrator", None), "conversations", None)

    def version():
        return getattr(conversation, "epoch", 0), getattr(conversation, "changes", 0)

    initial = version()
    ctx = source_context if source_context is not None else await asyncio.to_thread(gather_context, state, now, trigger)
    if version() != initial:
        return ""
    sources = select_sources(trigger, now, inner, ledger, ctx)
    if sources.cancelled or not (sources.text or "").strip():
        logger.info("thought sources cancelled kind=%s", decision.kind)
        return ""
    caller = complete
    if caller is None:
        planner = getattr(getattr(state, "config", None), "planner", None)
        if planner is None:
            logger.info("thought model skipped reason=disabled_or_no_key")
            return "failed"
        thought_cfg = getattr(getattr(getattr(state, "config", None), "life", None), "thought", None)
        client = ThoughtClient(planner, thought=thought_cfg)
        if not client.enabled:
            logger.info("thought model skipped reason=disabled_or_no_key")
            return "failed"
        caller = client.complete
    style = getattr(getattr(state, "orchestrator", None), "style", None)
    guard = ctx.style.guard

    async def stale():
        return (guard and (not style or not await style.valid(guard))) or version() != initial

    cfg = getattr(state, "config", None)
    style_managed = bool(getattr(getattr(cfg, "style", None), "enabled", False))
    options = dict(
        _thought_kwargs(state), has_style=bool(ctx.style.block), style_managed=style_managed
    )
    system = build_thought_system(**options)
    if await stale():
        return ""
    with thought_style_stats(ctx.style, hop=1, stage=options.get("stage", "")):
        raw = await _invoke(caller, sources.text, system=system)
    if await stale():
        return ""
    parsed = parse_inner(raw)
    if parsed is None:
        logger.info("thought parse failed")
        return "failed"
    if _needs_second_hop(parsed):
        with thought_style_stats(ctx.style, hop=2, stage=options.get("stage", "")):
            second_raw = await _invoke(
                caller,
                _second_user(sources.text, parsed, ctx, now),
                system=second_hop_system(**options),
            )
        if await stale():
            return ""
        second = parse_inner(second_raw)
        if second is None:
            logger.info("thought second hop failed; keeping the first")
        else:
            parsed = second
    engine = state.life
    live_spoke = dict(getattr(getattr(engine, "state", None), "spoke_at", None) or {})
    next_inner = commit_inner(
        now=now,
        inner=inner,
        ledger=ledger,
        parsed=parsed,
        journal=journal_of(state),
        arona=getattr(state, "arona_memory", None),
        queued=trigger,
    )
    # Stamps written while the model call was in flight must survive this commit.
    for channel, stamp in live_spoke.items():
        if not isinstance(stamp, datetime):
            continue
        kept = next_inner.spoke_at.get(channel)
        if kept is None or stamp > kept:
            next_inner.spoke_at[channel] = stamp
    engine.state = next_inner
    store = getattr(engine, "store", None)
    if store is not None:
        store.save(next_inner)
    state.thought = ledger
    thought_store = getattr(state, "thought_store", None)
    if thought_store is not None:
        thought_store.save(ledger)
    offered_ctx = source_context if source_context is not None else ctx
    maybe_offer_thought(
        engine,
        parsed,
        now=now,
        motive_pending=motive_pending,
        hold_speech=_hold_speech(now, offered_ctx, live_spoke),
        style_guard=guard,
    )
    if decision.kind == "consolidate":
        await _write_day_summary(state, now)
    return "committed"


async def _write_day_summary(state: "AppState", now: datetime) -> None:
    cfg = getattr(getattr(state, "config", None), "memory", None)
    store = getattr(state, "summary_store", None)
    if cfg is None or store is None or not getattr(cfg, "summary_enabled", False):
        return
    memory = getattr(getattr(state, "orchestrator", None), "memory_store", None)
    episodes: list[str] = []
    if memory is not None:
        since = (now - timedelta(days=1)).timestamp()
        try:
            rows = memory.list_recent("episodic", since_ts=since, limit=30)
        except Exception:
            logger.exception("day summary episode load failed")
            rows = []
        episodes = [str(row.get("content") or "").strip() for row in rows if str(row.get("content") or "").strip()]
    state_store = getattr(state, "state_store", None)
    state_lines: list[str] = []
    if state_store is not None:
        try:
            state_lines = [str(line).strip() for line in state_store.texts() if str(line).strip()]
        except Exception:
            logger.exception("day summary state load failed")
    from ...memory.summary import build_day_summary

    try:
        text = await build_day_summary(
            cfg.extractor,
            episodes=episodes,
            state_lines=state_lines,
        )
    except Exception:
        logger.exception("day summary failed")
        return
    if text.strip():
        store.save(now.date().isoformat(), text)


def _defer_failed_trigger(state: "AppState", now: datetime, decision: ThoughtDecision) -> None:
    """Keep a failed trigger queued, but do not call the model again on the next tick."""
    queued = decision.queued
    if queued is None:
        return
    cfg = getattr(getattr(getattr(state, "config", None), "life", None), "thought", None)
    backoff = float(getattr(cfg, "failure_backoff_sec", 600) or 600)
    queued.not_before = now + timedelta(seconds=max(0.0, backoff))
    logger.info("thought retry deferred kind=%s sec=%s", queued.kind, int(backoff))
    ledger = getattr(state, "thought", None)
    store = getattr(state, "thought_store", None)
    if store is not None and isinstance(ledger, ThoughtLedger):
        store.save(ledger)


def _hold_speech(now: datetime, ctx: Any, live_spoke: Any) -> bool:
    """Hard guards only: she spoke during this thought, or a teacher line still awaits its reply.

    There is no borrowed time window any more. How soon she may follow up her own
    last line is her call, made from the materials and the planner contract.
    """
    moment = now.replace(microsecond=0)
    stamps = live_spoke if isinstance(live_spoke, dict) else {}
    if any(isinstance(stamp, datetime) and stamp >= moment for stamp in stamps.values()):
        return True
    return str(getattr(ctx, "dialogue_state", "") or "") == "unanswered"


def _needs_second_hop(parsed: InnerThought) -> bool:
    """One more look only when she named a missing section."""
    return bool(parsed.need)


def _second_user(
    text: str,
    parsed: InnerThought,
    ctx: SourceContext | None,
    now: datetime,
) -> str:
    """Original material, sections she asked for, then the first result JSON."""
    hop_ctx = ctx
    focus = (parsed.focus or "").strip()
    if hop_ctx is not None and focus:
        hop_ctx = replace(hop_ctx, focus_text=focus)
    filled = fill_need(text, parsed.need, hop_ctx, now=now)
    previous = quote_material(_previous_json(parsed))
    if not filled:
        return f"【上一次结果】\n{previous}"
    return f"{filled}\n\n【上一次结果】\n{previous}"


def _previous_json(parsed: InnerThought) -> str:
    return json.dumps(
        {
            "focus": parsed.focus,
            "thought": parsed.thought,
            "keep": parsed.keep,
            "memory_note": parsed.memory_note,
            "urge": {"speak": parsed.speak, "about": parsed.about},
            "need": list(parsed.need),
        },
        ensure_ascii=False,
    )


async def _invoke(caller: Any, user_text: str, *, system: str | None = None) -> Any:
    if system is not None and _accepts_system(caller):
        return await caller(user_text, system=system)
    return await caller(user_text)


def _thought_kwargs(state: "AppState") -> dict[str, Any]:
    stance = getattr(state, "stance", None)
    kwargs: dict[str, Any] = {}
    if stance is not None:
        kwargs["stage"] = str(getattr(stance, "committed_stage", "") or "")
    cfg = getattr(state, "config", None)
    if cfg is not None and getattr(getattr(cfg, "style", None), "enabled", False):
        kwargs["style_managed"] = True
    return kwargs


def _thought_system(state: "AppState") -> str:
    return build_thought_system(**_thought_kwargs(state))


def _accepts_system(caller: Any) -> bool:
    try:
        params = inspect.signature(caller).parameters
    except (TypeError, ValueError):
        params = {}
    if "system" in params:
        return True
    if any(item.kind == inspect.Parameter.VAR_KEYWORD for item in params.values()):
        return True
    side_effect = getattr(caller, "side_effect", None)
    if callable(side_effect):
        try:
            return "system" in inspect.signature(side_effect).parameters
        except (TypeError, ValueError):
            return False
    return False


def _gap_band(now: datetime, *, online: bool) -> str:
    if online:
        return "online"
    if in_rest_hours(now):
        return "night"
    return "away"


def _gap_limits(band: str, cfg: object) -> tuple[float, float]:
    if band == "online":
        lo = float(getattr(cfg, "spontaneous_online_min_sec", 240))
        hi = float(getattr(cfg, "spontaneous_online_max_sec", 600))
    elif band == "night":
        lo = float(getattr(cfg, "spontaneous_night_min_sec", 1200))
        hi = float(getattr(cfg, "spontaneous_night_max_sec", 2400))
    else:
        lo = float(getattr(cfg, "spontaneous_away_min_sec", 600))
        hi = float(getattr(cfg, "spontaneous_away_max_sec", 1200))
    if hi < lo:
        lo, hi = hi, lo
    return lo, hi


def _gap_sec(
    state: "AppState",
    *,
    now: datetime,
    online: bool,
    last_thought_at: datetime | None,
    cfg: object,
) -> float:
    holder = getattr(state, "thought_spontaneous_gap", None)
    if not isinstance(holder, SpontaneousGap):
        holder = SpontaneousGap()
        state.thought_spontaneous_gap = holder
    band = _gap_band(now, online=online)
    if (
        not holder.rolled
        or holder.online != online
        or holder.band != band
        or holder.anchored_at != last_thought_at
    ):
        lo, hi = _gap_limits(band, cfg)
        holder.gap_sec = lo if lo == hi else random.uniform(lo, hi)
        holder.online = online
        holder.band = band
        holder.anchored_at = last_thought_at
        holder.rolled = True
    return holder.gap_sec


def _qq_connected(state: "AppState") -> bool:
    link = getattr(state, "napcat", None)
    return bool(link is not None and getattr(link, "connected", False))


def _teacher_just_spoke(state: "AppState", now: datetime) -> bool:
    journal = getattr(state, "journal", None)
    latest: datetime | None = None
    for entry in journal.visible_entries() if hasattr(journal, "visible_entries") else getattr(journal, "entries", []):
        if str(getattr(entry, "kind", "") or "") != "teacher_interrupt":
            continue
        if str(getattr(entry, "summary", "") or "") != TEACHER_OPENED_SUMMARY:
            continue
        spoken_at = getattr(entry, "at", None)
        if isinstance(spoken_at, datetime) and (latest is None or spoken_at > latest):
            latest = spoken_at
    if latest is None:
        return False
    return (now - latest).total_seconds() <= DEFAULT_TICK_SEC


async def greet_on_connect(
    state: "AppState",
    *,
    session_id: str = "",
    now: datetime | None = None,
    complete=None,
) -> None:
    """Think once on arrival. Silence stays silence when that produces nothing."""
    del session_id
    at = now or datetime.now()
    cfg = getattr(getattr(state.config, "life", None), "thought", None)
    limit = float(getattr(cfg, "arrived_fallback_sec", 2) or 2)
    try:
        await asyncio.wait_for(
            thought_tick_once(state, at, complete=complete),
            timeout=max(0.1, limit),
        )
    except asyncio.TimeoutError:
        return


def _resting(now: datetime) -> bool:
    return in_rest_hours(now)


