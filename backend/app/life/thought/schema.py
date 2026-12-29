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

"""Parse one inner-thought JSON object. Not an IntentCard."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

_KEEPS = frozenset({"open", "drop"})
_NEEDS = frozenset({"knowledge", "recent_talk"})
THOUGHT_HISTORY_PREFIX = "她想提起："


def is_thought_history_marker(text: str | None) -> bool:
    """True when this line is Arona's urge, not something the teacher said."""
    return (text or "").strip().startswith(THOUGHT_HISTORY_PREFIX)


@dataclass
class InnerThought:
    focus: str = ""
    thought: str = ""
    keep: str = ""
    memory_note: str = ""
    speak: bool = False
    about: str = ""
    need: list[str] = field(default_factory=list)


def parse_inner(raw: str | None) -> InnerThought | None:
    """Return None when the payload cannot be committed."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    focus = str(data.get("focus") or "").strip()
    thought = str(data.get("thought") or "").strip()
    keep_raw = str(data.get("keep") or "").strip()
    keep = keep_raw if keep_raw in _KEEPS else ""
    if not focus and not thought and not keep:
        return None
    urge = data.get("urge") if isinstance(data.get("urge"), dict) else {}
    need_raw = data.get("need") if isinstance(data.get("need"), list) else []
    need = []
    for item in need_raw:
        name = str(item or "").strip()
        if name in _NEEDS and name not in need:
            need.append(name)
    return InnerThought(
        focus=focus,
        thought=thought,
        keep=keep,
        memory_note=str(data.get("memory_note") or "").strip(),
        speak=urge.get("speak") is True,
        about=str(urge.get("about") or "").strip(),
        need=need,
    )
