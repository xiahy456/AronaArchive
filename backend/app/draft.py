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

"""Draft element model: ordered text/emotion items (V2.5 draft schema).

The planner draft is no longer one string chopped up by punctuation. It is an
ordered array the model already segmented by meaning: text items are spoken
lines, emotion items are face changes, and the empty array is silence. This
module is the single home of that element model, plus the legacy punctuation
splitter used when a plain spoken line (local GGUF fallback, crisis fallback)
still has to become items.
"""

from __future__ import annotations

import logging
import unicodedata
from dataclasses import dataclass
from typing import Literal

from .channel import METHOD_DIRECT, METHOD_MESSAGE, normalize_method
from .emoji_catalog import lookup_emoji
from .emotions import DEFAULT_EMOTION, normalize_emotion

logger = logging.getLogger(__name__)

ItemKind = Literal["text", "emotion"]

# QQ sticker line recorded into the dialogue log / planner prompts.
EMOJI_PLACEHOLDER_FMT = "（表情包：{description}）"


# ---------------------------------------------------------------------------
# Element model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DraftItem:
    """One ordered draft element: a spoken sentence or a face change."""

    kind: ItemKind
    value: str

    def wire(self) -> dict[str, str]:
        """chat_response wire form: {"text": ...} or {"emotion": ...}."""
        if self.kind == "emotion":
            return {"emotion": self.value}
        return {"text": self.value}


def strip_tail_stop(text: str) -> str:
    """Drop a trailing period or comma. Ellipsis and a two-dot run stay."""
    clause = (text or "").strip()
    while clause:
        if clause.endswith("…") or clause.endswith(".."):
            return clause
        if clause[-1] in "。.，,":
            clause = clause[:-1].rstrip()
            continue
        return clause
    return clause


def text_item(value: str) -> DraftItem:
    """One spoken sentence element with its trailing stop removed."""
    return DraftItem("text", strip_tail_stop(value))


def emotion_item(value: str) -> DraftItem:
    """One face-change element."""
    return DraftItem("emotion", (value or "").strip())


def text_items(text: str) -> list[DraftItem]:
    """A plain spoken line as a single text item (tail stop dropped)."""
    clause = strip_tail_stop(text)
    return [DraftItem("text", clause)] if clause else []


def parse_draft(raw: object, *, method: str) -> list[DraftItem]:
    """Parse the planner `draft` value into validated items for one channel.

    direct: emotion values fold onto the Spine whitelist (unknown -> normal).
    message: emotion values are QQ emoji ids; unknown ids are dropped.
    A bare non-empty string is accepted as one spoken sentence (legacy output).
    """
    channel = normalize_method(method) or METHOD_DIRECT
    if isinstance(raw, str):
        return text_items(raw)
    if not isinstance(raw, list):
        return []
    items: list[DraftItem] = []
    for element in raw:
        if isinstance(element, str):
            items.extend(text_items(element))
            continue
        if not isinstance(element, dict):
            continue
        text = str(element.get("text") or "").strip()
        if text:
            items.append(text_item(text))
            continue
        face = str(element.get("emotion") or "").strip()
        if not face:
            continue
        if channel == METHOD_MESSAGE:
            if lookup_emoji(face) is None:
                logger.info(
                    "draft emotion dropped reason=unknown_emoji_id value=%s", face
                )
                continue
            items.append(emotion_item(face))
        else:
            items.append(emotion_item(normalize_emotion(face)))
    return items


def has_text(items: list[DraftItem]) -> bool:
    """True when the draft contains at least one spoken sentence."""
    return any(item.kind == "text" and item.value for item in items)


def delivers(items: list[DraftItem], *, method: str) -> bool:
    """True when the draft has anything to put on the wire for this channel.

    message can send a QQ sticker on its own; direct needs a spoken line
    (an emotion alone is only a face change there).
    """
    channel = normalize_method(method) or METHOD_DIRECT
    for item in items:
        if not item.value:
            continue
        if item.kind == "text" or channel == METHOD_MESSAGE:
            return True
    return False


def text_values(items: list[DraftItem]) -> list[str]:
    return [item.value for item in items if item.kind == "text" and item.value]


def join_texts(items: list[DraftItem]) -> str:
    """The spoken lines only, newline-separated (face changes excluded)."""
    return "\n".join(text_values(items))


def first_emotion(items: list[DraftItem], *, default: str = DEFAULT_EMOTION) -> str:
    """First face change of the draft; `default` when absent."""
    for item in items:
        if item.kind == "emotion" and item.value:
            return item.value
    return default


def stored_content(items: list[DraftItem], *, method: str) -> str:
    """Dialogue-log / prompt form of a draft.

    direct drops face changes; message records each sticker as a
    （表情包：description） line. Spoken lines stay newline-separated.
    """
    channel = normalize_method(method) or METHOD_DIRECT
    lines: list[str] = []
    for item in items:
        if item.kind == "text":
            if item.value:
                lines.append(item.value)
            continue
        if channel != METHOD_MESSAGE:
            continue
        sticker = lookup_emoji(item.value)
        if sticker is not None:
            lines.append(EMOJI_PLACEHOLDER_FMT.format(description=sticker.description))
    return "\n".join(lines)


def to_wire(items: list[DraftItem]) -> list[dict[str, str]]:
    """chat_response content array: [{"text": ...} | {"emotion": ...}]."""
    return [item.wire() for item in items]


# ---------------------------------------------------------------------------
# Legacy punctuation splitter (plain spoken lines only)
# ---------------------------------------------------------------------------

_END = frozenset("。.；;？?！!")
_COMMA = frozenset("，,")
_MIN_COMMA_WORDS = 3
# Stack stores the expected closer for each open pair.
_PAIR_OPEN = {
    "「": "」",
    "【": "】",
    "{": "}",
    "“": "”",
    "‘": "’",
    '"': '"',
    "'": "'",
}


def split_qq_clauses(text: str) -> list[str]:
    """Split a plain spoken line into message-sized clauses.

    Split on sentence marks, and on a comma after at least three words. Ending
    `。` `.` `，` `,` are removed. `……`, `...`, `..`, `？`, and `！` stay. Marks
    inside paired quotes/brackets do not split. A `.` between digits stays.
    Used only for local-GGUF / fallback lines; planner drafts are already
    segmented by meaning and are never re-split.
    """
    raw = text or ""
    if not raw.strip():
        return []
    clauses: list[str] = []
    buf: list[str] = []
    words = 0
    pair_stack: list[str] = []

    def flush() -> None:
        nonlocal words
        clause = strip_tail_stop("".join(buf).strip())
        buf.clear()
        words = 0
        if clause:
            clauses.append(clause)

    def append_char(ch: str) -> None:
        nonlocal words
        buf.append(ch)
        if _is_word(ch):
            words += 1
        elif _is_punct(ch):
            words = 0

    def in_pair() -> bool:
        return bool(pair_stack)

    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if pair_stack and ch == pair_stack[-1]:
            pair_stack.pop()
            append_char(ch)
            i += 1
            continue
        if ch in _PAIR_OPEN:
            pair_stack.append(_PAIR_OPEN[ch])
            append_char(ch)
            i += 1
            continue
        if ch == "…":
            while i < n and raw[i] == "…":
                buf.append(raw[i])
                i += 1
            words = 0
            continue
        if ch == ".":
            j = i + 1
            while j < n and raw[j] == ".":
                j += 1
            count = j - i
            if count >= 3:
                buf.extend(raw[i:j])
                i = j
                words = 0
                continue
            if (
                count == 1
                and i > 0
                and j < n
                and raw[i - 1].isdigit()
                and raw[j].isdigit()
            ):
                append_char(".")
                i = j
                continue
            if in_pair():
                buf.extend(raw[i:j])
                i = j
                words = 0
                continue
        if in_pair():
            append_char(ch)
            i += 1
            continue
        if ch in _COMMA and words < _MIN_COMMA_WORDS:
            append_char(ch)
            i += 1
            continue
        if ch in _END or ch in _COMMA:
            buf.append(ch)
            i += 1
            words = 0
            while i < n and _continues_delimiter(raw, i):
                if raw[i] == ".":
                    j = i
                    while j < n and raw[j] == ".":
                        j += 1
                    buf.extend(raw[i:j])
                    i = j
                    continue
                buf.append(raw[i])
                i += 1
            flush()
            continue
        append_char(ch)
        i += 1
    flush()
    return clauses


def _continues_delimiter(raw: str, index: int) -> bool:
    ch = raw[index]
    if ch == "…":
        return False
    if ch == ".":
        j = index + 1
        while j < len(raw) and raw[j] == ".":
            j += 1
        return (j - index) < 3
    return ch in _END or ch in _COMMA


def _is_punct(ch: str) -> bool:
    return unicodedata.category(ch).startswith("P")


def _is_word(ch: str) -> bool:
    return not ch.isspace() and not _is_punct(ch)
