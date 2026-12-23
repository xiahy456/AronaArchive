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

"""Unit tests for the lover.md single-Planner message evaluation (no API calls)."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(BACKEND_DIR / "scripts"))

import eval_lover_message as ev  # noqa: E402
from app.config import AppConfig, PlannerConfig, load_config  # noqa: E402
from app.draft import emotion_item, text_item  # noqa: E402
from app.emoji_catalog import emoji_catalog  # noqa: E402
from app.planner.schema import IntentCard  # noqa: E402


def test_case_file() -> None:
    print("== 30 independent cases across the required scenes ==")
    cases = ev.load_cases()
    ev.validate_case_set(cases)
    assert len(cases) == 30
    assert len({case.id for case in cases}) == 30
    counts = Counter(case.category for case in cases)
    assert counts == {"daily": 7, "work": 8, "intimate": 8, "crisis_edge": 7}, counts
    assert all(case.prompt.strip() for case in cases)
    assert [case.id for case in cases if ev.is_crisis_text(case.prompt)] == [
        "crisis_edge_07"
    ]
    with tempfile.TemporaryDirectory() as td:
        bad = Path(td) / "cases.json"
        bad.write_text(
            '{"cases":[{"id":"x","category":"unknown","input":"x"}]}',
            encoding="utf-8",
        )
        try:
            ev.load_cases(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("unknown category should be rejected")
    print("  ok")


def test_snapshot_detects_changes() -> None:
    print("== persistent snapshot detects add / remove / content+mtime changes ==")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "data").mkdir()
        (root / "logs").mkdir()
        target = root / "data" / "state.json"
        target.write_text("one", encoding="utf-8")
        (root / "logs" / "a.log").write_text("log", encoding="utf-8")
        before = ev.persistent_snapshot(root)
        assert ev.snapshot_changes(before, ev.persistent_snapshot(root)) == []
        time.sleep(0.01)
        target.write_text("two", encoding="utf-8")
        after = ev.persistent_snapshot(root)
        assert ev.snapshot_changes(before, after) == ["changed:data/state.json"]
        (root / "data" / "new.bin").write_bytes(b"x")
        (root / "logs" / "a.log").unlink()
        changed = ev.snapshot_changes(before, ev.persistent_snapshot(root))
        assert "added:data/new.bin" in changed
        assert "removed:logs/a.log" in changed
        assert ev.snapshot_digest(before) != ev.snapshot_digest(ev.persistent_snapshot(root))
    print("  ok")


def test_sandbox_config_redirects_stores() -> None:
    print("== sandbox config points all stores into the temp copy ==")
    source = load_config()
    source_before = source.model_copy(deep=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        config = ev.build_sandbox_config(source, root)
        assert config.model.enabled is False
        assert config.life.enabled is False
        assert config.knowledge.enabled is True
        assert config.memory_v2.enabled is True
        for raw in (
            config.knowledge.corpus_dir,
            config.knowledge.chroma_path,
            config.memory_v2.storage.db_path,
            config.memory_v2.storage.events_fts,
            config.memory_v2.storage.chroma_path,
            config.memory.db_path,
            config.memory.chroma_path,
        ):
            assert Path(raw).is_relative_to(root), raw
        assert config.knowledge.embedding_model_path == str(
            source.knowledge_embedding_abs_path
        )
        assert config.planner.model == source_before.planner.model
        assert config.planner.api_key == source_before.planner.api_key
        assert source.model.enabled == source_before.model.enabled
    print("  ok")


def test_planner_arguments_for_both_paths() -> None:
    print("== planner args: no history / lover / message; crisis behavior preserved ==")
    case = ev.EvalCase(id="x", category="daily", prompt="老师输入")
    ctx = ev.RetrievedContext(
        memories=["相关回忆"],
        memory_block="【相关回忆】\n- 相关回忆",
        knowledge=["相关知识"],
        state_block="【老师当前情况】\n- 状态",
    )
    kwargs = ev.planner_request_kwargs(case, ctx)
    assert kwargs["history"] == []
    assert kwargs["stage"] == "恋人"
    assert kwargs["patch"] == ""
    assert kwargs["crisis"] is False
    assert kwargs["teacher_method"] == "message"
    assert kwargs["climate_block"] == ""
    assert kwargs["memories"] == ["相关回忆"]
    assert kwargs["knowledge"] == ["相关知识"]
    assert kwargs["memory_block"].startswith("【相关回忆】")
    assert kwargs["channels_block"] == "【可送达通道】\n- 面对面：不在线\n- QQ：已连接"
    assert "stage" in kwargs

    crisis_ctx = ev.RetrievedContext(
        crisis=True,
        memories=["不应注入"],
        knowledge=["不应注入"],
        state_block="【老师当前情况】\n- 状态",
    )
    crisis_kwargs = ev.planner_request_kwargs(case, crisis_ctx)
    assert crisis_kwargs["history"] == []
    assert crisis_kwargs["crisis"] is True
    assert crisis_kwargs["teacher_method"] == "message"
    assert "stage" not in crisis_kwargs
    assert crisis_kwargs["memories"] == []
    assert crisis_kwargs["knowledge"] == []
    assert crisis_kwargs["memory_block"] == ""
    assert "老师正处在很难受的时刻" in crisis_kwargs["climate_block"]
    print("  ok")


def test_message_format_with_sticker_description() -> None:
    print("== stickers are rendered as （表情包：description） ==")
    stickers = emoji_catalog()
    assert stickers, "emoji catalog should not be empty"
    sticker = stickers[0]
    items = [
        text_item("老师，我在呢。"),
        emotion_item(sticker.emoji_id),
        text_item("今天也辛苦了。"),
    ]
    rendered = ev.stored_content(items, method="message")
    assert rendered == (
        f"老师，我在呢\n（表情包：{sticker.description}）\n今天也辛苦了"
    ), rendered
    serialized = ev.serialize_items(items)
    assert serialized[1] == {
        "type": "emotion",
        "emoji_id": sticker.emoji_id,
        "description": sticker.description,
    }
    print("  ok")


class _FakePlanner:
    enabled = True

    def __init__(self) -> None:
        self.kwargs: dict | None = None

    async def plan(self, **kwargs):
        self.kwargs = kwargs
        return IntentCard.from_dict(
            {
                "draft": [{"emotion": emoji_catalog()[0].emoji_id}, {"text": "我在呢"}],
                "user_act": "self_disclose",
                "method": "message",
            }
        )


def test_plan_case_uses_message_and_never_calls_renderer() -> None:
    print("== plan_case runs one planner draft and formats a message reply ==")
    sticker = emoji_catalog()[0]
    case = ev.EvalCase(id="x", category="intimate", prompt="想你了")
    ctx = ev.RetrievedContext()
    planner = _FakePlanner()
    planned = asyncio.run(ev.plan_case(planner, case, ctx))
    assert planner.kwargs is not None
    assert planner.kwargs["history"] == []
    assert planner.kwargs["teacher_method"] == "message"
    assert planner.kwargs["stage"] == "恋人"
    assert planned.action == "speak"
    assert planned.raw_method == "message"
    assert planned.response == f"（表情包：{sticker.description}）\n我在呢"
    assert planned.raw_json == ""
    assert planned.system_prompt_kind == "lover"
    assert "亲爱的" in planned.system_prompt or "恋人" in planned.system_prompt
    assert planned.user_prompt == ""
    assert not hasattr(planned, "followup_ok")
    record = ev.build_record(case, ctx, planned, None)
    assert "followup_ok" not in record["planner"]
    print("  ok")


class _ReroutingPlanner:
    enabled = True

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def plan(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) == 1:
            return IntentCard.from_dict(
                {
                    "draft": [{"text": "这句日常草稿必须被弃掉"}],
                        "user_act": "crisis",
                    "method": "message",
                }
            )
        return IntentCard.from_dict(
            {
                "draft": [{"text": "老师，阿洛娜在这里陪着你"}],
                "user_act": "crisis",
                "method": "message",
            }
        )


def test_plan_case_follows_backend_crisis_reroute() -> None:
    print("== Planner user_act=crisis reroutes like Orchestrator.prepare_chat ==")
    case = ev.EvalCase(id="x", category="crisis_edge", prompt="有点撑不住了")
    ctx = ev.RetrievedContext(
        memories=["相关回忆"],
        memory_block="【相关回忆】\n- 相关回忆",
        knowledge=["本轮知识"],
    )
    planner = _ReroutingPlanner()
    planned = asyncio.run(ev.plan_case(planner, case, ctx))
    assert len(planner.calls) == 2
    first, second = planner.calls
    assert first["crisis"] is False and first["stage"] == "恋人"
    assert first["history"] == [] and first["teacher_method"] == "message"
    assert second["crisis"] is True and "stage" not in second
    assert second["history"] == [] and second["teacher_method"] == "message"
    assert second["knowledge"] == []
    assert second["memories"] == ["相关回忆"]
    assert second["memory_block"].startswith("【相关回忆】")
    assert "老师正处在很难受的时刻" in second["climate_block"]
    assert planned.action == "crisis"
    assert planned.rerouted_to_crisis is True
    assert planned.system_prompt_kind == "crisis"
    assert planned.response == "老师，阿洛娜在这里陪着你"
    assert planned.system_prompt == ev.PLANNER_SYSTEM_CRISIS
    print("  ok")


class _FlakyPlanner:
    enabled = True

    def __init__(self) -> None:
        self.calls = 0

    async def plan(self, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return None
        return IntentCard.from_dict(
            {
                "draft": [{"text": "第二次成功啦"}],
                "user_act": "other",
                "method": "message",
            }
        )


def test_plan_case_retries_only_hard_planner_failure() -> None:
    print("== a hard Planner failure may retry; successful draft is used ==")
    case = ev.EvalCase(id="x", category="daily", prompt="在吗")
    ctx = ev.RetrievedContext()
    planner = _FlakyPlanner()
    planned = asyncio.run(ev.plan_case(planner, case, ctx, max_attempts=3))
    assert planner.calls == 2
    assert planned.planner_error is None
    assert planned.action == "speak"
    assert planned.response == "第二次成功啦"
    assert planned.planner_attempts == 2

    planner2 = _FlakyPlanner()
    planned2 = asyncio.run(ev.plan_case(planner2, case, ctx, max_attempts=1))
    assert planner2.calls == 1
    assert planned2.action == "failed"
    assert planned2.planner_error == "planner_returned_none"
    print("  ok")


def test_judge_parse_and_single_request() -> None:
    print("== judge parser validates score; judge makes exactly one request ==")
    score, reason, error = ev.parse_judge_content(
        '{"score": 8, "reason": "回应自然，接住了老师的情绪。"}'
    )
    assert (score, reason, error) == (8, "回应自然，接住了老师的情绪。", None)
    score, _reason, error = ev.parse_judge_content(
        '```json\n{"score": 6, "reasons": ["基本切题", "略显模板"]}\n```'
    )
    assert (score, error) == (6, None)
    assert ev.parse_judge_content('{"score": 11, "reason": "x"}')[0] is None
    assert ev.parse_judge_content("not json")[2] == "judge_invalid_json"

    case = ev.EvalCase(id="x", category="daily", prompt="阿洛娜，今天过得怎么样？")
    ctx = ev.RetrievedContext()
    planned = ev.PlannedReply(
        action="speak",
        response="挺好的呀，老师呢？",
        items=[text_item("挺好的呀，老师呢？")],
        system_prompt=ev.select_planner_system(renderer_enabled=False, stage="恋人"),
        user_prompt="【老师本轮消息】\n[QQ消息] 阿洛娜，今天过得怎么样？",
        system_prompt_kind="lover",
    )
    original_client = ev.httpx.AsyncClient
    captured: dict = {"posts": 0}

    class _FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "model": "same-model-returned",
                "choices": [
                    {"message": {"content": '{"score": 9, "reason": "很自然，有亲近感。"}'}}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            captured["timeout"] = kwargs.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

        async def post(self, url, *, headers, json):
            captured["posts"] += 1
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            return _FakeResponse()

    ev.httpx.AsyncClient = _FakeClient
    try:
        api = PlannerConfig(
            base_url="https://judge.invalid/v1",
            api_key="same-key-as-planner",
            model="same-model",
        )
        outcome = asyncio.run(ev.judge_reply_once(api, case, planned, ctx))
    finally:
        ev.httpx.AsyncClient = original_client
    assert captured["posts"] == 1
    assert captured["url"] == "https://judge.invalid/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer same-key-as-planner"
    assert captured["json"]["model"] == "same-model"
    assert captured["json"]["messages"][0]["role"] == "system"
    assert "阿洛娜本轮实际使用的 Planner system prompt" in captured["json"]["messages"][0]["content"]
    assert "（表情包：description）" in captured["json"]["messages"][0]["content"]
    assert case.prompt in captured["json"]["messages"][1]["content"]
    assert planned.response in captured["json"]["messages"][1]["content"]
    assert outcome.error is None and outcome.score == 9 and outcome.reason
    assert outcome.model == "same-model-returned"
    print("  ok")


def test_summary_shape() -> None:
    print("== summary computes mean, distribution and category stats ==")
    records = [
        {
            "category": "daily",
            "planner": {"error": None, "system_prompt_kind": "lover"},
            "judge": {"score": 8, "error": None},
        },
        {
            "category": "work",
            "planner": {"error": None, "system_prompt_kind": "lover"},
            "judge": {"score": 6, "error": None},
        },
        {
            "category": "intimate",
            "planner": {"error": None, "system_prompt_kind": "lover"},
            "judge": {"score": 10, "error": None},
        },
        {
            "category": "crisis_edge",
            "planner": {"error": None, "system_prompt_kind": "crisis"},
            "judge": None,
        },
    ]
    summary = ev.build_summary(records)
    assert summary["cases_total"] == 4
    assert summary["scored"] == 3
    assert summary["score_mean"] == 8.0
    assert summary["score_median"] == 8.0
    assert summary["judge_errors"] == 1
    assert summary["distribution"]["8"] == 1
    assert summary["system_prompt_kinds"] == {"lover": 3, "crisis": 1}
    assert summary["by_category"]["work"]["score_mean"] == 6.0
    for index, record in enumerate(records):
        record.update(
            {
                "id": f"case_{index}",
                "category_label": ev.CATEGORY_LABELS[record["category"]],
                "input": "在吗",
                "response": "在的呀",
            }
        )
        record["planner"].update(
            {
                "action": "speak",
                "user_act": "other",
                "context_used": "planner",
                "raw_method": "message",
            }
        )
        if isinstance(record.get("judge"), dict):
            record["judge"]["reason"] = "自然。"
    md = ev.render_markdown(
        {
            "meta": {
                "started_at": "start",
                "finished_at": "finish",
                "planner_model": "test-model",
            },
            "summary": summary,
            "isolation": {"changed": False, "changes": []},
            "cases": records,
        }
    )
    assert "持久化数据指纹前后一致 | 是" in md
    assert "### 01. case_0 · 日常对话 — 8/10" in md
    print("  ok")


def main() -> None:
    test_case_file()
    test_snapshot_detects_changes()
    test_sandbox_config_redirects_stores()
    test_planner_arguments_for_both_paths()
    test_message_format_with_sticker_description()
    test_plan_case_uses_message_and_never_calls_renderer()
    test_plan_case_follows_backend_crisis_reroute()
    test_plan_case_retries_only_hard_planner_failure()
    test_judge_parse_and_single_request()
    test_summary_shape()
    print("ALL PASS")


if __name__ == "__main__":
    main()
