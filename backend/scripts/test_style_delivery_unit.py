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

"""生成和传输之间失效、发送成功前缀、单模型回落和交互门控。"""

from __future__ import annotations

import asyncio
from contextlib import closing
from types import SimpleNamespace

from style_fixtures import HABITS, NOW, directory, seed
from app.config import load_config
from app.conversation import ConversationManager
from app.draft import text_item
from app.life.impulse import _speak_impulse
from app.life.state import Impulse, InnerState
from app.napcat.link import NapcatLink, SegmentRecorder
from app.orchestrator import Orchestrator
from app.planner.prompts import TurnContext, build_thought_motive_block
from app.planner.schema import IntentCard
from app.style.inject import render
from app.style.schema import Change, ChangeSet
from app.style.service import StyleService
from eval_dialogue_delivery import Receiver


async def run(history, service):
    cfg = load_config()
    cfg.model.enabled = True
    expected = render(HABITS)
    calls, messages, sent = [], [], []
    planner = SimpleNamespace(enabled=True)

    async def plan(**args):
        calls.append(args)
        if len(calls) == 1:
            service.store.publish(ChangeSet(1, 1, "普通编辑", (Change("edit", 1, "普通编辑后的习惯"),)))
            return None
        if len(calls) == 2:
            return IntentCard.from_dict(dict(method="direct", draft=[dict(emotion="shy")]))
        if len(calls) == 3:
            return IntentCard.from_dict(dict(method="direct", draft=[]))
        if len(calls) == 4:
            return IntentCard.from_dict(dict(method="direct", draft=[dict(emotion="smile"), dict(text="原稿")]))
        service.store.publish(ChangeSet(2, 1, "停用", (Change("disable", 1),)))
        return IntentCard.from_dict(dict(method="direct", draft=[dict(text="过期结果")]))

    def local(msgs, config):
        messages.append(msgs)
        return "本地台词" if len(messages) == 1 else ""

    async def send(frame):
        sent.append(frame)

    planner.plan = plan
    orch = Orchestrator(
        cfg,
        style=service,
        model=SimpleNamespace(generate=local),
        planner=planner,
        conversations=history,
        knowledge=SimpleNamespace(enabled=False),
    )
    assert await orch.handle_chat(session_id="a", content="普通", options={}, send=send)
    assert calls[0]["style_block"] == expected and messages[0][-1]["content"].count(expected) == 1
    assert sent[-1]["content"] == [dict(text="本地台词")]
    assert await orch.handle_interact(session_id="b", action="pat_head", send=send)
    assert "摸了" in calls[-1]["user_text"] and "普通编辑后的习惯" in calls[-1]["style_block"]
    assert sent[-1]["content"] == [] and len(messages) == 1
    assert (
        await orch.handle_initiate(
            session_id="b",
            kind="thought",
            instruction="",
            history_marker="",
            motive_block=build_thought_motive_block("先不打扰"),
            send=send,
        )
        == "declined"
    )
    assert len(sent) == 2 and calls[-1]["user_text"] == "" and calls[-1]["motive_block"]
    assert await orch.handle_chat(session_id="c", content="第二条", options={}, send=send)
    assert sent[-1]["content"][-1]["text"] == "原稿" and len(messages) == 2
    assert "第二条" not in str(messages[-1]) and "普通编辑后的习惯" not in str(messages[-1])
    guard = service.snapshot().guard
    assert not await orch.handle_chat(session_id="d", content="第三条", options={}, send=send)
    assert len(sent) == 3 and "过期结果" not in str(history.entries())
    state = SimpleNamespace(
        orchestrator=orch,
        hub=SimpleNamespace(),
        life=SimpleNamespace(
            state=InnerState(pending_impulse=Impulse(kind="thought", from_thought=True, style_guard=guard)),
            store=SimpleNamespace(save=lambda *_: None),
        ),
    )
    assert not await _speak_impulse(state, now=NOW) and not state.life.state.pending_impulse
    assert len(calls) == 5
    planner.enabled = False
    await orch.prepare_chat(
        session_id="qq",
        content="新消息",
        options={},
        inbound_method="message",
        turn_context=TurnContext(inputs=("新消息",), sent="已发", carry="旧草稿", carry_guard=guard),
    )
    assert "旧草稿" not in messages[-1][-1]["content"] and "已发" in messages[-1][-1]["content"]

    class One(Receiver):
        async def send_text(self, raw):
            await super().send_text(raw)
            service.store.publish(ChangeSet(3, 1, "中途停用", (Change("disable", 2),)))

    link = NapcatLink("42", gap_sec=0)
    receiver = One()
    await link.bind(receiver)
    record = history.new_round()
    recorder = SegmentRecorder(history, record, "qq", history.changes, service, service.snapshot().guard)
    result = await link.send_items([text_item("第一段"), text_item("未发第二段")], recorder=recorder)
    assert result.interrupted and receiver.deliveries == [("message", "第一段")]
    assert len(record.seqs) == 1 and history.entries()[-1].content == "第一段"
    history.finish_round(record)
    link.unbind(receiver)
    print("回落同版、交互、主动沉默、待发失效与真实发送前缀通过")


if __name__ == "__main__":
    with (
        closing(ConversationManager(persist_path=directory() / "dialogue.db")) as history,
        closing(StyleService(seed(history))) as style,
    ):
        asyncio.run(run(history, style))
