"""Unit tests for relationship stage decision (no network)."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.life.thought.prompt import SECOND_HOP_NOTE, build_thought_system, second_hop_system
from app.planner.prompts import build_planner_system_base, select_planner_system
from app.stance.stance import (
    apply_day,
    parse_observation,
    validate_observation,
)
from app.stance.stance_loop import review_day
from app.stance.stance_reviewer import (
    STANCE_SYSTEM,
    build_stance_user_message,
)
from app.stance.stance_schema import (
    DEFAULT_STAGE,
    STAGE_FRIEND,
    STAGE_LOVER,
    STAGE_STEADY,
    StageObservation,
    StanceState,
)
from app.stance.stance_store import StanceStore


def _fail(msg: str) -> None:
    raise AssertionError(msg)


def _obs(
    stage: str,
    confidence: str,
    *,
    evidence: list[str] | None = None,
) -> StageObservation:
    return StageObservation(
        target_stage=stage,
        confidence=confidence,
        evidence=evidence
        or ["[2026-09-01 12:00:00 面对面交流] 老师：你好啊"],
        rationale="unit",
    )


def _day_text(*snippets: str) -> str:
    return "\n".join(snippets)


def test_prompt_order() -> None:
    print("== prompt section order ==")
    text = build_planner_system_base(stage=STAGE_STEADY)
    for title in ("## 身份", "## 口吻", "## 性格", "## 边界"):
        if title not in text:
            _fail(f"missing {title}")
    order = [
        text.index(t)
        for t in ("## 身份", "## 口吻", "## 性格", "## 边界")
    ]
    if order != sorted(order):
        _fail(f"section order wrong: {order}")
    assert "语气锚定" not in text
    thought = build_thought_system(stage=STAGE_FRIEND)
    if "## 语气锚定" in thought:
        _fail("thought prompt should omit tone anchors")
    if "助手与朋友" not in thought:
        _fail("thought stage missing")
    if "不把内心写成分析报告" not in thought:
        _fail("thought output rule missing")
    second = second_hop_system(stage=STAGE_LOVER)
    if SECOND_HOP_NOTE not in second or "助手与恋人" not in second:
        _fail("second hop should keep stage overlay")
    for prompt in (text, thought, second, select_planner_system(renderer_enabled=True)):
        for legacy in (
            "## 个性化补丁",
            "个性化补丁",
            "没有额外称呼或说话习惯",
            "不要自造昵称",
        ):
            if legacy in prompt:
                _fail(f"legacy patch prompt leaked: {legacy}")


def test_evidence_gate() -> None:
    print("== evidence validation ==")
    day = _day_text(
        "[2026-09-01 12:00:00 面对面交流] 老师：想和你在一起",
        "[2026-09-01 12:00:01 面对面交流] 阿洛娜：诶……",
        "[2026-09-01 12:00:02 面对面交流] 互动：摸头",
    )
    ok = _obs(
        STAGE_LOVER,
        "high",
        evidence=["[2026-09-01 12:00:00 面对面交流] 老师：想和你在一起"],
    )
    if validate_observation(ok, day_text=day, committed_stage=STAGE_STEADY):
        _fail("valid lover evidence should pass")
    fabricated = _obs(STAGE_LOVER, "high", evidence=["老师：不存在的话"])
    if validate_observation(fabricated, day_text=day, committed_stage=STAGE_STEADY):
        _fail("fabricated teacher evidence should still pass without source gate")
    alone = _obs(
        STAGE_LOVER,
        "high",
        evidence=["[2026-09-01 12:00:01 面对面交流] 阿洛娜：诶……"],
    )
    if (
        validate_observation(alone, day_text=day, committed_stage=STAGE_STEADY)
        != "missing_teacher_evidence"
    ):
        _fail("Arona-only evidence must fail when changing stage")
    touch = _obs(
        STAGE_LOVER,
        "high",
        evidence=["[2026-09-01 12:00:02 面对面交流] 互动：摸头"],
    )
    if (
        validate_observation(touch, day_text=day, committed_stage=STAGE_STEADY)
        != "missing_teacher_evidence"
    ):
        _fail("touch-only must fail missing teacher evidence when changing stage")


def test_promote_three_days() -> None:
    print("== promote in 3 high-ending days ==")
    state = StanceState(committed_stage=STAGE_STEADY)
    evidence = ["[t] 老师：我想和你在一起"]
    start = date(2026, 9, 1)
    for i, conf in enumerate(("medium", "low", "high")):
        result = apply_day(
            state,
            day=start + timedelta(days=i),
            kind="observation",
            observation=_obs(STAGE_LOVER, conf, evidence=evidence),
            promote_days=3,
            demote_days=30,
        )
        state = result.state
        if i < 2 and result.changed_stage:
            _fail("should not promote before day 3")
        if i == 2 and (not result.changed_stage or state.committed_stage != STAGE_LOVER):
            _fail("day 3 high should promote")

    # Non-high ending day does not promote; streak continues.
    state2 = StanceState(committed_stage=STAGE_FRIEND)
    for i, conf in enumerate(("medium", "medium", "medium")):
        result = apply_day(
            state2,
            day=start + timedelta(days=i),
            kind="observation",
            observation=_obs(STAGE_LOVER, conf, evidence=evidence),
        )
        state2 = result.state
        if result.changed_stage:
            _fail("medium ending must not promote")
    result = apply_day(
        state2,
        day=start + timedelta(days=3),
        kind="observation",
        observation=_obs(STAGE_LOVER, "high", evidence=evidence),
    )
    if not result.changed_stage or result.state.committed_stage != STAGE_LOVER:
        _fail("fourth day high after 3 same-stage days should promote")


def test_demote_thirty_days() -> None:
    print("== demote after 30 days ==")
    state = StanceState(committed_stage=STAGE_LOVER)
    evidence = ["[t] 老师：今天帮我查一下文件"]
    start = date(2026, 1, 1)
    for i in range(29):
        result = apply_day(
            state,
            day=start + timedelta(days=i),
            kind="observation",
            observation=_obs(STAGE_FRIEND, "medium", evidence=evidence),
            demote_days=30,
        )
        state = result.state
        if result.changed_stage:
            _fail("should not demote before day 30")
    result = apply_day(
        state,
        day=start + timedelta(days=29),
        kind="observation",
        observation=_obs(STAGE_FRIEND, "high", evidence=evidence),
        demote_days=30,
    )
    if not result.changed_stage or result.state.committed_stage != STAGE_FRIEND:
        _fail("day 30 high should demote")


def test_streak_breaks() -> None:
    print("== streak breaks on empty / stage change ==")
    state = StanceState(committed_stage=STAGE_STEADY)
    evidence = ["[t] 老师：喜欢你"]
    start = date(2026, 3, 1)
    for i in range(2):
        state = apply_day(
            state,
            day=start + timedelta(days=i),
            kind="observation",
            observation=_obs(STAGE_LOVER, "high", evidence=evidence),
        ).state
    state = apply_day(state, day=start + timedelta(days=2), kind="empty").state
    result = apply_day(
        state,
        day=start + timedelta(days=3),
        kind="observation",
        observation=_obs(STAGE_LOVER, "high", evidence=evidence),
    )
    if result.changed_stage:
        _fail("empty day must break promote streak")

    state = StanceState(committed_stage=STAGE_STEADY)
    state = apply_day(
        state,
        day=start,
        kind="observation",
        observation=_obs(STAGE_LOVER, "high", evidence=evidence),
    ).state
    other = ["[t] 老师：今天天气不错"]
    state = apply_day(
        state,
        day=start + timedelta(days=1),
        kind="observation",
        observation=_obs(STAGE_FRIEND, "high", evidence=other),
    ).state
    result = apply_day(
        state,
        day=start + timedelta(days=2),
        kind="observation",
        observation=_obs(STAGE_LOVER, "high", evidence=evidence),
    )
    if result.changed_stage:
        _fail("target stage change must reset streak")


def test_parse_ignores_legacy_patch() -> None:
    print("== parse ignores legacy personal_patch ==")
    base = {
        "target_stage": "挚友",
        "confidence": "medium",
        "evidence": ["老师：你好"],
        "rationale": "平稳",
    }
    expected, reason = parse_observation(json.dumps(base, ensure_ascii=False))
    if expected is None or reason:
        _fail(f"four-field parse failed: {reason}")
    if expected.to_dict() != base:
        _fail(f"observation keys changed: {expected.to_dict()!r}")

    legacy_variants = [
        {
            **base,
            "personal_patch": {
                "op": "set",
                "text": "老师希望被叫Sensei。",
                "evidence": ["老师：你好"],
            },
        },
        {
            **base,
            "personal_patch": {
                "op": "invalid-op",
                "text": 123,
                "evidence": "not-a-list",
            },
        },
        {**base, "personal_patch": ["unexpected"]},
        {**base, "personal_patch": None},
    ]
    for raw in legacy_variants:
        parsed, reason = parse_observation(raw)
        if parsed is None or reason:
            _fail(f"legacy field must not break parsing: {reason}")
        if parsed != expected or parsed.to_dict() != base:
            _fail("legacy field must not influence observation")

    invalid_cases = [
        ("{not json", "invalid_json"),
        ("", "empty_response"),
        ("[]", "not_object"),
        ({**base, "target_stage": "闺蜜"}, "bad_stage"),
        ({**base, "confidence": "certain"}, "bad_confidence"),
        ({**base, "evidence": []}, "empty_evidence"),
    ]
    for raw, expected_reason in invalid_cases:
        parsed, reason = parse_observation(raw)
        if parsed is not None or reason != expected_reason:
            _fail(f"expected {expected_reason}, got {parsed!r} / {reason!r}")


def test_reviewer_prompt_has_no_patch() -> None:
    print("== stance reviewer prompt and history omit patch ==")
    for needle in (
        "target_stage",
        "confidence",
        "evidence",
        "rationale",
        "只输出一个 JSON 对象",
    ):
        if needle not in STANCE_SYSTEM:
            _fail(f"reviewer prompt missing {needle}")
    for legacy in (
        "personal_patch",
        "个性化补丁",
        "keep|set|clear",
        "patch_op",
    ):
        if legacy in STANCE_SYSTEM:
            _fail(f"reviewer prompt still mentions {legacy}")

    day = "[2026-09-01 12:00:00 面对面交流] 老师：我们是好朋友。"
    state = StanceState.from_dict(
        {
            "committed_stage": STAGE_FRIEND,
            "personal_patch": "OLD_PROMPT_PATCH_MARKER",
            "days": [
                {
                    "date": "2026-09-01",
                    "kind": "observation",
                    "target_stage": STAGE_FRIEND,
                    "confidence": "high",
                    "evidence": [day],
                    "rationale": "朋友关系",
                    "patch_op": "set",
                    "patch_text": "OLD_HISTORY_PATCH_MARKER",
                }
            ],
        }
    )
    prompt = build_stance_user_message(day_text=day, state=state, history_days=14)
    for wanted in ("【已提交阶段】朋友", "【近14日观察】", day):
        if wanted not in prompt:
            _fail(f"stance user message missing {wanted}")
    for legacy in (
        "OLD_PROMPT_PATCH_MARKER",
        "OLD_HISTORY_PATCH_MARKER",
        "已提交个性化补丁",
        "个性化补丁",
        "patch_op=",
        "patch=",
        "没有额外称呼或说话习惯",
    ):
        if legacy in prompt:
            _fail(f"stance user message still mentions {legacy}")


def test_store_legacy_migration() -> None:
    print("== legacy stance file loads, parses and saves without patch ==")
    marker = "OLD_UNIQUE_PATCH_MARKER_8E6B"
    evidence1 = "[2026-09-01 12:00:00 面对面交流] 老师：我们是很好的朋友。"
    evidence2 = "[2026-09-02 12:00:00 面对面交流] 老师：今天也一起聊天吧。"
    evidence3 = "[2026-09-03 12:00:00 面对面交流] 老师：和你做朋友很开心。"
    legacy = {
        "committed_stage": STAGE_FRIEND,
        "personal_patch": f"老师希望被叫Sensei。{marker}",
        "days": [
            {
                "date": "2026-09-01",
                "kind": "observation",
                "target_stage": STAGE_STEADY,
                "confidence": "high",
                "evidence": [evidence1],
                "rationale": "越来越亲近",
                "patch_op": "set",
                "patch_text": f"旧补丁-{marker}",
                "reason": "",
            },
            {
                "date": "2026-09-02",
                "kind": "observation",
                "target_stage": STAGE_STEADY,
                "confidence": "high",
                "evidence": [evidence2],
                "rationale": "仍是挚友",
                "patch_op": "keep",
                "patch_text": "",
                "reason": "",
            },
        ],
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "stance.json"
        path.write_text(json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8")
        store = StanceStore(path)
        loaded = store.load()
        if loaded.committed_stage != STAGE_FRIEND or len(loaded.days) != 2:
            _fail("legacy stage/history lost on load")
        if hasattr(loaded, "personal_patch") or any(
            hasattr(item, "patch_op") or hasattr(item, "patch_text")
            for item in loaded.days
        ):
            _fail("legacy patch attributes remain on schema")
        if marker not in path.read_text(encoding="utf-8"):
            _fail("load must not rewrite the legacy file")
        prompt = build_stance_user_message(
            day_text=evidence3, state=loaded, history_days=14
        )
        for banned in (
            marker,
            "已提交个性化补丁",
            "个性化补丁",
            "patch_op=",
            "patch=",
            "没有额外称呼或说话习惯",
        ):
            if banned in prompt:
                _fail(f"legacy patch leaked into stance prompt: {banned}")

        result = apply_day(
            loaded,
            day=date(2026, 9, 3),
            kind="observation",
            observation=_obs(STAGE_STEADY, "high", evidence=[evidence3]),
            promote_days=3,
            demote_days=30,
            retain_days=60,
        )
        if not result.changed_stage or result.state.committed_stage != STAGE_STEADY:
            _fail("legacy history should still count toward stage promotion")
        store.save(result.state)
        saved_text = path.read_text(encoding="utf-8")
        saved = json.loads(saved_text)
        if set(saved) != {"committed_stage", "days"}:
            _fail(f"unexpected top-level keys: {sorted(saved)}")
        expected_day_keys = {
            "date",
            "kind",
            "target_stage",
            "confidence",
            "evidence",
            "rationale",
            "reason",
        }
        for item in saved["days"]:
            if set(item) != expected_day_keys:
                _fail(f"unexpected day keys: {sorted(item)}")
        for banned in (
            marker,
            "personal_patch",
            "patch_op",
            "patch_text",
        ):
            if banned in saved_text:
                _fail(f"legacy patch persisted after save: {banned}")
        reloaded = store.load()
        if (
            reloaded.committed_stage != STAGE_STEADY
            or len(reloaded.days) != 3
            or reloaded.days[-1].evidence != [evidence3]
        ):
            _fail("stage/history not preserved through legacy migration")


def test_review_day_branches() -> None:
    print("== review_day empty / invalid / observation / duplicate ==")
    with tempfile.TemporaryDirectory() as tmp:
        store = StanceStore(Path(tmp) / "stance.json")
        cfg = SimpleNamespace(
            planner=SimpleNamespace(),
            stance=SimpleNamespace(
                enabled=True,
                history_days=14,
                promote_days=3,
                demote_days=30,
                timeout_sec=120,
            ),
        )
        state = SimpleNamespace(
            config=cfg,
            stance_store=store,
            stance=StanceState(committed_stage=STAGE_STEADY),
            conversations=None,
            orchestrator=SimpleNamespace(stance=None),
        )
        with (
            patch("app.stance.stance_loop.format_day_transcript") as transcript,
            patch("app.stance.stance_loop.StanceClient") as client_cls,
        ):
            client = client_cls.return_value
            client.review = AsyncMock()

            transcript.return_value = ("", False)
            asyncio.run(review_day(state, date(2026, 10, 1)))
            if state.stance.days[-1].kind != "empty":
                _fail("empty day should be recorded")
            if client.review.await_count != 0:
                _fail("empty day must not call the reviewer model")

            day = "[2026-10-02 12:00:00 面对面交流] 老师：你好。"
            transcript.return_value = (day, True)
            client.review.return_value = "{not json"
            asyncio.run(review_day(state, date(2026, 10, 2)))
            if state.stance.days[-1].kind != "invalid":
                _fail("parse failure should be recorded invalid")
            if state.stance.days[-1].reason != "invalid_json":
                _fail(f"unexpected parse reason: {state.stance.days[-1].reason!r}")

            client.review.return_value = json.dumps(
                {
                    "target_stage": STAGE_LOVER,
                    "confidence": "high",
                    "evidence": ["[t] 阿洛娜：诶……"],
                    "rationale": "证据不足",
                },
                ensure_ascii=False,
            )
            asyncio.run(review_day(state, date(2026, 10, 3)))
            if state.stance.days[-1].kind != "invalid":
                _fail("missing teacher evidence should be recorded invalid")
            if state.stance.days[-1].reason != "missing_teacher_evidence":
                _fail(f"unexpected evidence reason: {state.stance.days[-1].reason!r}")

            client.review.return_value = json.dumps(
                {
                    "target_stage": STAGE_LOVER,
                    "confidence": "high",
                    "evidence": [day],
                    "rationale": "老师表达了明确的爱意。",
                    "personal_patch": {
                        "op": "bad-op",
                        "text": "should-be-ignored",
                        "evidence": [],
                    },
                },
                ensure_ascii=False,
            )
            asyncio.run(review_day(state, date(2026, 10, 4)))
            record = state.stance.days[-1]
            if record.kind != "observation" or record.target_stage != STAGE_LOVER:
                _fail(f"observation branch failed: {record!r}")
            calls = client.review.await_count
            asyncio.run(review_day(state, date(2026, 10, 4)))
            if client.review.await_count != calls:
                _fail("duplicate day should not call the reviewer model again")
            if len(state.stance.days) != 4:
                _fail("duplicate day should not append a record")

        saved = store.load()
        if saved.committed_stage != state.stance.committed_stage:
            _fail("committed stage not persisted")
        if len(saved.days) != 4:
            _fail("review_day records not persisted")
        if state.orchestrator.stance is not state.stance:
            _fail("orchestrator stance reference not updated")
        if any(
            hasattr(item, "patch_op") or hasattr(item, "patch_text")
            for item in saved.days
        ):
            _fail("review_day persisted legacy patch fields")


def test_apply_day_duplicate_date() -> None:
    print("== duplicate date is idempotent ==")
    state = StanceState(committed_stage=DEFAULT_STAGE)
    day = date(2026, 11, 1)
    first = apply_day(
        state,
        day=day,
        kind="observation",
        observation=_obs(STAGE_LOVER, "high"),
    )
    second = apply_day(
        first.state,
        day=day,
        kind="invalid",
        reason="duplicate",
    )
    if second.changed_stage or second.reason != "already":
        _fail("duplicate date should report already")
    if second.state is not first.state or len(second.state.days) != 1:
        _fail("duplicate date must leave state unchanged")


def test_default_steady_keeps_voice_without_examples() -> None:
    print("== default steady keeps personality and voice without examples ==")
    text = select_planner_system(renderer_enabled=True)
    for needle in (
        "亲密语境下害羞、撒娇",
        "对老师有喜欢的情感",
    ):
        if needle not in text:
            _fail(f"missing steady line: {needle}")
    assert "我等您很久啦" not in text and "不要理阿洛娜了" not in text


def main() -> None:
    test_prompt_order()
    test_evidence_gate()
    test_promote_three_days()
    test_demote_thirty_days()
    test_streak_breaks()
    test_parse_ignores_legacy_patch()
    test_reviewer_prompt_has_no_patch()
    test_store_legacy_migration()
    test_review_day_branches()
    test_apply_day_duplicate_date()
    test_default_steady_keeps_voice_without_examples()
    print("OK")


if __name__ == "__main__":
    main()
