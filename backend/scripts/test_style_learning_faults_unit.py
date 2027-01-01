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

"""在生产长期消费者的写入、发布和发送边界制造确定性的故障。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import unittest
from contextlib import closing, contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from style_fixtures import LONG_TERM_NOW as NOW, directory
from app.config import AppConfig
from app.conversation import ConversationManager
from app.draft import text_item
from app.life.impulse import _speak_impulse
from app.life.thought.loop import thought_tick_once
from app.life.thought.sources import SourceContext
from app.napcat.link import NapcatLink, SegmentRecorder
from app.orchestrator import Orchestrator
from app.planner.schema import IntentCard
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.long_term import LongTermError
from app.style.long_term_loop import StyleLongTermWorker
from app.style.service import StyleService
from app.style.store import Conflict, StyleStore
from eval_dialogue_delivery import Receiver
from test_style_learning_cycle_unit import CycleClient
from test_style_learning_sampling_unit import SamplingClient
from test_style_learning_scope_unit import SETTINGS
from test_thought_unit import _talk_state


HABIT = "平时对话里，阿洛娜会称呼老师为「老师」。"


@contextmanager
def library(root, *, create=False):
    with closing(ConversationManager(persist_path=root / "dialogue.db")) as history:
        if create:
            history.append("s", "assistant", "好呀，老师。", at=NOW)
            history.append("s", "user", "", at=NOW, method="message", qq_parts=[
                {"message_id": "keep", "text": "想起来一件事。"},
                {"message_id": "withdraw", "text": "以后叫我老师吧"},
            ])
        with closing(StyleStore(root / "style.db", history.persist_path, create=create)) as store:
            yield history, store


def worker(history, store, client):
    return StyleLongTermWorker(store, history, SETTINGS, client=client, clock=lambda: NOW)


def output_state(store):
    """省略时间戳与随机 ID；顺序执行和恢复执行必须产生同样的有效业务数据。"""
    queries = (
        "SELECT version,parent,actor,operation_id FROM publications ORDER BY version",
        "SELECT habit_id,revision,content,status FROM habit_revisions ORDER BY habit_id,revision",
        "SELECT habit_id,revision,seq,source_revision,message_id,opposing,invalid FROM evidence_refs ORDER BY 1,2,3,4,5",
        "SELECT id,payload FROM observations WHERE status='valid' ORDER BY id",
        "SELECT id,payload FROM learning_findings WHERE status='valid' ORDER BY id",
        "SELECT object_type,object_id,seq,source_revision,part_index,purpose,start_offset,end_offset,invalid "
        "FROM learning_refs ORDER BY 1,2,3,4,5,6,7,8",
        "SELECT stream,seq,source_revision,state FROM learning_inputs ORDER BY 1,2,3",
    )
    return [list(map(tuple, store.db.execute(query))) for query in queries]


class Faults(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = directory() / self._testMethodName

    async def disk_failure(self, statement, task):
        client = CycleClient()
        with library(self.root / "control", create=True) as (history, store):
            assert await worker(history, store, client).run_once()
            expected = output_state(store)
            assert store.snapshot().contents == (HABIT,)

        path = self.root / "interrupted"
        with library(path, create=True) as (history, store):
            store.initialize_learning_scope(history.high_water, history.changes, backfill_enabled=True)
            # 限制此 SQLite 连接的页数。临时触发器在指定写入点申请超额页，
            # 得到真实的 SQLITE_FULL，不耗尽机器磁盘，也不改动正式表结构。
            entered = []
            store.db.create_function("fault_point", 0, lambda: entered.append(task))
            pages = store.db.execute("PRAGMA page_count").fetchone()[0]
            store.db.execute(f"PRAGMA max_page_count={pages + 16}")
            store.db.execute(f"""CREATE TEMP TRIGGER inject_full {statement} BEGIN
                SELECT fault_point();
                UPDATE learning_jobs SET result=zeroblob(2097152) WHERE kind='{task}';
            END""")
            with self.assertRaisesRegex(sqlite3.OperationalError, "database or disk is full"):
                await worker(history, store, CycleClient()).run_once()
            self.assertEqual(entered, [task])
            self.assertEqual(store.snapshot().version, 0)
            self.assertFalse(store.list())
            self.assertEqual(store.learning_scope()["backfill_state"], "pending")
            [job] = [job for job in store.learning_jobs() if job["kind"] == task]
            self.assertNotEqual(job["state"], "done")
            if task == "observe":
                self.assertEqual(store.learning_objects("observations"), [])
                self.assertEqual(store.learning_refs_for("observation"), [])
                self.assertEqual(int(store.learning_run(job["run_id"])["cursor"] or 0), 0)
            else:
                self.assertFalse(store.db.execute("SELECT 1 FROM habit_revisions").fetchone())
                self.assertFalse(store.db.execute("SELECT 1 FROM learning_decisions").fetchone())

        with library(path) as (history, store):
            store.recover_learning_jobs()
            if store.learning_jobs(failed_only=True):
                store.retry_learning_job(job["id"])
            client = CycleClient()
            learning = worker(history, store, client)
            assert await learning.run_once()
            self.assertEqual(store.snapshot().contents, (HABIT,))
            self.assertEqual(output_state(store), expected)
            self.assertFalse(await learning.run_once())
            self.assertEqual(store.snapshot().version, 1)
            self.assertEqual(store.db.execute("PRAGMA foreign_key_check").fetchall(), [])
            print(f"{task}：SQLITE_FULL 后保留 v0；重启恢复为 v1，与顺序执行逐项一致")

    async def test_observation_disk_full(self):
        await self.disk_failure("BEFORE INSERT ON learning_refs WHEN NEW.object_type='observation'", "observe")

    async def test_publication_disk_full(self):
        await self.disk_failure("BEFORE UPDATE OF result_version ON learning_runs WHEN NEW.kind='revise'", "revise")

    async def test_week_not_finished_during_retry(self):
        class RetryVerifier(CycleClient):
            async def complete(self, *, task, **kwargs):
                if task == "style_revision_verify":
                    return StyleCallResult(StyleCallStatus.TRUNCATED, call_id="truncated")
                return await super().complete(task=task, **kwargs)

        monday = NOW + timedelta(days=3)
        with library(self.root, create=True) as (history, store):
            store.initialize_learning_scope(0, 0, backfill_enabled=False, now=NOW.timestamp())
            learning = StyleLongTermWorker(store, history, SETTINGS, client=RetryVerifier(), clock=lambda: monday)
            for _ in range(3):  # 1/2、1/3、1/4 三个完整日窗，含刚结束的周日
                assert await learning.run_once()
            with self.assertRaisesRegex(LongTermError, "revision_verify_truncated"):
                await learning.run_once()
            self.assertFalse(await learning.run_once())
            [week] = store.learning_runs_for("weekly")
            self.assertNotEqual(week["state"], "done")
            self.assertIsNone(store.learning_progress("weekly")["last_success_period"])
            self.assertEqual(store.snapshot().version, 0)
            [failed] = store.learning_jobs(failed_only=True)
            store.retry_learning_job(failed["id"])
            learning.client = CycleClient()
            assert await learning.run_once()
            self.assertEqual(store.snapshot().contents, (HABIT,))
            self.assertEqual(json.loads(store.learning_runs_for("weekly")[0]["coverage"]), {"findings": 1, "changed": 1})
            self.assertEqual([t for t, _ in learning.client.calls], ["style_revise", "style_revision_verify"])

    async def test_withdraw_inside_commit(self):
        # 另一 SQLite 写连接在发布事务中尝试撤回，覆盖最后一次核对到提交之间的间隙。
        with (library(self.root, create=True) as (history, store),
              closing(ConversationManager(persist_path=history.persist_path)) as other):
            other._store.db.execute("PRAGMA busy_timeout=0")
            commit = store._commit
            attempts = []

            def overlap(*args, **kwargs):
                version = commit(*args, **kwargs)
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.recall("withdraw")
                attempts.append(version)
                return version

            with patch.object(store, "_commit", side_effect=overlap):
                assert await worker(history, store, CycleClient()).run_once()
            self.assertEqual(attempts, [1])
            snap = store.snapshot()
            self.assertEqual(other.recall("withdraw"), 2)
            self.assertFalse(store.valid(snap.guard))
            store.reconcile()
            self.assertEqual(store.snapshot().contents, ())

    async def test_withdraw_before_commit(self):
        entered, release = asyncio.Event(), asyncio.Event()

        class WaitingVerifier(CycleClient):
            async def complete(self, *, task, **kwargs):
                result = await super().complete(task=task, **kwargs)
                if task == "style_revision_verify":
                    entered.set()
                    await release.wait()
                return result

        with library(self.root, create=True) as (history, store):
            learning = worker(history, store, WaitingVerifier())
            work = asyncio.create_task(learning.run_once())
            try:
                await asyncio.wait_for(entered.wait(), 5)
                self.assertEqual(history.recall("withdraw"), 2)
                with closing(StyleStore(store.path, history.persist_path)) as other:
                    other.reconcile()
                release.set()
                with self.assertRaises(Conflict):
                    await work
            finally:
                release.set()
                await asyncio.gather(work, return_exceptions=True)
            self.assertEqual(store.snapshot().contents, ())
            self.assertFalse(store.db.execute("SELECT 1 FROM publications").fetchone())
            [job] = [item for item in store.learning_jobs() if item["kind"] == "revise"]
            self.assertEqual(job["state"], "failed")
            self.assertEqual(store.learning_scope()["backfill_state"], "pending")
            # 复核排队的失效对象，再在退避期尝试一次。不得提前关闭回填。
            learning.client = SamplingClient()
            while store.db.execute("SELECT 1 FROM learning_jobs WHERE kind='recall' AND state='pending'").fetchone():
                await learning.run_once()
            self.assertTrue(any(2 in ids for _, ids in learning.client.targets), "部分撤回后必须看剩余分段的新修订")
            self.assertFalse(await learning.run_once())
            self.assertEqual(store.learning_scope()["backfill_state"], "pending")
        with library(self.root) as (history, store):
            async def recheck(*, task, user, **kwargs):
                self.assertEqual(task, "style_revise")
                self.assertNotIn("以后叫我老师吧", user)
                p = json.loads(user)
                self.assertFalse(p["findings"] or p["refs"])
                return StyleCallResult(StyleCallStatus.OK, call_id="recheck", value={
                    "base_version": 0, "reviews": [], "changes": [], "links": [], "explicit_refs": [],
                })

            store.retry_learning_job(job["id"])
            assert await worker(history, store, SimpleNamespace(complete=recheck)).run_once()
            self.assertEqual(store.learning_scope()["backfill_state"], "done")
            self.assertEqual(store.snapshot().version, 0)
            print("撤回先提交：迟到核验未发布；恢复后重新取材，结案且保持 v0")

    async def test_withdraw_after_commit(self):
        with library(self.root, create=True) as (history, store):
            assert await worker(history, store, CycleClient()).run_once()
            with closing(StyleService(StyleStore(store.path, history.persist_path))) as service:
                snap = service.snapshot()
                self.assertEqual((snap.version, snap.contents), (1, (HABIT,)))
                entered, release = asyncio.Event(), asyncio.Event()

                async def plan(**kwargs):
                    self.assertEqual(kwargs["style_block"], snap.block)
                    entered.set()
                    await release.wait()
                    return IntentCard.from_dict({"method": "direct", "draft": [{"text": "撤回前的草稿"}]})

                cfg = AppConfig()
                cfg.model.enabled = False
                orch = Orchestrator(cfg, style=service, conversations=history, model=None,
                                    planner=SimpleNamespace(enabled=True, plan=plan), knowledge=SimpleNamespace(enabled=False))
                state = _talk_state(history, NOW, "aftertaste")
                state.orchestrator = orch

                async def thought(_text, **_kwargs):
                    return json.dumps({"thought": "我想打招呼。", "urge": {"speak": True, "about": "打招呼"}})

                decision = await thought_tick_once(state, NOW, complete=thought,
                                                   source_context=SourceContext(style=snap, dialogue_state="answered"))
                self.assertEqual(decision.outcome, "committed")
                self.assertEqual(state.life.state.pending_impulse.style_guard, snap.guard)

                class WithdrawAfterFirst(Receiver):
                    async def send_text(self, raw):
                        await super().send_text(raw)
                        history.recall("withdraw")

                receiver = WithdrawAfterFirst()
                link = NapcatLink("42", gap_sec=0)
                await link.bind(receiver)
                turn = history.new_round()
                frames = []

                async def send(frame):
                    frames.append(frame)

                chat = asyncio.create_task(orch.handle_chat(session_id="s", content="下午好", options={}, send=send))
                try:
                    await asyncio.wait_for(entered.wait(), 5)
                    recorder = SegmentRecorder(history, turn, "qq", history.changes, service, snap.guard)
                    outcome = await link.send_items([text_item("已发前缀"), text_item("未发后缀")], recorder=recorder)
                    self.assertTrue(outcome.interrupted)
                    self.assertEqual(receiver.deliveries, [("message", "已发前缀")])
                    release.set()
                    self.assertFalse(await chat)
                    self.assertEqual(frames, [])
                    self.assertFalse(await _speak_impulse(state, now=NOW))
                    self.assertIsNone(state.life.state.pending_impulse)
                    self.assertFalse(await service.valid(snap.guard))
                    self.assertEqual(service.snapshot().contents, ())
                    self.assertEqual([e.content for e in history.entries() if e.role == "assistant"],
                                     ["好呀，老师。", "已发前缀"])
                finally:
                    release.set()
                    await asyncio.gather(chat, return_exceptions=True)
                    history.finish_round(turn)
                    link.unbind(receiver)
        with library(self.root) as (_, store):
            self.assertEqual(store.snapshot().contents, ())
            self.assertIsNone(store.list(1)[1]["content"])
            print("发布先提交：撤回后拦截即时草稿、待发 Thought 和 QQ 后缀；已发前缀仍在")


if __name__ == "__main__":
    unittest.main(verbosity=2)
