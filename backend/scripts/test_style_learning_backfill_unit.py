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

"""从 2,048 行旧 JSON 迁入；回填中断、实时纠正和恢复均走生产消费入口。"""

from __future__ import annotations

import asyncio
import json
from contextlib import closing
from datetime import timedelta

from style_fixtures import LONG_TERM_NOW as NOW, directory
from app.config import AppConfig
from app.conversation import ConversationManager
from app.dialogue_migration import migrate
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.long_term_loop import StyleLongTermWorker
from app.style.loop import StyleLearner
from app.style.schema import Change, ChangeSet, EvidenceRef
from app.style.store import Conflict, StyleStore
from test_style_learning_faults_unit import output_state
from test_style_learning_scope_unit import SETTINGS
from test_style_learning_sampling_unit import SamplingClient

OLD = "以前报平安时，两人用青灯作暗号。"
NEW = "老师报平安时，阿洛娜平常地应声。"
CORRECTION = "以后报平安就平常应声，别再用旧暗号了。"


class HistoricalClient:
    def __init__(self, *, interrupt=False):
        self.targets = []
        self.entered = asyncio.Event()
        self.interrupt = interrupt
        self.saw_decision = False
        self.proposed = False

    async def complete(self, *, task, user, **kwargs):
        p = json.loads(user)
        if task == "style_observe":
            seqs = [row["seq"] for row in p["targets"]]
            assert 0 < len(seqs) <= 40, "单次观察最多携带 40 条新发言，避免回显列表耗尽输出预算"
            assert max(row["seq"] for row in p["messages"]) <= 2048
            if self.interrupt and seqs[0] == 401:
                self.entered.set()
                await asyncio.Future()  # 调用者在这一页取消并重启
            self.targets.extend(seqs)
            segment = p["segments"][0]["segment"]
            source = next(row for row in p["messages"] if row["seq"] == seqs[0])
            value = {"examined": p["targets"], "scenes": [{"segment": segment, "scene": None}],
                     "observations": [{"segment": segment, "fact": source["text"], "teacher": "旧对话", "arona": None,
                                       "possible": None, "alternative": None, "refs": [{"seq": seqs[0], "revision": 1,
                                       "part": None, "kind": "support", "for_seq": None, "quote": source["text"]}]}]}
        elif task == "style_induce":
            # 11 个来源页按每批最多 40 条目标拆为 52 次观察并分别落库。
            assert len(p["items"]) == 52
            value = {"examined": [row["id"] for row in p["items"]], "findings": [{"id": "old", "content": OLD,
                     "scope": "旧时的报平安", "alternative": None, "groups": [[p["refs"][0]["id"]]],
                     "counter": [], "context": []}]}
        elif task == "style_check_sources":
            assert max(row["seq"] for row in p["messages"]) == 2048
            topic = p["topics"][0]["id"]
            value = {"examined": [topic], "matches": [{"topic": topic, "relation": "support", "explicit": False,
                     "seq": 1, "revision": 1, "part": None, "quote": OLD, "context": []}]}
        elif task == "style_revise":
            assert p["subjects"] == [{"id": 1, "revision": 2}] and p["habits"][0]["content"] == NEW
            assert any(item["through_seq"] == 2049 and item["op"] == "update" for item in p["decisions"])
            self.saw_decision = True
            # 第一遍故意提出用旧来源覆盖新要求；即使固定核验器错误放行，
            # 发布事务也必须拒绝。重新取材后，第二遍给合法的无变化结果。
            changes = [] if self.proposed else [{
                "op": "update", "target_id": 1, "merged_ids": [], "content": OLD,
                "support": [p["refs"][0]["id"]], "counter": [], "context": [], "retain": [], "reason_code": "clarify",
            }]
            self.proposed = True
            value = {"base_version": p["base_version"], "reviews": [dict(p["subjects"][0], result="revise" if changes else "keep", refs=[])],
                     "changes": changes, "explicit_refs": [], "links": []}
        elif task == "style_revision_verify":
            value = {"accepted": True, "code": "ok", "summaries": [False]}
        else:
            raise AssertionError(task)
        return StyleCallResult(StyleCallStatus.OK, call_id="history-fixture", value=value)


class FeedbackClient:
    async def complete(self, *, task, user, validate, **kwargs):
        p = json.loads(user)
        if task == "explicit_feedback":
            changes = []
            if all(row["seq"] <= 2048 for row in p["targets"]):
                assert all(row["seq"] <= 2048 for row in p["messages"])
            if {"seq": 2049, "revision": 1} in p["targets"]:
                changes.append({"op": "update", "target_id": 1, "merged_ids": [], "content": NEW, "reason": "老师改口",
                                "evidence": [{"seq": 2049, "revision": 1, "part": None, "for_seq": 2049,
                                              "kind": "support", "quote": CORRECTION}], "retain": []})
            value = {"base_version": p["base_version"], "examined": p["targets"], "changes": changes, "candidates": []}
        else:
            assert task == "explicit_verify"
            value = {"accepted": True, "code": "ok", "summaries": [True]}
        validate(value)
        return StyleCallResult(StyleCallStatus.OK, call_id="correction-fixture", value=value)


async def exercise(root, *, interrupt):
    root.mkdir()
    source, target = root / "dialogue.json", root / "dialogue.db"
    rows = [dict(seq=i, role="user" if i % 2 else "assistant", kind="speech", method="direct",
                 content=OLD if i == 1 else f"合成旧对话第{i}句。",
                 time=(NOW - timedelta(days=20) + timedelta(seconds=i)).isoformat()) for i in range(1, 2049)]
    raw = json.dumps({"entries": rows}, ensure_ascii=False).encode()
    source.write_bytes(raw)
    migrate(source, target, raw, AppConfig().conversation)
    first = HistoricalClient(interrupt=interrupt)
    with (closing(ConversationManager(persist_path=target)) as history,
          closing(StyleStore(root / "style.db", target, create=True)) as store):
        store.initialize_learning_scope(2048, history.changes, backfill_enabled=True, now=NOW.timestamp())
        store.publish(ChangeSet(0, 1, "隔离库的既有习惯", (Change("add", content=OLD, source="inferred",
                                evidence=(EvidenceRef(history.db_id, 1, 1),)),), automatic=True))
        if interrupt:
            learning = StyleLongTermWorker(store, history, SETTINGS, client=first, clock=lambda: NOW)
            work = asyncio.create_task(learning.run_once())
            try:
                await asyncio.wait_for(first.entered.wait(), 10)
            finally:
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
            assert work.cancelled() and first.targets == list(range(1, 401))
            [run] = store.learning_runs_for("backfill")
            assert run["cursor"] == "400" and store.learning_scope()["backfill_state"] == "pending"
        assert history.append("s", "user", CORRECTION, at=NOW) == 2049
        # 模拟长期消费者先启动，实时消费者首次启动之间已有新输入和已排队的历史任务。
        assert store.initialize_live_start(history.high_water)["live_after_seq"] == 2048
        store.discover_backfill_feedback(limit=200)
        assert store.queue_feedback_jobs(history.high_water) > 0
        live = StyleLearner(store, history, SETTINGS, client=FeedbackClient())
        assert await live.run_once()
        assert store.snapshot().contents == (NEW,), "实时纠正被历史反馈队列挡住"
        assert store.snapshot().version == 2

    with (closing(ConversationManager(persist_path=target)) as history,
          closing(StyleStore(root / "style.db", target)) as store):
        store.recover_learning_jobs()
        client = HistoricalClient()
        learning = StyleLongTermWorker(store, history, SETTINGS, client=client, clock=lambda: NOW + timedelta(days=3))
        try:
            await learning.run_once()
        except Conflict as exc:
            assert "更新的明确老师输入" in str(exc)
        else:
            raise AssertionError("旧批次覆盖新纠正未被事务拒绝")
        assert store.snapshot().contents == (NEW,) and store.learning_scope()["backfill_state"] == "pending"
        assert not await learning.run_once() and store.learning_scope()["backfill_state"] == "pending"
        [job] = store.learning_jobs(failed_only=True)
        store.retry_learning_job(job["id"])
        assert await learning.run_once() and client.saw_decision
        assert first.targets + client.targets == list(range(1, 2049)), "观察漏页或重复处理已提交页"
        finished = store.db.execute("SELECT seq,source_revision FROM learning_inputs "
                                    "WHERE stream='backfill' AND state='done' ORDER BY seq").fetchall()
        assert [tuple(row) for row in finished] == [(i, 1) for i in range(1, 2049)]
        assert store.learning_scope()["backfill_state"] == "done" and store.learning_progress("backfill")["completed_seq"] == 2048
        live = StyleLearner(store, history, SETTINGS, client=FeedbackClient())
        await live.run_until_idle(max_jobs=160)
        registered = store.db.execute("SELECT seq FROM feedback_inputs WHERE seq<=2048 AND state='done' ORDER BY seq").fetchall()
        assert [row[0] for row in registered] == list(range(1, 2049, 2)), "历史老师输入未完整进入明确反馈队列"
        assert store.snapshot().version == 2 and store.snapshot().contents == (NEW,)
        assert [item["seq"] for item in store.evidence(1, 2)] == [2049]
        daily = SamplingClient()
        learning.client = daily
        assert await learning.run_once() and daily.targets == [("style_observe", [2049])]
    with (closing(ConversationManager(persist_path=target)) as history,
          closing(StyleStore(root / "style.db", target)) as store):
        assert not await StyleLongTermWorker(store, history, SETTINGS, client=HistoricalClient(), clock=lambda: NOW).run_once()
        assert store.snapshot().version == 2 and history.high_water == 2049 and source.read_bytes() == raw
        return output_state(store)


async def main():
    recovered = await exercise(directory() / "migration", interrupt=True)
    reference = await exercise(directory() / "uninterrupted", interrupt=False)
    assert recovered == reference, "中断恢复与顺序执行的发布、有效来源或输入记录不一致"
    print("迁入 2048 条，400 条后中断，续做 1648 条；1024 条历史老师输入均处理，实时纠正 #2049 保持 v2")


if __name__ == "__main__":
    asyncio.run(main())
