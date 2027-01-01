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

"""冻结 SQLite 版提示，核对所有空资料分支及带习惯的提示差异。"""

from __future__ import annotations

import difflib
import io
import json
import os
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "1a34ee901b6f0686f5956d2b5f27645238c47d42"
ANCHOR_BASE = "8b742899372a24c239c92b3d5ffcc24526ed14dc"

# 允许沿用未发草稿是已确认的 Planner 行为调整。只更新预期中的对应措辞，
# 保留对完整样本的逐字比较，包括已发送内容不得重复的约束。
APPROVED_BASELINE_CHANGES = {
    "主动": (
        (
            "【对话状态】只是事实说明：本轮没有等着阿洛娜回应的老师消息，"
            "已经回复过的话不要再答一遍。\n",
            "【对话状态】只是事实说明：本轮没有等着阿洛娜回应的老师消息，"
            "已经回复过的话不要再答一遍。\n"
            "只使用文字材料中明确给出的事实。没有被实际提供的图片、截图或物件细节，"
            "不要声称自己看到了、看不清或能直接检查它们；需要时请老师说明或给出内容。\n",
        ),
    ),
    "插话": (
        (
            "老师在你说话时又补充了消息。请结合本轮全部消息整体改写，不要原样重发。",
            "老师在你说话时又补充了消息。请结合本轮全部消息整体改写。"
            "除非补充消息不影响你要回答的内容，否则不要原样重发。",
        ),
        (
            "也不要原样重发【上一版尚未发出的回复草稿】。",
            "除非补充消息不影响你要回答的内容，否则不要原样重发【上一版尚未发出的回复草稿】。",
        ),
    ),
}


def capture(styled=False):
    from app.config import load_config
    from app.life.state import InnerState
    from app.life.thought.prompt import build_thought_system, second_hop_system
    from app.life.thought.sources import SourceContext, select_sources, fill_need
    from app.life.thought.store import PendingTrigger, ThoughtLedger
    from app.planner.prompts import (
        select_planner_system,
        build_planner_user_message,
        build_thought_motive_block,
        TurnContext,
    )
    from app.prompt import build_messages, build_renderer_messages
    from app.stance.stance_schema import STAGES

    now = datetime(2026, 12, 31, 16, 30)
    cfg = load_config()
    rules, material, context = {}, {}, {}
    if styled:
        from app.style.schema import StyleSnapshot
        from style_fixtures import HABITS

        snap = StyleSnapshot(contents=HABITS)
        rules = {"has_style": True}
        material = {"style_block": snap.block}
        context = {"style": snap}
    docs = {}
    for stage in STAGES:
        for prefix in (False, True):
            for initiative in (False, True):
                docs[f"{stage}/{prefix}/{initiative}"] = select_planner_system(
                    stage=stage, renderer_enabled=prefix, initiative=initiative, **rules
                )
        docs[f"{stage}/一跳"] = build_thought_system(stage=stage, **rules)
        docs[f"{stage}/二跳"] = second_hop_system(stage=stage, **rules)
    facts = SourceContext(state_lines=("老师在做小船。",), **context)
    text = select_sources(PendingTrigger(kind="spontaneous"), now, InnerState(), ThoughtLedger(), facts).text
    docs["思考一跳"] = text
    docs["思考二跳"] = fill_need(text, ["knowledge", "recent_talk"], facts, now=now)
    args = dict(
        user_text="拼完了",
        history=[dict(role="user", content="我在做模型船")],
        memories=[],
        knowledge=[],
        **material,
    )
    docs["回落"] = str(build_messages(cfg, **args))
    docs["改写"] = str(build_renderer_messages(cfg, draft="拿下！", **rules))
    for name, opts in (
        ("普通", {}),
        ("截图", dict(has_screenshot=True)),
        (
            "插话",
            dict(
                has_qq_images=True,
                turn_context=TurnContext(inputs=("拼完了", "不对"), sent="不错", carry="辛苦了"),
            ),
        ),
        ("主动", dict(motive_block=build_thought_motive_block("我想看看小船"))),
    ):
        docs[name] = build_planner_user_message(now=now, **args, **opts)
    return docs


def main():
    sys.path.insert(0, str(ROOT))
    from style_fixtures import directory
    from style_learning_paths import selected_stage

    dest = directory()

    def frozen_prompts(reference, target):
        data = subprocess.check_output(["git", "archive", "--format=zip", reference, "backend/app"], cwd=ROOT.parent)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(target)
        return json.loads(subprocess.check_output(
            [sys.executable, "-B", __file__, str(target / "backend")], cwd=target,
            env=dict(os.environ, PYTHONUTF8="1"), encoding="utf8",
        ))

    baseline = frozen_prompts(ANCHOR_BASE, dest)
    if selected_stage() != "05":
        # 历史回归检查旧版之间的既定差异；当前工作区另和第五阶段实施基线比较。
        historical = frozen_prompts(BASE, dest / "historical")
        for case, replacements in APPROVED_BASELINE_CHANGES.items():
            for old, new in replacements:
                assert historical[case].count(old) == 1, (case, old)
                historical[case] = historical[case].replace(old, new, 1)
            assert historical[case] == baseline[case], case
    empty = capture()
    styled = capture(True)
    assert baseline.keys() == empty.keys() == styled.keys()
    expected = baseline.copy()
    approved_anchors = 0
    for name, value in expected.items():
        # 第五阶段只批准移除静态例句区段与相应口吻引用。
        marker = "## 语气锚定（仅供语气参考，不是对话模板，不要套用）\n"
        if marker in value:
            prefix, _, tail = value.partition(marker)
            _, separator, rest = tail.partition("\n\n## 边界\n")
            assert separator
            expected[name] = (prefix + "## 边界\n" + rest).replace(
                "符合上面的口吻与语气示例，含本轮全部意思。", "含本轮全部意思。结合此刻的语境，参考当前关系的口吻。",
            )
            approved_anchors += 1
    unexpected = [case for case in expected if expected[case] != empty[case]]
    assert not unexpected, unexpected
    changes = []
    for key, text in empty.items():
        changes.extend(difflib.unified_diff(text.splitlines(), styled[key].splitlines(), key, key, lineterm=""))
    (dest / "prompts.diff").write_text("\n".join(changes), encoding="utf8")
    print(f"冻结基线 {ANCHOR_BASE}，共 {len(baseline)} 个提示词；"
          f"{approved_anchors} 个 Planner 系统提示词仅移除静态例句与相关引用。")


if __name__ == "__main__":
    if len(sys.argv) == 2:
        sys.path.insert(0, sys.argv[1])
        print(json.dumps(capture()))
    else:
        main()
