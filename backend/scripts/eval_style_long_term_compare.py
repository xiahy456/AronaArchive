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

"""第四阶段远端回放：同题分别采集 Planner draft 与 Thought thought/speak。"""

from __future__ import annotations

import asyncio
import json
import os
import random
import sys
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.life.impulse import _speak_impulse
from app.life.thought.loop import thought_tick_once
from app.life.thought.schema import parse_inner
from app.logging_utils import configure_logging, log_llm_exchange, reset_trace, shutdown_logging
from app.napcat import NapcatLink
from app.orchestrator import Orchestrator
from app.planner.schema import extract_json_object
from app.query_time import format_clock_stamp
from app.style.client import StyleClient
from app.style.inject import HEADER, render
from app.style.long_term import check_sources_period, induce_period, observe_period, revise_period
from app.style.service import StyleService
from app.style.store import StyleStore
from app.stance.stance_schema import STAGES, StanceState
from eval_dialogue_delivery import Receiver
from eval_style_pairs import config_for, generate, open_replay_store
from style_fixtures import LONG_TERM_NOW as NOW, LONG_TERM_THOUGHT_REPLIES, cases
from style_learning_paths import ensure_stage_path, stage_location
from test_thought_unit import _talk_state


def selected_cases(*, full=False):
    result = []
    counts = {}
    for case in cases():
        if case["kind"] != "适用":
            continue
        counts[case["topic"]] = counts.get(case["topic"], 0) + 1
        result.append(case)
        if len(result) >= 20 and all(counts.get(topic, 0) >= 5 for topic in (
            "称呼", "分享", "庆祝", "默契"
        )):
            break
    result = [dict(case, now=NOW.isoformat()) for case in result]
    if full:
        return result
    limit = int(os.environ.get("ARONA_LT_COMPARE_CASES", "0") or 0)
    start = int(os.environ.get("ARONA_LT_COMPARE_CASE_START", "0") or 0)
    count = os.environ.get("ARONA_LT_COMPARE_CASE_COUNT")
    if start < 0:
        raise ValueError("ARONA_LT_COMPARE_CASE_START 不能小于 0")
    if count is not None and int(count) <= 0:
        raise ValueError("ARONA_LT_COMPARE_CASE_COUNT 必须大于 0")
    if count is not None:
        end = start + int(count)
    elif limit > 0:
        end = limit
    else:
        end = None
    return result[start:end]


@contextmanager
def replay_clock(now: datetime):
    """仅在隔离评测中固定取材、模型时间及对话提交时间，同步保留真实日志时戳。"""
    class ReplayDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    with (
        patch("app.query_time.datetime", ReplayDateTime),
        patch("app.conversation.datetime", ReplayDateTime),
        patch("app.orchestrator.datetime", ReplayDateTime),
    ):
        yield


@contextmanager
def capture_calls():
    """在真实客户端记录请求时按当前回放采集原始业务响应，保留日志关联 ID。"""
    calls = {"planner": [], "thought": []}

    def observe(purpose, *, prompt, response=None, **kwargs):
        call_id = log_llm_exchange(purpose, prompt=prompt, response=response, **kwargs)
        content = prompt[-1]["content"]
        label = "【当前时间】"
        clock = ""
        if isinstance(content, str) and content.startswith(label):
            clock = content.removeprefix(label).lstrip().partition("\n")[0].strip()
        style_sections = []
        lines = content.splitlines() if isinstance(content, str) else []
        for index, line in enumerate(lines):
            if line == HEADER:
                block = [line]
                for entry in lines[index + 1:]:
                    if not entry.startswith("- "):
                        break
                    block.append(entry)
                style_sections.append("\n".join(block))
        calls[purpose.value].append({
            "call_id": call_id, "clock": clock, "response": response, "style_sections": style_sections,
            "request_text": content,
        })
        return call_id

    with (
        patch("app.planner.client.log_llm_exchange", observe),
        patch("app.life.thought.client.log_llm_exchange", observe),
    ):
        yield calls


def load_learning(run_id, cases, config):
    """只重测生成时复用指定隔离分片的真实学习结果，避免改变 A/C 的资料。"""
    root = ensure_stage_path(
        stage_location(run_id, "remote", "04") / Path(__file__).stem, "04"
    )
    summary = json.loads((root / "summary.json").read_text(encoding="utf8"))
    if (summary["phase"], summary["status"], summary["style_model"]) != ("04", "ok", config.style.model):
        raise ValueError("历史学习分片未通过，或 Style 模型不一致")
    source_cases = {
        case["id"]: case for case in json.loads((root / "cases.json").read_text(encoding="utf8"))
    }
    learned = {}
    for case in cases:
        case_id = case["id"]
        if ({k: v for k, v in source_cases[case_id].items() if k != "now"}
                != {k: v for k, v in case.items() if k != "now"}):
            raise ValueError(f"学习分片题目不一致：{case_id}")
        item = summary["learned"][case_id]
        if not isinstance(item["contents"], list) or not all(isinstance(text, str) for text in item["contents"]):
            raise ValueError(f"学习分片习惯正文无效：{case_id}")
        learned[case_id] = item
    return learned


async def learn_topic(root: Path, config, case):
    history = ConversationManager(persist_path=root / "dialogue.db")
    store = None
    try:
        base = datetime(2026, 11, 1, 12, 0)
        history.append("s", "assistant", "好的，老师。", at=base)
        history.append("s", "user", case["first"], at=base + timedelta(seconds=2))
        history.append("s", "assistant", "我记住啦。", at=base + timedelta(days=3))
        history.append("s", "user", case["first"], at=base + timedelta(days=3, seconds=2))
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        store.initialize_learning_scope(0, history.changes, backfill_enabled=False)
        client = StyleClient(config.style)
        common = {
            "start": base.timestamp(), "end": (base + timedelta(days=4)).timestamp(),
            "high": history.high_water, "change_id": history.changes,
        }
        observed = await observe_period(
            store, history, client, kind="daily", period_key="2026-11-01", **common
        )
        induced = await induce_period(
            store, history, client, period_key="2026-11-01", mode="weekly", **common
        )
        checked = await check_sources_period(
            store, history, client, period_key="2026-11-01",
            mode="weekly", finding_run_id=induced["run"], **common
        )
        revised = await revise_period(
            store, history, client, mode="weekly", period_key="2026-11-01",
            finding_run_id=induced["run"], **common
        )
        return {
            "contents": list(store.snapshot().contents),
            "observations": observed.get("observations", 0),
            "findings": induced.get("findings", 0),
            "matches": len(checked.get("matches", [])),
            "changed": revised.get("changed", 0),
        }
    finally:
        if store is not None:
            store.close()
        history.close()


async def generate_thought(root: Path, case, stage: str, config, *, now: datetime, thought_calls, contents,
                           style_store_path=None):
    """通过真实 Thought → Planner → Receiver 路径生成一个主动/余味样本。"""
    cfg = config_for(root, config)
    with ExitStack() as stack:
        history = stack.enter_context(closing(ConversationManager(persist_path=root / "dialogue.db")))
        service = stack.enter_context(closing(StyleService(open_replay_store(history, contents, style_store_path))))
        state = _talk_state(history, now, "aftertaste")
        state.config = cfg
        orch = Orchestrator(
            cfg,
            model=None,
            style=service,
            conversations=history,
            memory_v2=None,
            knowledge=SimpleNamespace(enabled=False),
        )
        orch.stance = StanceState(committed_stage=stage)
        state.stance = orch.stance
        state.orchestrator = orch
        receiver = Receiver()
        link = state.napcat = orch.napcat = NapcatLink("42", gap_sec=0)
        await link.bind(receiver)

        async def send(frame):
            await receiver.send_text(json.dumps(frame, ensure_ascii=False))

        sent_at = now - timedelta(minutes=2)
        prior_reply_at = now - timedelta(minutes=1)
        prior_reply = case.get("prior_reply") or LONG_TERM_THOUGHT_REPLIES[case["question"]]
        history.append(
            "s", "user", case["question"],
            at=sent_at,
            method=case["method"],
        )
        # Thought 的 aftertaste 只处理已经完成的对话轮次；未回复的老师消息
        # 必须由正常聊天路径负责，不能在评测夹具中被主动 impulse 越过。
        history.append("s", "assistant", prior_reply, at=prior_reply_at, method=case["method"])
        state.hub = SimpleNamespace(
            all_sessions=lambda: ["s"],
            any_busy=lambda: False,
            idle_sessions=lambda: [("s", send)],
            set_busy=lambda *_: None,
        )
        plan = orch.planner.plan
        initiate = orch.handle_initiate
        planner_attempts = []
        initiate_result = None

        async def observe_plan(**kwargs):
            card = await plan(**kwargs)
            planner_attempts.append(None if card is None else {"speaks": card.speaks})
            return card

        async def observe_initiate(**kwargs):
            nonlocal initiate_result
            initiate_result = await initiate(**kwargs)
            return initiate_result

        orch.planner.plan = observe_plan
        orch.handle_initiate = observe_initiate
        try:
            decision = await thought_tick_once(state, now)
            # 与生产两跳行为一致：第二跳可用时采用第二跳，否则保留第一跳。
            last_thought = output = None
            hops = []
            for call in thought_calls:
                raw = str(call["response"] or "")
                parsed = parse_inner(raw)
                hops.append({"parsed": parsed is not None})
                if parsed is not None:
                    last_thought = parsed
                    payload = extract_json_object(raw)
                    thought = payload.get("thought")
                    urge = payload.get("urge")
                    speak = urge.get("speak") if isinstance(urge, dict) else None
                    output = {
                        "call_id": call["call_id"],
                        "thought": thought if isinstance(thought, str) else None,
                        "speak": speak if type(speak) is bool else None,
                    }
            offered = state.life.state.pending_impulse is not None
            spoken = False
            if offered:
                spoken = await _speak_impulse(state, now=now)
            deliveries = list(receiver.deliveries)
            committed = decision.outcome == "committed" and last_thought is not None
            if not committed:
                delivery_status = "thought_failed" if thought_calls else "thought_skipped"
            elif spoken and deliveries:
                delivery_status = "delivered"
            elif not offered and output["speak"] is False:
                delivery_status = "no_urge"
            elif (initiate_result == "declined" and planner_attempts
                  and planner_attempts[-1] == {"speaks": False}):
                delivery_status = "planner_declined"
            else:
                delivery_status = "undelivered"
            return {
                "parsed": committed,
                "output": output,
                "deliveries": deliveries,
                "text": "\n".join(text for _, text in deliveries),
                "delivery_status": delivery_status,
                "sent_at": sent_at.isoformat(),
                "prior_reply": {"at": prior_reply_at.isoformat(), "text": prior_reply},
                "attempts": [{
                    "outcome": decision.outcome, "spoken": spoken, "impulse_offered": offered,
                    "urge_speak": last_thought.speak if committed else None,
                    "urge_has_content": bool(last_thought.about) if committed else None,
                    "hops": hops, "planner": planner_attempts, "initiate": initiate_result,
                }],
                "version": service.snapshot().version,
            }
        finally:
            reset_trace()
            link.unbind(receiver)


async def generate_case(root, case, condition, stage, path, config, *, contents, style_store_path=None):
    now = datetime.fromisoformat(case["now"])
    with replay_clock(now), capture_calls() as calls:
        if path == "thought":
            result = await generate_thought(
                root, case, stage, config, now=now,
                thought_calls=calls["thought"], contents=contents if condition == "C" else (),
                style_store_path=style_store_path,
            )
        else:
            result = await generate(root, case, condition, stage, config, contents_override=contents,
                                    style_store_path=style_store_path)
            output = None
            if result["parsed"]:
                call = calls["planner"][-1]
                payload = extract_json_object(call["response"])
                output = {"call_id": call["call_id"], "draft": payload["draft"]}
            if not result["parsed"]:
                delivery_status = "planner_failed"
            elif result["text"]:
                delivery_status = "delivered"
            elif output["draft"] in ([], ""):
                delivery_status = "planner_declined"
            else:
                delivery_status = "undelivered"
            result.update(
                output=output, sent_at=case["now"],
                delivery_status=delivery_status,
            )
    expected_clock = format_clock_stamp(now)
    expected_style = [render(contents)] if condition == "C" and contents else []
    for path_calls in calls.values():
        for call in path_calls:
            if call["clock"] != expected_clock:
                raise ValueError(f"模型请求时钟不一致：{case['id']}/{path}/{call['call_id']}")
            if call["style_sections"] != expected_style:
                raise ValueError(f"模型请求习惯与已发布快照不一致：{case['id']}/{path}/{call['call_id']}")
    if path == "thought" and calls["thought"]:
        # 第一跳必须真的见过同一条已送达前文；第二跳可能按需加入其他材料。
        first = calls["thought"][0]
        if result["prior_reply"]["text"] not in first["request_text"]:
            raise ValueError(f"Thought 请求缺少已送达前文：{case['id']}/{first['call_id']}")
    result["llm_calls"] = {key: len(value) for key, value in calls.items()}
    result["verified_calls"] = {
        purpose: [call["call_id"] for call in path_calls] for purpose, path_calls in calls.items()
    }
    return result


async def run(root: Path) -> int:
    summary = {"phase": "04", "status": "blocked", "topics": [], "pairs": 0}
    if BACKEND_DIR != ROOT or not (ROOT / "config.yaml").is_file():
        summary["reason"] = "未找到源码后端的 backend/config.yaml"
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        return 2
    loaded = load_config(ROOT / "config.yaml")
    if not loaded.style.enabled or loaded.style.missing or not loaded.planner.enabled:
        summary["reason"] = "Style 或 Planner 配置未就绪"
        summary["missing"] = list(loaded.style.missing)
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        return 2
    config = loaded.model_copy(deep=True)
    config.logging.dir = str(root / "logs")
    configure_logging(config)
    try:
        all_cases = selected_cases()
        case_stages = {
            case["id"]: STAGES[index % len(STAGES)]
            for index, case in enumerate(selected_cases(full=True))
        }
        (root / "cases.json").write_text(json.dumps(all_cases, ensure_ascii=False, indent=2), encoding="utf8")
        results = []
        learning_run = os.environ.get("ARONA_LT_COMPARE_LEARNING_RUN")
        if learning_run:
            learned = load_learning(learning_run, all_cases, config)
        else:
            learned = {}
            for case in all_cases:
                learned[case["id"]] = await learn_topic(root / "learning" / case["id"], config, case)
        rng = random.Random(20270101)
        repeats = int(os.environ.get("ARONA_LT_COMPARE_REPEATS", "3") or 3)
        if not all_cases or repeats <= 0:
            raise ValueError("回放必须包含题目，且重复次数必须大于 0")
        selected_paths = tuple(
            item.strip() for item in os.environ.get("ARONA_LT_COMPARE_PATHS", "planner,thought").split(",")
            if item.strip() in {"planner", "thought"}
        ) or ("planner", "thought")
        jobs = [
            (case, repeat, condition, case_stages[case["id"]], path)
            for case in all_cases
            for repeat in range(repeats)
            for condition in ("A", "C")
            for path in selected_paths
        ]
        rng.shuffle(jobs)
        for index, (case, repeat, condition, stage, path) in enumerate(jobs):
            generation = "generation" if path == "planner" else "thought-generation"
            result = await generate_case(
                root / generation / str(index), case, condition, stage, path, config,
                contents=learned[case["id"]]["contents"],
            )
            results.append({
                "id": case["id"], "repeat": repeat, "condition": condition,
                "stage": stage, "method": case["method"], "kind": case["kind"],
                "topic": case["topic"], "path": path, "now": case["now"],
                "parsed": result["parsed"], "sent_at": result["sent_at"],
                "output": result["output"], "llm_calls": result["llm_calls"],
                "delivery_status": result["delivery_status"],
                **({"prior_reply": result["prior_reply"]} if path == "thought" else {}),
                "deliveries": result["deliveries"], "text": result["text"],
                "attempts": result["attempts"], "version": result["version"],
            })
        with (root / "results.jsonl").open("w", encoding="utf8") as handle:
            for row in results:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        summary.update({
            "status": "ok", "pairs": len(results) // 2,
            "results": len(results), "repeats": repeats, "learned": learned,
            "evaluation_now": NOW.isoformat(),
            "thought_context": "scene_reply_v1",
            "learning_source_run": learning_run,
            "style_model": config.style.model, "planner_model": config.planner.model,
            "paths": {
                path: len([row for row in results if row["path"] == path])
                for path in sorted({row["path"] for row in results})
            },
        })
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        return 0
    finally:
        shutdown_logging()


def main():
    value = os.environ.get("ARONA_CHECK_DIR")
    if not value:
        raise SystemExit("请使用 run_style_checks.py 的隔离目录")
    raise SystemExit(asyncio.run(run(ensure_stage_path(value, os.environ.get("ARONA_STYLE_STAGE") or "04"))))


if __name__ == "__main__":
    main()

