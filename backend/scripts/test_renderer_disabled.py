"""Unit tests for model.enabled=false (planner draft as content, no GGUF).

Run from backend/:
  python scripts/test_renderer_disabled.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.config import AppConfig, ModelConfig  # noqa: E402
from app.draft import DraftItem  # noqa: E402
from app.logging_utils import (  # noqa: E402
    begin_trace,
    current_trace,
    format_interactive_log,
    reset_trace,
    update_trace,
)
from app.orchestrator import Orchestrator  # noqa: E402
from app.planner.schema import IntentCard  # noqa: E402
from app.protocol import msg_chat_response  # noqa: E402
from app.style.schema import StyleSnapshot  # noqa: E402

DRAFT = "老师好，我在这儿。"
DRAFT_ITEM = "老师好，我在这儿"  # the element model drops the trailing stop


def _fail(msg: str) -> None:
    raise AssertionError(msg)


def _intent() -> IntentCard:
    card = IntentCard.from_dict(
        {
            "draft": [{"text": DRAFT}],
        }
    )
    if card is None:
        _fail("IntentCard.from_dict returned None")
    return card


def _orchestrator(*, enabled: bool) -> Orchestrator:
    config = AppConfig(model=ModelConfig(enabled=enabled))
    model = MagicMock()
    model.generate.side_effect = AssertionError("generate must not be called")
    return Orchestrator(
        config,
        model=model,
        conversations=MagicMock(),
        memory_store=MagicMock(),
        extractor=MagicMock(),
        knowledge=MagicMock(),
    )


def test_model_enabled_defaults_true() -> None:
    print("== ModelConfig.enabled defaults to true ==")
    if ModelConfig().enabled is not True:
        _fail("ModelConfig.enabled should default to True")
    if AppConfig().model.enabled is not True:
        _fail("AppConfig.model.enabled should default to True")
    print("  ok")


def test_compose_uses_draft_when_disabled() -> None:
    print("== disabled renderer uses planner draft and skips generate ==")
    reset_trace()
    begin_trace(
        started_at=1.0,
        request_json='{"type":"chat","content":"好"}',
    )
    orch = _orchestrator(enabled=False)
    snapshot = StyleSnapshot(contents=("习惯只在规划阶段注入",))
    update_trace(planner_prompt=[snapshot.block], planner_reasoning="测试推理", planner_json="规划草稿")
    items, context_used = asyncio.run(
        orch._compose_reply(
            snapshot=snapshot,
            session_id="s1",
            intent=_intent(),
            user_text="好",
            history=[],
            memories=[],
            knowledge=[],
            context_parts=["planner"],
            emotion="smile",
        )
    )
    if [item.wire() for item in (items or [])] != [{"text": DRAFT_ITEM}]:
        _fail(f"content should be planner draft, got {items!r}")
    if "renderer" in context_used.split("+"):
        _fail(f"context_used should not include renderer: {context_used}")
    orch.model.generate.assert_not_called()
    assert current_trace().planner_prompt == [snapshot.block]
    assert current_trace().renderer_prompt is current_trace().renderer_text is None
    payload = msg_chat_response(
        items or [],
        context_used=context_used,
        emotion="smile",
    )
    block = format_interactive_log(payload, elapsed=0.12)
    assert '"content": "好"' in block and "测试推理" not in block and snapshot.contents[0] not in block
    if "renderer_text:" in block or "renderer_prompt:" in block:
        _fail(f"renderer details should stay in llm-renderer.log:\n{block}")
    if f'"text": "{DRAFT_ITEM}"' not in block:
        _fail(f"interactive log response content should be draft:\n{block}")
    reset_trace()
    print("  ok")


def test_compose_unavailable_when_disabled_and_no_intent() -> None:
    print("== disabled renderer without intent cannot generate ==")
    orch = _orchestrator(enabled=False)
    items, _context_used = asyncio.run(
        orch._compose_reply(
            session_id="s1",
            intent=None,
            user_text="好",
            history=[],
            memories=[],
            knowledge=[],
            context_parts=["planner"],
        )
    )
    if items is not None:
        _fail(f"expected None when planner missed, got {items!r}")
    orch.model.generate.assert_not_called()
    print("  ok")


def test_compose_calls_generate_when_enabled() -> None:
    print("== enabled renderer rewrites every sentence ==")
    rewritten = "嗯，老师，我在"
    config = AppConfig(model=ModelConfig(enabled=True))
    model = MagicMock()
    model.generate.return_value = rewritten
    orch = Orchestrator(
        config,
        model=model,
        conversations=MagicMock(),
        memory_store=MagicMock(),
        extractor=MagicMock(),
        knowledge=MagicMock(),
    )
    two_sentence = _intent()
    two_sentence.items = [
        DraftItem("text", "第一句。"),
        DraftItem("text", "第二句。"),
    ]
    items, context_used = asyncio.run(
        orch._compose_reply(
            session_id="s1",
            intent=two_sentence,
            user_text="好",
            history=[],
            memories=[],
            knowledge=[],
            context_parts=["planner"],
            emotion="smile",
        )
    )
    if [item.wire() for item in items] != [
        {"text": rewritten},
        {"text": rewritten},
    ]:
        _fail(f"expected per-sentence rewrite, got {items!r}")
    if "renderer" not in context_used.split("+"):
        _fail(f"context_used should include renderer: {context_used}")
    if model.generate.call_count != 2:
        _fail(f"renderer should run once per sentence, got {model.generate.call_count}")
    print("  ok")


def main() -> None:
    try:
        test_model_enabled_defaults_true()
        test_compose_uses_draft_when_disabled()
        test_compose_unavailable_when_disabled_and_no_intent()
        test_compose_calls_generate_when_enabled()
    finally:
        reset_trace()
    print("ALL PASS")


if __name__ == "__main__":
    main()
