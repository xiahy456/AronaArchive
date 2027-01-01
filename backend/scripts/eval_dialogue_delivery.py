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

"""真实 Planner，经 QQ 流水线和桌面处理器发送到本机内存接收端。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import WebSocketDisconnect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.emoji_catalog import lookup_emoji
from app.napcat import NapcatLink, QqPipeline
from app.orchestrator import Orchestrator
from app.planner.client import PlannerClient
from app.planner.prompts import build_planner_user_message, build_thought_motive_block
from app.stance.stance_schema import STAGES, StanceState
from app.ws_handler import AppState, websocket_endpoint


class Receiver:
    headers = {}

    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
        self.deliveries = []

    async def accept(self):
        pass

    async def receive_text(self):
        item = await self.incoming.get()
        if item is None:
            raise WebSocketDisconnect()
        return json.dumps(item)

    async def send_text(self, raw):
        frame = json.loads(raw)
        if "action" in frame:
            assert frame["action"] == "send_private_msg" and frame["params"]["user_id"] == 42
            (part,) = frame["params"]["message"]
            if part["type"] == "text":
                text = part["data"]["text"]
            else:
                assert part["type"] == "mface"
                text = "（表情包：" + lookup_emoji(part["data"]["emoji_id"]).description + "）"
            self.deliveries.append(("message", text))
        else:
            if frame["type"] == "chat_response":
                text = "\n".join(item["text"] for item in frame["content"] if "text" in item)
                if text:
                    self.deliveries.append(("direct", text))
            await self.outgoing.put(frame)

    async def expect(self, kind):
        frame = await asyncio.wait_for(self.outgoing.get(), 90)
        assert frame["type"] == kind, frame["type"]
        return frame


async def exercise(config, path, report):
    history = ConversationManager(persist_path=path)
    receiver = Receiver()
    planner = PlannerClient(config.planner, renderer_enabled=False)
    assert planner.enabled
    orch = Orchestrator(
        config, model=None, conversations=history, planner=planner, knowledge=SimpleNamespace(enabled=False)
    )
    orch.stance = StanceState(committed_stage=report["stage"])
    state = AppState(config, orch, history)
    link = state.napcat = orch.napcat = NapcatLink("42", gap_sec=0)
    await link.bind(receiver)
    pipe = state.qq_inbox = QqPipeline(state, generate_sec=0, deliver_sec=0)
    first = asyncio.Event()
    resume = asyncio.Event()
    finished = asyncio.Event()
    record = history.record
    commit = orch.commit_chat
    plan = planner.plan
    report.update(prompts=[], deliveries=receiver.deliveries, commits=[], decisions=[])

    async def observe_plan(**kwargs):
        card = await plan(**kwargs)
        assert card is not None, "Planner 请求失败或未解析出决策"
        report["decisions"].append(dict(method=card.method, speaks=card.speaks, draft=card.text))
        return card

    async def observe_record(turn, session, role, text, **kwargs):
        seq = await record(turn, session, role, text, **kwargs)
        if role == "assistant" and not first.is_set():
            first.set()
            await resume.wait()
        return seq

    async def observe_commit(plan, **kwargs):
        result = await commit(plan, **kwargs)
        report["commits"].append(plan.action)
        finished.set()
        return result

    def prompt(**kwargs):
        text = build_planner_user_message(**kwargs)
        report["prompts"].append(text)
        return text

    desktop = None
    question = "我把模型小船取名叫银杏七号，刚刚终于做完了！请用两条QQ消息，先庆祝，再问我一个问题。"
    reply = "我喜欢这个反应！先不问问题啦，你还记得船叫什么吗？"
    try:
        with (
            patch.object(history, "record", observe_record),
            patch.object(orch, "commit_chat", observe_commit),
            patch.object(planner, "plan", observe_plan),
            patch("app.planner.client.build_planner_user_message", prompt),
        ):
            await pipe.push(question, message_id="1")
            await asyncio.wait_for(first.wait(), 90)
            await pipe.push(reply, message_id="2")
            prefix = history.entries()
            assert [e.content for e in prefix] == [question, receiver.deliveries[0][1], reply]
            resume.set()
            await asyncio.wait_for(finished.wait(), 90)
            rows = history.entries()
            assert len(rows) >= 4 and len({r.turn_id for r in rows}) == 1
            assert [r.part_no for r in rows] == list(range(len(rows)))
            assert report["commits"] == ["speak"] and len(report["prompts"]) == 2
            rewrite = report["prompts"][1]
            assert rewrite.count(question) == rewrite.count(reply) == 1
            assert prefix[1].content in rewrite
            report["rewrite_answer"] = [r.content for r in rows[3:]]
            assert "银杏七号" in "".join(report["rewrite_answer"])
            await pipe.recall("2")
            await pipe.recall("2")
            assert history.lookup(history.db_id, prefix[2].seq)[0] == "deleted"
            before = history.entries()
            desktop = asyncio.create_task(websocket_endpoint(receiver, state))
            await receiver.expect("connected")
            await receiver.incoming.put({"type": "clear_session"})
            assert "session cleared" in str(await receiver.expect("result"))
            assert history.entries()[: len(before)] == before and not history.get_history()
            finished.clear()
            link.unbind(receiver)
            await receiver.incoming.put({"type": "chat", "content": "现在当面跟我打声招呼吧。"})
            await receiver.expect("chat_response")
            await asyncio.wait_for(finished.wait(), 90)
            assert report["commits"] == ["speak", "speak"]
            assert receiver.deliveries[-1][0] == "direct"
            await receiver.incoming.put(None)
            await desktop
            desktop = None
            await link.bind(receiver)
            initial = history.high_water
            delivered = len(receiver.deliveries)
            outcome = await orch.handle_initiate(
                session_id="qq",
                kind="thought",
                instruction="",
                history_marker="她想提起：给老师送一句祝福",
                client_online=False,
                motive_block=build_thought_motive_block("想给老师发一条QQ消息，祝老师工作顺利。"),
                send=receiver.send_text,
            )
            report["initiative"] = outcome
            assert len(report["decisions"]) == len(report["prompts"]) == 4
            if report["decisions"][-1]["speaks"]:
                assert outcome == "sent" and len(receiver.deliveries) > delivered
                assert all(method == "message" for method, _ in receiver.deliveries[delivered:])
                assert history.high_water - initial == len(receiver.deliveries) - delivered
            else:
                assert outcome == "declined" and len(receiver.deliveries) == delivered
                assert history.high_water == initial
            assert all("银杏七号" not in p and reply not in p for p in report["prompts"][2:])
            assert all("银杏七号" not in e["content"] for e in history.get_history())
            assert [
                (e.method, e.content) for e in history.entries() if e.role == "assistant"
            ] == receiver.deliveries
    finally:
        resume.set()
        if desktop is not None:
            desktop.cancel()
            await asyncio.gather(desktop, return_exceptions=True)
        await pipe.close()
        report["rows"] = [
            dict(seq=e.seq, epoch=e.epoch, part=e.part_no, role=e.role, method=e.method, content=e.content)
            for e in history.entries()
        ]
        history.close()


async def main(root):
    from app.logging_utils import configure_logging

    assert BACKEND_DIR == ROOT and (ROOT / "config.yaml").is_file()
    cfg = load_config(ROOT / "config.yaml").model_copy(deep=True)
    cfg.logging.dir = str(root / "logs")
    configure_logging(cfg)
    cfg.model.enabled = cfg.life.enabled = cfg.life.thought.enabled = False
    cfg.knowledge.enabled = cfg.computer_use.enabled = False
    cfg.server.token = ""
    results = []
    for index, stage in enumerate(STAGES):
        report = {"stage": stage}
        try:
            await exercise(cfg, root / f"stage-{index}.db", report)
            report["ok"] = True
        except Exception as exc:
            report.update(ok=False, error=type(exc).__name__)
            traceback.print_exc()
        results.append(report)
        (root / "delivery.json").write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf8"
        )
    assert all(r["ok"] for r in results)
    assert any(r["initiative"] == "sent" for r in results), "未覆盖真实主动 QQ 发送"


if __name__ == "__main__":
    from app.logging_utils import shutdown_logging

    try:
        asyncio.run(main(Path(os.environ["ARONA_CHECK_DIR"])))
    finally:
        shutdown_logging()
