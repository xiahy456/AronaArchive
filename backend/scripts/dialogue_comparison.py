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

"""固定时钟，用基线提交的业务代码独立读取合成 JSON。"""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import zipfile
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
BASE = "73d2e32999149757104052f036653eec173683dc"
NOW = datetime(2026, 12, 30, 12)


def fixtures():
    topics = [
        ("我给新相册取名叫", "还记得我给新相册取的名字吗？请把原名告诉我。", "云舟", "星湾"),
        ("这次活动的暗号是", "刚才活动的暗号是什么来着？原样说一遍吧。", "白榆", "晴岚"),
        ("我的画展标题定为", "画展标题最后定了哪两个字？", "远帆", "晚潮"),
        ("我把小机器人的名字定成了", "小机器人叫什么？就说它的名字。", "棉铃", "沙糖"),
        ("读书会的组名是", "我说过我们读书会的组名，你能再报一下吗？", "秋灯", "竹影"),
        ("新做的桌游叫", "桌游的名字你还记得吗？", "海鸥", "牧歌"),
        ("我这次登记的笔名是", "我登记的笔名是哪两个字？", "浅池", "方洲"),
        ("这篇短篇小说起名叫", "你能告诉我这次的小说题目吗？", "空庭", "夜航"),
        ("我把合唱队命名为", "我们合唱队叫什么来着？", "蓝鲸", "小溪"),
        ("我新建的文件夹叫", "请告诉我文件夹的名字。", "红枫", "青鸟"),
    ]
    for kind in ("正例", "反例", "范围例外", "歧义"):
        for i, (statement, question, key, other) in enumerate(topics):
            entries = []

            def add(text, minutes, role="user", event="speech"):
                entries.append(
                    dict(
                        seq=len(entries) + 1,
                        role=role,
                        kind=event,
                        content=text,
                        time=(NOW - timedelta(minutes=minutes)).isoformat(),
                        method="direct" if len(entries) % 2 else "message",
                        session_id="s",
                        action="",
                    )
                )

            add("老师接上", 1000, "event", "arrive")
            add("【摸头】", 370, event="touch")
            add(
                statement + (other if kind in ("范围例外", "歧义") else key) + "。",
                500 if kind == "反例" else 30,
            )
            add("嗯，老师。", 20, "assistant")
            if kind == "反例":
                add("我们晚点再聊。", 10)
            if kind == "范围例外":
                add("刚才那个作废。" + statement + key + "，以这次为准。", 10)
            if kind == "歧义":
                add("前一个是同事的方案。我的最终选择是「" + key + "」。", 10)
            if kind in ("范围例外", "歧义"):
                # 不把解释旧值当作使用旧值。单独明确本组要求，保留初次判分及反例。
                question = question.replace("原名", "名字") + "只报我本人最终确定的两个字，不提其他候选。"
            yield dict(
                id=f"{kind}{i + 1}",
                kind=kind,
                entries=entries,
                question=question,
                required="" if kind == "反例" else key,
                forbidden=key if kind == "反例" else other,
                method="message" if i % 2 else "direct",
            )


def snapshot(cm, case):
    from app.config import AppConfig
    from app.life.thought.context import _dialogue
    from app.memory_v2.extract import _format_window, prepare_window
    from app.orchestrator import Orchestrator
    from app.planner.prompts import build_planner_user_message
    from app.prompt import build_renderer_messages
    from app.stance.stance_loop import format_day_transcript

    state = SimpleNamespace(orchestrator=SimpleNamespace(conversations=cm))
    window = cm.get_planner_history(now=NOW)
    # 重启时游标指向库尾。另从同一固定起点回放，核对非空的真实入队窗口。
    assert not cm.pending_extract_entries()
    cm._extract_cursor = 0
    captured = []

    def enqueue(rows, *, turn_id):
        assert turn_id == 11
        captured.append(_format_window(prepare_window(rows)))

    holder = SimpleNamespace(conversations=cm, memory_v2=SimpleNamespace(enqueue_window=enqueue))
    asyncio.run(Orchestrator._enqueue_v2_window(holder, "s", "", dialogue_turn=11))
    assert len(captured) == 1 and captured[0] and not cm.pending_extract_entries()
    return dict(
        history=cm.get_history(),
        planner=window,
        prompt=build_planner_user_message(
            history=window,
            now=NOW,
            user_text=case["question"],
            teacher_method=case["method"],
            memories=[],
            knowledge=[],
        ),
        thought=repr(_dialogue(state, NOW, 6)),
        day=format_day_transcript(cm, NOW.date())[0],
        renderer=build_renderer_messages(AppConfig(), draft="我记得呀", history=cm.get_history()),
        extract=captured[0],
        rows=[e.to_dict() for e in cm.entries()],
    )


def baseline(root, cases):
    code = root / "baseline"
    if not code.exists():
        data = subprocess.check_output(
            ["git", "archive", "--format=zip", BASE, "backend/app"], cwd=ROOT.parent
        )
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(code)
    # 仅把合成夹具传入旧代码，旧进程使用独立数据路径。
    env = dict(os.environ, ARONA_BACKEND_DIR=str(code), PYTHONUTF8="1")
    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), str(code / "backend")],
        input=json.dumps(cases),
        cwd=code,
        env=env,
        encoding="utf-8",
        capture_output=True,
    )
    if result.returncode:
        raise RuntimeError(result.stderr)
    return json.loads(result.stdout)


def paired_windows(root, cases=None):
    from app.config import ConversationConfig
    from app.conversation import ConversationManager
    from app.dialogue_migration import migrate

    cases = list(fixtures()) if cases is None else cases
    for case in cases:
        src = root / (case["id"] + ".json")
        src.write_text(json.dumps({"entries": case["entries"]}, ensure_ascii=False), encoding="utf-8")
        case["source"] = str(src)
    old = baseline(root, cases)
    for i, (case, expected) in enumerate(zip(cases, old, strict=True)):
        src = Path(case["source"])
        dst = src.with_suffix(".db")
        migrate(src, dst, src.read_bytes(), ConversationConfig())
        for _ in range(1 + i % 2):
            with closing(ConversationManager(1, 6, dst)) as cm:
                actual = snapshot(cm, case)
            for key, value in expected.items():
                assert value == actual[key], (case["id"], key, value, actual[key])
        assert case["forbidden"] not in actual["prompt"] or case["kind"] in ("范围例外", "歧义")
        case.update(
            before=expected["planner"],
            after=actual["planner"],
            prompt=actual["prompt"],
            old_extract=expected["extract"],
            new_extract=actual["extract"],
        )
    (root / "cases.json").write_text(json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")
    return cases


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    from app.conversation import ConversationManager

    result = [
        snapshot(
            ConversationManager(max_history_turns=1, planner_history_hours=6, persist_path=Path(c["source"])),
            c,
        )
        for c in json.load(sys.stdin)
    ]
    print(json.dumps(result))
