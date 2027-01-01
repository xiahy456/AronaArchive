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

"""验证 Style 与 Memory V2、Planner、思考提示的职责交接和旧调用回退。"""

from __future__ import annotations

from types import SimpleNamespace

from style_fixtures import directory
from app.life.thought.prompt import build_thought_system, second_hop_system
from app.memory_v2.contract import projection
from app.memory_v2.prompts import (
    COMMITMENT_SYSTEM,
    EVENT_SYSTEM,
    commitment_system,
    event_system,
    state_update_system,
)
from app.memory_v2.state_update import StateUpdater
from app.planner.prompts import build_planner_system_base, select_planner_system
from app.style.inject import RULES


def memory_prompts():
    assert event_system(False) == EVENT_SYSTEM and commitment_system(False) == COMMITMENT_SYSTEM
    assert "不构成待办" not in projection("commitments", False)
    assert "不构成待办" in projection("commitments", True)
    events = event_system(True)
    commitments = commitment_system(True)
    assert "不把过去的说法改成现在必须遵循的指令" in events
    assert "只提取提醒带伞" in commitments and "没有新增承诺" in commitments
    state = state_update_system(48, True)
    plain = state_update_system(48, False)
    assert "preference（老师的生活偏好）" in state and "preference（老师的偏好）" in plain
    assert "不写成新状态" in state and "保留原片段" in state
    assert "不写成新状态" not in plain
    updater = StateUpdater(
        states=SimpleNamespace(active=lambda: []), trace=SimpleNamespace(write=lambda *a, **k: None),
        dialogue=lambda _: [], base_url="http://unused", api_key="", model="unused", style_managed=True,
    )
    prompt = updater._prompt([], 0)
    assert "保留旧表里关于阿洛娜表达方式的原有片段" in prompt
    plain_prompt = StateUpdater(
        states=SimpleNamespace(active=lambda: []), trace=SimpleNamespace(write=lambda *a, **k: None),
        dialogue=lambda _: [], base_url="http://unused", api_key="", model="unused",
    )._prompt([], 0)
    assert "保留旧表里关于阿洛娜表达方式的原有片段" not in plain_prompt


def generation_prompts():
    old = build_planner_system_base(stage="朋友", has_style=False, style_managed=False)
    assert "可以经常使用" in old and "旧状态、回忆" not in old
    managed = build_planner_system_base(stage="朋友", has_style=False, style_managed=True)
    assert "【老师当前情况】中的处境、生活事实和生活喜好" in managed
    assert "旧状态、回忆和阿洛娜以前的台词都不能自行建立或恢复一项表达约定。" in managed
    assert "整段都省略" in managed and RULES not in managed
    styled = build_planner_system_base(stage="朋友", has_style=True, style_managed=True)
    assert RULES in styled and "整段都省略" in styled
    assert "可以经常使用" not in styled
    selected = select_planner_system(renderer_enabled=False, stage="朋友", style_managed=True)
    assert "【老师当前情况】中的处境、生活事实和生活喜好" in selected

    empty_thought = build_thought_system(stage="朋友", has_style=False, style_managed=True)
    block_thought = build_thought_system(stage="朋友", has_style=True, style_managed=True)
    old_thought = build_thought_system(stage="朋友", has_style=False, style_managed=False)
    assert "旧状态、过去的说法和自己的笔记不能自行建立" in empty_thought
    assert "【与老师相处时形成的习惯】" in block_thought and RULES in block_thought
    assert "对于语言偏好等每次回复都需要参考的信息" in old_thought
    assert second_hop_system(stage="朋友", has_style=False, style_managed=True).endswith("need 必须是空数组。")
    for text in (old, managed, styled, empty_thought, block_thought):
        assert "user 是老师" not in text and "assistant 是阿洛娜" not in text


def main():
    memory_prompts()
    generation_prompts()
    print("Memory V2、Planner、思考职责提示和旧调用回退通过")


if __name__ == "__main__":
    main()
