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

"""在隔离维护进程删除原文，检查跨库中断恢复、所有修订和下一次请求。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from style_fixtures import LONG_TERM_NOW as NOW, ROOT, directory
from app.config import AppConfig
from app.conversation import ConversationManager
from app.life.thought.loop import thought_tick_once
from app.logging_utils import configure_logging, reset_trace, shutdown_logging
from app.orchestrator import Orchestrator
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.long_term import observe_period_paged, review_recalled_job, revise_period
from app.style.long_term_loop import StyleLongTermWorker
from app.style.loop import StyleLearner
from app.style.schema import V4_SCHEMA, Change, ChangeSet, EvidenceRef
from app.style.service import StyleService
from app.style.store import Conflict, StyleStore
from test_memory_v2_states_unit import _memory
from test_style_learning_cycle_unit import CycleClient
from test_style_learning_scope_unit import SETTINGS
from test_style_learning_sampling_unit import SamplingClient
from test_thought_unit import _talk_state

MARKER = "青瓷雨铃七四九。"
SUMMARY = "老师问候时，阿洛娜自然应声。"
UNRELATED = "分享绘画进展时，阿洛娜愿意听老师慢慢说。"
MEMORY = "老师在阳台养了一盆薄荷。"


class QuotedContextClient(CycleClient):
    async def complete(self, *, task, **kwargs):
        result = await super().complete(task=task, **kwargs)
        p = self.calls[-1][1]
        if task == "style_observe":
            obs = result.value["observations"][0]
            obs["fact"] += MARKER
            obs["refs"][1]["quote"] = MARKER
        elif task == "style_induce":
            finding = result.value["findings"][0]
            finding["content"] += MARKER
            finding["context"] = [ref["id"] for ref in p["refs"] if ref["seq"] == 1]
        elif task == "style_check_sources":
            message = next(row for row in p["messages"] if row["seq"] == 1)
            result.value["matches"][0]["context"] = [dict(ref=message["ref"], quote=MARKER, kind="object")]
        elif task == "style_revise":
            item = result.value["changes"][0]
            item["content"] = f"老师问好时，阿洛娜用「{MARKER}」轻轻应声。"
            item["context"] = [ref["id"] for ref in p["refs"] if ref["seq"] == 1]
            result.value["changes"].append(dict(item, content=SUMMARY))
            result.value["reviews"] = [dict(subject, result="keep", refs=[]) for subject in p["subjects"]]
        elif task == "style_revision_verify":
            result.value["summaries"] = [False, True]
        return result


def prepare(root):
    data = root / "data" / "memory"
    data.mkdir(parents=True)
    (root / "config.yaml").write_text(json.dumps({"server": {"port": 0}, "napcat": {"user_qq_id": ""},
        "conversation": {"persist_path": str(data / "dialogue.db")}}), encoding="utf8")
    memory = _memory(data)
    try:
        memory.states.apply_ops([dict(key="routine", value=MEMORY, active=1)], NOW.timestamp())
    finally:
        memory.db.close()
    return data


def maintenance(root, spec, *, crash=False, answer=""):
    if crash:
        # 实际执行维护入口；原文删除事务提交后、Style 对账之前退出子进程。
        code = "import os,sys;sys.path.insert(0,'scripts');import maintain_dialogue as m;from unittest.mock import patch\n" \
               "with patch('app.style.store.StyleStore.reconcile',side_effect=lambda:os._exit(71)): m.main()"
        command = [sys.executable, "-B", "-c", code]
    else:
        command = [sys.executable, "-B", "scripts/maintain_dialogue.py"]
    return subprocess.run([*command, "delete", *spec], input=answer, encoding="utf8", capture_output=True,
                           cwd=ROOT, env=dict(os.environ, ARONA_BACKEND_DIR=str(root)), timeout=25)


def use_legacy_schema(data):
    path = data / "style.db"
    target = data / "v4-fixture.db"
    with closing(sqlite3.connect(target)) as db:
        db.executescript(V4_SCHEMA)
        db.execute("ATTACH DATABASE ? AS source", (str(path),))
        tables = db.execute("SELECT name FROM main.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        for (table,) in tables:
            db.execute(f'INSERT INTO main."{table}" SELECT * FROM source."{table}"')
        db.commit()
    target.replace(path)
    owner = data / "style-owner.json"
    binding = json.loads(owner.read_text(encoding="utf8"))
    binding.pop("anchor_floor")
    owner.write_text(json.dumps(binding), encoding="utf8")


async def front_end_requests(root, history, service):
    cfg = AppConfig()
    cfg.planner.api_key = "fixture"
    cfg.planner.base_url = "https://planner.test"
    cfg.model.enabled = cfg.knowledge.enabled = False
    cfg.logging.dir = str(root / "post-delete-logs")
    configure_logging(cfg)
    orch = Orchestrator(cfg, conversations=history, style=service, model=None, knowledge=SimpleNamespace(enabled=False))
    requests = []

    async def send(client, request, **kwargs):
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        answer = {"draft": [{"text": "你好呀"}], "method": "direct"} if len(requests) == 1 else {
            "thought": "已经打过招呼了。", "urge": {"speak": False}}
        return httpx.Response(200, request=request, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    async def deliver(_frame):
        pass

    try:
        with patch.object(httpx.AsyncClient, "send", send):
            assert await orch.handle_chat(session_id="s", content="你好", options={}, send=deliver)
            state = _talk_state(history, NOW, "aftertaste")
            state.config, state.orchestrator = cfg, orch
            decision = await thought_tick_once(state, NOW)
            assert decision.outcome == "committed" and state.life.state.pending_impulse is None
        assert len(requests) == 2
        for messages in requests:
            assert MARKER not in json.dumps(messages, ensure_ascii=False) and UNRELATED in messages[-1]["content"]
    finally:
        reset_trace()
        shutdown_logging()


class Cleanup(unittest.IsolatedAsyncioTestCase):
    async def check_delete(self, *, all_rows, legacy=False):
        root = directory() / self._testMethodName
        data = prepare(root)
        with (closing(ConversationManager(persist_path=data / "dialogue.db")) as history,
              closing(StyleStore(data / "style.db", history.persist_path, create=True)) as store):
            store.initialize_live_start(0)
            history.append("s", "assistant", "好呀，老师。" + MARKER, at=NOW - timedelta(days=1))
            history.append("s", "user", "", at=NOW, method="message", qq_parts=[
                {"message_id": "ctx", "text": "刚才那句我喜欢。"}, {"message_id": "teacher", "text": "以后叫我老师吧"}])
            client = QuotedContextClient()
            await StyleLongTermWorker(store, history, SETTINGS, client=client, clock=lambda: NOW).run_once()
            self.assertIn(MARKER, store.snapshot().block)
            self.assertEqual([item["summary"] for item in store.list().values()], [0, 1])
            ref = EvidenceRef(history.db_id, 1, 1)
            store.publish(ChangeSet(1, 1, "隔离数据类型对照", (
                Change("add", content=UNRELATED),
                Change("add", content="留待观察：" + MARKER, status="candidate", evidence=(ref,)),
                Change("add", content="旧措辞：" + MARKER, evidence=(ref,)),
            )))
            store.publish(ChangeSet(2, 1, "有来源的第二版措辞", (Change("edit", 5, "当前措辞：" + MARKER, evidence=(ref,)),)))
            store.discover_feedback(2)
            store.queue_feedback_jobs(2)
            job = store.claim_feedback_job()
            store.complete_feedback_noop(job["id"], "candidate", candidates=[{
                "kind": "anchor", "use": "候选里的" + MARKER,
                "evidence": [dict(seq=1, revision=1, kind="object", for_seq=2), dict(seq=2, revision=1, kind="support", for_seq=2)],
            }])
            cached = store.snapshot()
            assert cached.version == 3 and MARKER in cached.block

        if legacy:
            # 与归档 v4 的旧发布一致：当时只落了老师支持证据，没有把变化项的
            # context 链接到习惯修订。此夹具不依赖某台开发机的旧验收产物。
            with closing(sqlite3.connect(data / "style.db")) as db:
                db.execute("DELETE FROM learning_refs WHERE object_type='habit'")
                db.commit()
            if legacy == "before":
                use_legacy_schema(data)
        spec = ["--all"] if all_rows else ["--before", NOW.astimezone().isoformat()]
        count = 2 if all_rows else 1
        preview = maintenance(root, spec)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn(f"共 {count} 条", preview.stdout)
        self.assertEqual(maintenance(root, [*spec, "--apply"], answer="NO\n").returncode, 1)
        with closing(StyleStore(data / "style.db", data / "dialogue.db")) as reader:
            assert reader.snapshot() == cached
            interrupted = legacy != "after"
            proc = maintenance(root, [*spec, "--apply"], crash=interrupted, answer=f"DELETE {count}\n")
            self.assertEqual(proc.returncode, 71 if interrupted else 0, proc.stderr + proc.stdout)
            self.assertFalse(reader.valid(cached.guard))
            if interrupted:
                with self.assertRaises(Conflict):
                    reader.snapshot()
            else:
                # 旧库已推进 change_id，但只登记老师支持，仍残留阿洛娜的原话。
                self.assertIn(MARKER, reader.snapshot().block)

        if legacy == "after":
            with closing(sqlite3.connect(data / "style.db")) as db:
                # 还原旧实现中已经失效的用途，以及删除游标推进后才到达的候选。
                db.execute("UPDATE feedback_candidates SET use_summary=? WHERE status='invalid'", (MARKER,))
                db.execute("""INSERT INTO feedback_candidates(generation,job_id,kind,use_summary,evidence,status,created)
                              VALUES(1,1,'unresolved',?,?,'candidate',0)""",
                           (MARKER, json.dumps([dict(seq=1, revision=1, part=None)])))
                db.commit()
            use_legacy_schema(data)

        with (closing(ConversationManager(persist_path=data / "dialogue.db")) as history,
              closing(StyleService(StyleStore(data / "style.db", history.persist_path))) as service):
            store = service.store
            self.assertEqual([e.seq for e in history.entries()], [] if all_rows else [2])
            self.assertEqual(service.snapshot().contents, (SUMMARY, UNRELATED))
            for version in (1, 2, 3, store.snapshot().version):
                for habit in store.list(version).values():
                    self.assertNotIn(MARKER, habit["content"] or "")
            for table in ("observations", "learning_findings"):
                if all_rows:
                    self.assertFalse(store.learning_objects(table))
                self.assertFalse(store.db.execute(f"SELECT 1 FROM {table} WHERE instr(payload,?)", (MARKER,)).fetchone())
            self.assertEqual(store.feedback_candidate_count(), 0)
            # 逻辑删除不仅要隐藏无效候选，还须清除其实际保存的自由文本。
            self.assertFalse(any(MARKER in line for line in store.db.iterdump()), "业务库仍保留可还原的被删原文")
            self.assertEqual(store.status()["change_id"], count)
            while job := store.claim_learning_job_kind("recall"):
                await review_recalled_job(store, history, SamplingClient(), job)
            self.assertEqual(store.learning_status()["cleanup_pending"], 0)
            await front_end_requests(root, history, service)
            self.assertFalse(await service.valid(cached.guard))
        memory = _memory(data)
        try:
            self.assertEqual(memory.states.live(), [MEMORY])
        finally:
            memory.db.close()
        print(f"已确认删除 {count} 条；恢复后历史/候选/快照及两条请求均无标记，独立概括和记忆保留")

    async def test_delete_all(self):
        await self.check_delete(all_rows=True)

    async def test_delete_only_evaluated_line(self):
        await self.check_delete(all_rows=False)

    async def test_v4_delete_only_evaluated_line(self):
        await self.check_delete(all_rows=False, legacy="before")

    async def test_v4_delete_already_consumed(self):
        await self.check_delete(all_rows=False, legacy="after")

    async def test_link_only_and_disabled_history(self):
        root = directory() / self._testMethodName
        with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
              closing(StyleStore(root / "style.db", history.persist_path, create=True)) as store):
            teacher = history.append("s", "user", "以后就这么叫我吧。", at=NOW)
            store.initialize_learning_scope(0, 0, backfill_enabled=True)
            store.publish(ChangeSet(0, 1, "既有措辞", (Change("add", content=MARKER,
                                    evidence=(EvidenceRef(history.db_id, teacher, 1),)),)))
            quoted = history.append("s", "assistant", MARKER, at=NOW - timedelta(days=1))
            support = history.append("s", "user", "是的，就像刚才那句。", at=NOW)
            finding = store.ensure_learning_run(kind="induce", period_key="weekly:links", high=support, change_id=0)
            store.record_learning_object("learning_findings", object_id="links", run_id=finding["id"], payload={"content": "补证"})
            for seq, purpose in ((quoted, "object"), (support, "support")):
                store.record_learning_ref(object_type="finding", object_id="links", seq=seq, source_revision=1, purpose=purpose)

            async def complete(*, task, user, **kwargs):
                p = json.loads(user)
                if task == "style_revise":
                    ids = {r["seq"]: r["id"] for r in p["refs"]}
                    value = {"base_version": 1, "changes": [], "explicit_refs": [],
                             "reviews": [dict(p["subjects"][0], result="keep", refs=[ids[support]])],
                             "links": [dict(p["subjects"][0], support=[ids[support]], counter=[], context=[ids[quoted]])]}
                else:
                    assert task == "style_revision_verify"
                    value = {"accepted": True, "code": "ok", "summaries": []}
                return StyleCallResult(StyleCallStatus.OK, call_id="links", value=value)

            result = await revise_period(store, history, SimpleNamespace(complete=complete), mode="weekly",
                                         period_key="links", start=None, end=None, high=support, change_id=0,
                                         finding_run_id=finding["id"])
            self.assertEqual((result["version"], result["changed"]), (1, 0))
            self.assertEqual(len(store.learning_refs_for_habit(1, 1)), 2)
            store.publish(ChangeSet(1, 1, "停用", (Change("disable", 1),)))
            self.assertEqual(store.list(2)[1]["content"], MARKER)
            # 只删被评价的阿洛娜台词；原有老师支持和后来补充的老师支持均保留。
            self.assertEqual(history._store.delete_batch(NOW.timestamp(), support, "manual"), [quoted])
            store.reconcile()
            self.assertTrue(all(store.list(v)[1]["content"] is None for v in (1, 2)))

    async def test_source_deleted_while_observing(self):
        root = directory() / self._testMethodName
        with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
              closing(StyleStore(root / "style.db", history.persist_path, create=True)) as store):
            store.initialize_learning_scope(0, 0, backfill_enabled=False)
            history.append("s", "assistant", "好呀，老师。" + MARKER, at=NOW)
            history.append("s", "user", "", at=NOW, method="message", qq_parts=[
                {"message_id": "ctx", "text": "喜欢刚才那句。"}, {"message_id": "teacher", "text": "以后叫我老师吧"}])

            class LateClient(QuotedContextClient):
                async def complete(self, *, task, **kwargs):
                    result = await super().complete(task=task, **kwargs)
                    history._store.delete_batch(None, 1, "manual")
                    store.reconcile()  # 删除游标已经消费，迟到的正文不能再落库
                    return result

            options = dict(kind="daily", period_key="delayed", start=NOW.timestamp() - 1, end=NOW.timestamp() + 1,
                           high=2, change_id=0, stream="observe")
            with self.assertRaises(Conflict):
                await observe_period_paged(store, history, LateClient(), **options)
            self.assertFalse(any(MARKER in line for line in store.db.iterdump()))
            [failed] = store.learning_jobs(failed_only=True)
            store.retry_learning_job(failed["id"])
            client = SamplingClient()
            await observe_period_paged(store, history, client, **options)
            self.assertEqual(client.targets, [("style_observe", [2])])
            states = store.db.execute("SELECT seq,state FROM learning_inputs ORDER BY seq").fetchall()
            self.assertEqual(list(map(tuple, states)), [(1, "invalid"), (2, "done")])

    async def test_late_feedback_candidate(self):
        root = directory() / self._testMethodName
        with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
              closing(StyleStore(root / "style.db", history.persist_path, create=True)) as store):
            store.initialize_live_start(0)
            history.append("s", "assistant", MARKER, at=NOW)
            history.append("s", "user", "这句挺好。", at=NOW)
            store.discover_feedback(2)
            store.queue_feedback_jobs(2)
            job = store.claim_feedback_job()
            history._store.delete_batch(None, 1, "manual")
            store.reconcile()
            with self.assertRaises(Conflict):
                store.complete_feedback_noop(job["id"], "candidate", candidates=[{
                    "kind": "anchor", "use": MARKER,
                    "evidence": [dict(seq=1, revision=1, kind="object"), dict(seq=2, revision=1, kind="support")],
                }])
            self.assertEqual(store.feedback_candidate_count(), 0)
            self.assertFalse(any(MARKER in line for line in store.db.iterdump()))

    async def test_deleted_background_during_explicit_verify(self):
        # 被删行只是模型见到的前文；目标老师发言的序号/修订仍有效。
        root = directory() / self._testMethodName
        with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
              closing(StyleStore(root / "style.db", history.persist_path, create=True)) as store):
            store.initialize_live_start(0)
            history.append("s", "assistant", MARKER, at=NOW)
            history.append("s", "user", "以后再聊这件事。", at=NOW)

            async def complete(*, task, user, validate, **kwargs):
                p = json.loads(user)
                if task == "explicit_feedback":
                    candidates = []
                    if MARKER in user:
                        candidates.append({"kind": "unresolved", "use": MARKER, "evidence": [
                            dict(seq=2, revision=1, part=None, for_seq=2, kind="support", quote="以后再聊这件事。"),
                        ]})
                    value = {"base_version": 0, "examined": p["targets"], "changes": [], "candidates": candidates}
                else:
                    self.assertEqual(task, "explicit_verify")
                    self.assertIn(MARKER, user)
                    history._store.delete_batch(None, 1, "manual")
                    store.reconcile()
                    value = {"accepted": True, "code": "ok", "summaries": []}
                validate(value)
                return StyleCallResult(StyleCallStatus.OK, call_id="late-feedback", value=value)

            live = StyleLearner(store, history, SETTINGS, client=SimpleNamespace(complete=complete))
            assert await live.run_once()
            self.assertEqual(store.feedback_status()["failed"], 1)
            self.assertEqual(store.feedback_candidate_count(), 0)
            store.requeue_feedback_jobs()
            assert await live.run_once()
            self.assertEqual(store.feedback_status()["completed_seq"], 2)
            self.assertFalse(any(MARKER in line for line in store.db.iterdump()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
