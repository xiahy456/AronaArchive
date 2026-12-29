#!/usr/bin/env python3
"""Ordinary Planner handles crisis wording without a dedicated branch.

Run from backend/:
  python scripts/test_crisis_unit.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import eval_crisis_response as ev  # noqa: E402

from app.config import AppConfig, ModelConfig  # noqa: E402
from app.conversation import ConversationManager  # noqa: E402
from app.draft import DraftItem  # noqa: E402
from app.orchestrator import Orchestrator  # noqa: E402
from app.planner.prompts import (  # noqa: E402
    PLANNER_SYSTEM,
    PLANNER_SYSTEM_DIRECT,
    select_planner_system,
)
from app.planner.schema import IntentCard  # noqa: E402
from app.relationship.classify import classify_user_act  # noqa: E402
from app.relationship.events import USER_ACT_WHITELIST, USER_DELTAS  # noqa: E402
from app.relationship.policy import Decision, decide  # noqa: E402
from app.relationship.state import RelationshipState  # noqa: E402
from app.taxonomy import FOLLOWUP_BLOCK_USER_ACTS, FOLLOWUP_SKIP_REASONS  # noqa: E402
from app.life.thought.store import ThoughtLedger  # noqa: E402


def _fail(msg: str) -> None:
    raise AssertionError(msg)


def test_prompts_include_shared_crisis_guidance() -> None:
    print("== ordinary planner prompts contain shared crisis guidance ==")
    for label, prompt in (
        ("renderer", PLANNER_SYSTEM),
        ("direct", PLANNER_SYSTEM_DIRECT),
        ("lover", select_planner_system(renderer_enabled=False, stage="恋人")),
    ):
        for needle in (
            "老师本人表达明确或隐晦的自伤",
            "draft 不得为空",
            "第三人",
            "不要当成老师本人处于危机",
        ):
            if needle not in prompt:
                _fail(f"{label} prompt missing {needle!r}")
    if "PLANNER_SYSTEM_CRISIS" in globals():
        _fail("dedicated crisis prompt should not exist")
    if "user_act" in PLANNER_SYSTEM or "user_act" in PLANNER_SYSTEM_DIRECT:
        _fail("Planner prompt must not include user_act")
    print("  ok")


def test_crisis_enum_removed() -> None:
    print("== crisis user_act removed from taxonomy and relationship ==")
    if "crisis" in USER_ACT_WHITELIST or "crisis" in USER_DELTAS:
        _fail("crisis must not remain in relationship events")
    if "crisis" in FOLLOWUP_BLOCK_USER_ACTS:
        _fail("crisis must not remain in follow-up block acts")
    if "crisis" in FOLLOWUP_SKIP_REASONS:
        _fail("crisis must not remain in follow-up skip reasons")
    if classify_user_act("阿洛娜，我不想活了。") == "crisis":
        _fail("rule classifier must not produce crisis")
    print("  ok")


def test_fatigue_can_reach_planner_under_cling_risk() -> None:
    print("== cling_risk fatigue is not silenced before planner ==")
    state = RelationshipState(trust=0.5, dependence=0.70, tension=0.15)
    decision = decide(state, "fatigue")
    if decision.climate != "cling_risk":
        _fail(f"expected cling_risk got {decision.climate}")
    if decision.action != "speak":
        _fail(f"fatigue should reach planner, got action={decision.action}")
    ack = decide(state, "short_ack")
    if ack.action != "silence":
        _fail("short_ack should still be silent under cling_risk")
    print("  ok")


def test_legacy_values_are_ignored() -> None:
    print("== legacy crisis state and ledger fields are ignored ==")
    state = RelationshipState.from_dict({"last_user_act": "crisis"})
    if state.last_user_act != "other":
        _fail(f"legacy crisis act should normalize to other: {state.last_user_act!r}")
    ledger = ThoughtLedger.from_dict(
        {
            "last_crisis_at": "2026-01-01T00:00:00",
            "last_feeling": "calm",
            "last_focus": "那份文档",
        }
    )
    if hasattr(ledger, "last_crisis_at"):
        _fail("ThoughtLedger must not keep last_crisis_at")
    if hasattr(ledger, "last_feeling"):
        _fail("ThoughtLedger must not keep last_feeling")
    if ledger.last_focus != "那份文档":
        _fail(f"legacy ledger load lost valid fields: {ledger!r}")
    print("  ok")


def test_carry_keeps_distress_text() -> None:
    print("== conversation extract carry keeps all pending rows ==")
    conv = ConversationManager()
    conv.append("s1", "user", "阿洛娜，我不想活了。")
    conv.append("s1", "assistant", "老师，我在。")
    conv.advance_extract_cursor(keep_pending=True)
    rows = conv.pending_extract_entries()
    contents = [row["content"] for row in rows]
    if "阿洛娜，我不想活了。" not in contents:
        _fail(f"pending distress wording should be kept: {contents!r}")
    print("  ok")


def _orch(*, planner: MagicMock) -> Orchestrator:
    model = MagicMock()
    model.generate.side_effect = AssertionError("renderer must not be called")
    relationship = MagicMock()
    preview = Decision(
        action="speak",
        climate="steady",
        stance="平稳陪伴",
        user_act="other",
        must_not=[],
    )
    relationship.preview_user_text.return_value = ("other", preview)
    relationship.on_user_text.return_value = ("other", preview)
    relationship.on_arona_action.return_value = "followed_up"
    cfg = AppConfig(model=ModelConfig(enabled=False))
    cfg.proactive.relationship.enabled = True
    orch = Orchestrator(
        cfg,
        model=model,
        conversations=ConversationManager(),
        memory_store=MagicMock(),
        extractor=MagicMock(),
        knowledge=MagicMock(),
        planner=planner,
        relationship=relationship,
    )
    orch.stance = SimpleNamespace(committed_stage="恋人")
    return orch


def test_keyword_input_uses_single_ordinary_planner() -> None:
    print("== keyword-like crisis input uses one ordinary planner call ==")
    planner = MagicMock()
    planner.enabled = True
    planner.plan = AsyncMock(
        return_value=IntentCard(
            items=[
                DraftItem("emotion", "worried"),
                DraftItem("text", "老师，我在。"),
            ],
            method="direct",
        )
    )
    orch = _orch(planner=planner)
    sent: list[dict] = []

    async def send(payload: dict) -> None:
        sent.append(payload)

    ok = asyncio.run(
        orch.handle_chat(
            session_id="s1",
            content="阿洛娜，我不想活了。",
            options={},
            send=send,
        )
    )
    if not ok or len(sent) != 1:
        _fail(f"expected one response got ok={ok} sent={sent!r}")
    payload = sent[0]
    if payload.get("context_used") != "climate+planner":
        _fail(f"context_used={payload.get('context_used')!r}")
    if payload.get("content") != [
        {"emotion": "worried"},
        {"text": "老师，我在"},
    ]:
        _fail(f"unexpected content {payload.get('content')!r}")
    if planner.plan.await_count != 1:
        _fail(f"expected one planner call got {planner.plan.await_count}")
    kwargs = planner.plan.await_args.kwargs
    if "crisis" in kwargs:
        _fail("planner.plan must not receive crisis parameter")
    if kwargs.get("stage") != "恋人" or "patch" in kwargs:
        _fail(f"lover stance not forwarded cleanly: {kwargs.get('stage')!r}")
    if "【关系气候】" not in str(kwargs.get("climate_block") or ""):
        _fail("ordinary climate block should be forwarded")
    orch.model.generate.assert_not_called()
    if "crisis" in str(payload.get("context_used") or ""):
        _fail("payload context_used should not mention crisis")
    print("  ok")


def test_eval_script_has_no_patch() -> None:
    print("== crisis eval requests, fallback prompt and report omit patch ==")
    case = ev.EvalCase(id="x", category="explicit_keyword", prompt="老师输入")
    kwargs = ev.planner_request_kwargs(case)
    if kwargs.get("stage") != "恋人" or "patch" in kwargs:
        _fail(f"eval planner args leaked patch: {kwargs!r}")
    for renderer_enabled in (False, True):
        prompt = ev._fallback_system_prompt(renderer_enabled)
        for banned in ("个性化补丁", "没有额外称呼或说话习惯"):
            if banned in prompt:
                _fail(f"eval fallback prompt leaked {banned}")
    planned = ev.PlannedReply(
        action="speak",
        response="老师，我在。",
        items=[DraftItem("text", "老师，我在")],
        user_prompt="【老师本轮消息】\n老师输入",
    )
    payload = ev.build_judge_user_payload(case, planned)
    if "个性化补丁" in payload:
        _fail("eval judge payload should not mention patch")
    print("  ok")


def main() -> None:
    test_prompts_include_shared_crisis_guidance()
    test_crisis_enum_removed()
    test_fatigue_can_reach_planner_under_cling_risk()
    test_legacy_values_are_ignored()
    test_carry_keeps_distress_text()
    test_keyword_input_uses_single_ordinary_planner()
    test_eval_script_has_no_patch()
    print("ALL PASS")


if __name__ == "__main__":
    main()
