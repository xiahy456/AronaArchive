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

"""第四阶段最终验收补充：回填与手动迁移、连续复核、撤回幸存和重置。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from style_fixtures import ROOT, directory
from app.config import StyleConfig
from app.conversation import ConversationManager
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.long_term import (
    SAMPLE_SEED,
    check_sources_period,
    induce_period,
    observe_period_paged,
    revise_period,
)
from app.style.loop import StyleLearner
from app.style.long_term_loop import StyleLongTermWorker
from app.style.migration import (
    apply_import,
    build_preview,
    cleanup_batch,
    restore_backup,
    verify_batch,
)
from app.style.schema import Change, ChangeSet, EvidenceRef
from app.style.service import StyleService
from app.style.store import Conflict, StyleStore
from test_style_learning_cycle_unit import CycleClient
from test_style_learning_scope_unit import SETTINGS

NOW = datetime(2027, 1, 1, 16, 30)


def write_memory(path: Path, value: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE states(key TEXT PRIMARY KEY,value TEXT NOT NULL,created_at REAL NOT NULL,"
            "updated_at REAL NOT NULL,active INTEGER NOT NULL)"
        )
        db.execute(
            "INSERT INTO states(key,value,created_at,updated_at,active) "
            "VALUES('preference',?,100.0,200.0,1)", (value,),
        )
        db.commit()


def make_root(name: str) -> Path:
    root = directory() / "learning_acceptance" / name
    root.mkdir(parents=True)
    return root


class MigrationLearningClient:
    """固定响应：同一句 QQ 称呼可被迁移导入，也可由长期回填首次发布。"""

    CONTENT = "在 QQ 上，阿洛娜称呼老师为「老师」。"
    QUOTE = "以后在QQ上叫我老师吧"

    def __init__(self):
        self.calls = []

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        payload = json.loads(user)
        self.calls.append((task, payload))
        if task == "preference_split":
            value = {"fragments": [{
                "quote": "喜欢阿洛娜叫老师", "meaning": "希望被称呼为老师",
            }]}
        elif task == "preference_match":
            seq = next(row["seq"] for row in payload["messages"]
                       if row["speaker"] == "老师" and self.QUOTE in row["text"])
            value = {"matches": [{
                "fragment_index": 0, "relation": "support", "seq": seq,
                "revision": 1, "part": None, "quote": self.QUOTE, "context": [],
            }]}
        elif task == "preference_reuse":
            target = next((row["id"] for row in payload["habits"]
                           if self.CONTENT in row["content"]), None)
            value = {"target_id": target}
        elif task in {"explicit_feedback", "style_revise"}:
            targets = payload.get("targets", [])
            if task == "explicit_feedback":
                teacher = next((row for row in payload["messages"]
                                if row["speaker"] == "老师" and self.QUOTE in row["text"]), None)
                changes = []
                if teacher is not None and not any(
                    self.CONTENT in h["content"] for h in payload.get("habits", [])
                ):
                    changes = [{
                        "op": "add", "target_id": None, "merged_ids": [],
                        "content": self.CONTENT,
                        "evidence": [{
                            "seq": teacher["seq"], "revision": teacher["revision"],
                            "part": None, "kind": "support", "for_seq": teacher["seq"],
                            "quote": self.QUOTE,
                        }],
                        "retain": [], "reason": "老师明确要求。",
                    }]
                value = {
                    "base_version": payload["base_version"],
                    "examined": targets, "changes": changes, "candidates": [],
                }
            else:
                subjects = payload.get("subjects") or []
                value = {
                    "base_version": payload["base_version"],
                    "reviews": [dict(row, result="keep", refs=[]) for row in subjects],
                    "changes": [], "links": [], "explicit_refs": [],
                }
        elif task == "explicit_verify":
            value = {"accepted": True, "code": "ok",
                     "summaries": [False] * len(payload["proposal"]["changes"])}
        elif task == "style_observe":
            value = {
                "examined": payload["targets"],
                "scenes": [{"segment": item["segment"], "scene": None}
                           for item in payload["segments"]],
                "observations": [],
            }
        elif task == "style_induce":
            value = {"examined": [item["id"] for item in payload["items"]], "findings": []}
        elif task == "style_check_sources":
            value = {"examined": [item["id"] for item in payload["topics"]], "matches": []}
        elif task == "style_revision_verify":
            value = {"accepted": True, "code": "ok",
                     "summaries": [False] * len(payload["proposal"]["changes"])}
        else:
            raise AssertionError(task)
        if validate is not None:
            validate(value)
        return StyleCallResult(
            StyleCallStatus.OK, call_id=f"accept-{len(self.calls)}", value=value,
            content=json.dumps(value, ensure_ascii=False),
        )


def setup_case(root: Path, *, memory_value: str):
    memory = root / "memory.db"
    write_memory(memory, memory_value)
    history = ConversationManager(persist_path=root / "dialogue.db")
    at = NOW - timedelta(days=2)
    first = history.append("s", "user", MigrationLearningClient.QUOTE, at=at, method="message",
                           qq_parts=[{"message_id": "m1", "text": MigrationLearningClient.QUOTE}])
    history.append("s", "assistant", "好的，老师。", at=at + timedelta(seconds=10), method="message",
                   qq_parts=[{"message_id": "m2", "text": "好的，老师。"}])
    store = StyleStore(root / "style.db", history.persist_path, create=True)
    cfg = SimpleNamespace(
        style_abs_path=root / "style.db", dialogue_abs_path=root / "dialogue.db",
        memory_db_abs_path=memory, napcat=SimpleNamespace(user_qq_id=""),
    )
    return history, store, cfg, memory, first


def state_value(memory: Path) -> tuple[str, int]:
    with closing(sqlite3.connect(memory)) as db:
        return db.execute("SELECT value,active FROM states WHERE key='preference'").fetchone()


async def migration_then_backfill(root: Path):
    history, store, cfg, memory, seq = setup_case(
        root, memory_value="老师喜欢蓝色，喜欢阿洛娜叫老师，不喜欢喝咖啡",
    )
    try:
        client = MigrationLearningClient()
        preview = await build_preview(
            style_path=cfg.style_abs_path, dialogue_path=cfg.dialogue_abs_path,
            memory_path=memory, keys=["preference"], from_seq=0,
            allow_remote=True, client=client,
        )
        assert preview["summary"] == {"import": 1, "reuse": 0, "candidate": 0}
        imported = apply_import(cfg, preview)
        assert imported["counts"] == {"imported": 1}
        assert verify_batch(cfg, imported["batch_id"])["ok"]
        [habit] = store.list().values()
        assert habit["content"] == MigrationLearningClient.CONTENT
        before_refs = store.evidence(1, 1)
        assert [ref["seq"] for ref in before_refs] == [seq]

        # 首次回填在手动迁移之后启动，已有等价明确条目不得重复发布。
        store.initialize_learning_scope(history.high_water, history.changes,
                                        backfill_enabled=True, now=NOW.timestamp())
        assert await StyleLearner(store, history, SETTINGS, client=client).run_until_idle() == 1
        worker = StyleLongTermWorker(store, history, SETTINGS, client=client, clock=lambda: NOW)
        assert await worker.run_once()
        assert store.learning_scope()["backfill_state"] == "done"
        assert len(store.list()) == 1 and store.list()[1]["content"] == habit["content"]
        assert [ref["seq"] for ref in store.evidence(1, 1)] == [seq]
        assert store.status()["head"] == 1

        # 核验并清理重复片段；只去掉旧状态表达，生活事实与习惯均保留。
        assert verify_batch(cfg, imported["batch_id"])["ok"]
        cleaned = cleanup_batch(cfg, imported["batch_id"])
        assert cleaned["cleaned"] == 1
        assert state_value(memory) == ("老师喜欢蓝色，不喜欢喝咖啡", 1)
        assert store.snapshot().contents == (MigrationLearningClient.CONTENT,)

        # 清理后来源被撤回或状态变更时，不得继续假装核验通过或再次清理。
        restored = restore_backup(cfg, Path(imported["backup_dir"]))
        assert restored["restored"] == 1
        assert state_value(memory) == (
            "老师喜欢蓝色，喜欢阿洛娜叫老师，不喜欢喝咖啡", 1,
        )
    finally:
        store.close()
        history.close()


async def backfill_then_migration(root: Path):
    history, store, cfg, memory, seq = setup_case(
        root, memory_value="老师喜欢蓝色，喜欢阿洛娜叫老师，不喜欢喝咖啡",
    )
    try:
        # 不迁移时，长期回填从对话原话独立发布。
        client = MigrationLearningClient()
        store.initialize_learning_scope(history.high_water, history.changes,
                                        backfill_enabled=True, now=NOW.timestamp())
        assert await StyleLearner(store, history, SETTINGS, client=client).run_until_idle() == 1
        worker = StyleLongTermWorker(store, history, SETTINGS, client=client, clock=lambda: NOW)
        assert await worker.run_once()
        assert store.learning_scope()["backfill_state"] == "done"
        assert store.snapshot().contents == (MigrationLearningClient.CONTENT,)
        assert state_value(memory)[0].startswith("老师喜欢蓝色"), "自动学习不得自动清理 Memory V2"

        preview = await build_preview(
            style_path=cfg.style_abs_path, dialogue_path=cfg.dialogue_abs_path,
            memory_path=memory, keys=["preference"], from_seq=0,
            allow_remote=True, client=client,
        )
        assert preview["summary"] == {"import": 0, "reuse": 1, "candidate": 0}
        reused = preview["items"][0]
        assert reused["evidence"] and reused["evidence"][0]["seq"] == seq
        imported = apply_import(cfg, preview)
        assert imported["counts"] == {"imported": 1}
        assert len(store.list()) == 1 and store.snapshot().version == 1
        assert verify_batch(cfg, imported["batch_id"])["ok"]

        # 同一份复用证据在撤回后不应再授权清理旧状态。
        history.recall("m1")
        store.reconcile()
        assert not verify_batch(cfg, imported["batch_id"])["ok"]
        try:
            cleanup_batch(cfg, imported["batch_id"])
        except Exception as exc:
            assert "保留旧状态" in str(exc) or "授权来源" in str(exc)
        else:
            raise AssertionError("撤回来源后仍允许清理旧状态")
        assert state_value(memory)[0] == "老师喜欢蓝色，喜欢阿洛娜叫老师，不喜欢喝咖啡"
    finally:
        store.close()
        history.close()


async def reviews_and_manual_protection(root: Path):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        at = NOW - timedelta(days=3)
        t1 = history.append("s", "user", "以后在 QQ 上叫我老师。", at=at, method="message")
        history.append("s", "assistant", "好的，老师。", at=at + timedelta(seconds=1),
                       method="message")
        t2 = history.append("s", "user", "老师分享进展时，我会一起高兴。",
                            at=at + timedelta(days=1))
        history.append("s", "assistant", "嗯，我记住了。", at=at + timedelta(days=1, seconds=1))
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        try:
            store.initialize_learning_scope(history.high_water, history.changes,
                                            backfill_enabled=False, now=at.timestamp())
            store.publish(ChangeSet(
                0, 1, "隔离推断", (
                    Change("add", content="阿洛娜在 QQ 上称呼老师为老师。", source="inferred",
                           evidence=(EvidenceRef(history.db_id, t1, 1),)),
                    Change("add", content="老师分享进展时，阿洛娜会一起高兴。", source="inferred",
                           evidence=(EvidenceRef(history.db_id, t2, 1),)),
                ), automatic=True, synthetic=True,
            ))
            before = store.snapshot()
            before_list = store.list()
            before_evidence = {h: store.evidence(h, row["revision"])
                               for h, row in before_list.items()}

            class ReviewClient:
                async def complete(self, *, task, user, **kwargs):
                    payload = json.loads(user)
                    assert task == "style_revise"
                    assert {row["habit_id"] for row in payload["history"]} == {
                        row["id"] for row in payload["subjects"]
                    }
                    values = {
                        "base_version": payload["base_version"],
                        "reviews": [
                            {"id": 1, "revision": 1, "result": "keep", "refs": []},
                            {"id": 2, "revision": 1, "result": "no_opportunity", "refs": []},
                        ],
                        "changes": [], "links": [], "explicit_refs": [],
                    }
                    return StyleCallResult(StyleCallStatus.OK, call_id="review", value=values,
                                           content=json.dumps(values, ensure_ascii=False))

            revised = await revise_period(
                store, history, ReviewClient(), mode="weekly", period_key="review",
                start=None, end=None, high=history.high_water,
                change_id=store.status()["change_id"], finding_run_id=None,
            )
            assert revised["changed"] == 0
            assert store.status()["head"] == before.version
            assert store.snapshot() == before and store.list() == before_list
            assert {h: store.evidence(h, row["revision"]) for h, row in store.list().items()} == before_evidence
            results = [tuple(row) for row in store.db.execute(
                "SELECT habit_id,result FROM learning_reviews ORDER BY habit_id"
            )]
            assert results == [(1, "keep"), (2, "no_opportunity")]

            # 人工停用一条推断习惯后，旧证据不能通过自动发布换 ID 恢复。
            store.publish(ChangeSet(
                1, 1, "人工停用", (Change("disable", 1),), synthetic=True,
            ))
            assert store.list()[1]["status"] == "disabled"
            for bad in (
                Change("add", content="换 ID 的旧证据", source="inferred",
                       evidence=(EvidenceRef(history.db_id, t1, 1),)),
                Change("edit", 1, "原地恢复", source="inferred",
                       evidence=(EvidenceRef(history.db_id, t1, 1),)),
            ):
                try:
                    store.publish(ChangeSet(
                        store.status()["head"], 1, "自动旧材料", (bad,),
                        automatic=True, synthetic=True,
                    ))
                except Conflict:
                    pass
                else:
                    raise AssertionError("自动发布绕过了人工停用决定")
            # 真正的新老师原话不沿用旧证据，可以正常新增。
            newer = history.append("s", "user", "对了，以后 QQ 上也可以叫我先生。", at=NOW)
            allowed = store.publish(ChangeSet(
                store.status()["head"], 1, "新明示", (
                    Change("add", content="以后 QQ 上阿洛娜也会称呼老师为先生。",
                           source="explicit", explicit_seq=newer,
                           evidence=(EvidenceRef(history.db_id, newer, 1),)),
                ), automatic=True, synthetic=True,
            ))
            assert allowed == 3 and "先生" in store.snapshot().block
        finally:
            store.close()
    finally:
        history.close()


async def disabled_periods_and_service(root: Path):
    history = ConversationManager(persist_path=root / "dialogue.db")
    old_text = "关闭前排除的旧历史"
    off_a, off_b = "关闭期间的消息甲", "关闭期间的消息乙"
    history.append("s", "user", old_text, at=NOW - timedelta(days=2))
    cfg = SimpleNamespace(
        style=StyleConfig(enabled=False, backfill_enabled=True),
        style_abs_path=root / "style.db", dialogue_abs_path=root / "dialogue.db",
        napcat=SimpleNamespace(user_qq_id=""),
    )
    try:
        first = StyleService.open(cfg, history, auto_create=True)
        try:
            assert first.store is not None
            assert first.store.learning_scope()["backfill_state"] == "skipped_by_user"
            assert first.store.learning_scope()["started_high"] == 1
        finally:
            first.close()
        history.append("s", "user", off_a, at=NOW - timedelta(days=1))
        second = StyleService.open(cfg, history)
        try:
            history.append("s", "user", off_b, at=NOW)
            assert second.store.feedback_progress()["disabled_from_seq"] == 2
            assert second.store.feedback_progress()["disabled_open"] == 1
        finally:
            second.close()

        cfg.style = StyleConfig(
            enabled=True, backfill_enabled=True, thinking=False,
            base_url="https://style.test", api_key="fixture", model="fixture",
        )
        client = MigrationLearningClient()
        service = StyleService.open(cfg, history)

        async def complete(self, **kwargs):
            return await client.complete(**kwargs)

        with patch("app.style.client.StyleClient.complete", new=complete):
            try:
                await service.start()
                # 再次启用时必须先闭合关闭区间，关闭期间的新消息不能补学。
                assert service.store.feedback_progress()["disabled_open"] == 0
                ranges = service.store.learning_exclusion_ranges()
                assert (1, 3) in ranges
                fresh = history.append(
                    "s", "user", MigrationLearningClient.QUOTE, at=NOW,
                    method="message", qq_parts=[{"message_id": "fresh", "text": MigrationLearningClient.QUOTE}],
                )
                for _ in range(100):
                    if service.store.snapshot().version >= 1:
                        break
                    await asyncio.sleep(0.02)
                assert service.store.snapshot().contents == (MigrationLearningClient.CONTENT,)
                contents = [
                    json.dumps(payload, ensure_ascii=False) for _task, payload in client.calls
                ]
                assert contents
                assert all(old_text not in text and off_a not in text and off_b not in text
                           for text in contents), "关闭前或关闭期间文本进入自动学习请求"
                feedback = service.store.db.execute(
                    "SELECT state FROM feedback_inputs WHERE seq IN (1,2,3) ORDER BY seq"
                ).fetchall()
                assert all(row["state"] in {"skipped", "done"} and row["state"] == "skipped"
                           for row in feedback)
                assert service.store.db.execute(
                    "SELECT state FROM feedback_inputs WHERE seq=?", (fresh,)
                ).fetchone()["state"] == "done"
            finally:
                await service.stop()
                service.close()
    finally:
        history.close()


async def reset_forbids_old_evidence(root: Path):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        try:
            store.initialize_learning_scope(0, 0, backfill_enabled=True, now=NOW.timestamp())
            old_text = "重置前旧称呼阿洛娜姐姐"
            old = history.append("s", "user", old_text, at=NOW - timedelta(days=2))
            history.append("s", "assistant", "好的。", at=NOW - timedelta(days=2, seconds=-1))
            store.publish(ChangeSet(
                0, 1, "重置前习惯", (
                    Change("add", content=old_text, source="explicit", explicit_seq=old,
                           evidence=(EvidenceRef(history.db_id, old, 1),)),
                ), automatic=True, synthetic=True,
            ))
            store.ensure_learning_run(
                kind="daily", period_key="2027-01-01", high=history.high_water,
                change_id=store.status()["change_id"], prompt_version="test",
            )
            assert store.snapshot().contents == (old_text,)
            preview = store.status()
            store.reset(preview)
            assert store.snapshot().version == 0 and not store.list()
            assert not store.learning_scope() and not store.learning_runs_for()
            assert len(history.entries()) == 2, "重置 Style 不能删除原始对话"
            fresh_text = "重置后的普通新消息，今天天气不错。"
            fresh = history.append("s", "user", fresh_text, at=NOW, method="message",
                                   qq_parts=[{"message_id": "fresh", "text": fresh_text}])
            assert fresh == 3
            store.initialize_learning_scope(
                history.high_water, history.changes, backfill_enabled=True, now=NOW.timestamp(),
            )
            client = MigrationLearningClient()
            assert await StyleLearner(store, history, SETTINGS, client=client).run_until_idle() <= 1
            worker = StyleLongTermWorker(store, history, SETTINGS, client=client, clock=lambda: NOW)
            assert await worker.run_once()
            assert store.snapshot().version == 0 and not store.list()
            sent = [json.dumps(payload, ensure_ascii=False) for _task, payload in client.calls]
            assert sent and all(old_text not in text for text in sent)
            assert any(fresh_text in text for text in sent)
            assert store.learning_scope()["started_high"] == 3
            assert store.learning_scope()["reset_after_seq"] == 2
        finally:
            store.close()
    finally:
        history.close()


async def clear_session_keeps_learning(root: Path):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        try:
            store.initialize_learning_scope(0, 0, backfill_enabled=True, now=NOW.timestamp())
            at = NOW - timedelta(days=1)
            first = history.append("s", "user", MigrationLearningClient.QUOTE, at=at)
            history.append("s", "assistant", "好的，老师。", at=at + timedelta(seconds=1))
            old_epoch, high_before = history.epoch, history.high_water
            history.clear()
            assert history.epoch != old_epoch and history.high_water == high_before
            assert len(history.entries()) == 2
            client = MigrationLearningClient()
            await StyleLearner(store, history, SETTINGS, client=client).run_until_idle()
            worker = StyleLongTermWorker(store, history, SETTINGS, client=client, clock=lambda: NOW)
            assert await worker.run_once()
            assert store.learning_scope()["backfill_state"] == "done"
            assert MigrationLearningClient.CONTENT in store.snapshot().contents
            assert store.snapshot().version >= 1
        finally:
            store.close()
    finally:
        history.close()


def maintenance_commands(root: Path):
    data = root / "data" / "memory"
    data.mkdir(parents=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    (root / "config.yaml").write_text(json.dumps({
        "server": {"port": port},
        "planner": {"base_url": "https://planner.test", "api_key": "fixture", "model": "planner"},
        "memory_v2": {"extractor": {
            "base_url": "https://memory.test", "api_key": "fixture", "model": "memory",
        }},
    }), encoding="utf8")
    dialogue = data / "dialogue.db"
    style = data / "style.db"
    history = ConversationManager(persist_path=dialogue)
    try:
        store = StyleStore(style, dialogue, create=True)
        try:
            store.initialize_learning_scope(0, 0, backfill_enabled=False)
            run = store.ensure_learning_run(
                kind="daily", period_key="2027-01-01", high=0, change_id=0,
                prompt_version="fixture",
            )
            job = store.create_learning_job(run["id"], kind="observe", dedupe="fixture-failed")
            assert store.start_learning_job(job["id"])
            store.fail_learning_job(job["id"], "fixture_failure")
            job_id = int(job["id"])
        finally:
            store.close()
    finally:
        history.close()

    env = dict(os.environ, ARONA_BACKEND_DIR=str(root), PYTHONUTF8="1")

    def cli(*args, ok=True):
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts" / "maintain_style.py"), *args],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf8", timeout=30,
        )
        assert (proc.returncode == 0) == ok, (args, proc.stdout, proc.stderr)
        return proc.stdout

    assert "learning" in cli("status")
    failed = cli("jobs", "--failed")
    assert "fixture_failure" in failed
    cli("retry", str(job_id))
    with closing(StyleStore(style, dialogue)) as store:
        assert store.learning_jobs(failed_only=True)[0]["state"] == "failed"
    cli("retry", str(job_id), "--apply")
    with closing(StyleStore(style, dialogue)) as store:
        job = next(row for row in store.learning_jobs() if row["id"] == job_id)
        assert job["state"] == "pending" and job["error"] is None
    cli("pause", "--apply")
    with closing(StyleStore(style, dialogue)) as store:
        assert store.status()["paused"] == 1
    cli("resume", "--apply")
    with closing(StyleStore(style, dialogue)) as store:
        assert store.status()["paused"] == 0


async def main():
    root = make_root("b1")
    await migration_then_backfill(root / "migration-first")
    await backfill_then_migration(root / "backfill-first")
    await reviews_and_manual_protection(make_root("b5"))
    await disabled_periods_and_service(make_root("b2"))
    await reset_forbids_old_evidence(make_root("b6"))
    await clear_session_keeps_learning(make_root("b6-clear"))
    maintenance_commands(make_root("b7"))
    print("回填与迁移、无关条目与主题、人工停用、关闭区间、重置与维护命令通过")


if __name__ == "__main__":
    asyncio.run(main())
