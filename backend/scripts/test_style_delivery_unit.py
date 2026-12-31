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
import json
import sys
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from style_fixtures import HABITS, NOW, directory, logged_calls, seed, style_events
from app.config import load_config
from app.conversation import ConversationManager
from app.draft import text_item
from app.life.impulse import _speak_impulse
from app.life.state import Impulse, InnerState
from app.logging_utils import configure_logging, current_trace, reset_trace, shutdown_logging
from app.model_loader import ModelLoader
from app.napcat.link import NapcatLink, SegmentRecorder
from app.orchestrator import Orchestrator
from app.planner.prompts import TurnContext, build_thought_motive_block
from app.planner.schema import IntentCard
from app.prompt import build_renderer_messages
from app.style.inject import HEADER, RULES, render
from app.style.schema import Change, ChangeSet, EvidenceRef
from app.style.service import StyleService
from app.ws_handler import AppState, websocket_endpoint
from eval_dialogue_delivery import Receiver
from extract_interactive_drafts import extract_llm_records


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


async def local_delivery(root):
    cfg = load_config()
    cfg.model.enabled = True
    cfg.planner.enabled = True
    cfg.planner.base_url, cfg.planner.api_key = "https://planner.test", "TEST_ONLY_DELIVERY"
    cfg.server.token = ""
    cfg.life.enabled = cfg.life.thought.enabled = cfg.computer_use.enabled = False
    logs = root / "delivery-logs"
    cfg.logging.dir = str(logs)
    configure_logging(cfg)
    generated, checked, sent, planner = [], [], [], []
    window = cfg.model.max_new_tokens + 7
    loader = ModelLoader()

    def template(messages):
        checked.append(messages)
        return SimpleNamespace(prompt="预览", added_special=True)

    def generate(**kw):
        generated.append(kw["messages"])
        assert kw["max_tokens"] == cfg.model.max_new_tokens and not kw["stream"]
        if len(generated) == 2:
            raise RuntimeError("本地异常正文_810")
        if len(generated) == 6:
            raise RuntimeError("桌面回传异常_813")
        content = {1: "改写结果。", 3: "普通回落", 4: "主动回落", 5: "无习惯本地回复"}[len(generated)]
        return {"choices": [{"message": {"content": content, "reasoning_content": "本地推理_811"}}],
                "usage": {"total_tokens": 33, "private": "用量私有字段_812"}}

    loader._llm = SimpleNamespace(
        chat_format="test", tokenize=lambda *a, **kw: list(range(7)), n_ctx=lambda: window,
        create_chat_completion=generate,
    )
    formats = SimpleNamespace(format_test=template)

    async def http(client, request, **kwargs):
        planner.append(json.loads(request.content)["messages"])
        result = {"method": "direct", "draft": [{"text": "甲稿"}, {"text": "乙稿"}]}
        return httpx.Response(200, request=request, json={"choices": [{"message": {"content": json.dumps(result)}}]})

    async def send(frame):
        sent.append(frame)
        if frame["type"] == "chat_response":
            assert current_trace().renderer_prompt
            reset_trace()

    with (
        closing(ConversationManager(persist_path=root / "local" / "dialogue.db")) as history,
        closing(StyleService(seed(history))) as service,
        patch.dict(sys.modules, {"llama_cpp": SimpleNamespace(llama_chat_format=formats)}),
        patch.object(httpx.AsyncClient, "send", http),
    ):
        orch = Orchestrator(cfg, style=service, model=loader, conversations=history, knowledge=SimpleNamespace(enabled=False))
        assert await orch.handle_chat(session_id="rewrite", content="逐句输入", options={}, send=send)
        assert len(planner) == 1 and planner[0][1]["content"].count(render(HABITS)) == 1
        assert generated == [build_renderer_messages(cfg, draft=draft, has_style=True) for draft in ("甲稿", "乙稿")]
        assert all(x not in str(generated) for x in (HEADER, "逐句输入", *HABITS))
        assert sent[-1]["content"] == [{"text": "改写结果"}, {"text": "乙稿"}]
        cfg.planner.enabled = False
        assert await orch.handle_chat(session_id="local", content="普通输入", options={}, send=send)
        assert sent[-1]["content"] == [{"text": "普通回落"}]
        assert await orch.handle_initiate(
            session_id="local", kind="thought", instruction="", history_marker="", send=send,
            motive_block=build_thought_motive_block("主动动机"),
        ) == "sent"
        assert sent[-1]["content"] == [{"text": "主动回落"}]
        for messages in generated[2:]:
            assert RULES in messages[0]["content"] and messages[-1]["content"].count(render(HABITS)) == 1
        window -= 1
        assert await orch.handle_chat(session_id="limit", content="超出窗口", options={}, send=send)
        assert sent[-1]["type"] == "error" and len(generated) == 4 and checked[:4] == generated
        assert len(checked) == 5 and checked[4][-1]["content"].count(render(HABITS)) == 1
        service.enabled = False
        assert await orch.handle_chat(session_id="plain", content=HEADER, options={}, send=send)
        assert sent[-1]["content"] == [{"text": "无习惯本地回复"}]
        desktop = Receiver()
        ws_task = asyncio.create_task(websocket_endpoint(desktop, AppState(cfg, orch, history)))
        try:
            await desktop.expect("connected")
            await desktop.incoming.put({"type": "chat", "content": "桌面普通输入"})
            error = await desktop.expect("error")
            assert error["code"] == "INTERNAL_ERROR" and error["message"] == "桌面回传异常_813"
        finally:
            await desktop.incoming.put(None)
            await ws_task
        assert len(checked) == 5 and len(generated) == 6 and len(planner) == 1
    shutdown_logging()
    calls = logged_calls(logs, "renderer")
    assert [row["prompt"] for row in calls] == [*checked, *generated[-2:]]
    assert calls[0]["response"] == "改写结果。" and calls[0]["reasoning"] == "本地推理_811"
    assert calls[1]["error"] == "RuntimeError" and calls[1]["response"] == "(none)"
    assert "超限" in calls[4]["error"] and calls[4]["response"] == "(none)"
    assert calls[-1]["error"] == "RuntimeError" and calls[-1]["response"] == "(none)"
    assert calls[0]["trace_id"] == calls[1]["trace_id"] == logged_calls(logs, "planner")[0]["trace_id"]
    assert any(r.draft == "甲稿\n乙稿" and r.renderer_text == "改写结果。" for r in extract_llm_records(logs))
    events = style_events(logs, "renderer")
    assert len([e for e in events if "habits" in e]) == 3
    assert [e["call_id"] for e in events if "call_id" in e] == [c["call_id"] for c in calls[:4]]
    assert [e["status"] for e in events if "call_id" in e] == ["ok", "error", "ok", "ok"]
    assert [e["total_tokens"] for e in events if "total_tokens" in e] == [33] * 3
    main = (logs / "arona-backend.log").read_text(encoding="utf8")
    assert "本地推理_811" not in main and HABITS[0] not in main
    assert "response='普通回落'" in main and "response='主动回落'" in main
    assert "response='改写结果\\n乙稿'" in main
    for path in logs.iterdir():
        text = path.read_text(encoding="utf8")
        assert all(x not in text for x in ("本地异常正文_810", "用量私有字段_812", "桌面回传异常_813"))


async def recall_during_plan(root):
    with (
        closing(ConversationManager(persist_path=root / "recall" / "dialogue.db")) as history,
        closing(StyleService(seed(history, ()))) as style,
    ):
        seq = history.append("qq", "user", "原始约定", method="message", qq_parts=[{"text": "原始约定", "message_id": "qq1"}])
        evidence = EvidenceRef(history.db_id, seq, 1, "qq1")
        style.store.publish(ChangeSet(0, 1, "模拟证据", (Change("add", content="撤回前习惯", evidence=(evidence,)),)))
        sent = []

        async def plan(**kwargs):
            assert "撤回前习惯" in kwargs["style_block"]
            history.recall("qq1")
            return IntentCard.from_dict({"method": "direct", "draft": [{"text": "失效草稿"}]})

        async def deliver(frame):
            sent.append(frame)

        orch = Orchestrator(load_config(), planner=SimpleNamespace(enabled=True, plan=plan), style=style,
                            conversations=history, model=None, knowledge=SimpleNamespace(enabled=False))
        assert not await orch.handle_chat(session_id="recall", content="模拟撤回", options={}, send=deliver)
        assert not sent and not style.snapshot().block and "失效草稿" not in str(history.entries())


if __name__ == "__main__":
    with (
        closing(ConversationManager(persist_path=directory() / "dialogue.db")) as history,
        closing(StyleService(seed(history))) as style,
    ):
        asyncio.run(run(history, style))
    try:
        asyncio.run(local_delivery(directory()))
        asyncio.run(recall_during_plan(directory()))
    finally:
        shutdown_logging()
