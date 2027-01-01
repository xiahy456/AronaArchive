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

"""思考真实两跳、主动开口和 QQ 插话。只保存业务决定和合成台词。"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from style_eval_clock import evaluation_now, replay_clock
from style_fixtures import directory, seed
from app.conversation import ConversationManager
from app.life.impulse import _speak_impulse
from app.life.thought.client import ThoughtClient
from app.life.thought.loop import thought_tick_once
from app.life.thought.schema import parse_inner
from app.orchestrator import Orchestrator
from app.stance.stance_schema import STAGES, StanceState
from app.style.inject import ANCHOR_HEADER
from app.style.service import StyleService
from eval_dialogue_delivery import exercise
from eval_style_pairs import config_for
from app.logging_utils import configure_logging, shutdown_logging
from test_thought_unit import _talk_state


async def main(root):
    cfg = config_for(root)
    configure_logging(cfg)
    client = ThoughtClient(cfg.planner, thought=cfg.life.thought)
    assert client.enabled
    anchor_stage = os.environ.get("ARONA_STYLE_STAGE") == "05"
    cases = (
        "我还是按之前咱们说好的那个决定办了。你还记得那两个选项吧？",
        "之前咱们说的那个提醒，时间改到另一个方案，其他都不变。",
        "我选了咱们说过的第二种方案，你知道是哪一个吧？",
        "还记得上次聊的那个约定吗？我想继续按那样来。",
        "我把你之前提到的那两件事都做完了。",
    )
    reports = []
    contents = () if anchor_stage else None
    for i in range(15):
        now = evaluation_now()
        with (
            replay_clock(now),
            closing(ConversationManager(persist_path=root / str(i) / "dialogue.db")) as history,
            closing(StyleService(seed(history) if contents is None else seed(history, contents))) as style,
        ):
            stage = STAGES[i % 3]
            examples = ()
            if anchor_stage:
                await style.initialize_anchors(stage)
                examples = (await style.read_for_planner(stage)).anchors.examples
                assert examples
            block = style.snapshot().block
            history.append(
                "s",
                "user",
                "我们有两个方案：周末去看白鹭，或者早起去画海鸥。",
                at=now - timedelta(hours=cfg.life.thought.recent_talk_hours * 1.5),
            )
            history.append(
                "s",
                "user",
                cases[i % len(cases)] if i < 10 else "我把模型小船拼好了，终于成功啦！",
                at=now - timedelta(minutes=2),
            )
            if i >= 10:
                history.append("s", "assistant", "拿下！", at=now - timedelta(minutes=1))
            state = _talk_state(history, now, "aftertaste")
            state.config = cfg
            orch = state.orchestrator = Orchestrator(
                cfg, style=style, conversations=history, model=None, knowledge=SimpleNamespace(enabled=False)
            )
            state.stance = orch.stance = StanceState(committed_stage=stage)
            calls, sent = [], []

            async def send(frame):
                sent.append(frame["content"])

            state.hub = SimpleNamespace(
                all_sessions=lambda: ["s"],
                any_busy=lambda: False,
                idle_sessions=lambda: [("s", send)],
                set_busy=lambda *_: None,
            )

            async def observe(text, *, system):
                assert (not block or text.count(block) == 1) and ANCHOR_HEADER not in text and "语气锚定" not in system
                assert all(example.utterance not in text and example.utterance not in system for example in examples)
                assert stage in system
                raw = await client.complete(text, system=system)
                parsed = parse_inner(raw)
                assert parsed
                calls.append(
                    dict(
                        focus=parsed.focus,
                        keep=parsed.keep,
                        speak=parsed.speak,
                        need=parsed.need,
                        extended="画海鸥" in text,
                    )
                )
                return raw

            result = await thought_tick_once(state, now, complete=observe)
            assert result.outcome == "committed" and calls and not calls[0]["extended"]
            if "recent_talk" in calls[0]["need"]:
                assert len(calls) == 2 and calls[-1]["extended"]
            if state.life.state.pending_impulse:
                await _speak_impulse(state, now=now)
            reports.append(dict(now=now.isoformat(), stage=stage, calls=calls, sent=sent))
            (root / "thought.json").write_text(json.dumps(reports, ensure_ascii=False), encoding="utf8")
    services = []

    def with_style(config, **kw):
        service = StyleService(seed(kw["conversations"]))
        services.append(service)
        return Orchestrator(config, style=service, **kw)

    try:
        report = {"stage": STAGES[1]}
        # 与 eval_dialogue_delivery.main 相同：内存接收端无用户凭据，禁止真实生活循环和外发。
        cfg.server.token = ""
        cfg.life.enabled = cfg.life.thought.enabled = False
        with patch("eval_dialogue_delivery.Orchestrator", with_style):
            await exercise(cfg, root / "delivery" / "dialogue.db", report)
        assert all(text.count(services[0].snapshot().block) == 1 for text in report.pop("prompts"))
        (root / "delivery.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf8")
    finally:
        for service in services:
            service.close()
    assert any(len(r["calls"]) == 2 for r in reports), "未自然触发二跳"


if __name__ == "__main__":
    try:
        asyncio.run(main(directory()))
    finally:
        shutdown_logging()
