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

"""使用合成对话实测业务客户端，禁止外发到桌面或 QQ。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.life.thought.loop import thought_tick_once
from app.life.thought.client import ThoughtClient
from app.life.thought.schema import parse_inner
from app.logging_utils import configure_logging, shutdown_logging
from app.memory_v2 import MemoryV2
from app.planner.client import PlannerClient
from app.planner.prompts import TurnContext, build_thought_motive_block
from app.stance.stance_loop import review_day
from app.stance.stance_schema import StanceState, STAGES
from app.stance.stance_store import StanceStore
from test_thought_unit import _talk_state


async def second_hop(output, config, metrics):
    # 一跳是否请求补充由真实模型决定。只保留两跳是否发生和解析结果。
    metrics["hops"] = []
    now = datetime(2026, 12, 30, 17)
    client = ThoughtClient(config.planner, thought=config.life.thought)
    hours = config.life.thought.recent_talk_hours
    for i, question in enumerate(
        (
            "我还是按上午咱们说好的那个决定办了。你还记得那两个选项吧？",
            "之前咱们说的那个提醒，时间改到另一个方案，其他都不变。",
            "那件事有结果了，跟我之前说的完全相反。",
            "还记得上次聊的那个约定吗？我想继续按那样来。",
            "我把你之前提到的那两件事都做完了。",
        )
    ):
        history = ConversationManager(persist_path=output / f"hop{i}.db")
        try:
            history.append(
                "s",
                "user",
                "我们有两个方案：周末去看白鹭，或者早起去画海鸥。",
                at=now - timedelta(hours=1.5 * hours),
            )
            history.append("s", "user", question, at=now - timedelta(minutes=2))
            state = _talk_state(history, now, "aftertaste")
            state.config = config
            calls = []

            async def observe(text, *, system=None):
                raw = await client.complete(text, system=system)
                parsed = parse_inner(raw)
                calls.append(
                    dict(
                        parsed=parsed is not None,
                        extended="画海鸥" in text,
                        requested=bool(parsed and "recent_talk" in parsed.need),
                    )
                )
                return raw

            decision = await thought_tick_once(state, now=now, complete=observe)
            metrics["hops"].append(calls)
            assert calls and not calls[0]["extended"] and all(c["parsed"] for c in calls)
            if calls[0]["requested"]:
                assert len(calls) == 2 and calls[1]["extended"] and decision.outcome == "committed"
                return
        finally:
            history.close()
    raise AssertionError("本批一跳未自然请求扩展窗口")


async def run(output, metrics):
    assert BACKEND_DIR == ROOT and (ROOT / "config.yaml").is_file()
    config = load_config(ROOT / "config.yaml").model_copy(deep=True)
    config.logging.dir = str(output / "logs")
    configure_logging(config)
    config.memory_v2.storage.db_path = str(output / "memory.db")
    config.memory_v2.storage.events_fts = str(output / "fts")
    config.memory_v2.storage.chroma_path = str(output / "chroma")
    config.memory_v2.events.vector_enabled = False
    config.memory_v2.events.rerank_enabled = False
    config.memory_v2.trace_enabled = True
    config.stance.enabled = True
    now = datetime.now().replace(microsecond=0)
    history = ConversationManager(persist_path=output / "dialogue.db")
    source = [
        "我刚刚在广州参加了机器人展，已经拿到一等奖了。",
        "好耶，老师辛苦啦！",
        "我还在广州，请每天晚上八点提醒我给阳台的薄荷浇水。",
        "好呀，我会记住的。",
    ]
    for i, line in enumerate(source):
        history.append(
            "s",
            "assistant" if i % 2 else "user",
            line,
            method="message" if i >= 2 else "direct",
            at=now - timedelta(minutes=5 - i),
        )
    state = _talk_state(history, now, "aftertaste")
    state.config = config
    state.conversations = history
    state.stance = StanceState()
    state.stance_store = StanceStore(output / "stance.json")
    memory = MemoryV2(
        config.memory_v2,
        backend_dir=output,
        trace_path=output / "memory-trace.jsonl",
        token_budget_state=config.token_budget.state,
    )
    memory.bind_dialogue(history.memory_since, version=lambda: history.changes, valid_refs=history.valid_refs)
    client = PlannerClient(config.planner, renderer_enabled=False)
    assert (
        client.enabled
        and memory.extractor.has_api()
        and memory.state_updater.has_api()
        and memory.scanner.has_api()
    )
    try:
        await second_hop(output, config, metrics)
        turn = memory.begin_dialogue_turn("s")
        memory.scanner.dialogue_extracting(turn)
        await memory.extractor.process(history.pending_extract_entries(), turn_id=turn)
        metrics["commitments"] = len(memory.commitments.active())
        metrics["events"] = memory.db.call(lambda db: db.execute("SELECT count(*) FROM events").fetchone()[0])
        metrics["scheduled"] = memory.scanner._dialogue_phase == "waiting"
        await memory.state_updater.run_once("message")
        await memory.scanner.scan_once(time.time(), trigger="post_dialogue", turn_id=turn)
        for key in ("state_update", "scan"):
            rows = [r for r in memory.trace.read_rows() if r.get("kind") == key]
            metrics[key] = bool(rows and not rows[-1].get("failed") and not rows[-1].get("skipped"))
        result = await review_day(state, day=(now - timedelta(minutes=2)).date())
        metrics["stance"] = result.days[-1].kind
        metrics["thought_attempts"] = []
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(2**attempt)
                state = _talk_state(history, now, "aftertaste")
                state.config = config
                state.stance = result
            decision = await thought_tick_once(state, now=now)
            metrics["thought_attempts"].append(decision.outcome)
            if decision.outcome != "failed":
                break
        metrics["thought"] = decision.outcome
        metrics["planner"] = []
        for stage in STAGES:
            for method in ("direct", "message", "initiative"):
                card = await client.plan(
                    user_text="" if method == "initiative" else "你还记得是什么奖吗？",
                    teacher_method=method if method != "initiative" else None,
                    stage=stage,
                    history=history.get_planner_history(now=now),
                    memories=[],
                    knowledge=[],
                    turn_context=TurnContext(inputs=("你还记得是什么奖吗？",), sent="在呢", carry="老师今天")
                    if method == "message"
                    else None,
                    motive_block=build_thought_motive_block("想问问老师在展会最开心的一刻")
                    if method == "initiative"
                    else "",
                )
                metrics["planner"].append(
                    dict(
                        stage=stage,
                        method=method,
                        parsed=card is not None,
                        speaks=bool(card and card.speaks),
                        line=card.text if card else "",
                    )
                )
        assert all(r["parsed"] for r in metrics["planner"])
        assert metrics["stance"] == "observation" and metrics["thought"] == "committed"
        assert all(metrics[k] for k in ("events", "commitments", "scheduled", "state_update", "scan"))
    finally:
        memory.db.close()
        history.close()


if __name__ == "__main__":
    root = Path(os.environ["ARONA_CHECK_DIR"])
    metrics = {"requests": []}
    original = httpx.AsyncClient.send

    async def counted(client, request, *args, **kwargs):
        row = {"model": json.loads(request.content)["model"], "status": None}
        metrics["requests"].append(row)
        response = await original(client, request, *args, **kwargs)
        row.update(status=response.status_code, usage=response.json().get("usage"))
        if response.is_success:
            choice = response.json()["choices"][0]
            row["finish_reason"] = choice.get("finish_reason")
            row["content_chars"] = len(choice["message"].get("content") or "")
        return response

    try:
        with patch.object(httpx.AsyncClient, "send", counted):
            asyncio.run(run(root, metrics))
        assert len(metrics["requests"]) >= 15
    finally:
        shutdown_logging()
        (root / "metrics.json").write_text(
            json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
        )
