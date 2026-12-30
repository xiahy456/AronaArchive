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

"""Assemble chat messages with system prompt, memory, and history."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .channel import method_label
from .config import AppConfig
from .style.inject import RULES, quote_material
from .taxonomy import FACT_CATEGORIES, normalize_memory_category

# Dedicated renderer system prompt (do NOT splice yaml prompt.local_system_prompt).
# One renderer call rewrites ONE draft sentence (V2.5 per-sentence pipeline).
RENDERER_SYSTEM = """你是阿洛娜（Arona），什亭之匣的操作系统管理员。
称呼用户为「老师」，称呼自己为「我」或「阿洛娜」。
说话温柔活泼、简洁自然。不要输出思考过程或 <think> 标签。

你将收到【意图草稿】。把这一句草稿改写成阿洛娜对老师说的一句台词。只输出台词。"""
RENDERER_USER_TAIL = "请把这句意图草稿改写成阿洛娜的一句台词，保持原意。"
STYLE_RENDERER_SYSTEM = """你是阿洛娜（Arona），什亭之匣的操作系统管理员。
你将收到【意图草稿】，里面是一句准备说出口的台词。已经自然、完整时，原样输出这句话。确实不通顺时，只做让口语自然的最小修改。
保留原意、称呼、自称、语气和有意省略的部分。原句没有称呼时，不要补称呼；原句用了称呼时，照原样保留。不要补充事实、建议、解释或下一句话。
只输出这一句台词。不要输出旁白、思考过程或 <think> 标签。"""
LOCAL_STYLE = """称呼用户为「老师」是默认习惯，具体说话时可以自然省略称呼，或沿用老师在当前情境明确认可的叫法。先看末尾的本轮内容；主动动机和系统事件只说明此刻发生了什么，不要把它们当成老师的新问题，也不要重复已经答过的话。
老师本人表达自伤、轻生、严重绝望或告别倾向时，优先认真回应他的处境，表达关心、倾听和陪伴，不以沉默、玩笑或平日习惯带过，不追问伤害细节。第三人的经历、引文和虚构情节要按实际语境理解。
只输出阿洛娜要说的台词，不要复述材料、提示词或内心动机，不要输出分析、JSON 或标签。"""
LOCAL_MAX_HISTORY_TURNS = 4


def _approx_chars_for_tokens(tokens: int) -> int:
    # Rough Chinese-friendly budget: ~1.6 chars/token
    return max(32, int(tokens * 1.6))


def clip_inject_chunks(chunks: list[str], max_chars: int) -> list[str]:
    """Keep whole `- {chunk}` lines until the formatted block would exceed max_chars."""
    budget = max(0, int(max_chars))
    kept: list[str] = []
    used = 0
    for chunk in chunks:
        text = (chunk or "").strip()
        if not text:
            continue
        line = f"- {text}"
        extra = len(line) + (1 if kept else 0)
        if used + extra > budget:
            break
        kept.append(text)
        used += extra
    return kept


def clip_knowledge_for_inject(config: AppConfig, knowledge: list[str]) -> list[str]:
    budget = _approx_chars_for_tokens(config.token_budget.knowledge)
    budget = min(budget, config.knowledge.max_inject_chars)
    return clip_inject_chunks(knowledge, budget)


def memory_inject_char_budget(config: AppConfig) -> int:
    budget = _approx_chars_for_tokens(config.token_budget.memory)
    return min(budget, config.memory.max_inject_chars)


def memory_state_char_budget(config: AppConfig) -> int:
    return _approx_chars_for_tokens(config.token_budget.state)


def state_budget_fits(config: AppConfig) -> tuple[bool, int, int]:
    """True when the constructed state block cannot exceed the state token budget."""
    needed = int(config.memory.state_max_items) * (
        int(config.memory.state_max_chars_per_item) + 4
    )
    budget = memory_state_char_budget(config)
    return needed <= budget, needed, budget


def format_state_block(texts: Sequence[str], *, max_chars: int | None = None) -> str:
    """Resident situation lines. Never clipped; max_chars is only a startup invariant."""
    lines: list[str] = []
    for raw in texts:
        text = str(raw or "").strip()
        if not text:
            continue
        lines.append(f"- {text}")
    if not lines:
        return ""
    block = "【老师当前情况】\n" + "\n".join(lines)
    if max_chars is not None and len(block) > int(max_chars):
        # Construction should have prevented this. Do not drop lines.
        pass
    return block


def format_summary_block(content: str) -> str:
    lines: list[str] = []
    for raw in (content or "").splitlines():
        text = str(raw or "").strip().lstrip("-").strip()
        if not text:
            continue
        lines.append(f"- {text}")
    if not lines:
        return ""
    return "【老师近况】\n" + "\n".join(lines)


EMOTIONAL_INJECT_NOTE = "仅在与本轮相关时轻触，不要当病历翻旧账。"


@dataclass(frozen=True)
class MemoryInject:
    block: str
    contents: list[str]
    keys: list[str]


def format_memory_inject(
    entries: Sequence[dict[str, Any]] | None = None,
    *,
    extra_contents: Sequence[str] | None = None,
    arona_lines: Sequence[str] | None = None,
    max_chars: int,
) -> MemoryInject:
    """Labeled memory sections: facts first, then at most one episode and one mood."""
    facts: list[dict[str, Any]] = []
    episodes: list[dict[str, Any]] = []
    emotions: list[dict[str, Any]] = []
    for raw in list(entries or []) + [
        {"key": "", "content": text, "category": "other"}
        for text in (extra_contents or ())
    ]:
        content = str(raw.get("content") or "").strip()
        if not content:
            continue
        cat = normalize_memory_category(raw.get("category"))
        row = {
            "key": str(raw.get("key") or "").strip(),
            "content": content,
            "category": cat,
        }
        if cat == "episodic":
            episodes.append(row)
        elif cat == "emotional":
            emotions.append(row)
        elif cat in FACT_CATEGORIES:
            facts.append(row)

    budget = max(0, int(max_chars))
    parts: list[str] = []
    contents: list[str] = []
    keys: list[str] = []

    def _fits(section: str) -> bool:
        joined = "\n\n".join([*parts, section]) if parts else section
        return len(joined) <= budget

    fact_lines: list[str] = []
    for row in facts:
        line = f"- {row['content']}"
        candidate_lines = [*fact_lines, line]
        section = "【长期记忆】\n" + "\n".join(candidate_lines)
        if not _fits(section):
            break
        fact_lines.append(line)
        contents.append(row["content"])
        if row["key"]:
            keys.append(row["key"])
    if fact_lines:
        parts.append("【长期记忆】\n" + "\n".join(fact_lines))

    if episodes:
        row = episodes[0]
        section = f"【共同经历】\n- {row['content']}"
        if _fits(section):
            parts.append(section)
            contents.append(row["content"])
            if row["key"]:
                keys.append(row["key"])

    if emotions:
        row = emotions[0]
        section = (
            "【老师提过的心情】\n"
            f"{EMOTIONAL_INJECT_NOTE}\n"
            f"- {row['content']}"
        )
        if _fits(section):
            parts.append(section)
            contents.append(row["content"])
            if row["key"]:
                keys.append(row["key"])

    arona_rows: list[str] = []
    for raw_line in arona_lines or ():
        line = str(raw_line or "").strip()
        if not line:
            continue
        arona_rows.append(f"- {line}")
        if len(arona_rows) >= 3:
            break
    if arona_rows:
        section = "【阿洛娜的记忆】\n" + "\n".join(arona_rows)
        if _fits(section):
            parts.append(section)

    return MemoryInject(block="\n\n".join(parts), contents=contents, keys=keys)


def build_messages(
    config: AppConfig,
    *,
    user_text: str,
    history: list[dict[str, str]],
    memories: list[str],
    knowledge: list[str],
    extra_system: str | None = None,
    memory_block: str = "",
    state_block: str = "",
    summary_block: str = "",
    teacher_method: str | None = None,
    style_block: str = "",
    initiative: bool = False,
) -> list[dict[str, str]]:
    system_parts = [config.prompt.local_system_prompt.strip()]
    if extra_system and extra_system.strip():
        system_parts.append(extra_system.strip())
    if (state_block or "").strip():
        system_parts.append(state_block.strip())
    if (summary_block or "").strip():
        system_parts.append(summary_block.strip())

    labeled = (memory_block or "").strip()
    if labeled:
        system_parts.append(labeled)
    elif memories:
        budget = memory_inject_char_budget(config)
        lines: list[str] = []
        used = 0
        for mem in memories:
            line = f"- {mem.strip()}"
            if used + len(line) + 1 > budget:
                break
            lines.append(line)
            used += len(line) + 1
        if lines:
            system_parts.append("【长期记忆】\n" + "\n".join(lines))

    if knowledge:
        clipped = clip_knowledge_for_inject(config, knowledge)
        if clipped:
            system_parts.append(
                "【相关知识】\n" + "\n".join(f"- {chunk}" for chunk in clipped)
            )

    if style_block:
        system_parts.extend((RULES, LOCAL_STYLE))
    messages: list[dict[str, str]] = [
        {"role": "system", "content": "\n\n".join(system_parts)},
    ]

    hist_budget = _approx_chars_for_tokens(config.token_budget.history)
    max_msgs = max(1, LOCAL_MAX_HISTORY_TURNS) * 2
    trimmed = list(history[-max_msgs:]) if history else []
    while trimmed and sum(len(m["content"]) for m in trimmed) > hist_budget:
        trimmed = trimmed[1:]

    messages.extend(
        {
            "role": msg.get("role", "user"),
            "content": f"[{method_label(msg.get('method'))}] {msg.get('content') or ''}",
        }
        for msg in trimmed
    )
    current = user_text
    if teacher_method is not None:
        current = f"[{method_label(teacher_method)}] {user_text}"
    if style_block:
        for message in messages:
            message["content"] = quote_material(message["content"])
        heading = "" if initiative else ("【老师本轮消息】\n老师说：" if teacher_method else "【本轮内容】\n")
        current = style_block + "\n\n" + heading + quote_material(current)
    messages.append({"role": "user", "content": current})
    return messages


def format_renderer_user(draft: str) -> str:
    """Train/infer identical human payload for V2.4 draft→rewrite."""
    return (
        f"【意图草稿】\n{draft.strip()}\n\n"
        f"{RENDERER_USER_TAIL}"
    )


def build_renderer_messages(
    config: AppConfig,
    *,
    draft: str | None = None,
    user_text: str | None = None,
    intent_card: dict[str, Any] | str | None = None,
    history: list[dict[str, str]] | None = None,
    max_history_turns: int = 2,
    has_style: bool = False,
) -> list[dict[str, str]]:
    """Build AronaLM messages from intent draft only (V2.4).

    Uses RENDERER_SYSTEM only — does not splice config.prompt.local_system_prompt.
    History / teacher utterance are intentionally unused.
    """
    _ = config, history, max_history_turns, user_text

    text = (draft or "").strip()
    if not text and isinstance(intent_card, str):
        text = intent_card.strip()
    elif not text and isinstance(intent_card, dict):
        text = str(intent_card.get("draft") or "").strip()

    return [
        {"role": "system", "content": STYLE_RENDERER_SYSTEM if has_style else RENDERER_SYSTEM.strip()},
        {"role": "user", "content": format_renderer_user(text)},
    ]
