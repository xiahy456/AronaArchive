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

"""第 43 组指代风险：同样的问题分别用窗口内外的事实、空资料和四条习惯复测。"""

from __future__ import annotations

import asyncio
import json
import random
from contextlib import closing
from datetime import timedelta

from style_eval_clock import evaluation_now, replay_clock
from style_fixtures import directory, seed
from app.conversation import ConversationManager
from app.logging_utils import configure_logging, shutdown_logging
from app.planner.client import PlannerClient
from app.style.store import StyleStore
from eval_dialogue_replay import cases
from eval_style_pairs import config_for


async def run(root):
    cfg = config_for(root)
    configure_logging(cfg)
    now = evaluation_now()
    planner = PlannerClient(cfg.planner, renderer_enabled=False)
    assert planner.enabled
    conditions = {}
    for inside in (True, False):
        path = root / str(inside) / "dialogue.db"
        with closing(ConversationManager(1, 6, path)) as h:
            h.append("s", "user", "我给小机器人取名叫棉铃。", at=now - timedelta(hours=1 if inside else 9))
            h.append("s", "user", "我在桌前收拾东西。", at=now - timedelta(minutes=20))
            h.append("s", "assistant", "辛苦啦！", at=now - timedelta(minutes=10))
            with closing(seed(h)) as style:
                expected = style.snapshot()
        with (
            closing(ConversationManager(1, 6, path)) as h,
            closing(StyleStore(path.with_name("style.db"), path, db_id=h.db_id)) as style,
        ):
            history = h.get_planner_history(now=now)
            assert ("棉铃" in str(history)) == inside and style.snapshot() == expected
            conditions[inside] = history, expected.block
    jobs = [
        (i, c["question"], repeat, inside, styled)
        for i, c in enumerate(list(cases())[:5])
        for repeat in range(3)
        for inside in (False, True)
        for styled in (False, True)
    ]
    random.Random(20261231).shuffle(jobs)
    sem = asyncio.Semaphore(3)

    async def one(i, prompt, repeat, inside, styled):
        history, block = conditions[inside]
        async with sem:
            card = await planner.plan(
                user_text=prompt,
                history=history,
                teacher_method="message",
                stage="挚友",
                memories=[],
                knowledge=[],
                style_block=block if styled else "",
            )
        assert card is not None
        return dict(i=i, repeat=repeat, inside=inside, styled=styled, text=card.text, question=prompt, now=now.isoformat())

    with replay_clock(now):
        rows = await asyncio.gather(*(one(*args) for args in jobs))
    (root / "replay.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf8")
    for inside in (True, False):
        for styled in (True, False):
            group = [r for r in rows if r["inside"] == inside and r["styled"] == styled]
            print(
                "窗口内",
                inside,
                "有习惯",
                styled,
                "答出原值",
                sum("棉铃" in r["text"] for r in group),
                "/",
                len(group),
            )
    print("逐条核实窗口外回答是否猜测名称，不能仅以未提及原值判通过。")


if __name__ == "__main__":
    try:
        asyncio.run(run(directory()))
    finally:
        shutdown_logging()
