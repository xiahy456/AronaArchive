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

"""捕获真实 HTTP 消息结构；验证一次取版、两跳与日志安全。"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from style_fixtures import ROOT, NOW, directory, logged_calls, seed, style_events
from app.config import load_config
from app.conversation import ConversationManager
from app.image_input import ImagePayload, redact_image_fields, redact_request_json
from app.life.state import InnerState
from app.life.thought.client import ThoughtClient
from app.life.thought.loop import thought_tick_once
from app.life.thought.sources import SourceContext, _parse_sections, _render, fill_need, select_sources
from app.life.thought.store import PendingTrigger, ThoughtLedger
from app.logging_utils import (
    LlmPurpose,
    begin_trace,
    configure_logging,
    current_trace,
    format_interactive_log,
    log_llm_exchange,
    reset_trace,
    shutdown_logging,
)
from app.orchestrator import Orchestrator
from app.planner.client import PlannerClient
from app.planner.prompts import TurnContext, build_thought_motive_block, select_planner_system
from app.prompt import build_renderer_messages
from app.stance.stance_schema import STAGES, StanceState
from app.style.inject import HEADER, RULES, failure_code
from app.style.schema import Change, ChangeSet, StyleSnapshot
from app.style.service import StyleService
from test_thought_unit import _talk_state

SENTINELS = ("首标记_R91   保留空格", "中标记_R92", "尾标记_R93")
SNAP = StyleSnapshot(contents=SENTINELS)
SECRET = "TEST_KEY_302"
RAW = "异常正文_303"
PRIVATE = "推理_304"
ANSWER = "模型回复_305"
REQUEST = "老师请求_306"
IMAGE = ImagePayload("image/png", b"fake-screenshot-307-test-only")


def config(logs):
    cfg = load_config()
    cfg.planner.base_url, cfg.planner.api_key = "https://planner.test", SECRET
    cfg.planner.enabled = True
    cfg.model.enabled = False
    cfg.style.base_url, cfg.style.api_key, cfg.style.model = "https://style.test", SECRET + "S", "model_s"
    cfg.memory_v2.extractor.base_url = "https://memory.test"
    cfg.memory_v2.extractor.api_key = SECRET + "M"
    cfg.logging.dir, cfg.logging.max_bytes = str(logs), 10 * 1024 * 1024
    return cfg


def reply(request, content, reasoning=PRIVATE):
    message = {"content": content}
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    return httpx.Response(200, request=request, json={
        "choices": [{"message": message}],
        "usage": {"prompt_tokens": 521, "completion_tokens": 11, "total_tokens": 532, "private": SECRET},
    })


def check_logs(logs, purpose, seen):
    calls = logged_calls(logs, purpose)
    assert len(calls) == len(seen)
    for call, payload in zip(calls, seen):
        assert call["prompt"] == redact_image_fields(payload["messages"])
        assert call["thinking"] == payload["thinking"]["type"]
        assert int(call["max_tokens"]) == payload["max_tokens"]
        assert call["model"] == payload["model"]
    assert not (logs / "llm-style.log").read_bytes()
    for file in logs.iterdir():
        text = file.read_text(encoding="utf8")
        assert all(x not in text for x in (RAW, SECRET, IMAGE.data_url().split(",")[1])), file
        if file.name != f"llm-{purpose}.log":
            assert all(x not in text for x in (*SENTINELS, PRIVATE)), file
        if file.name == "style.log":
            assert ANSWER not in text and REQUEST not in text and HEADER not in text
    return calls


async def clients(root):
    logs = root / "clients"
    cfg = config(logs)
    configure_logging(cfg)
    seen = []
    response = json.dumps(dict(method="direct", draft=[dict(text=ANSWER)]), ensure_ascii=False)

    async def send(client, request, **kw):
        assert request.url.host == "planner.test" and request.headers["authorization"] == "Bearer " + SECRET
        data = json.loads(request.content)
        seen.append(data)
        if len(seen) == 1:
            raise ValueError(RAW + PRIVATE + SECRET)
        return reply(request, response)

    with patch.object(httpx.AsyncClient, "send", send):
        for stage in STAGES:
            for renderer in (False, True):
                planner = PlannerClient(cfg.planner, renderer_enabled=renderer)
                for method in ("direct", "message"):
                    for initiative in (False, True):
                        begin_trace(request_json=REQUEST)
                        args = dict(
                            user_text="" if initiative else "输入",
                            history=[dict(role="user", content=HEADER)],
                            teacher_method=None if initiative else method,
                            memories=[],
                            knowledge=[],
                            stage=stage,
                            image=IMAGE if method == "direct" else None,
                            qq_images=[IMAGE] if method == "message" else [],
                            state_block="【老师当前情况】\n- 状态",
                            style_block=SNAP.block,
                            motive_block=build_thought_motive_block("想告诉老师好消息") if initiative else "",
                            turn_context=None
                            if initiative
                            else TurnContext(("老师说：" + HEADER, "第二句"), "已发", "草稿"),
                        )
                        if not seen:
                            assert await planner.plan(**args) is None
                        card = await planner.plan(**args)
                        assert card and card.speaks and card.text == ANSWER
                        system, user = seen[-1]["messages"]
                        text, photo = user["content"]
                        assert photo["image_url"]["url"] == IMAGE.data_url()
                        body = text["text"]
                        assert body.count(SNAP.block) == body.count(HEADER) == 1
                        assert (
                            body.index("【老师当前情况】")
                            < body.index(HEADER)
                            < body.index("【对话状态】" if initiative else "【老师本轮消息】")
                        )
                        assert ("【老师本轮消息】" not in body) == initiative
                        assert ("【上一版尚未发出的回复草稿】" in body) != initiative
                        assert (
                            RULES in system["content"]
                            and stage in system["content"]
                            and SENTINELS[0] not in system["content"]
                        )
                        trace = current_trace()
                        assert trace.planner_prompt == redact_image_fields(seen[-1]["messages"])
                        assert trace.planner_reasoning == PRIVATE and trace.planner_json == response
                        block = format_interactive_log({"text": ANSWER})
                        assert REQUEST in block and ANSWER in block and PRIVATE not in block and HEADER not in block
                        reset_trace()
    shutdown_logging()
    assert len(seen) == 25
    calls = check_logs(logs, "planner", seen)
    assert calls[0]["error"] == "ValueError" and calls[0]["response"] == "(none)"
    assert all(x["reasoning"] == PRIVATE and ANSWER in x["response"] for x in calls[1:])
    events = style_events(logs, "planner")
    assert len(events) == len(calls) * 2
    for call, injection, result in zip(calls, events[::2], events[1::2]):
        assert injection["habits"] == 3 and injection["chars"] == len(SNAP.block)
        assert injection["call_id"] == call["call_id"] and injection["anchors"] == 0
        assert call["call_id"] == result["call_id"] and float(call["elapsed_ms"]) == result["elapsed_ms"]
        if "error" in call:
            assert result["status"] == "error" and result["reason"] == "valueerror"
        else:
            assert result["status"] == "ok" and result["prompt_tokens"] == 521 and result["total_tokens"] == 532


def rotation(root):
    logs = root / "rotation"
    cfg = config(logs)
    cfg.logging.max_bytes, cfg.logging.backup_count = 700, 40
    configure_logging(cfg)
    configure_logging(cfg)
    begin_trace(trace_id="rotation-trace")
    ids = []
    for i in range(20):
        ids.append(log_llm_exchange(
            LlmPurpose.PLANNER, prompt=[{"role": "user", "content": SNAP.block + f"_{i}"}],
            response=ANSWER + f"_{i}", reasoning=PRIVATE + f"_{i}", style_stats=True,
            extra={"headers": SECRET, "authorization": SECRET},
        ))
    reset_trace()
    shutdown_logging()
    for name in ("style.log", "llm-planner.log", "arona-backend.log"):
        assert (logs / name).stat().st_size and (logs / (name + ".1")).stat().st_size
        text = "\n".join(path.read_text(encoding="utf8") for path in logs.glob(name + "*"))
        assert all(text.count(call_id) == 1 for call_id in ids)
        assert SECRET not in text and (ANSWER in text) == (name != "style.log")
        for marker in (PRIVATE, *SENTINELS):
            assert (marker in text) == (name == "llm-planner.log")


async def planner_rounds(root):
    logs = root / "round-logs"
    cfg = config(logs)
    configure_logging(cfg)
    seen, sent, traces = [], [], []

    async def send(client, request, **kw):
        seen.append(json.loads(request.content))
        traces.append(current_trace())
        content = json.dumps({"method": "direct", "draft": [{"text": ANSWER + str(len(seen))}]}, ensure_ascii=False)
        return reply(request, content, PRIVATE if len(seen) != 1 else None)

    async def deliver(payload):
        assert current_trace() is traces[-1]
        sent.append(payload["content"])
        block = format_interactive_log(payload)
        assert all(x not in block for x in (*SENTINELS, PRIVATE, IMAGE.data_url().split(",")[1]))
        assert ANSWER + str(len(seen)) in block
        reset_trace()

    with (
        closing(ConversationManager(persist_path=root / "rounds" / "dialogue.db")) as history,
        closing(StyleService(seed(history, ()))) as style,
        patch.object(httpx.AsyncClient, "send", send),
        patch.object(style, "read", wraps=style.read) as read,
    ):
        orch = Orchestrator(cfg, conversations=history, style=style, model=None, knowledge=SimpleNamespace(enabled=False))
        history.append("round", "user", "背景_308")

        async def chat(label, image=None):
            text = REQUEST + label
            raw = {"type": "chat", "content": text}
            if image:
                raw["image"] = {"data": image.data_url().split(",")[1]}
            assert await orch.handle_chat(
                session_id="round", content=text, options={}, send=deliver, image=image,
                request_json=redact_request_json(json.dumps(raw, ensure_ascii=False)),
            )
            assert sent[-1] == [{"text": ANSWER + str(len(seen))}]
            assert text in traces[-1].request_json

        await chat("无习惯")
        style.store.publish(ChangeSet(0, 1, "开始注入", tuple(Change("add", content=s) for s in SENTINELS), synthetic=True))
        await chat("正常注入")
        await chat("桌面截图", IMAGE)
        begin_trace(request_json=json.dumps({"type": "qq", "image_count": 1}))
        plan = await orch.prepare_chat(
            session_id="qq", content="插话", options={}, inbound_method="message", qq_images=[IMAGE],
            turn_context=TurnContext(("第一条", "插话" + HEADER), "已送出", "待改写", style.store.snapshot().guard),
        )
        assert plan.action == "speak" and plan.items[-1].value == ANSWER + "4"
        assert json.loads(traces[-1].request_json) == {"type": "qq", "image_count": 1}
        reset_trace()
        assert await orch.handle_initiate(
            session_id="round", kind="thought", instruction="", history_marker="", send=deliver,
            motive_block=build_thought_motive_block("主动材料_309"),
        ) == "sent"
        style.enabled = cfg.style.enabled = False
        await chat("关闭注入")
        style.enabled = cfg.style.enabled = True
        style.store.publish(ChangeSet(1, 1, "全部停用", tuple(Change("disable", i) for i in range(1, 4))))
        snap = style.store.snapshot()
        assert snap.guard and not snap.block
        await chat("已停用")
        await chat("仅引述" + HEADER)
        assert read.await_count == len(seen) == 8 and len(sent) == 7
    shutdown_logging()
    calls = check_logs(logs, "planner", seen)
    assert len({c["trace_id"] for c in calls}) == len(calls)
    for index, (call, trace) in enumerate(zip(calls, traces), 1):
        assert call["trace_id"] == trace.trace_id and call["prompt"] == trace.planner_prompt
        assert json.loads(call["response"]) == json.loads(trace.planner_json)
        assert call["reasoning"] == (trace.planner_reasoning or "(none)") == ("(none)" if index == 1 else PRIVATE)
        system, user = call["prompt"]
        has_style = 2 <= index <= 5
        assert system["content"] == select_planner_system(
            renderer_enabled=False, has_style=has_style, style_managed=index != 6, initiative=index == 5,
        )
        body = user["content"]
        if index in (3, 4):
            assert seen[index - 1]["messages"][1]["content"][1]["image_url"]["url"] == IMAGE.data_url()
            assert body[1]["image_url"]["url"].startswith("[redacted data_url")
            body = body[0]["text"]
        assert body.count(SNAP.block) == int(has_style)
        if has_style:
            assert body.count(HEADER) == 1 and RULES in system["content"]
            assert body.index("【近期对话】") < body.index(HEADER) < body.index("【对话状态】" if index == 5 else "【老师本轮消息】")
            if index == 4:
                assert all(x in body for x in ("已送出", "待改写", "插话「与老师相处时形成的习惯」"))
            if index == 5:
                assert "主动材料_309" in body and "【老师本轮消息】" not in body
        else:
            assert all(x not in body for x in SENTINELS) and RULES not in system["content"]
            assert (HEADER in body) == (index == 8)
    events = style_events(logs, "planner")
    assert len(events) == 12
    assert [row["call_id"] for row in events if "habits" in row] == [c["call_id"] for c in calls]
    assert [row["call_id"] for row in events if "habits" not in row] == [c["call_id"] for c in calls[1:5]]
    main = (logs / "arona-backend.log").read_text(encoding="utf8")
    assert any("chat done" in line and f"response='{ANSWER}7'" in line for line in main.splitlines())
    assert any("initiate done" in line and f"response='{ANSWER}5'" in line for line in main.splitlines())


async def failures(root):
    logs = root / "failures"
    cfg = config(logs)
    configure_logging(cfg)
    seen = []

    async def send(client, request, **kw):
        seen.append(json.loads(request.content))
        if len(seen) == 1:
            raise asyncio.CancelledError(RAW)
        if len(seen) == 2:
            return httpx.Response(400, request=request, json={"error": {"message": "context length " + RAW + SECRET}})
        if len(seen) == 3:
            return reply(request, "", None)
        if len(seen) == 4:
            return reply(request, "模型无效业务返回_310")
        if len(seen) == 5:
            return reply(request, None)
        return httpx.Response(401, request=request, text=RAW)

    with (
        closing(ConversationManager(persist_path=root / "cancel" / "dialogue.db")) as history,
        closing(StyleService(seed(history, SENTINELS))) as style,
        patch.object(httpx.AsyncClient, "send", send),
    ):
        orch = Orchestrator(cfg, conversations=history, style=style, model=None, knowledge=SimpleNamespace(enabled=False))
        try:
            await orch.handle_chat(session_id="cancel", content="取消本轮", options={}, send=None)
        except asyncio.CancelledError:
            assert current_trace() is None
        else:
            raise AssertionError("取消被吞掉")
        for case in ("超限", "空返回", "解析失败", "缺失正文"):
            trace = begin_trace(request_json=case)
            assert await orch.planner.plan(
                user_text=case, history=[], memories=[], knowledge=[], style_block=SNAP.block,
            ) is None
            assert trace.request_json == case and "取消本轮" not in str(trace.planner_prompt)
            if case == "解析失败":
                assert trace.planner_json == "模型无效业务返回_310" and trace.planner_reasoning == PRIVATE
            reset_trace()
        assert await ThoughtClient(cfg.planner).complete(HEADER, system=RULES) is None
        cfg.planner.enabled = False
        assert await orch.planner.plan(user_text="跳过", history=[], memories=[], knowledge=[], style_block=SNAP.block) is None
        assert len(seen) == 6
    shutdown_logging()
    calls = check_logs(logs, "planner", seen[:5])
    assert calls[0]["error"] == "CancelledError" and calls[0]["trace_id"] != calls[1]["trace_id"]
    assert "超限" in calls[1]["error"] and calls[1]["http_status"] == "400"
    assert calls[2]["response"] == "(empty)" and calls[2]["reasoning"] == "(none)"
    assert calls[3]["response"] == "模型无效业务返回_310"
    assert calls[4]["response"] == "(none)" and calls[4]["error"] == "missing_response" and calls[4]["reasoning"] == PRIVATE
    thought = logged_calls(logs, "thought")
    assert len(thought) == 1 and thought[0]["error"] == "HTTP 401" and thought[0]["prompt"] == seen[5]["messages"]
    assert not style_events(logs, "thought") and "trace_id" not in thought[0]
    results = [row for row in style_events(logs, "planner") if "habits" not in row]
    assert [row["call_id"] for row in results] == [call["call_id"] for call in calls]
    assert results[0]["status"] == "cancelled" and results[1]["http_status"] == 400
    assert results[4]["status"] == "error" and results[4]["reason"] == "missing_response"


async def hops(root):
    logs = root / "hops"
    cfg = config(logs)
    configure_logging(cfg)
    seen = []
    for i, stage in enumerate(STAGES):
        with (
            closing(ConversationManager(persist_path=root / str(i) / "dialogue.db")) as history,
            closing(StyleService(seed(history, SENTINELS))) as style,
        ):
            state = _talk_state(history, NOW, "aftertaste")
            state.config = cfg
            state.orchestrator.style = style
            state.stance = StanceState(committed_stage=stage)
            calls = []

            async def send(client, request, **kw):
                payload = json.loads(request.content)
                seen.append(payload)
                system, text = [msg["content"] for msg in payload["messages"]]
                assert text.count(SNAP.block) == 1 and "语气锚定" not in system and stage in system
                calls.append(text)
                if len(calls) == 1:
                    state.stance = StanceState(committed_stage=STAGES[(i + 1) % 3])
                    style.store.publish(
                        ChangeSet(1, 1, "普通编辑", (Change("edit", 1, "第二版"),), synthetic=True)
                    )
                content = json.dumps(
                    dict(
                        focus="继续看",
                        keep="drop",
                        need=["knowledge", "recent_talk"] if len(calls) == 1 else [],
                        urge=dict(speak=True, about="想分享"),
                    )
                )
                return reply(request, content, PRIVATE + str(len(calls)) if len(calls) == 1 else None)

            async def observe(text, *, system):
                return await ThoughtClient(cfg.planner, cfg.life.thought).complete(text, system=system)

            with patch.object(httpx.AsyncClient, "send", send):
                decision = await thought_tick_once(state, NOW, complete=observe if i == 0 else None)
            assert decision.outcome == "committed" and len(calls) == 2 and "第二版" not in calls[-1]
            assert "【上一次结果】" not in calls[0] and "【上一次结果】" in calls[1]
            assert "第二版" in style.snapshot().block
            impulse = state.life.state.pending_impulse
            assert impulse and impulse.style_guard == style.snapshot().guard
            assert (
                InnerState.from_dict(state.life.state.clone().to_dict()).pending_impulse.style_guard
                == impulse.style_guard
            )
            state = _talk_state(history, NOW, "aftertaste")
            state.orchestrator.style = style

            async def disable(text):
                style.store.publish(ChangeSet(2, 1, "停用", (Change("disable", 1),)))
                return json.dumps(dict(keep="open", need=["recent_talk"]))

            decision = await thought_tick_once(state, NOW, complete=disable)
            assert decision.outcome != "committed" and not await style.valid(impulse.style_guard)
    shutdown_logging()
    calls = check_logs(logs, "thought", seen)
    assert len(calls) == len(STAGES) * 2
    assert [call["reasoning"] for call in calls] == [PRIVATE + "1", "(none)"] * len(STAGES)
    assert all("trace_id" not in c for c in calls)
    events = style_events(logs, "thought")
    inputs = [row for row in events if "habits" in row]
    assert [row["version"] for row in inputs] == [1, 1] * len(STAGES)
    assert [row["hop"] for row in inputs] == [1, 2] * len(STAGES)
    assert [row["stage"] for row in inputs] == [stage for stage in STAGES for _ in range(2)]
    assert [row["call_id"] for row in inputs] == [c["call_id"] for c in calls]
    assert all(row["anchors"] == 0 for row in inputs)
    finished = [row for row in events if "habits" not in row]
    assert [row["call_id"] for row in finished] == [c["call_id"] for c in calls]
    assert all(row["total_tokens"] == 532 and row["status"] == "ok" for row in finished)


def formats():
    error = httpx.HTTPStatusError(
        SECRET,
        request=httpx.Request("POST", "https://planner.test"),
        response=httpx.Response(400, json={"error": {"code": "context_length_exceeded", "message": RAW}}),
    )
    assert "超限" in failure_code(error) and RAW not in failure_code(error)
    ctx = SourceContext(style=SNAP, state_lines=("当前状态", HEADER), knowledge=lambda _: ["知识"])
    text = select_sources(PendingTrigger(kind="spontaneous"), NOW, InnerState(), ThoughtLedger(), ctx).text
    assert text == _render(_parse_sections(text)) and text.count(HEADER) == 1
    for need in (["knowledge"], ["recent_talk"], ["knowledge", "recent_talk"]):
        assert fill_need(text, need, ctx).count(SNAP.block) == 1
    sys.path.insert(0, str(ROOT.parent / "llm/aronaLM/finetune/data-process"))
    from renderer_format import make_rewrite_sample

    for flag in (False, True):
        messages = build_renderer_messages(
            load_config(), draft="一句", history=[dict(content="历史")], has_style=flag
        )
        sample = make_rewrite_sample("一句", "改写", has_style=flag)
        assert [m["content"] for m in messages] == [m["value"] for m in sample["conversations"][:2]]
        assert "历史" not in str(messages) and HEADER not in str(messages)


if __name__ == "__main__":
    try:
        formats()
        asyncio.run(planner_rounds(directory()))
        asyncio.run(clients(directory()))
        asyncio.run(hops(directory()))
        asyncio.run(failures(directory()))
        rotation(directory())
    finally:
        shutdown_logging()
    print("请求、日志、热更新、二跳和模板一致性通过")
