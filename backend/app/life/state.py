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

"""Arona's private inner state — not relationship climate, not a draft face."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Literal

Activity = Literal[
    "idle_in_classroom",
    "looking_at_teacher",
    "thinking",
    "resting",
    "using_computer",
]

Attention = Literal["teacher", "self", "rumination", "diffuse"]

PrivateMood = Literal["calm", "bright", "weary", "preoccupied", "sleepy"]

DEFAULT_ACTIVITY: Activity = "idle_in_classroom"
DEFAULT_ATTENTION: Attention = "diffuse"
DEFAULT_MOOD: PrivateMood = "calm"
MAX_RUMINATION = 2
MAX_THOUGHT_RUMINATION = 1
THOUGHT_RUMINATION_PREFIX = "thought-"

ImpulseKind = Literal[
    "welcome",
    "festival",
    "breakfast",
    "lunch",
    "dinner",
    "sleep",
    "idle",
    "goal",
    "commitment",
    "mood_followup",
    "thought",
]
IMPULSE_KINDS: frozenset[str] = frozenset(
    {
        "welcome",
        "festival",
        "breakfast",
        "lunch",
        "dinner",
        "sleep",
        "idle",
        "goal",
        "commitment",
        "mood_followup",
        "thought",
    }
)

ACTIVITIES: frozenset[str] = frozenset(
    {
        "idle_in_classroom",
        "looking_at_teacher",
        "thinking",
        "resting",
        "using_computer",
    }
)
SPOKE_CHANNELS: frozenset[str] = frozenset({"direct", "message"})
ATTENTIONS: frozenset[str] = frozenset(
    {"teacher", "self", "rumination", "diffuse"}
)
PRIVATE_MOODS: frozenset[str] = frozenset(
    {"calm", "bright", "weary", "preoccupied", "sleepy"}
)

_DT_FMT = "%Y-%m-%dT%H:%M:%S"


def format_life_dt(value: datetime | None) -> str:
    if value is None:
        return ""
    return value.strftime(_DT_FMT)


def parse_life_dt(raw: object) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, _DT_FMT)
    except ValueError:
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None


def retain_rumination(items: list[Rumination]) -> list[Rumination]:
    """Keep newest impulse concerns and one thought concern. They do not displace each other.

    Non-thought ids share the existing impulse budget. A list with only those
    ids still keeps the newest ``MAX_RUMINATION`` items.
    """
    thoughts = [item for item in items if item.id.startswith(THOUGHT_RUMINATION_PREFIX)]
    others = [item for item in items if not item.id.startswith(THOUGHT_RUMINATION_PREFIX)]
    keep_thought = {id(item) for item in thoughts[-MAX_THOUGHT_RUMINATION:]}
    keep_other = {id(item) for item in others[-MAX_RUMINATION:]}
    return [
        item
        for item in items
        if id(item) in keep_thought or id(item) in keep_other
    ]


def _one_of(value: object, allowed: frozenset[str], default: str) -> str:
    text = str(value or "").strip()
    if text in allowed:
        return text
    return default


@dataclass
class Impulse:
    """One pending urge. Not relationship climate; the loop may ignore it."""

    kind: ImpulseKind
    created_at: datetime | None = None
    source_id: str = ""
    hint: str = ""
    instruction: str = ""
    history_marker: str = ""
    retrieve_memory: bool = False
    memory_query: str = ""
    extra_memories: tuple[str, ...] = ()
    due_soon: bool = False
    allow_speak: bool = True
    first_in_slot: bool = False
    slot_id: str = ""
    date_key: str = ""
    from_thought: bool = False
    await_channel: str = ""
    style_guard: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "kind": self.kind,
            "created_at": format_life_dt(self.created_at),
            "source_id": self.source_id,
            "hint": self.hint,
            "instruction": self.instruction,
            "history_marker": self.history_marker,
            "retrieve_memory": self.retrieve_memory,
            "memory_query": self.memory_query,
            "extra_memories": list(self.extra_memories),
            "due_soon": self.due_soon,
            "allow_speak": self.allow_speak,
            "first_in_slot": self.first_in_slot,
            "slot_id": self.slot_id,
            "date_key": self.date_key,
            "from_thought": self.from_thought,
        }
        if self.await_channel:
            payload["await_channel"] = self.await_channel
        if self.style_guard:
            payload["style_guard"] = self.style_guard
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Impulse | None:
        if not isinstance(data, dict):
            return None
        kind = str(data.get("kind") or "").strip()
        if kind not in IMPULSE_KINDS:
            return None
        extras_raw = data.get("extra_memories") or []
        extras: list[str] = []
        if isinstance(extras_raw, list):
            extras = [str(item).strip() for item in extras_raw if str(item).strip()]
        return cls(
            kind=kind,  # type: ignore[arg-type]
            created_at=parse_life_dt(data.get("created_at")),
            source_id=str(data.get("source_id") or "").strip(),
            hint=str(data.get("hint") or "").strip(),
            instruction=str(data.get("instruction") or "").strip(),
            history_marker=str(data.get("history_marker") or "").strip(),
            retrieve_memory=bool(data.get("retrieve_memory", False)),
            memory_query=str(data.get("memory_query") or "").strip(),
            extra_memories=tuple(extras),
            due_soon=bool(data.get("due_soon", False)),
            allow_speak=bool(data.get("allow_speak", True)),
            first_in_slot=bool(data.get("first_in_slot", False)),
            slot_id=str(data.get("slot_id") or "").strip(),
            date_key=str(data.get("date_key") or "").strip(),
            from_thought=bool(data.get("from_thought", False)),
            style_guard=str(data.get("style_guard") or ""),
            await_channel=_one_of(
                data.get("await_channel"),
                frozenset({"client", "napcat"}),
                "",
            ),
        )


@dataclass
class Rumination:
    """Unspoken concern. Care / follow-up windows may fill this."""

    id: str
    content: str
    created_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "content": self.content,
            "created_at": format_life_dt(self.created_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Rumination | None:
        if not isinstance(data, dict):
            return None
        item_id = str(data.get("id") or "").strip()
        content = str(data.get("content") or "").strip()
        if not item_id or not content:
            return None
        return cls(
            id=item_id,
            content=content,
            created_at=parse_life_dt(data.get("created_at")),
        )


@dataclass
class InnerState:
    activity: Activity = DEFAULT_ACTIVITY
    attention: Attention = DEFAULT_ATTENTION
    private_mood: PrivateMood = DEFAULT_MOOD
    rumination: list[Rumination] = field(default_factory=list)
    pending_impulse: Impulse | None = None
    can_hear: bool = False
    spoke_at: dict[str, datetime] = field(default_factory=dict)
    last_event_at: datetime | None = None
    activity_since: datetime | None = None

    def clone(self) -> InnerState:
        impulse = self.pending_impulse
        copied_impulse = None
        if impulse is not None:
            copied_impulse = Impulse(
                kind=impulse.kind,
                created_at=impulse.created_at,
                source_id=impulse.source_id,
                hint=impulse.hint,
                instruction=impulse.instruction,
                history_marker=impulse.history_marker,
                retrieve_memory=impulse.retrieve_memory,
                memory_query=impulse.memory_query,
                extra_memories=impulse.extra_memories,
                due_soon=impulse.due_soon,
                allow_speak=impulse.allow_speak,
                first_in_slot=impulse.first_in_slot,
                slot_id=impulse.slot_id,
                date_key=impulse.date_key,
                from_thought=impulse.from_thought,
                style_guard=impulse.style_guard,
                await_channel=impulse.await_channel,
            )
        return replace(
            self,
            rumination=[
                Rumination(
                    id=item.id,
                    content=item.content,
                    created_at=item.created_at,
                )
                for item in self.rumination
            ],
            pending_impulse=copied_impulse,
            spoke_at=dict(self.spoke_at),
        )

    def has_rumination(self) -> bool:
        return bool(self.rumination)

    def with_rumination(self, items: list[Rumination]) -> InnerState:
        """Keep impulse concerns and at most one thought concern."""
        copied = self.clone()
        copied.rumination = retain_rumination(list(items))
        return copied

    def to_dict(self) -> dict[str, Any]:
        return {
            "activity": self.activity,
            "attention": self.attention,
            "private_mood": self.private_mood,
            "rumination": [item.to_dict() for item in self.rumination],
            "pending_impulse": (
                self.pending_impulse.to_dict() if self.pending_impulse else None
            ),
            "can_hear": self.can_hear,
            "spoke_at": {
                channel: format_life_dt(stamp)
                for channel, stamp in self.spoke_at.items()
                if channel in SPOKE_CHANNELS
            },
            "last_event_at": format_life_dt(self.last_event_at),
            "activity_since": format_life_dt(self.activity_since),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> InnerState:
        if not data:
            return cls()
        rumination: list[Rumination] = []
        raw_items = data.get("rumination") or []
        if isinstance(raw_items, list):
            for raw in raw_items:
                item = Rumination.from_dict(raw if isinstance(raw, dict) else None)
                if item is not None:
                    rumination.append(item)
        rumination = retain_rumination(rumination)
        raw_impulse = data.get("pending_impulse")
        pending = Impulse.from_dict(raw_impulse if isinstance(raw_impulse, dict) else None)
        return cls(
            activity=_one_of(  # type: ignore[arg-type]
                data.get("activity"), ACTIVITIES, DEFAULT_ACTIVITY
            ),
            attention=_one_of(  # type: ignore[arg-type]
                data.get("attention"), ATTENTIONS, DEFAULT_ATTENTION
            ),
            private_mood=_one_of(  # type: ignore[arg-type]
                data.get("private_mood"), PRIVATE_MOODS, DEFAULT_MOOD
            ),
            rumination=rumination,
            pending_impulse=pending,
            can_hear=bool(data.get("can_hear", False)),
            spoke_at=_parse_spoke_at(data),
            last_event_at=parse_life_dt(data.get("last_event_at")),
            activity_since=parse_life_dt(data.get("activity_since")),
        )


def _parse_spoke_at(data: dict[str, Any]) -> dict[str, datetime]:
    """Per-channel spoke clocks. A legacy last_spoke_at string reads as direct."""
    stamps: dict[str, datetime] = {}
    raw = data.get("spoke_at")
    if isinstance(raw, dict):
        for channel, value in raw.items():
            key = str(channel or "").strip()
            if key not in SPOKE_CHANNELS:
                continue
            stamp = parse_life_dt(value)
            if stamp is not None:
                stamps[key] = stamp
    legacy = parse_life_dt(data.get("last_spoke_at"))
    if legacy is not None and "direct" not in stamps:
        stamps["direct"] = legacy
    return stamps
