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

    dest = directory()
    data = subprocess.check_output(["git", "archive", "--format=zip", BASE, "backend/app"], cwd=ROOT.parent)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        z.extractall(dest)
    baseline = json.loads(
        subprocess.check_output(
            [sys.executable, "-B", __file__, str(dest / "backend")],
            cwd=dest,
            env=dict(os.environ, PYTHONUTF8="1"),
            encoding="utf8",
        )
    )
    empty = capture()
    styled = capture(True)
    assert baseline.keys() == empty.keys() == styled.keys()
    assert not [k for k in baseline if baseline[k] != empty[k]], [k for k in baseline if baseline[k] != empty[k]]
    changes = []
    for key, text in empty.items():
        changes.extend(difflib.unified_diff(text.splitlines(), styled[key].splitlines(), key, key, lineterm=""))
    (dest / "prompts.diff").write_text("\n".join(changes), encoding="utf8")
    print(len(baseline), "组空资料消息逐字一致")


if __name__ == "__main__":
    if len(sys.argv) == 2:
        sys.path.insert(0, sys.argv[1])
        print(json.dumps(capture()))
    else:
        main()
