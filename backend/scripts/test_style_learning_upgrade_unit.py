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

"""第四阶段 Style 升级和首次学习范围的离线契约。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime

from style_fixtures import directory
from app.conversation import ConversationManager
from app.style.schema import V1_SCHEMA, V2_SCHEMA, V3_SCHEMA, V4_SCHEMA, VERSION
from app.style.store import Conflict, StyleStore


def make_old_store(root, schema):
    root.mkdir(parents=True, exist_ok=True)
    history = ConversationManager(persist_path=root / "dialogue.db")
    path = root / "style.db"
    teacher = str(uuid.uuid4())
    with closing(sqlite3.connect(path)) as db:
        db.executescript(schema)
        db.execute(
            "INSERT INTO style_meta(singleton,db_id,teacher_id,head,generation,change_id,verified_high) "
            "VALUES(1,?,?,0,1,0,0)",
            (history.db_id, teacher),
        )
        db.commit()
    (root / "style-owner.json").write_text(
        json.dumps({"teacher_id": teacher, "account": "", "generation": 1}), encoding="utf8"
    )
    return history, path


def test_upgrade(root):
    history, path = make_old_store(root / "upgrade", V1_SCHEMA)
    try:
        with closing(StyleStore(path, history.persist_path)) as store:
            assert store.db.execute("PRAGMA user_version").fetchone()[0] == VERSION == 6
            tables = {
                row[0] for row in store.db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            assert {"learning_scope", "learning_runs", "observations", "learning_refs"} <= tables
            backups = list((path.parent / "style-backups").glob("style-v1-*.db"))
            assert len(backups) == 1
            with closing(sqlite3.connect(backups[0])) as backup:
                assert backup.execute("PRAGMA user_version").fetchone()[0] == 1
    finally:
        history.close()


def test_v3_segment_upgrade(root):
    history, path = make_old_store(root / "segments", V3_SCHEMA)
    try:
        seq = history.append("s", "user", "旧周期的原文", at=datetime(2026, 12, 1, 12))
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(
                "INSERT INTO learning_scope(generation,db_id,teacher_id,created,started_at,started_high,"
                "started_change,live_after_seq,reset_after_seq,backfill_enabled,backfill_state,updated) "
                "SELECT generation,db_id,teacher_id,0,0,0,0,0,0,0,'skipped_by_user',0 FROM style_meta"
            )
            db.execute(
                "INSERT INTO learning_runs(id,generation,kind,period_key,edition,high,change_id,"
                "prompt_version,state,created,updated) VALUES('old',1,'monthly_review','2026-12-01',1,?,0,'v1','done',0,0)",
                (seq,),
            )
            db.execute(
                "INSERT INTO learning_segments(id,generation,stream,run_id,epoch,start_seq,end_seq,state,created,updated) "
                "VALUES('old-segment',1,'monthly_review','old',0,?,?,'done',0,0)",
                (seq, seq),
            )
            db.execute(
                "INSERT INTO observations(id,generation,run_id,segment_id,status,payload,created) "
                "VALUES('old-observation',1,'old','old-segment','valid','{}',0)"
            )
            db.commit()
        with closing(StyleStore(path, history.persist_path)) as store:
            [saved] = store.learning_objects("observations", run_id="old")
            assert saved["segment_id"] == "old-segment"
            run = store.ensure_learning_run(kind="monthly_review", period_key="2027-01-01",
                                            high=seq, change_id=history.changes)
            [segment] = store.discover_learning_page(run["id"], stream="monthly_review", after_seq=0, high=seq)["segments"]
            assert store.learning_segment(segment["id"])["run_id"] == run["id"]
            assert store.db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert store.db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        [backup_path] = (path.parent / "style-backups").glob("style-v3-*.db")
        with closing(sqlite3.connect(backup_path)) as backup:
            assert backup.execute("PRAGMA user_version").fetchone()[0] == 3
    finally:
        history.close()


def test_v2_and_stale_v4(root):
    history, path = make_old_store(root / "v2", V2_SCHEMA)
    with closing(history):
        with closing(sqlite3.connect(path)) as db:
            db.execute("INSERT INTO feedback_progress(singleton,updated) VALUES(1,0)")
            db.commit()
        with closing(StyleStore(path, history.persist_path)) as store:
            assert store.db.execute("PRAGMA user_version").fetchone()[0] == VERSION
            assert store.snapshot().version == 0
        [backup_path] = (path.parent / "style-backups").glob("style-v2-*.db")
        with closing(sqlite3.connect(backup_path)) as backup:
            assert backup.execute("PRAGMA user_version").fetchone()[0] == 2

    history, path = make_old_store(root / "stale-v4", V4_SCHEMA)
    with closing(history):
        owner = path.with_name("style-owner.json")
        binding = json.loads(owner.read_text(encoding="utf8"))
        owner.write_text(json.dumps(dict(binding, generation=2)), encoding="utf8")
        try:
            with closing(StyleStore(path, history.persist_path)):
                raise AssertionError("旧备份不得跨越重置代次")
        except Conflict:
            pass
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert not (path.parent / "style-backups").exists()


def test_scope_and_backfill_boundary(root):
    history = ConversationManager(persist_path=root / "scope" / "dialogue.db")
    try:
        style = StyleStore(root / "scope" / "style.db", history.persist_path, create=True)
        try:
            first = history.append("s", "user", "历史里的称呼", at=datetime(2026, 12, 1))
            high = history.high_water
            scope = style.initialize_learning_scope(high, history.changes, backfill_enabled=True)
            assert scope["started_high"] == high and scope["backfill_state"] == "pending"
            again = style.initialize_learning_scope(high + 10, history.changes, backfill_enabled=False)
            assert again["started_high"] == high
            assert bool(again["backfill_enabled"]) is True

            more, added = style.discover_backfill_feedback(limit=20)
            assert not more and added == 1
            row = style.db.execute(
                "SELECT state,reason FROM feedback_inputs WHERE seq=?", (first,)
            ).fetchone()
            assert tuple(row) == ("pending", "backfill")
            progress = style.learning_progress("feedback_backfill")
            assert progress["target_high"] == high and progress["discovered_seq"] == high
            assert style.learning_progress("backfill")["discovered_seq"] == 0
        finally:
            style.close()
    finally:
        history.close()


def main():
    root = directory() / "style_learning_upgrade"
    test_upgrade(root)
    test_v3_segment_upgrade(root)
    test_v2_and_stale_v4(root)
    test_scope_and_backfill_boundary(root)
    print("Style 升级、分段引用、首次范围和回填边界通过")


if __name__ == "__main__":
    main()

