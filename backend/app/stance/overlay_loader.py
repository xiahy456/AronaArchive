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

"""Load handwritten stage overlay markdown files."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from .stance_schema import DEFAULT_STAGE, STAGE_FILES, normalize_stage

_OVERLAY_DIR = Path(__file__).resolve().parent / "overlays"
_REQUIRED = ("口吻", "性格")
_ANCHORS = "语气锚定（仅供语气参考，不是对话模板，不要套用）"


@lru_cache(maxsize=8)
def load_overlay_sections(stage: str) -> dict[str, str]:
    """读取关系底色；不解析或缓存例句。"""
    key = normalize_stage(stage)
    filename = STAGE_FILES[key]
    path = _OVERLAY_DIR / filename
    text = path.read_text(encoding="utf-8")
    sections = _parse_sections(text, _REQUIRED)
    missing = [name for name in _REQUIRED if not sections.get(name, "").strip()]
    if missing:
        raise ValueError(f"overlay {filename} missing sections: {', '.join(missing)}")
    return {name: sections[name].strip() for name in _REQUIRED}


def format_overlay_block(stage: str) -> str:
    sections = load_overlay_sections(stage)
    parts = [f"## {name}\n{sections[name]}" for name in _REQUIRED]
    return "\n\n".join(parts).rstrip() + "\n"


def read_seed_anchors(stage: str) -> tuple[tuple[str, str], ...]:
    """只由首次导入调用；空区段是一个合法结果。"""
    if stage not in STAGE_FILES:
        raise ValueError("首次导入缺少可信的关系阶段")
    text = (_OVERLAY_DIR / STAGE_FILES[stage]).read_text(encoding="utf-8")
    sections = _parse_sections(text, (_ANCHORS,))
    if _ANCHORS not in sections:
        raise ValueError("缺少语气锚定区段")
    rows = []
    for number, line in enumerate(sections[_ANCHORS].split("\n"), 1):
        if not line.strip():
            continue
        scene, separator, utterance = line.partition(" → 「")
        if not (separator and scene.startswith("- ") and utterance.endswith("」")):
            raise ValueError(f"语气锚定区段第 {number} 行格式错误")
        rows.append((scene[2:], utterance[:-1]))
    return tuple(rows)


def clear_overlay_cache() -> None:
    load_overlay_sections.cache_clear()


def _parse_sections(text: str, wanted: tuple[str, ...]) -> dict[str, str]:
    sections: dict[str, str] = {}
    current = ""
    lines: list[str] = []
    for raw in text.split("\n"):
        if raw.startswith("## "):
            if current:
                sections[current] = "\n".join(lines)
            name = raw[3:].strip()
            if name in sections:
                raise ValueError("关系文档区段重复")
            current = name if name in wanted else ""
            lines = []
            continue
        if current and not (current in _REQUIRED and raw.startswith("- ") and " → 「" in raw):
            lines.append(raw)
    if current:
        sections[current] = "\n".join(lines)
    return sections


# Touch default stage so import fails early if steady.md is broken.
load_overlay_sections(DEFAULT_STAGE)
