# AronaArchive - 自循环 AI
# Copyright (C) 2026 xia_hy456
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
# SPDX-License-Identifier: GPL-3.0-or-later

"""一次初始化、动态请求、可靠来源、维护及撤回的离线检查。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from eval_dialogue_delivery import Receiver
from style_fixtures import NOW, ROOT, directory, seed
from test_style_learning_upgrade_unit import make_old_store
from app.config import AppConfig
from app.conversation import ConversationManager
from app.draft import text_item
from app.life.thought.prompt import build_thought_system, second_hop_system
from app.napcat.link import NapcatLink, SegmentRecorder
from app.napcat.pipeline import QqPipeline
from app.orchestrator import Orchestrator
from app.planner.client import PlannerClient
from app.planner.prompts import TurnContext, build_planner_system_base, build_thought_motive_block
from app.planner.schema import IntentCard
from app.stance import overlay_loader
from app.stance.stance_schema import STAGES, STAGE_STEADY, StanceState
from app.style.anchor_loop import AnchorWorker
from app.style.anchor_store import AnchorConflict
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.inject import ANCHOR_HEADER, ANCHOR_RULES, HEADER, render
from app.style.schema import V5_SCHEMA, AnchorExample, AnchorSnapshot, Change, ChangeSet
from app.style.service import StyleService
from app.style.store import StyleStore
from app.ws_handler import AppState

STAGE = STAGE_STEADY
MARKER = "终于把铜纸鹤逮到了！"


def test_open_seed_and_recovery(root):
    loader = overlay_loader.read_seed_anchors
    for stage in STAGES:
        with (closing(ConversationManager(persist_path=root / stage / "dialogue.db")) as history,
              closing(seed(history, ())) as store):
            assert store.anchors.status()["usage"] == "unused"
            assert not store.snapshot().block and store.anchors.status()["usage"] == "unused"

            def open_concurrently(_):
                with closing(StyleStore(store.path, history.persist_path)) as reader:
                    return reader.initialize_anchors(stage, loader)

            with ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(open_concurrently, range(3)))
            assert [item for item in results if item is not None] == [(1, 6)]
            snapshot = store.planner_snapshot(stage).anchors
            assert [(item.scene, item.utterance) for item in snapshot.examples] == list(loader(stage))
            for other in STAGES:
                if other != stage:
                    assert not store.planner_snapshot(other).anchors.block
            backup = store._validated_backup("seeded")
            assert store.anchors.maintain("clear", high=0, base=1) == 2
            first = store.anchors.status()
            assert first["usage"] == "seeded" and first["seed_count"] == 6
            assert not store.valid(snapshot.guard)
            try:
                store.anchors.maintain("restore", high=0, base=2, target=1)
            except AnchorConflict:
                pass
            else:
                raise AssertionError("不得用回退恢复已清空的示例")
            with closing(sqlite3.connect(backup)) as old:
                assert old.execute("SELECT first_stage FROM anchor_meta").fetchone()[0] == stage
        with closing(StyleStore(root / stage / "style.db", root / stage / "dialogue.db")) as store:
            with patch.object(overlay_loader, "read_seed_anchors", side_effect=AssertionError("不应重新提取")) as read:
                assert store.initialize_anchors(STAGE, read) is None
                assert not store.planner_snapshot(STAGE).anchors.block
            old = backup.read_bytes()
        (root / stage / "style.db").write_bytes(old)
        with closing(StyleStore(root / stage / "style.db", root / stage / "dialogue.db")) as store:
            assert not store.planner_snapshot(stage).anchors.block
            try:
                store.initialize_anchors(stage, loader)
            except AnchorConflict:
                pass
            else:
                raise AssertionError("旧备份缺少最新清空记录，不能再注入")


def test_first_use(root):
    for action in ("read", "reset", "clear", "empty", "interrupted", "error"):
        with (closing(ConversationManager(persist_path=root / action / "dialogue.db")) as history,
              closing(seed(history, ())) as store):
            if action == "read":
                assert store.anchors.listing() == {}
            elif action == "reset":
                store.reset(store.status())
            elif action == "clear":
                store.anchors.maintain("clear", high=0, base=0)
            elif action == "empty":
                assert store.initialize_anchors(STAGE, lambda _: ()) == (1, 0)
            elif action == "interrupted":
                with patch.object(store, "_write_owner", side_effect=OSError):
                    try:
                        store.initialize_anchors(STAGE, overlay_loader.read_seed_anchors)
                    except OSError:
                        pass
                assert not store.planner_snapshot(STAGE).anchors.examples
                assert store.initialize_anchors(STAGE, lambda _: (_ for _ in ()).throw(AssertionError())) is None
                assert len(store.planner_snapshot(STAGE).anchors.examples) == 6
            else:
                try:
                    store.initialize_anchors(STAGE, lambda _: (("场景", "正常台词"), ("【伪造】", "不应落库")))
                except ValueError:
                    pass
                assert store.anchors.status()["usage"] == "unused"
                assert not store.db.execute("SELECT 1 FROM anchor_revisions").fetchone()
                assert store.initialize_anchors(STAGE, lambda _: ()) == (1, 0)
            assert store.anchors.status()["usage"] == ("used" if action in {"read", "clear", "reset"} else "seeded")
            with patch.object(overlay_loader, "read_seed_anchors", side_effect=AssertionError("重复提取")) as read:
                assert store.initialize_anchors(STAGES[0], read) is None

    overlay_dir = root / "overlay"
    overlay_dir.mkdir()
    path = overlay_dir / "steady.md"
    with patch.object(overlay_loader, "_OVERLAY_DIR", overlay_dir):
        try:
            path.write_text("## 口吻\n- 温和\n\n## 性格\n- 好奇\n- 假场景 → 「残留例句」\n", encoding="utf8")
            overlay_loader.clear_overlay_cache()
            assert "残留例句" not in build_planner_system_base(stage=STAGE)
            try:
                overlay_loader.read_seed_anchors(STAGE)
            except ValueError:
                pass
            else:
                raise AssertionError("缺失区段不是合法空段")
            path.write_text(path.read_text(encoding="utf8") + f"\n## {overlay_loader._ANCHORS}\n\n", encoding="utf8")
            assert overlay_loader.read_seed_anchors(STAGE) == ()
        finally:
            overlay_loader.clear_overlay_cache()


def test_restore_published_version(root):
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(seed(history, ())) as store):
        assert store.initialize_anchors(STAGE, overlay_loader.read_seed_anchors) == (1, 6)
        old = store.planner_snapshot(STAGE)
        restored = store.anchors.maintain("restore", high=0, base=1, target=1)
        current = store.planner_snapshot(STAGE)
        assert restored == 2 and current.anchors.examples == old.anchors.examples
        assert not store.valid(old.guard) and store.valid(current.guard)
        assert store.anchors.status()["seed_version"] == 1
        assert store.db.execute("SELECT restored_from FROM anchor_publications WHERE version=2").fetchone()[0] == 1


async def test_owner_sync_failure_keeps_habits(root):
    habit = "老师报喜时，阿洛娜和他一起开心。"
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(seed(history, (habit,))) as store):
        with patch.object(store, "_write_owner", side_effect=OSError("只读绑定文件")):
            try:
                store.initialize_anchors(STAGE, overlay_loader.read_seed_anchors)
            except OSError:
                pass
            else:
                raise AssertionError("首次导入尚未同步外部记录")
            assert store.reconcile()
            assert store.snapshot().contents == (habit,)
            assert not store.planner_snapshot(STAGE).anchors.examples
        with patch.object(StyleStore, "_write_owner", side_effect=OSError("只读绑定文件")):
            with closing(StyleService(StyleStore(store.path, history.persist_path))) as service:
                await service.initialize_anchors(STAGE)
                snapshot = await service.read_for_planner(STAGE)
                assert snapshot.habits.contents == (habit,) and not service.anchors_ready
        assert store.initialize_anchors(STAGE, lambda _: (_ for _ in ()).throw(AssertionError("重复导入"))) is None
        assert store.anchors.status()["seed_count"] == 6


def test_v5_upgrade(root):
    history, path = make_old_store(root, V5_SCHEMA)
    with closing(history):
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                INSERT INTO feedback_progress(singleton,updated) VALUES(1,1);
                INSERT INTO publications(version,parent,created,actor,reason,high,count) VALUES(1,0,1,'manual','旧习惯',0,1);
                INSERT INTO habits(id,created) VALUES(1,1);
                INSERT INTO habit_revisions VALUES(1,1,1,'老师分享进展时，阿洛娜和他一起高兴。','manual','active',0,0,NULL);
                INSERT INTO publication_items VALUES(1,1,1);
                UPDATE style_meta SET head=1;
                INSERT INTO feedback_jobs(id,generation,kind,state,seqs,base_version,created,updated,dedupe)
                  VALUES(1,1,'live','done','[]',1,1,1,'fixture');
                INSERT INTO feedback_candidates(generation,job_id,kind,use_summary,evidence,status,created)
                  VALUES(1,1,'anchor','旧候选','[]','candidate',1);
            """)
        with closing(StyleStore(path, history.persist_path)) as store:
            assert store.snapshot().version == 1 and store.feedback_candidate_count() == 1
            assert store.anchors.status()["usage"] == "unused"
            assert store.initialize_anchors(STAGE, overlay_loader.read_seed_anchors) == (1, 6)
            assert not store.planner_snapshot(STAGE).anchors.examples
            assert len(store.anchors.listing()) == 6
        [backup] = list(path.parent.glob("style-backups/style-v5-*.db"))
        with closing(sqlite3.connect(backup)) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 5


def test_startup_after_review(root):
    root.mkdir()
    (root / "config.yaml").write_text(json.dumps(dict(model=dict(enabled=False), life=dict(enabled=False),
        planner=dict(enabled=False), memory_v2=dict(extractor=dict(enabled=False)), stance=dict(enabled=True))), encoding="utf8")
    smoke = """from unittest.mock import patch
from fastapi.testclient import TestClient
from app.stance.stance_schema import STAGE_FRIEND, StanceState
from app import main

async def review(state):
    assert not state.orchestrator.style.anchors_ready
    assert state.orchestrator.style.learner is None
    final = StanceState(committed_stage=STAGE_FRIEND)
    state.stance_store.save(final)
    state.stance = state.orchestrator.stance = final

with patch('app.main.review_day', review):
    with TestClient(main.app):
        state = main.app.state.arona
        assert state.orchestrator.style.store.anchors.status()['first_stage'] == STAGE_FRIEND
        assert state.orchestrator.style.anchors_ready
"""
    proc = subprocess.run([sys.executable, "-B", "-c", smoke], cwd=ROOT,
                          env=dict(os.environ, ARONA_BACKEND_DIR=str(root), PYTHONUTF8="1"),
                          encoding="utf8", capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


def test_process_initialization(root):
    root.mkdir()
    with closing(ConversationManager(persist_path=root / "data/memory/dialogue.db")):
        pass
    smoke = """import asyncio, json, sys
from contextlib import closing
from app.config import AppConfig
from app.conversation import ConversationManager
from app.style.service import StyleService

async def run():
    cfg = AppConfig()
    with closing(ConversationManager(persist_path=cfg.dialogue_abs_path)) as history:
        print('ready', flush=True)
        sys.stdin.readline()
        with closing(StyleService.open(cfg, history, auto_create=True)) as style:
            await style.initialize_anchors('挚友')
            status = style.store.anchors.status()
            assert style.anchors_ready and status['usage'] == 'seeded' and status['seed_version'] == status['head'] == 1
            print(json.dumps([status['serial'], status['seed_count']]))

asyncio.run(run())
"""
    env = dict(os.environ, ARONA_BACKEND_DIR=str(root), PYTHONUTF8="1")
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: subprocess.run(
            [sys.executable, "-B", "-c", smoke], cwd=ROOT, env=env,
            encoding="utf8", input="start\n", capture_output=True, timeout=30,
        ), range(3)))
    for result in results:
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip().endswith("[1, 6]")


def add_candidate(store, *, support, support_text, support_part=None, object_seq=None, line=None, part=None, kind="anchor"):
    store.discover_feedback(store.status()["high"])
    store.queue_feedback_jobs(store.status()["high"])
    job = store.claim_feedback_job()
    assert job is not None
    refs = [dict(seq=support, revision=1, part=support_part, kind="support", for_seq=support, start=0, end=len(support_text))]
    if object_seq is not None:
        refs.append(dict(seq=object_seq, revision=1, part=part, kind="object", for_seq=support, start=0, end=len(line)))
    store.complete_feedback_noop(job["id"], "candidate", candidates=(dict(kind=kind, use="庆祝语气", evidence=refs),))


class AnchorClient:
    def __init__(self, operation="add", turn=None):
        self.operation = operation
        self.turn = turn
        self.calls = []

    async def complete(self, *, task, system, user, validate, **kwargs):
        material = json.loads(user)
        self.calls.append((task, material))
        if task == "anchor_verify":
            if self.turn:
                self.turn()
            result = {"accepted": True, "code": "ok"}
        else:
            candidate = material["candidate"]
            target = candidate["subject"]
            operation = "keep" if target else self.operation
            if operation in {"disable", "replace", "merge"}:
                targets = [{"id": row["id"], "revision": row["revision"]} for row in material["anchors"]]
                target = targets[:2] if operation == "merge" else targets[-1:]
            else:
                target = [target] if target else []
            body = operation in {"add", "merge", "replace"}
            form = "generated" if candidate["kind"] == "habit_generated" else "original"
            result = dict(anchor_version=material["anchor_version"], habit_version=material["habit_version"],
                          op=operation, targets=target, scene="老师解决了困扰很久的问题" if body else "",
                          utterance=MARKER if body else "", form=form if body else "",
                          stages=[STAGE] if body or operation == "keep" else [], refs=candidate["refs"],
                          habit_refs=candidate["habit_refs"], reason="supported")
        validate(result)
        return StyleCallResult(StyleCallStatus.OK, value=result)


async def test_learning(root):
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(StyleService(seed(history, ()))) as service):
        store = service.store
        await service.initialize_anchors(STAGE)
        store.initialize_live_start(0)
        text = "我喜欢你刚才那句庆祝的方式。"
        await history.record(None, "s", "assistant", MARKER, method="message", qq_parts=[{"message_id": "31", "text": MARKER}])
        support = history.append("s", "user", text, at=NOW, method="message", qq_parts=[{"message_id": "32", "text": text}])
        add_candidate(store, support=support, support_text=text, support_part=0, object_seq=support-1, line=MARKER, part=0)
        client = AnchorClient()
        worker = AnchorWorker(store, history, SimpleNamespace(api_ready=True), client=client)
        assert await worker.run_once()
        assert [task for task, _ in client.calls] == ["anchor_curate", "anchor_verify"]
        snapshot = await service.read_for_planner(STAGE)
        assert not snapshot.habits.block and MARKER in snapshot.anchors.block
        row = next(item for item in store.anchors.listing().values() if item["utterance"] == MARKER)
        assert row["origin"] == "approved_reply" and row["form"] == "original"
        assert len(store.anchors.refs(row["anchor_id"], row["revision"])) == 2
        assert await service.valid(snapshot.guard)
        assert history.recall("32") == support
        assert not await service.valid(snapshot.guard)
        assert MARKER not in (await service.read_for_planner(STAGE)).anchors.block
        assert MARKER not in "\n".join(store.db.iterdump())
        assert len(store.anchors.listing()) == 6


async def test_correction_and_maintenance(root):
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(seed(history, ())) as store):
        store.initialize_anchors(STAGE, lambda stage: ())
        store.initialize_live_start(0)
        cfg = SimpleNamespace(api_ready=True)
        line = MARKER
        support = history.append("s", "user", line, at=NOW)
        add_candidate(store, support=support, support_text=line, kind="alternative")
        await AnchorWorker(store, history, cfg, client=AnchorClient()).run_once()
        snapshot = store.planner_snapshot(STAGE)
        [learned] = list(store.anchors.listing().values())
        assert learned["origin"] == "teacher_suggestion"
        correction = "以后不要再用刚才认可的那种俏皮说法。"
        negative = history.append("s", "user", correction, at=NOW)
        add_candidate(store, support=negative, support_text=correction, kind="anchor_negative")
        assert not store.valid(snapshot.guard) and not store.planner_snapshot(STAGE).anchors.examples
        await AnchorWorker(store, history, cfg, client=AnchorClient("disable")).run_once()
        head = store.anchors.status()["head"]
        assert not store.anchors.listing()
        # 停用后可清掉所有历史正文；恢复旧版应拒绝。
        store.anchors.maintain("delete", high=negative, base=head, target=learned["anchor_id"], revision=1)
        assert MARKER not in "\n".join(store.db.iterdump())
        head = store.anchors.status()["head"]
        draft = dict(scene="老师解开特别费力的问题", utterance="这下总算说通啦！", stages=[STAGE])
        store.anchors.maintain("add", high=negative, base=head, draft=draft)
        assert not store.planner_snapshot(STAGE).anchors.examples
        worker = AnchorWorker(store, history, cfg, client=AnchorClient())
        while await worker.run_once():
            pass
        assert store.planner_snapshot(STAGE).anchors.examples[0].origin == "manual"


async def test_late_result_and_qq_tail(root):
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(StyleService(seed(history, ()))) as service):
        store = service.store
        await service.initialize_anchors(STAGE)
        store.initialize_live_start(0)
        support = history.append("s", "user", MARKER, at=NOW, method="message",
                                 qq_parts=[{"message_id": "93", "text": MARKER}])
        add_candidate(store, support=support, support_text=MARKER, support_part=0, kind="alternative")
        with closing(StyleStore(store.path, history.persist_path)) as maintenance:
            original = await service.read_for_planner(STAGE)
            record = history.new_round()
            sent = []

            class Receiver:
                async def send_text(self, raw):
                    sent.append(json.loads(raw)["params"]["message"][0]["data"]["text"])
                    maintenance.anchors.maintain("clear", high=history.high_water, base=maintenance.anchors.status()["head"])

            worker = AnchorWorker(store, history, SimpleNamespace(api_ready=True), client=AnchorClient(turn=lambda: history.recall("93")))
            assert await worker.run_once()
            assert not any(row["origin"] != "stance_seed" for row in store.anchors.all_revisions())
            # 撤回使原草稿失效；为分段测试另取最新快照。
            assert not await service.valid(original.guard)
            new = await service.read_for_planner(STAGE)
            assert new.anchors.examples and await service.valid(new.guard)
            link = NapcatLink("42", gap_sec=0)
            receiver = Receiver()
            await link.bind(receiver)
            result = await link.send_items([text_item("已发送前段"), text_item("待发送尾段")],
                                          recorder=SegmentRecorder(history, record, "s", history.changes, service, new.guard))
            assert result.interrupted and sent == ["已发送前段"]
            assert [item.content for item in history.entries() if item.role == "assistant"] == sent
            history.finish_round(record)
            link.unbind(receiver)


async def test_merge_and_partial_recall(root):
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(seed(history, ())) as store):
        seeds = (("老师做好难度很大的模型", "居然一次就装好了呀！"),
                 ("老师克服一道难题", "这可真不容易呢！"),
                 ("老师分享午饭", "听起来很香呀！"))
        store.initialize_anchors(STAGE, lambda _: seeds)
        store.initialize_live_start(0)
        text = "留这句参考。"
        seq = history.append("s", "user", f"{MARKER}\n{text}", at=NOW, method="message", qq_parts=[
            {"message_id": "94", "text": MARKER}, {"message_id": "95", "text": text},
        ])
        add_candidate(store, support=seq, support_text=MARKER, support_part=0, kind="alternative")
        await AnchorWorker(store, history, SimpleNamespace(api_ready=True), client=AnchorClient("merge")).run_once()
        merged = store.planner_snapshot(STAGE)
        assert [row.utterance for row in merged.anchors.examples] == [MARKER, seeds[2][1]]
        [row] = [row for row in store.anchors.listing().values() if row["origin"] == "teacher_suggestion"]
        [revision, _] = store.anchors.show(row["anchor_id"], evidence=True)
        assert {p["parent_id"] for p in revision["parents"]} == {1, 2}
        assert history.recall("94") == seq
        assert not store.valid(merged.guard)
        store.reconcile()
        assert MARKER not in "\n".join(store.db.iterdump())
        assert [row.utterance for row in store.planner_snapshot(STAGE).anchors.examples] == [seeds[2][1]]
        assert any(item.content == text for item in history.entries())


async def test_generated_and_shared(root):
    cfg = SimpleNamespace(api_ready=True)
    with (closing(ConversationManager(persist_path=root / "habit" / "dialogue.db")) as history,
          closing(seed(history, ())) as store):
        store.initialize_anchors(STAGE, lambda stage: ())
        version = store.publish(ChangeSet(0, 1, "确认习惯", (Change("add", content="老师报喜时，阿洛娜愿意和他一起庆祝。"),)))
        await AnchorWorker(store, history, cfg, client=AnchorClient()).run_once()
        [row] = list(store.anchors.listing().values())
        assert row["origin"] == "habit_generated" and row["form"] == "generated"
        assert store.anchors.habit_refs(row["anchor_id"], row["revision"])[0]["habit_version"] == version
        store.publish(ChangeSet(version, 1, "更正范围", (Change("edit", 1, "老师分享进展时，阿洛娜安静听。"),)))
        assert not store.planner_snapshot(STAGE).anchors.examples

    with (closing(ConversationManager(persist_path=root / "shared" / "dialogue.db")) as history,
          closing(seed(history, ())) as store):
        store.initialize_anchors(STAGE, lambda stage: ())
        store.initialize_learning_scope(0, 0, backfill_enabled=True)
        samples = [("user", "我们又过了一关，给自己庆祝一下！"), ("assistant", MARKER),
                   ("user", "新的难题解决了，也用这个说法庆祝一下。")]
        for role, text in samples:
            history.append("s", role, text, at=NOW)
        prefix = dict(period_key="weekly:fixture", high=3, change_id=0)
        induction = store.ensure_learning_run(kind="induce", **prefix)
        store.record_learning_object("learning_findings", object_id="shared-fixture", run_id=induction["id"],
                                     payload={"content": "双方用俏皮方式庆祝"})
        for n, (role, text) in enumerate(samples, 1):
            store.record_learning_ref(object_type="finding", object_id="shared-fixture", seq=n, source_revision=1,
                                      part_index=-1, purpose="support" if role == "user" else "context",
                                      start_offset=0, end_offset=len(text))
        for kind, result in (("check_sources", {"matches": 2, "supported_topics": ["shared-fixture"]}),
                             ("revise", {"no_change": True})):
            run = store.ensure_learning_run(kind=kind, **prefix)
            job = store.create_learning_job(run["id"], kind=kind, payload={"finding_run_id": induction["id"]})
            store.finish_learning_job(job["id"], result=result)
        store.publish(ChangeSet(0, 1, "确认习惯", (Change("add", content="老师报喜时，两人有自己的庆祝用语。"),)))
        client = AnchorClient()
        assert await AnchorWorker(store, history, cfg, client=client).run_once()
        assert client.calls[0][1]["candidate"]["kind"] == "shared"
        [shared] = list(store.anchors.listing().values())
        assert shared["origin"] == "shared" and shared["utterance"] == MARKER


async def test_stop_releases_claim(root):
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(seed(history, ())) as store):
        store.initialize_anchors(STAGE, lambda _: (("老师解决了难题", MARKER),))
        store.publish(ChangeSet(0, 1, "确认习惯", (Change("add", content="老师报喜时一起庆祝。"),)))
        loop = asyncio.get_running_loop()
        claimed = asyncio.Event()
        claim = store.anchors.claim

        def claim_during_stop():
            job = claim()
            # 先排入停机操作，再让 SQLite 领取结果返回给工作任务。
            loop.call_soon_threadsafe(claimed.set)
            return job

        class WaitingClient:
            async def complete(self, **kwargs):
                await asyncio.Future()

        worker = AnchorWorker(store, history, SimpleNamespace(api_ready=True), client=WaitingClient())
        with patch.object(store.anchors, "claim", claim_during_stop):
            worker.start()
            try:
                await asyncio.wait_for(claimed.wait(), timeout=5)
            finally:
                await worker.stop()
        [review] = [job for job in store.anchors.jobs() if job["kind"] == "review"]
        assert review["state"] == "pending" and review["attempts"] == 0
        assert store.anchors.claim()["id"] == review["id"]


async def test_qq_discards_stale_silence(root):
    cfg = AppConfig()
    cfg.model.enabled = cfg.knowledge.enabled = False
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(StyleService(seed(history, ()))) as service):
        await service.initialize_anchors(STAGE)
        calls = []

        async def plan(**kwargs):
            calls.append(kwargs["anchors"].examples)
            draft = [] if len(calls) == 1 else [{"text": "重新判断后的话"}]
            return IntentCard.from_dict(dict(method="message", draft=draft))

        orch = Orchestrator(cfg, conversations=history, style=service, model=None,
                            planner=SimpleNamespace(enabled=True, plan=plan), knowledge=SimpleNamespace(enabled=False))
        orch.stance = StanceState(committed_stage=STAGE)
        state = AppState(cfg, orch, history)
        receiver = Receiver()
        link = state.napcat = orch.napcat = NapcatLink("42", gap_sec=0)
        await link.bind(receiver)
        pipe = QqPipeline(state, generate_sec=0, deliver_sec=0)
        finish = pipe._finish
        finished = asyncio.Event()
        commit = orch.commit_chat

        async def clear_before_finish(revision):
            if len(calls) == 1:
                version = service.store.anchors.status()["head"]
                service.store.anchors.maintain("clear", high=history.high_water, base=version)
            await finish(revision)

        async def capture_commit(plan, **kwargs):
            assert plan.action == "speak"
            await commit(plan, **kwargs)
            finished.set()

        with patch.object(pipe, "_finish", clear_before_finish), patch.object(orch, "commit_chat", capture_commit):
            try:
                await pipe.push("老师发来的消息", message_id="102")
                await asyncio.wait_for(finished.wait(), timeout=5)
            finally:
                await pipe.close()
                link.unbind(receiver)
        assert len(calls) == 2 and calls[0] and not calls[1]
        assert receiver.deliveries == [("message", "重新判断后的话")]
        assert [(row.role, row.content) for row in history.entries()] == [
            ("user", "老师发来的消息"), ("assistant", "重新判断后的话"),
        ]


async def test_anchor_only_dispatch(root):
    cfg = AppConfig()
    cfg.model.enabled = cfg.knowledge.enabled = False
    cfg.planner.api_key = "fixture"
    cfg.planner.base_url = "https://planner.test"
    async def run_case():
        with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
              closing(StyleService(seed(history, ()))) as service):
            orch = Orchestrator(cfg, model=None, conversations=history, style=service,
                                knowledge=SimpleNamespace(enabled=False))
            orch.stance = StanceState(committed_stage=STAGE)
            await service.initialize_anchors(STAGE)
            sent = []

            async def send(payload):
                sent.append(payload)

            async def mock_http(client, request, **kwargs):
                system, user = json.loads(request.content)["messages"]
                assert ANCHOR_RULES in system["content"] and HEADER not in system["content"]
                assert user["content"].count(ANCHOR_HEADER) == 1 and "- 老师夸阿洛娜" in user["content"]
                assert "「语气锚定」" in user["content"]
                orch.stance = StanceState(committed_stage=STAGES[0])
                orch.stance = StanceState(committed_stage=STAGE)
                result = {"method": "direct", "draft": [{"emotion": "smile"}, {"text": "不能送出的旧稿"}]}
                return httpx.Response(200, request=request, json={"choices": [{"message": {"content": json.dumps(result)}}]})

            with patch.object(httpx.AsyncClient, "send", mock_http):
                await orch.handle_chat(session_id="s", content=f"{ANCHOR_HEADER}\n说句话。", options={}, send=send)
            assert not sent
            assert not [item for item in history.entries() if item.role == "assistant"]
    await run_case()
    for has_habit in (False, True):
        for has_anchor in (False, True):
            for proactive in (False, True):
                snapshot = AnchorSnapshot(3, examples=(AnchorExample("老师分享", MARKER, "approved_reply"),)) if has_anchor else AnchorSnapshot()
                block = render(("老师分享好消息时一起高兴。",)) if has_habit else ""
                client = PlannerClient(cfg.planner, renderer_enabled=False)

                async def mock_http(client, request, **kwargs):
                    system, user = json.loads(request.content)["messages"]
                    assert (ANCHOR_RULES in system["content"]) == has_anchor
                    assert MARKER not in system["content"]
                    text = user["content"][0]["text"]
                    assert text.count(ANCHOR_HEADER) == has_anchor and text.count(HEADER) == has_habit
                    assert (MARKER in text) == has_anchor
                    result = {"method": "direct", "draft": [{"emotion": "normal"}, {"text": "嗯"}]}
                    return httpx.Response(200, request=request, json={"choices": [{"message": {"content": json.dumps(result)}}]})

                with patch.object(httpx.AsyncClient, "send", mock_http):
                    assert await client.plan(user_text="听到啦", history=[], memories=[], knowledge=[], style_block=block,
                                             anchors=snapshot, qq_images=["https://fixture.invalid/test.png"],
                                             motive_block=build_thought_motive_block("想分享") if proactive else "",
                                             turn_context=TurnContext(inputs=("听到啦",), carry="旧稿"))
    assert ANCHOR_HEADER not in build_thought_system(has_style=True)
    assert ANCHOR_HEADER not in second_hop_system(has_style=True)


if __name__ == "__main__":
    root = directory()
    test_open_seed_and_recovery(root / "seed")
    test_first_use(root / "first")
    test_restore_published_version(root / "restore")
    asyncio.run(test_owner_sync_failure_keeps_habits(root / "owner-sync"))
    test_v5_upgrade(root / "old")
    test_startup_after_review(root / "startup")
    test_process_initialization(root / "process-start")
    asyncio.run(test_learning(root / "learning"))
    asyncio.run(test_correction_and_maintenance(root / "moderation"))
    asyncio.run(test_late_result_and_qq_tail(root / "qq-tail"))
    asyncio.run(test_merge_and_partial_recall(root / "merge"))
    asyncio.run(test_generated_and_shared(root / "derived"))
    asyncio.run(test_stop_releases_claim(root / "stop"))
    asyncio.run(test_qq_discards_stale_silence(root / "qq-silence"))
    asyncio.run(test_anchor_only_dispatch(root / "send"))
    print("首次导入、v5 升级、版本与撤回、Planner 动态注入及实际送达边界通过。")
