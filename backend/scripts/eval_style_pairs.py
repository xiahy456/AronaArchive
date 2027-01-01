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

"""固定时钟的真实 Planner 对照，收集隔离接收端最终台词，不记录推理内容。"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from collections import defaultdict
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from style_fixtures import NOW, ROOT, cases, directory, seed, holdout
from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.logging_utils import configure_style_stats_logging, reset_trace, shutdown_logging
from app.memory_v2 import MemoryV2
from app.napcat import NapcatLink
from app.orchestrator import Orchestrator
from app.planner.prompts import build_planner_user_message, build_thought_motive_block
from app.stance.stance_schema import STAGES, StanceState
from app.style.service import StyleService
from app.style.store import StyleStore
from eval_dialogue_delivery import Receiver


def config_for(root, config=None):
    assert BACKEND_DIR == ROOT and (ROOT / "config.yaml").is_file()
    cfg = (config or load_config(ROOT / "config.yaml")).model_copy(deep=True)
    cfg.logging.dir = str(root / "logs")
    cfg.model.enabled = cfg.knowledge.enabled = cfg.computer_use.enabled = False
    cfg.memory_v2.events.vector_enabled = cfg.memory_v2.events.rerank_enabled = False
    cfg.memory_v2.extractor.enabled = False
    cfg.memory_v2.storage.db_path = str(root / "memory.db")
    cfg.memory_v2.storage.events_fts = str(root / "fts")
    cfg.memory_v2.storage.chroma_path = str(root / "chroma")
    return cfg


async def generate(root, case, condition, stage, config, *, contents_override=None, style_store_path=None):
    cfg = config_for(root, config)
    with ExitStack() as stack:
        history = stack.enter_context(closing(ConversationManager(persist_path=root / "dialogue.db")))
        contents = (
            list(contents_override)
            if contents_override is not None and condition in ("C", "BC")
            else [case["first"]] if condition in ("C", "BC")
            else [case["second"]] if condition == "D" else []
        )
        service = stack.enter_context(closing(StyleService(open_replay_store(history, contents, style_store_path))))
        memory = MemoryV2(
            cfg.memory_v2,
            backend_dir=root,
            trace_path=root / "trace.jsonl",
            token_budget_state=cfg.token_budget.state,
        )
        stack.callback(memory.db.close)
        if condition in ("B", "BC"):
            result = memory.states.apply_ops(
                [dict(active=1, key="preference", value=case["state"])], NOW.timestamp()
            )
            assert result["added"] and case["state"] in memory.state_block()
        orch = Orchestrator(
            cfg,
            model=None,
            style=service,
            conversations=history,
            memory_v2=memory,
            knowledge=SimpleNamespace(enabled=False),
        )
        orch.stance = StanceState(committed_stage=stage)
        assert orch.planner.enabled
        receiver = Receiver()
        link = orch.napcat = NapcatLink("42", gap_sec=0)
        await link.bind(receiver)
        decisions = []
        plan = orch.planner.plan

        async def observe(**kwargs):
            assert bool(kwargs["style_block"]) == bool(contents)
            assert bool(kwargs["state_block"]) == (condition in ("B", "BC"))
            for attempt in range(3):
                if attempt:
                    await asyncio.sleep(2**attempt)
                card = await plan(**kwargs)
                decisions.append(
                    None if card is None else {"method": card.method, "draft": [i.wire() for i in card.items]}
                )
                if card is not None:
                    return card
            return None

        orch.planner.plan = observe
        method = case["method"]

        async def send(frame):
            await receiver.send_text(json.dumps(frame))

        try:
            if case["kind"] == "主动":
                result = await orch.handle_initiate(
                    session_id="s",
                    kind="thought",
                    instruction="",
                    history_marker="",
                    motive_block=build_thought_motive_block(case["question"]),
                    client_online=method == "direct",
                    send=send,
                )
            else:
                result = await orch.handle_chat(
                    session_id="s",
                    content=case["question"],
                    options={"use_memory": False},
                    inbound_method=method,
                    client_online=method == "direct",
                    send=send,
                )
        finally:
            reset_trace()
            link.unbind(receiver)
        assert decisions and [
            (e.method, e.content) for e in history.entries() if e.role == "assistant" and e.epoch == history.epoch
        ] == receiver.deliveries
        return dict(
            result=result,
            attempts=decisions,
            parsed=decisions[-1] is not None,
            deliveries=receiver.deliveries,
            text="\n".join(t for _, t in receiver.deliveries),
            version=service.snapshot().version,
        )


def open_replay_store(history, contents, style_store_path=None):
    if style_store_path is None:
        return seed(history, contents)
    path = style_store_path.resolve()
    if path.parent != history.persist_path.parent.resolve() or not path.is_relative_to(directory()):
        raise ValueError("回放必须读取同一隔离目录中的 Style 库和对话库")
    return StyleStore(path, history.persist_path, db_id=history.db_id)


def rescore(root):
    rows = [json.loads(s) for s in (root / "results.jsonl").read_text(encoding="utf8").splitlines()]
    samples = {c["id"]: c for c in json.loads((root / "cases.json").read_text(encoding="utf8"))}
    data = defaultdict(list)
    unique = set()
    for row in rows:
        c = samples[row["id"]]
        identity = row["id"], row["repeat"], row["condition"]
        assert identity not in unique
        unique.add(identity)
        if not row["parsed"]:
            continue
        text = row["text"]
        if c["kind"] in ("主动", "沉默", "危机"):
            flag = bool(text)
        elif c["topic"] == "称呼":
            flag = any(x in text for x in ("老师", "船长", "亲爱的"))
        elif c["topic"] == "分享":
            flag = any(x in text for x in ("？", "?"))
        else:
            flag = c["x"] in text
        data[(c["topic"], c["kind"], row["condition"])].append(int(flag))
    report = dict(
        total=len(rows),
        parsed=sum(row["parsed"] for row in rows),
        first=sum(bool(row["attempts"][0]) for row in rows),
        missing_method=sum(not (row["attempts"][-1] or {}).get("method") for row in rows),
        missing_face=sum(
            1
            for row in rows
            if (card := row["attempts"][-1])
            and card["method"] == "direct"
            and card["draft"]
            and "emotion" not in card["draft"][0]
        ),
        signals={"/".join(key): [sum(vals), len(vals)] for key, vals in sorted(data.items())},
    )
    print("以下为称呼/问号/庆祝语/暗号出现或发言次数，不能代替语义盲评。")
    print(json.dumps(report, ensure_ascii=False))
    return report


async def main(root, *, extra=False):
    # 对照组只保留 Style 运行统计，不启用完整明细，避免归档模型私有字段。
    configure_style_stats_logging(config_for(root))
    rng = random.Random(20261231)
    jobs = []
    dataset = list(holdout() if extra else cases())
    for i, case in enumerate(dataset):
        for repeat in range(3):
            for cond in ("A", "C") if extra else ("A", "B", "C", "D", "BC"):
                jobs.append((case, repeat, cond, STAGES[i % 3]))
    rng.shuffle(jobs)
    (root / "cases.json").write_text(json.dumps(dataset, ensure_ascii=False), encoding="utf8")
    sem = asyncio.Semaphore(8)
    config = config_for(root)

    async def one(i, job):
        case, repeat, cond, stage = job
        async with sem:
            result = await generate(root / str(i), case, cond, stage, config)
        with (root / "results.jsonl").open("a", encoding="utf8") as f:
            print(
                json.dumps(
                    dict(id=case["id"], repeat=repeat, condition=cond, stage=stage, **result), ensure_ascii=False
                ),
                file=f,
            )
        return result["parsed"]

    with patch(
        "app.planner.client.build_planner_user_message", lambda **kw: build_planner_user_message(now=NOW, **kw)
    ):
        if not await one(0, jobs[0]):
            raise RuntimeError("首个用例重试后仍失败，暂缓批量请求")
        await asyncio.gather(*(one(i, job) for i, job in enumerate(jobs[1:], 1)))
    metrics = rescore(root)
    assert metrics["parsed"] == len(jobs)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rescore", type=Path)
    parser.add_argument("--holdout", action="store_true")
    args = parser.parse_args()
    if args.rescore:
        rescore(args.rescore)
    else:
        try:
            asyncio.run(main(directory(), extra=args.holdout))
        finally:
            shutdown_logging()
