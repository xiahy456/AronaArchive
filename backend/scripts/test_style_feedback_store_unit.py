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

"""验证 Style v1 升级、反馈队列进度、缺口与人工决定保护。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing

from style_fixtures import directory, seed
from app.conversation import ConversationManager
from app.style.schema import (
    APPLICATION_ID, Change, ChangeSet, EvidenceRef, V1_SCHEMA, VERSION,
)
from app.style.store import Conflict, StyleStore


def upgrade_v1(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        path = history.persist_path.with_name("style.db")
        teacher = str(uuid.uuid4())
        with closing(sqlite3.connect(path)) as db:
            db.executescript(V1_SCHEMA)
            db.execute(
                "INSERT INTO style_meta(singleton,db_id,teacher_id,head,generation,change_id,verified_high) "
                "VALUES(1,?,?,1,1,0,0)",
                (history.db_id, teacher),
            )
            db.execute(
                "INSERT INTO publications(version,parent,created,actor,reason,high,operation_id,count) "
                "VALUES(1,0,1,'manual','旧手写',0,NULL,1)"
            )
            db.execute("INSERT INTO habits(id,created) VALUES(1,1)")
            db.execute(
                "INSERT INTO habit_revisions VALUES(1,1,1,'旧手写习惯','manual','active',0,0,NULL)"
            )
            db.execute("INSERT INTO publication_items VALUES(1,1,1)")
            db.commit()
        (root / "style-owner.json").write_text(
            json.dumps({"teacher_id": teacher, "account": "", "generation": 1}), encoding="utf8"
        )
        with closing(StyleStore(path, history.persist_path)) as store:
            assert store.db.execute("PRAGMA user_version").fetchone()[0] == VERSION == 6
            assert store.snapshot().contents == ("旧手写习惯",)
            assert store.db.execute("SELECT count(*) FROM feedback_progress").fetchone()[0] == 1
            assert store.db.execute("SELECT count(*) FROM learning_progress").fetchone()[0] == 0
            backups = list((root / "style-backups").glob("style-v1-*.db"))
            assert len(backups) == 1
            with closing(sqlite3.connect(backups[0])) as old:
                assert old.execute("PRAGMA user_version").fetchone()[0] == 1
            assert store.feedback_status()["live_after_seq"] is None
    finally:
        history.close()


def queue_and_gap(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        store = seed(history, ())
        try:
            store.initialize_live_start(history.high_water)
            seq1 = history.append("s", "user", "以后叫我老师", method="direct")
            seq2 = history.append("s", "user", "以后在 QQ 上叫我老师", method="direct")
            seq3 = history.append("s", "assistant", "好的", method="direct")
            high = history.high_water
            more, added = store.discover_feedback(high)
            assert not more and added == 3
            assert store.queue_feedback_jobs(high) == 1
            job = store.claim_feedback_job()
            assert job and job["seqs"] == [seq1, seq2]
            store.fail_feedback_job(job["id"], "timeout", now=0)
            status = store.feedback_status()
            assert status["completed_seq"] == 0 and status["pending"] == 2 and status["failed"] == 1
            # 失败缺口保留，但不能挡住后续不同批次完成。
            seq4 = history.append("s", "user", "以后少用感叹号", method="direct")
            more, added = store.discover_feedback(history.high_water)
            assert added == 1
            assert store.queue_feedback_jobs(history.high_water) == 1
            with store._transaction(True):
                store.db.execute("UPDATE feedback_jobs SET state='dead' WHERE id=?", (job["id"],))
            job2 = store.claim_feedback_job(now=10**12 + 10)
            assert job2 and job2["seqs"] == [seq4]
            store.complete_feedback_noop(job2["id"], "no_change")
            status = store.feedback_status()
            assert status["completed_seq"] == 0 and status["pending"] == 2
            # 旧批人工重试成功后连续进度跨过全部已完成行。
            with store._transaction(True):
                store.db.execute("UPDATE feedback_jobs SET state='pending',attempts=0,next_attempt=0 WHERE id=?", (job["id"],))
            retry = store.claim_feedback_job(now=10**12 + 20)
            store.complete_feedback_noop(retry["id"], "no_change")
            assert store.feedback_status()["completed_seq"] == history.high_water
        finally:
            store.close()
    finally:
        history.close()


def decision_high(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        seq = history.append("s", "user", "以后叫我老师", method="direct")
        store = seed(history, ())
        try:
            ref = EvidenceRef(history.db_id, seq, 1)
            store.publish(
                ChangeSet(0, 1, "自动明确反馈", (Change("add", content="称呼老师", source="explicit", evidence=(ref,)),),
                          automatic=True, operation_id="fb:1:1", decision_high=seq)
            )
            # 同一来源的迟到任务不能重新建习惯。
            try:
                store.publish(
                    ChangeSet(1, 1, "重复", (Change("add", content="再次称呼老师", source="explicit", evidence=(ref,)),),
                              automatic=True, operation_id="fb:1:2", decision_high=seq)
                )
            except Conflict:
                pass
            else:
                raise AssertionError("同证据换 ID 应被人工/明确决定保护拒绝")
            later = history.append("s", "user", "以后不用这么叫了", method="direct")
            later_ref = EvidenceRef(history.db_id, later, 1)
            store.publish(
                ChangeSet(1, 1, "明确撤销", (Change("disable", 1, source="explicit", evidence=(later_ref,)),),
                          automatic=True, operation_id="fb:1:3", decision_high=later)
            )
            assert not store.snapshot().contents
            # 撤销后的旧习惯不能再恢复，即使旧证据仍存在。
            try:
                store.restore(1, base_version=2, generation=1, reviewed_high=later, reason="旧版")
            except Conflict:
                pass
            else:
                raise AssertionError("明确撤销后不应允许整版恢复")
        finally:
            store.close()
    finally:
        history.close()


def main():
    root = directory() / "feedback_store"
    upgrade_v1(root / "upgrade")
    queue_and_gap(root / "queue")
    decision_high(root / "decision")
    print("Style v1 升级、反馈队列缺口和明确决定保护通过")


if __name__ == "__main__":
    main()
