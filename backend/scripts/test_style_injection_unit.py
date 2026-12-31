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
from unittest.mock import patch

import httpx

from style_fixtures import ROOT, NOW, directory, seed
from app.config import load_config
from app.conversation import ConversationManager
from app.image_input import ImagePayload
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
    update_trace,
)
from app.planner.client import PlannerClient
from app.planner.prompts import TurnContext, build_thought_motive_block
from app.prompt import build_renderer_messages
from app.stance.stance_schema import STAGES, StanceState
from app.style.inject import HEADER, RULES, failure_code
from app.style.schema import Change, ChangeSet, StyleSnapshot
from app.style.service import StyleService
from test_thought_unit import _talk_state

SENTINELS = ("首标记_R91   保留空格", "中标记_R92", "尾标记_R93")
SNAP = StyleSnapshot(contents=SENTINELS)
SECRET = "TEST_KEY_302"
RAW = "原始证据_303"
PRIVATE = "推理_304"


async def clients(root):
    cfg = load_config()
    cfg.planner.base_url, cfg.planner.api_key = "https://planner.test", SECRET
    cfg.style.base_url, cfg.style.api_key, cfg.style.model = "https://style.test", SECRET + "S", "model_s"
    cfg.memory_v2.extractor.base_url = "https://memory.test"
    cfg.memory_v2.extractor.api_key = SECRET + "M"
    cfg.logging.dir, cfg.logging.max_bytes = str(root / "logs"), 2048
    with patch("app.logging_utils.get_config", return_value=cfg):
        configure_logging()
        configure_logging()
    seen = []

    async def send(client, request, **kw):
        assert request.url.host == "planner.test" and request.headers["authorization"] == "Bearer " + SECRET
        data = json.loads(request.content)
        seen.append(data)
        if len(seen) == 1:
            raise ValueError(RAW + PRIVATE + SECRET)
        reply = dict(
            content=json.dumps(dict(method="direct", draft=[dict(text=SENTINELS[1])])), reasoning_content=PRIVATE
        )
        return httpx.Response(
            200, request=request, json=dict(choices=[dict(message=reply)], usage={"prompt_tokens": 521})
        )

    with patch.object(httpx.AsyncClient, "send", send):
        for stage in STAGES:
            for renderer in (False, True):
                planner = PlannerClient(cfg.planner, renderer_enabled=renderer)
                for method in ("direct", "message"):
                    for initiative in (False, True):
                        begin_trace(request_json=RAW)
                        image = ImagePayload("image/png", b"fake")
                        args = dict(
                            user_text="" if initiative else "输入",
                            history=[dict(role="user", content=HEADER)],
                            teacher_method=None if initiative else method,
                            memories=[],
                            knowledge=[],
                            stage=stage,
                            image=image if method == "direct" else None,
                            qq_images=[image] if method == "message" else [],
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
                        assert card and card.speaks and card.text == SENTINELS[1]
                        system, user = seen[-1]["messages"]
                        text, photo = user["content"]
                        assert photo["image_url"]["url"] == image.data_url()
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
                        assert not current_trace().planner_prompt and not current_trace().planner_reasoning
                        assert SENTINELS[1] not in format_interactive_log({"text": SENTINELS[1]})
                        reset_trace()
        thought = ThoughtClient(cfg.planner)
        assert await thought.complete(SNAP.block, system=RULES)
        assert len(seen) == 26
    # 先核对真实 Planner/思考收到习惯时：调用用途仍是原用途，不写 Style 请求明细或响应。
    for file in (root / "logs").iterdir():
        if not file.is_file():
            continue
        text = file.read_text(encoding="utf8")
        assert all(marker not in text for marker in (*SENTINELS, RAW, PRIVATE, SECRET)), file
    style_prompt = "STYLE_CALL_PROMPT_911"
    style_reasoning = "STYLE_CALL_REASONING_912"
    style_response = "STYLE_CALL_RESPONSE_913"
    begin_trace(trace_id="style-injection-trace")
    update_trace(protected=True)
    for i in range(20):
        log_llm_exchange(
            LlmPurpose.STYLE,
            prompt=[{"role": "user", "content": style_prompt + f"_{i}"}],
            response=style_response + f"_{i}",
            reasoning=style_reasoning + f"_{i}",
            model="style-log-model",
            extra={"task": "injection_probe", "headers": SECRET, "authorization": SECRET, "status": "ok"},
        )
    reset_trace()
    shutdown_logging()
    logs = root / "logs"
    assert list(logs.glob("style.log.*"))
    assert list(logs.glob("llm-style.log.*"))
    assert list(logs.glob("arona-backend.log.*"))
    main_text = "\n".join(path.read_text(encoding="utf8") for path in sorted(logs.glob("arona-backend.log*")))
    detail_text = "\n".join(path.read_text(encoding="utf8") for path in sorted(logs.glob("llm-style.log*")))
    stats_text = "\n".join(path.read_text(encoding="utf8") for path in sorted(logs.glob("style.log*")))
    assert all(marker not in main_text for marker in (style_prompt, style_reasoning, SECRET, *SENTINELS))
    assert style_response in main_text
    assert all(marker not in stats_text for marker in (style_prompt, style_reasoning, style_response, SECRET, *SENTINELS))
    assert all(marker in detail_text for marker in (style_prompt, style_reasoning, style_response))
    assert SECRET not in detail_text and all(marker not in detail_text for marker in (*SENTINELS, RAW, PRIVATE))
    for file in logs.iterdir():
        if file.name.startswith(("arona-backend.log", "llm-style.log", "style.log")):
            continue
        text = file.read_text(encoding="utf8")
        assert all(
            marker not in text
            for marker in (style_prompt, style_reasoning, style_response, SECRET, *SENTINELS, RAW, PRIVATE)
        ), file


async def hops(root):
    for i, stage in enumerate(STAGES):
        with (
            closing(ConversationManager(persist_path=root / str(i) / "dialogue.db")) as history,
            closing(StyleService(seed(history, SENTINELS))) as style,
        ):
            state = _talk_state(history, NOW, "aftertaste")
            state.orchestrator.style = style
            state.stance = StanceState(committed_stage=stage)
            calls = []

            async def complete(text, *, system):
                assert text.count(SNAP.block) == 1 and "语气锚定" not in system and stage in system
                calls.append(text)
                if len(calls) == 1:
                    state.stance = StanceState(committed_stage=STAGES[(i + 1) % 3])
                    style.store.publish(
                        ChangeSet(1, 1, "普通编辑", (Change("edit", 1, "第二版"),), synthetic=True)
                    )
                return json.dumps(
                    dict(
                        focus="继续看",
                        keep="drop",
                        need=["knowledge", "recent_talk"] if len(calls) == 1 else [],
                        urge=dict(speak=True, about="想分享"),
                    )
                )

            decision = await thought_tick_once(state, NOW, complete=complete)
            assert decision.outcome == "committed" and len(calls) == 2 and "第二版" not in calls[-1]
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
    formats()
    asyncio.run(clients(directory()))
    asyncio.run(hops(directory()))
    print("请求、日志、热更新、二跳和模板一致性通过")
