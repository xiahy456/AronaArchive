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

"""Intent parsing and gating (V2.5 element-array draft schema).

The card no longer carries speak/silence flags. Whether Arona opens her mouth
is derived from the draft items themselves: text items are spoken lines,
emotion items are face changes, and an empty array is silence.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from ..channel import normalize_method
from ..draft import (
    DraftItem,
    first_emotion,
    has_text,
    parse_draft,
    stored_content,
    text_item,
)
from ..relationship.events import DEFAULT_USER_ACT, normalize_user_act
from .emotions import DEFAULT_EMOTION

logger = logging.getLogger(__name__)

_JSON_OBJECT_RE = re.compile(r"\{[\s\S]*\}")


def _as_bool(value: object | None, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return default


@dataclass
class IntentCard:
    """V2.5 intent: an ordered draft element array + followup_ok + user_act."""

    items: list[DraftItem] = field(default_factory=list)
    followup_ok: bool = False
    user_act: str = DEFAULT_USER_ACT
    method: str = ""

    def __post_init__(self) -> None:
        # Enforce the element model no matter how the card was built:
        # text values always carry their trailing stop removed.
        self.items = [
            text_item(item.value) if item.kind == "text" else item
            for item in self.items
        ]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> IntentCard | None:
        """None when the model did not output a draft at all (hard failure)."""
        if "draft" not in data:
            logger.info("planner gate failed: draft key missing")
            return None
        method = normalize_method(data.get("method"))
        items = parse_draft(data.get("draft"), method=method or "direct")
        followup_ok = _as_bool(data.get("followup_ok"), False)
        if not has_text(items):
            followup_ok = False
        return cls(
            items=items,
            followup_ok=followup_ok,
            user_act=normalize_user_act(data.get("user_act")),
            method=method,
        )

    @property
    def speaks(self) -> bool:
        """True when the draft contains at least one spoken sentence."""
        return has_text(self.items)

    @property
    def emotion(self) -> str:
        """First face change of the draft; normal when absent."""
        return first_emotion(self.items, default=DEFAULT_EMOTION)

    @property
    def text(self) -> str:
        """Stored-dialogue form of the draft for this method."""
        return stored_content(self.items, method=self.method or "direct")


def extract_json_object(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    candidates = [raw]
    match = _JSON_OBJECT_RE.search(raw)
    if match:
        candidates.append(match.group(0))
    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def parse_and_gate_intent(raw_text: str) -> IntentCard | None:
    """Parse planner output into a gated IntentCard, or None on hard failure.

    An empty draft array is a deliberate silence, not a failure; a missing
    draft key is a hard failure so the caller falls back to the local model.
    """
    data = extract_json_object(raw_text)
    if data is None:
        return None
    return IntentCard.from_dict(data)


LIFE_ACTIONS: frozenset[str] = frozenset(
    {"speak", "continue_activity", "emotion_only"}
)


def resolve_life_action(
    intent: IntentCard | None,
    *,
    suggested_silence: bool = False,
) -> str:
    """Loop-recognized action, derived from the draft items themselves."""
    if suggested_silence:
        return "continue_activity"
    if intent is None:
        return "speak"
    if intent.speaks:
        return "speak"
    if intent.items:
        return "emotion_only"
    return "continue_activity"
