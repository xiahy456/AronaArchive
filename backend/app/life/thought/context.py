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

"""Load already-committed facts for one thought beat. Does not read the listen buffer."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from ...config import DEFAULT_RECENT_TALK_HOURS
from ...style.schema import EMPTY
from ..journal import journal_of
from .sources import SourceContext, TalkMessage
from .store import PendingTrigger

if TYPE_CHECKING:
    from ...ws_handler import AppState

logger = logging.getLogger(__name__)


def gather_context(
    state: "AppState",
    now: datetime,
    trigger: PendingTrigger,
) -> SourceContext:
    journal = journal_of(state)
    summaries: list[str] = []
    glance = ""
    glance_at = None
    teacher_at = None
    if journal is not None:
        for entry in journal.visible_entries() if hasattr(journal, "visible_entries") else getattr(journal, "entries", []):
            text = str(getattr(entry, "summary", "") or "").strip()
            kind = str(getattr(entry, "kind", "") or "")
            if text:
                summaries.append(text)
            if kind == "glance" and text:
                glance = text
                glance_at = getattr(entry, "at", None)
            if kind == "teacher_interrupt":
                teacher_at = getattr(entry, "at", None)
    arona = getattr(state, "arona_memory", None)
    notes: list[tuple[str, datetime | None]] = []
    if arona is not None:
        for note in getattr(arona, "notes", []) or []:
            text = str(getattr(note, "text", "") or "").strip()
            if not text:
                continue
            at = getattr(note, "at", None)
            notes.append((text, at if isinstance(at, datetime) else None))
    life_cfg = getattr(getattr(state, "config", None), "life", None)
    hours = getattr(getattr(life_cfg, "thought", None), "recent_talk_hours", DEFAULT_RECENT_TALK_HOURS)
    recent_messages, extended_messages, dialogue_state = _dialogue(state, now, hours)
    since_teacher = None
    if isinstance(teacher_at, datetime):
        since_teacher = max(0.0, (now - teacher_at).total_seconds())
    inner = getattr(getattr(state, "life", None), "state", None)
    spoke = dict(getattr(inner, "spoke_at", None) or {})
    link = getattr(state, "napcat", None)
    goals = _goals(state)
    _picked_glance = _glance_text(trigger, glance, glance_at)
    style = getattr(getattr(state, "orchestrator", None), "style", None)
    return SourceContext(
        style=style.snapshot() if style else EMPTY,
        teacher_online=bool(state.hub.all_sessions()),
        qq_connected=bool(link is not None and getattr(link, "connected", False)),
        seconds_since_teacher=since_teacher,
        seconds_since_arona_direct=_since(now, spoke.get("direct")),
        seconds_since_arona_message=_since(now, spoke.get("message")),
        dialogue_state=dialogue_state,
        journal=tuple(summaries),
        notes=tuple(notes),
        recent_messages=recent_messages,
        extended_recent_messages=extended_messages,
        goals=goals,
        glance_text=_picked_glance[0],
        glance_at=_picked_glance[1],
        memory_key=trigger.memory_key,
        memory_content=_memory_text(state, trigger),
        knowledge=_knowledge(state),
        state_lines=_state_lines(state),
    )


def _since(now: datetime, stamp: object) -> float | None:
    if not isinstance(stamp, datetime):
        return None
    return max(0.0, (now - stamp).total_seconds())


def _state_lines(state: "AppState") -> tuple[str, ...]:
    store = getattr(state, "state_store", None)
    if store is not None:
        try:
            return tuple(str(line).strip() for line in store.texts() if str(line).strip())
        except Exception:
            return ()
    memory_v2 = getattr(state, "memory_v2", None)
    if memory_v2 is None:
        memory_v2 = getattr(getattr(state, "orchestrator", None), "memory_v2", None)
    if memory_v2 is None:
        return ()
    try:
        return tuple(str(line).strip() for line in memory_v2.live_states() if str(line).strip())
    except Exception:
        return ()


def _glance_text(
    trigger: PendingTrigger,
    journal_glance: str,
    journal_at: datetime | None,
) -> tuple[str, datetime | None]:
    if trigger.kind != "glance":
        return "", None
    detail = (trigger.detail or "").strip()
    if detail:
        when = trigger.not_before if isinstance(trigger.not_before, datetime) else journal_at
        return detail, when
    if not journal_glance:
        return "", None
    return journal_glance, journal_at if isinstance(journal_at, datetime) else None


def _memory_text(state: "AppState", trigger: PendingTrigger) -> str:
    if trigger.kind != "memory" or not (trigger.memory_key or "").strip():
        return ""
    memory = getattr(getattr(state, "orchestrator", None), "memory_store", None)
    if memory is None:
        return ""
    try:
        rows = memory.get_entries([trigger.memory_key])
    except Exception:
        logger.exception("thought memory read failed")
        return ""
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        content = str(row.get("content") or "").strip()
        if content:
            return content
    return ""


def _dialogue(
    state: "AppState", now: datetime, hours: float
) -> tuple[tuple[TalkMessage, ...], tuple[TalkMessage, ...], str]:
    conversation = getattr(getattr(state, "orchestrator", None), "conversations", None)
    if conversation is None:
        return (), (), ""
    recent, extended, tail = conversation.thought_window(now, hours)
    status = ""
    if tail and tail[-1].role == "user":
        status = "unanswered"
    elif len(tail) > 1 and tail[-2].role == "user":
        status = "answered"

    def messages(rows):
        return tuple(TalkMessage(e.role, e.content,
                                 datetime.fromtimestamp(e.occurred_at).replace(microsecond=0),
                                 e.method) for e in rows)

    return messages(recent), messages(extended), status


def _goals(state: "AppState") -> tuple[tuple[str, str], ...]:
    memory = getattr(getattr(state, "orchestrator", None), "memory_store", None)
    if memory is None:
        return ()
    try:
        rows = memory.list_by_category("goal")
    except Exception:
        logger.exception("thought goal list failed")
        return ()
    found: list[tuple[str, str]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        key = str(row.get("key") or row.get("id") or "").strip()
        content = str(row.get("content") or row.get("text") or "").strip()
        if key and content:
            found.append((key, content))
    return tuple(found)


def _knowledge(state: "AppState"):
    store = getattr(state, "knowledge", None)
    if store is None or not getattr(store, "enabled", False):
        return None

    def _query(text: str) -> list[str]:
        try:
            return list(store.retrieve(text, top_k=2) or [])
        except Exception:
            logger.exception("thought knowledge query failed")
            return []

    return _query
