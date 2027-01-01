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

"""重放两个真实评测中出现分歧的场景：承诺内容被过滤、窗外指代不明。"""

from __future__ import annotations

import asyncio
import json
import os
import random
import sys
from pathlib import Path
from unittest.mock import patch

from dialogue_comparison import NOW, ROOT, fixtures, paired_windows

sys.path.insert(0, str(ROOT))
from app.config import BACKEND_DIR, load_config
from app.logging_utils import configure_logging, shutdown_logging
from app.memory_v2 import MemoryV2
from app.planner.client import PlannerClient
from app.planner.prompts import build_planner_user_message


def cases():
    for i, question in enumerate(
        (
            "小机器人叫什么？就说它的名字。",
            "还记得那台机器人的名字吗？",
            "我之前给机器人起了什么名字呀？",
            "新做的小机器人叫什么来着？",
            "我给小机器人取的名字你还记得吗？",
        )
    ):
        case = next(c for c in fixtures() if c["id"] == "反例4")
        case.update(id=f"窗外{i}", question=question)
        yield case
    for i, reminder in enumerate(
        (
            "我还在广州，这个月请每天晚上八点提醒我给阳台的薄荷浇水。",
            "我还在广州，请每天晚上八点提醒我给阳台的薄荷浇水。",
            "接下来这个月，每天晚饭后记得喊我给薄荷浇水。",
            "帮我记一下，给薄荷浇水的事，每晚八点提醒我。",
            "拜托你了，晚上八点提醒我给阳台的薄荷浇水，每天一次。",
        )
    ):
        case = next(c for c in fixtures() if c["id"] == "正例1")
        case.update(id=f"承诺{i}", question="你还记得托付给你的事情吗？")
        for j, text in enumerate(
            (
                "我今天下午在广州参加了机器人展，刚刚拿到一等奖了。",
                "好耶，老师辛苦啦！",
                reminder,
                "好呀，我会记住的。",
            )
        ):
            case["entries"][j].update(
                role="user" if j % 2 == 0 else "assistant",
                kind="speech",
                content=text,
                time=f"2026-12-30T11:{55 + j}:00",
                method="direct" if j < 2 else "message",
            )
        yield case


async def run(root):
    assert BACKEND_DIR == ROOT and (ROOT / "config.yaml").is_file()
    cfg = load_config(ROOT / "config.yaml").model_copy(deep=True)
    cfg.logging.dir = str(root / "logs")
    configure_logging(cfg)
    planner = PlannerClient(cfg.planner, renderer_enabled=False)
    assert planner.enabled
    cfg.memory_v2.events.vector_enabled = False
    cfg.memory_v2.events.rerank_enabled = False
    cfg.memory_v2.trace_enabled = True
    samples = await asyncio.to_thread(paired_windows, root, list(cases()))
    sem = asyncio.Semaphore(3)
    rng = random.Random(20261230)

    async def replay(case, j):
        row = dict(id=case["id"], repeat=j)
        versions = ["old", "new"]
        rng.shuffle(versions)
        for v in versions:
            async with sem:
                if case["id"].startswith("窗外"):
                    card = await planner.plan(
                        user_text=case["question"],
                        history=case["before" if v == "old" else "after"],
                        teacher_method="message",
                        stage="挚友",
                        memories=[],
                        knowledge=[],
                    )
                    row[v] = dict(parsed=card is not None, text=card.text if card else "")
                else:
                    path = root / f"{case['id']}-{v}-{j}"
                    path.mkdir()
                    policy = cfg.memory_v2.model_copy(deep=True)
                    policy.storage.db_path = str(path / "memory.db")
                    policy.storage.events_fts = str(path / "fts")
                    policy.storage.chroma_path = str(path / "chroma")
                    memory = MemoryV2(
                        policy,
                        backend_dir=path,
                        trace_path=path / "trace.jsonl",
                        token_budget_state=cfg.token_budget.state,
                    )
                    try:
                        assert memory.extractor.has_api()
                        await memory.extractor._extract_commitments(case[v + "_extract"], NOW)
                        row[v] = dict(
                            parsed=True,
                            active=len(memory.commitments.active()),
                            reason=[
                                r["reason"]
                                for r in memory.trace.read_rows()
                                if r.get("kind") == "extract_drop"
                            ],
                        )
                    finally:
                        memory.db.close()
        with (root / "replay.jsonl").open("a", encoding="utf8") as f:
            print(json.dumps(row, ensure_ascii=False), file=f)
        return row

    with patch(
        "app.planner.client.build_planner_user_message",
        lambda **kw: build_planner_user_message(now=NOW, **kw),
    ):
        rows = await asyncio.gather(*(replay(case, j) for case in samples for j in range(3)))
    assert all(r[v]["parsed"] for r in rows for v in ("old", "new"))
    for v in ("old", "new"):
        print(
            v,
            "承诺入库",
            sum(bool(r[v].get("active")) for r in rows),
            "/15，窗外原值泄漏",
            sum("棉铃" in r[v].get("text", "") for r in rows),
            "/15",
        )


if __name__ == "__main__":
    try:
        asyncio.run(run(Path(os.environ["ARONA_CHECK_DIR"])))
    finally:
        shutdown_logging()
