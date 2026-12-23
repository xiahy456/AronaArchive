"""Unit tests for silence/refuse skip still sending empty chat_response.

Run from backend/:
  python scripts/test_skip_ack.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.config import AppConfig, ModelConfig, load_config  # noqa: E402
from app.conversation import ConversationManager  # noqa: E402
from app.orchestrator import Orchestrator  # noqa: E402
from app.draft import DraftItem  # noqa: E402
from app.planner import DEFAULT_EMOTION, IntentCard  # noqa: E402
from app.planner.schema import parse_and_gate_intent  # noqa: E402
from app.relationship.policy import Decision  # noqa: E402


def _fail(msg: str) -> None:
    raise AssertionError(msg)


def _orchestrator() -> Orchestrator:
    model = MagicMock()
    model.generate.side_effect = AssertionError("generate must not be called")
    conversations = MagicMock()
    # Silent turns reach the extract gate, so the dialogue counters must be ints.
    conversations.turn_count.return_value = 0
    conversations.extract_window_turn_count.return_value = 0
    conversations.extract_window_transcript.return_value = ""
    conversations.extract_window_user_texts.return_value = []
    conversations.get_history.return_value = []
    return Orchestrator(
        AppConfig(model=ModelConfig(enabled=False)),
        model=model,
        conversations=conversations,
        memory_store=MagicMock(),
        extractor=MagicMock(),
        knowledge=MagicMock(),
    )


def _decision(*, action: str) -> Decision:
    return Decision(
        action=action,  # type: ignore[arg-type]
        climate="secure_play",
        stance="",
        user_act="short_ack",
    )


async def _collect_skip(
    orch: Orchestrator,
    *,
    user_text: str,
    decision: Decision | None,
    reason: str | None = None,
    latency: float = 0.0,
    emotion: str = DEFAULT_EMOTION,
) -> list[dict]:
    sent: list[dict] = []

    async def send(payload: dict) -> None:
        sent.append(payload)

    await orch._skip_generation(
        session_id="s1",
        user_text=user_text,
        decision=decision,
        send=send,
        reason=reason,
        latency=latency,
        emotion=emotion,
    )
    return sent


def test_reply_ok_false_sends_empty_silence() -> None:
    print("== empty draft sends empty chat_response context_used=silence ==")
    orch = _orchestrator()
    sent = asyncio.run(
        _collect_skip(
            orch,
            user_text="嗯",
            decision=_decision(action="speak"),
            reason="empty_draft",
            latency=1.138,
            emotion=DEFAULT_EMOTION,
        )
    )
    if len(sent) != 1:
        _fail(f"expected one payload, got {sent!r}")
    payload = sent[0]
    if payload.get("type") != "chat_response":
        _fail(f"expected chat_response, got {payload!r}")
    if payload.get("content") != []:
        _fail(f"content should be empty, got {payload.get('content')!r}")
    if payload.get("context_used") != "silence":
        _fail(f"context_used should be silence, got {payload.get('context_used')!r}")
    if payload.get("emotion") != DEFAULT_EMOTION:
        _fail(f"emotion should be {DEFAULT_EMOTION}, got {payload.get('emotion')!r}")
    if payload.get("latency") != 1.138:
        _fail(f"latency should be 1.138, got {payload.get('latency')!r}")
    if orch.stats.get("silence_count") != 1:
        _fail(f"silence_count should be 1, got {orch.stats.get('silence_count')!r}")
    if orch.stats.get("chat_count") != 0:
        _fail("chat_count should stay 0 on skip")
    orch.conversations.append.assert_called_once_with(
        "s1", "user", "嗯", method="direct"
    )
    orch.model.generate.assert_not_called()
    print("  ok")


def test_refuse_sends_empty_refuse() -> None:
    print("== relationship refuse sends empty chat_response context_used=refuse ==")
    orch = _orchestrator()
    sent = asyncio.run(
        _collect_skip(
            orch,
            user_text="走开",
            decision=_decision(action="refuse"),
            latency=0.0123,
        )
    )
    if len(sent) != 1:
        _fail(f"expected one payload, got {sent!r}")
    payload = sent[0]
    if payload.get("content") != []:
        _fail(f"content should be empty, got {payload.get('content')!r}")
    if payload.get("context_used") != "refuse":
        _fail(f"context_used should be refuse, got {payload.get('context_used')!r}")
    if payload.get("latency") != 0.0123:
        _fail(f"latency should be rounded to 0.0123, got {payload.get('latency')!r}")
    if orch.stats.get("refuse_count") != 1:
        _fail(f"refuse_count should be 1, got {orch.stats.get('refuse_count')!r}")
    if orch.stats.get("silence_count") != 0:
        _fail("silence_count should stay 0 on refuse")
    orch.conversations.append.assert_called_once_with(
        "s1", "user", "走开", method="direct"
    )
    print("  ok")


def test_relationship_silence_emits_continue_activity() -> None:
    print("== relationship silence still empty ack and continue_activity ==")
    orch = _orchestrator()
    cfg = orch.config
    cfg.proactive.relationship.enabled = True
    preview = Decision(
        action="silence",
        climate="cling_risk",
        stance="",
        user_act="short_ack",
    )
    relationship = MagicMock()
    relationship.preview_user_text.return_value = ("short_ack", preview)
    relationship.on_user_text.return_value = ("short_ack", preview)
    relationship.note_planner_user_act.return_value = ("short_ack", False)
    orch.relationship = relationship
    planner = MagicMock()
    planner.enabled = True
    planner.plan = MagicMock(side_effect=AssertionError("planner must not run"))
    orch.planner = planner
    actions: list[tuple[str, str]] = []
    sent: list[dict] = []

    async def send(payload: dict) -> None:
        sent.append(payload)

    asyncio.run(
        orch.handle_chat(
            session_id="s1",
            content="嗯",
            options={},
            send=send,
            on_life_action=lambda action, emotion: actions.append((action, emotion)),
        )
    )
    if len(sent) != 1 or sent[0].get("content") != []:
        _fail(f"expected empty chat_response, got {sent!r}")
    if sent[0].get("context_used") != "silence":
        _fail(sent[0].get("context_used"))
    if actions != [("continue_activity", "normal")]:
        _fail(f"life action {actions!r}")
    orch.planner.plan.assert_not_called()
    print("  ok")


def test_reply_ok_false_emits_life_action() -> None:
    print("== emotion-only draft: empty ack and emotion_only ==")
    orch = _orchestrator()
    orch.conversations.get_history.return_value = []
    orch.conversations.get_planner_history.return_value = []
    orch.conversations.planner_history_hours = 6.0
    card = IntentCard(
        items=[DraftItem("emotion", "smile")],
        user_act="short_ack",
    )
    planner = MagicMock()
    planner.enabled = True
    planner.plan = AsyncMock(return_value=card)
    orch.planner = planner
    actions: list[tuple[str, str]] = []
    sent: list[dict] = []

    async def send(payload: dict) -> None:
        sent.append(payload)

    asyncio.run(
        orch.handle_chat(
            session_id="s1",
            content="嗯",
            options={"use_rag": False, "use_memory": False},
            send=send,
            on_life_action=lambda action, emotion: actions.append((action, emotion)),
        )
    )
    if len(sent) != 1 or sent[0].get("content") != []:
        _fail(f"expected empty chat_response, got {sent!r}")
    if sent[0].get("context_used") != "silence":
        _fail(sent[0].get("context_used"))
    if actions != [("emotion_only", "smile")]:
        _fail(f"life action {actions!r}")
    print("  ok")


def test_emotion_only_reason_maps_to_silence() -> None:
    print("== skip reason emotion_only maps to silence (direct face-only draft) ==")
    orch = _orchestrator()
    sent = asyncio.run(
        _collect_skip(
            orch,
            user_text="嗯",
            decision=_decision(action="speak"),
            reason="emotion_only",
            latency=0.02,
            emotion="shy",
        )
    )
    if len(sent) != 1 or sent[0].get("content") != []:
        _fail(f"expected one empty ack, got {sent!r}")
    if sent[0].get("context_used") != "silence":
        _fail(f"context_used should stay silence, got {sent[0].get('context_used')!r}")
    if orch.stats.get("silence_count") != 1:
        _fail(f"silence_count should increment, got {orch.stats.get('silence_count')!r}")
    print("  ok")


class _LegacyPayloadPlanner:
    enabled = True

    def __init__(self, raw_json: str) -> None:
        self.raw_json = raw_json
        self.calls = 0

    async def plan(self, **kwargs):
        self.calls += 1
        return parse_and_gate_intent(self.raw_json)


def test_one_reply_per_turn_even_with_legacy_followup_config() -> None:
    print("== legacy followup config and flag cannot trigger a second reply ==")

    async def exercise(
        *,
        renderer_enabled: bool,
        raw_json: str,
        model_outputs: list[str],
        expected_wire: list[dict[str, str]],
        expected_stored: str,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            override = Path(tmp) / "config.yaml"
            override.write_text(
                "proactive:\n"
                "  continue:\n"
                "    enabled: true\n"
                "    delay_sec: 0\n",
                encoding="utf-8",
            )
            cfg = load_config(override)
            if hasattr(cfg.proactive, "continue_line"):
                _fail("legacy continue config must be ignored")
            cfg.model.enabled = renderer_enabled
            cfg.knowledge.enabled = False
            planner = _LegacyPayloadPlanner(raw_json)
            model = MagicMock()
            if renderer_enabled:
                model.generate.side_effect = model_outputs
            else:
                model.generate.side_effect = AssertionError(
                    "renderer must not be called when disabled"
                )
            conversations = ConversationManager()
            orch = Orchestrator(
                cfg,
                model=model,
                conversations=conversations,
                memory_store=MagicMock(),
                extractor=None,
                knowledge=MagicMock(),
                planner=planner,  # type: ignore[arg-type]
            )
            original_commit = orch.commit_chat
            commits: list[object] = []

            async def counted_commit(*args, **kwargs):
                commits.append((args, kwargs))
                return await original_commit(*args, **kwargs)

            orch.commit_chat = counted_commit  # type: ignore[method-assign]
            orch.handle_initiate = AsyncMock(
                side_effect=AssertionError("follow-up initiate must not run")
            )
            sent: list[dict] = []
            committed: list[int] = []

            async def send(payload: dict) -> None:
                sent.append(payload)

            await orch.handle_chat(
                session_id="s1",
                content="老师好",
                options={"use_rag": False, "use_memory": False},
                send=send,
                on_committed=lambda: committed.append(1),
            )

            if planner.calls != 1:
                _fail(f"expected one planner call, got {planner.calls}")
            if len(sent) != 1 or sent[0].get("content") != expected_wire:
                _fail(f"expected one logical delivery {expected_wire!r}, got {sent!r}")
            if "continue" in str(sent[0].get("context_used") or "").split("+"):
                _fail(f"context_used must not include continue: {sent[0]!r}")
            if len(commits) != 1:
                _fail(f"expected one commit, got {len(commits)}")
            if committed != [1]:
                _fail(f"expected one completion callback, got {committed!r}")
            orch.handle_initiate.assert_not_awaited()
            rows = [(entry.role, entry.content) for entry in conversations.entries()]
            if rows != [("user", "老师好"), ("assistant", expected_stored)]:
                _fail(f"expected one user/assistant pair, got {rows!r}")
            if any("【补充】" in content for _role, content in rows):
                _fail("follow-up marker must not be stored")
            if "continue_count" in orch.stats:
                _fail("continue_count must be removed from stats")
            if renderer_enabled:
                if model.generate.call_count != len(model_outputs):
                    _fail(
                        f"renderer calls {model.generate.call_count} != {len(model_outputs)}"
                    )
            else:
                model.generate.assert_not_called()

    single_legacy = (
        '{"draft":[{"text":"只有一句。"}],"followup_ok":true,'
        '"user_act":"other","method":"direct"}'
    )
    multi_legacy = (
        '{"draft":[{"emotion":"smile"},{"text":"第一句。"},'
        '{"emotion":"shy"},{"text":"第二句。"}],'
        '"followup_ok":true,"user_act":"other","method":"direct"}'
    )
    for enabled in (False, True):
        asyncio.run(
            exercise(
                renderer_enabled=enabled,
                raw_json=single_legacy,
                model_outputs=["改写一句。"],
                expected_wire=[{"text": "改写一句" if enabled else "只有一句"}],
                expected_stored="改写一句" if enabled else "只有一句",
            )
        )
        asyncio.run(
            exercise(
                renderer_enabled=enabled,
                raw_json=multi_legacy,
                model_outputs=["改写一。", "改写二。"],
                expected_wire=[
                    {"emotion": "smile"},
                    {"text": "改写一" if enabled else "第一句"},
                    {"emotion": "shy"},
                    {"text": "改写二" if enabled else "第二句"},
                ],
                expected_stored="改写一\n改写二" if enabled else "第一句\n第二句",
            )
        )
    print("  ok")


def main() -> None:
    test_reply_ok_false_sends_empty_silence()
    test_refuse_sends_empty_refuse()
    test_relationship_silence_emits_continue_activity()
    test_reply_ok_false_emits_life_action()
    test_emotion_only_reason_maps_to_silence()
    test_one_reply_per_turn_even_with_legacy_followup_config()
    print("ALL PASS")


if __name__ == "__main__":
    main()
