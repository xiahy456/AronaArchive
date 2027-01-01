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

"""只读对话库，独立提交习惯版本。对话失效通知可在重启后重新消费。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from ..dialogue_store import change_page, dialogue_boundary, inspect_db, read_entries
from ..logging_utils import log_style_event
from .anchor_store import AnchorConflict, AnchorStore, create_catalog
from .inject import validate_content
from .schema import (
    APPLICATION_ID,
    SCHEMA,
    V1_SCHEMA,
    V2_SCHEMA,
    V2_STATEMENTS,
    V3_SCHEMA,
    V3_STATEMENTS,
    V4_SCHEMA,
    V4_STATEMENTS,
    V5_SCHEMA,
    V6_STATEMENTS,
    VERSION,
    Change,
    ChangeSet,
    PlannerSnapshot,
    StyleSnapshot,
)


class Conflict(ValueError):
    """调用者必须重新取得版本或核对资料。"""


def _connect(path, mode):
    db = sqlite3.connect(
        path.resolve().as_uri() + f"?mode={mode}",
        uri=True,
        timeout=1,
        check_same_thread=False,
        isolation_level=None,
    )
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


class StyleStore:
    def __init__(self, path: Path, dialogue: Path, *, account="", create=False, db_id=None):
        self.path = path
        self.owner = path.with_name("style-owner.json")
        self.account = account
        self.lock = threading.RLock()
        self._source_reserved = False
        self._last = None
        self._anchor_owner_dirty = False
        self.history = _connect(dialogue, "ro")
        try:
            self.history.execute("BEGIN")
            meta = inspect_db(self.history)
            self.db_id, high, cursor = dialogue_boundary(self.history)
            self.history.commit()
            if self.db_id != meta["db_id"] or db_id and db_id != self.db_id:
                raise Conflict("对话库标识不一致")
            if create:
                self._create(high, cursor)
            self.teacher_id, self.generation = self._identity()
            self.db = _connect(path, "rw")
            self.db.execute("PRAGMA secure_delete=ON")
            self.db.execute("PRAGMA synchronous=FULL")
            self.files = [(p, p.stat().st_ino) for p in (path, dialogue)]
            self.anchors = AnchorStore(self)
            self._upgrade_schema()
            self._check_schema()
            with self._transaction() as current:
                meta = current
            if meta["generation"] < self.generation:
                raise Conflict("Style 库早于最近一次重置，请核对备份")
            try:
                self._sync_anchor_owner()
            except (AnchorConflict, OSError):
                # 习惯仍可独立验真；锚定入口会拒绝无可信标记的资料。
                pass
        except BaseException:
            self.close()
            raise

    def _create(self, high, cursor):
        if self.path.exists():
            raise FileExistsError("Style 资料已经存在或正在创建")
        if any(
            p.exists()
            for p in (self.owner, Path(str(self.path) + "-wal"), Path(str(self.path) + "-shm"))
        ):
            if self.path.exists():
                raise FileExistsError("Style 资料已经存在或正在创建")
            raise Conflict("已有资料或残留文件，不能重新初始化")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        teacher = str(uuid.uuid4())
        self.path.touch(exist_ok=False)
        with closing(_connect(self.path, "rw")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("BEGIN IMMEDIATE;" + SCHEMA)
            db.execute(
                "INSERT INTO style_meta(singleton,db_id,teacher_id,change_id,verified_high) VALUES(1,?,?,?,?)",
                (self.db_id, teacher, cursor, high),
            )
            db.execute(
                "INSERT INTO feedback_progress(singleton,updated) VALUES(1,?)", (time.time(),)
            )
            create_catalog(db, self.db_id, teacher)
            db.commit()
        with self.owner.open("x", encoding="utf-8") as handle:
            json.dump(dict(teacher_id=teacher, account=self.account, generation=1), handle)
            handle.flush()
            os.fsync(handle.fileno())
        log_style_event("init", progress=cursor)

    def _owner_data(self):
        data = json.loads(self.owner.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("account") != self.account:
            raise Conflict("老师账号绑定变化，请核对资料目录")
        generation = data.get("generation")
        if type(generation) is not int or generation < 1:
            raise Conflict("缺少有效的资料重置标记")
        return data

    def _identity(self):
        data = self._owner_data()
        return str(uuid.UUID(str(data.get("teacher_id")))), data["generation"]

    def _write_owner(self, data):
        temp = self.owner.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            with temp.open("x", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            temp.replace(self.owner)
        finally:
            temp.unlink(missing_ok=True)

    def _sync_anchor_owner(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                m = self._meta()
                self.anchors.sync_owner(m["generation"])
                self.db.commit()
                self.generation = m["generation"]
                self._anchor_owner_dirty = False
            except BaseException:
                self.db.rollback()
                raise

    def _resume_anchor_sync(self):
        with self.lock:
            if self.db.in_transaction:
                return
            pending = self.db.execute("SELECT owner_from FROM anchor_meta WHERE singleton=1").fetchone()
            if pending and pending[0] is not None:
                self._sync_anchor_owner()

    def _check_schema(self):
        sql = "SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        with closing(sqlite3.connect(":memory:")) as expected:
            expected.executescript(SCHEMA)
            if (
                self.db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
                or self.db.execute("PRAGMA user_version").fetchone()[0] != VERSION
                or dict(self.db.execute(sql)) != dict(expected.execute(sql))
                or self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or self.db.execute("PRAGMA foreign_key_check").fetchone()
            ):
                raise Conflict("Style 库结构、版本或完整性异常")

    def _schema_sql(self, schema):
        with closing(sqlite3.connect(":memory:")) as expected:
            expected.executescript(schema)
            return dict(expected.execute("SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))

    def _validated_backup(self, suffix: str, *, source=None):
        backup_dir = self.path.parent / "style-backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / f"{self.path.stem}-{suffix}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.db"
        src = self.db if source is None else source
        checks = ("PRAGMA application_id", "PRAGMA user_version", "SELECT * FROM style_meta",
                  "SELECT count(*) FROM publications")
        with closing(sqlite3.connect(backup_path)) as dst:
            src.backup(dst)
            if (dst.execute("PRAGMA quick_check").fetchone()[0] != "ok" or dst.execute("PRAGMA foreign_key_check").fetchone()
                    or any(tuple(src.execute(sql).fetchone()) != tuple(dst.execute(sql).fetchone()) for sql in checks)):
                raise Conflict("Style 备份校验失败，未升级")
        if source is not None:
            with backup_path.with_suffix(".owner.json").open("xb") as handle:
                handle.write(self.owner.read_bytes())
                handle.flush()
                os.fsync(handle.fileno())
        return backup_path

    def _validate_upgrade_source(self, expected_schema: str, *, expected_version: int):
        actual_sql = dict(
            self.db.execute("SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")
        )
        expected_sql = self._schema_sql(expected_schema)
        meta = self.db.execute("SELECT * FROM style_meta WHERE singleton=1").fetchone()
        db_id, high, cursor = dialogue_boundary(self.history)
        if (
            actual_sql != expected_sql
            or meta is None
            or meta["db_id"] != self.db_id
            or meta["teacher_id"] != self.teacher_id
            or meta["generation"] != self.generation
            or "anchor_floor" in self._owner_data()
            or db_id != self.db_id or high < max(meta["verified_high"], meta["reset_after_seq"])
            or cursor < meta["change_id"]
            or meta["head"] != self.db.execute("SELECT coalesce(max(version),0) FROM publications").fetchone()[0]
            or self.db.execute("PRAGMA user_version").fetchone()[0] != expected_version
            or self.db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
            or self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
            or self.db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise Conflict("旧版 Style 库不完整或绑定不一致，未升级")

    def _upgrade_schema(self):
        """只升级经过严格验真的旧库，任何失败保持原库。"""
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version == VERSION:
            return
        app_id = self.db.execute("PRAGMA application_id").fetchone()[0]
        if app_id != APPLICATION_ID or version not in (1, 2, 3, 4, 5):
            raise Conflict("Style 库结构、版本或完整性异常")
        expected_schema = {1: V1_SCHEMA, 2: V2_SCHEMA, 3: V3_SCHEMA, 4: V4_SCHEMA, 5: V5_SCHEMA}[version]
        # 重建被 observations 引用的分段表。提交前检查完整的表结构及外键。
        self.db.execute("PRAGMA foreign_keys=OFF")
        try:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("PRAGMA user_version").fetchone()[0] == VERSION:
                # 并发打开时另一连接可能已经完成升级，不再次重放旧版迁移。
                self._check_schema()
                self.db.commit()
                return
            self._validate_upgrade_source(expected_schema, expected_version=version)
            # 由独立读连接备份写事务尚未修改的旧库，避免备份 API 等待本连接的写事务。
            backup_db = _connect(self.path, "ro")
            try:
                self._validated_backup(f"v{version}", source=backup_db)
            finally:
                backup_db.close()
            statements = (
                *(V2_STATEMENTS if version == 1 else ()),
                *(V3_STATEMENTS if version < 3 else ()),
                *(V4_STATEMENTS if version < 4 else ()),
            )
            for statement in statements:
                self.db.execute(statement)
            if version == 1:
                self.db.execute(
                    "INSERT INTO feedback_progress(singleton,discovered_seq,completed_seq,updated) VALUES(1,0,0,?)",
                    (time.time(),),
                )
            for statement in V6_STATEMENTS:
                self.db.execute(statement)
            create_catalog(self.db, self.db_id, self.teacher_id)
            if version < 5:
                self._upgrade_cleanup_dependencies()
            self.db.execute(f"PRAGMA user_version={VERSION}")
            self._check_schema()
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self.db.execute("PRAGMA foreign_keys=ON")
        log_style_event("upgrade", version=VERSION)

    def _upgrade_cleanup_dependencies(self):
        """旧库没有逐变更 context 映射：把同次修订的输入登记为保守删除依赖，不作支持证据。"""
        db = self.db
        changed = db.execute(
            """SELECT i.habit_id,i.revision,r.generation,r.period_key,r.high,p.created
               FROM publications p JOIN learning_runs r ON p.operation_id='lt:'||r.id
               JOIN publication_items i USING(version)
               LEFT JOIN publication_items old ON old.version=p.parent AND old.habit_id=i.habit_id
               WHERE old.revision IS NOT i.revision ORDER BY p.version,i.habit_id"""
        ).fetchall()
        for row in changed:
            generation = row["generation"]
            mode, _, key = row["period_key"].partition(":")
            object_id = f"{row['habit_id']}:{row['revision']}"
            db.execute(
                """WITH inputs(type,id) AS (
                   SELECT 'finding',f.id FROM learning_findings f JOIN learning_runs r ON f.run_id=r.id
                   WHERE r.generation=? AND r.kind='induce' AND r.period_key=?
                   UNION ALL SELECT 'observation',o.id FROM observations o JOIN learning_runs r ON o.run_id=r.id
                   WHERE ?='monthly' AND r.generation=? AND r.kind='monthly_review' AND r.period_key=?)
                   INSERT OR IGNORE INTO learning_refs
                   SELECT lower(hex(randomblob(16))),l.generation,'habit',?,l.seq,l.source_revision,l.part_index,
                          'legacy_input',NULL,0,0,l.invalid FROM learning_refs l
                   WHERE l.generation=? AND l.object_type IN ('observation','finding') AND l.seq<=?
                     AND ((l.object_type,l.object_id) IN (SELECT type,id FROM inputs) OR
                          (NOT EXISTS (SELECT 1 FROM inputs) AND l.object_id IN (
                             SELECT id FROM observations WHERE created<=? UNION ALL
                             SELECT id FROM learning_findings WHERE created<=?)))""",
                (generation, row["period_key"], mode, generation, key, object_id, generation,
                 row["high"], row["created"], row["created"]),
            )
        # 停用保存的是前一版正文。老的停用/合并记录也要继承其删除依赖。
        for row in db.execute("""SELECT h.habit_id,h.revision,old.revision AS previous FROM habit_revisions h
                JOIN habit_revisions old ON old.habit_id=h.habit_id AND old.revision=h.revision-1
                WHERE h.status='disabled' AND h.content=old.content ORDER BY h.habit_id,h.revision""").fetchall():
            self._inherit_source_links(row["habit_id"], row["previous"], row["revision"])
        # 旧观察消费者可能在正文与引用的两次提交之间退出。未完成页的
        # 半成品不再参与取材；保留段、输入、任务及游标，重启仍能重做该页。
        for table, object_type, job_kind, segment_match in (
            ("observations", "observation", "observe", "AND json_extract(j.payload,'$.segment_id') IS o.segment_id"),
            ("learning_findings", "finding", "induce", ""),
        ):
            unfinished = db.execute(f"""SELECT o.id FROM {table} o WHERE o.invalid IS NULL AND EXISTS (
                SELECT 1 FROM learning_jobs j WHERE j.run_id=o.run_id AND j.kind=? AND j.state<>'done'
                {segment_match})""", (job_kind,)).fetchall()
            for (object_id,) in unfinished:
                db.execute("DELETE FROM learning_refs WHERE object_type=? AND object_id=?", (object_type, object_id))
                db.execute(f"DELETE FROM {table} WHERE id=?", (object_id,))
        db.execute("UPDATE feedback_candidates SET use_summary='',evidence='[]' WHERE status='invalid'")
        db.execute("UPDATE cleanup_pending SET state='done' WHERE object_type='habit' AND state='pending'")
        # 已经消费过的删除也须作用于刚补登记的依赖；原有失效标记仍然有效。
        dependencies = db.execute("""SELECT habit_id,revision,invalid FROM feedback_links WHERE invalid IS NOT NULL
            UNION SELECT CAST(substr(object_id,1,instr(object_id,':')-1) AS INTEGER),
                         CAST(substr(object_id,instr(object_id,':')+1) AS INTEGER),invalid
            FROM learning_refs WHERE object_type='habit' AND invalid IS NOT NULL""").fetchall()
        changed = False
        for habit, rev, reason in dependencies:
            changed |= self._invalidate_revision(habit, rev, reason)
        meta = self._meta()
        if changed:
            self._commit(meta, self._items(meta["head"]), meta["verified_high"], "system", "旧资料删除依据对账", invalidate=True)
        if meta["change_id"]:
            # 旧版本可能在变更已经消费后才保存了迟到的候选/观察。重放原库的
            # 变更记录，而非读取原文或备份；游标和清理结果在升级事务内一同提交。
            db.execute("UPDATE style_meta SET change_id=0")
            self._reconcile_changes(meta["change_id"])

    def close(self):
        with self.lock:
            self._last = None
            if hasattr(self, "db"):
                self.db.close()
            self.history.close()

    def checkpoint(self):
        with self.lock:
            if not self.db.in_transaction:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _meta(self):
        m = self.db.execute("SELECT * FROM style_meta WHERE singleton=1").fetchone()
        if not m or m["db_id"] != self.db_id or m["teacher_id"] != self.teacher_id:
            raise Conflict("Style 与当前老师或对话库不匹配")
        if m["head"] != self.db.execute("SELECT coalesce(max(version),0) FROM publications").fetchone()[0]:
            raise Conflict("发布指针异常")
        return dict(m)

    def _boundary(self, m):
        if any(path.stat().st_ino != inode for path, inode in self.files):
            raise Conflict("运行期间发生了数据库替换，请重启核对")
        db_id, high, cursor = dialogue_boundary(self.history)
        if (
            db_id != self.db_id
            or high < max(m["verified_high"], m["reset_after_seq"])
            or cursor < m["change_id"]
            or self._identity() != (self.teacher_id, m["generation"])
        ):
            raise Conflict("资料身份或对话库进度异常")
        return high, cursor

    @contextmanager
    def _reserve_sources(self):
        """只在短提交期间占用对话库的 SQLite 写锁，不修改对话，也不跨模型调用。"""
        with self.lock:
            if self._source_reserved:
                yield
                return
            # WAL 读事务允许另一连接在最后一次证据核对与 Style COMMIT 之间撤回。
            # 取材继续用原来的只读连接；这里使用不建库的 rw 连接，仅保留写槽。
            with closing(_connect(self.files[1][0], "rw")) as guard:
                guard.execute("BEGIN IMMEDIATE")
                guard.execute("PRAGMA query_only=ON")
                self._source_reserved = True
                try:
                    yield
                finally:
                    self._source_reserved = False
                    guard.rollback()

    @contextmanager
    def _transaction(self, write=False):
        with self.lock:
            if self.db.in_transaction:
                # publish 的提交钩子与维护方法可能嵌套；内层用保存点保持原子性。
                if not write:
                    yield self._meta()
                    return
                savepoint = f"style_{uuid.uuid4().hex[:12]}"
                self.db.execute(f"SAVEPOINT {savepoint}")
                try:
                    yield self._meta()
                    self.db.execute(f"RELEASE {savepoint}")
                except BaseException:
                    # SQLITE_FULL 等错误可能已让 SQLite 回滚了整个外层事务。
                    if self.db.in_transaction:
                        self.db.execute(f"ROLLBACK TO {savepoint}")
                        self.db.execute(f"RELEASE {savepoint}")
                    raise
                return
            self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            self._anchor_owner_dirty = False
            try:
                yield self._meta()
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
            if self._anchor_owner_dirty:
                try:
                    self._sync_anchor_owner()
                finally:
                    self._anchor_owner_dirty = False

    def _items(self, version):
        if not version:
            return {}
        pub = self.db.execute("SELECT count FROM publications WHERE version=?", (version,)).fetchone()
        if not pub:
            raise Conflict("版本不存在")
        rows = self.db.execute(
            """SELECT r.* FROM publication_items i JOIN habit_revisions r
            USING(habit_id,revision) WHERE i.version=? ORDER BY i.habit_id""",
            (version,),
        )
        items = {row["habit_id"]: dict(row) for row in rows}
        if len(items) != pub[0]:
            raise Conflict("快照不完整")
        return items

    def _commit(self, m, items, high, actor, reason, *, restored=None, operation_id=None, invalidate=False):
        if invalidate:
            self._last = None
        db = self.db
        version = db.execute(
            """INSERT INTO publications(parent,restored_from,created,actor,reason,high,operation_id,count)
            VALUES(?,?,?,?,?,?,?,?)""",
            (m["head"], restored, time.time(), actor, reason, high, operation_id or None, len(items)),
        ).lastrowid
        db.executemany(
            "INSERT INTO publication_items VALUES(?,?,?)", [(version, k, r["revision"]) for k, r in items.items()]
        )
        db.execute(
            "UPDATE style_meta SET head=?,verified_high=?,invalidation=invalidation+?", (version, high, invalidate)
        )
        previous = {key: row["revision"] for key, row in self._active_habits(m["head"]).items()}
        current = {key: row["revision"] for key, row in items.items() if row["status"] == "active" and not row["invalid"]}
        self.anchors.quarantine(m, high, reason="habit_version", habit_version=version,
                                revisions=current, unchanged=previous == current and not invalidate)
        if restored is not None or (operation_id or "").startswith("mig:"):
            return version
        for key, revision in current.items():
            if previous.get(key) == revision:
                continue
            if items[key]["source"] in {"manual", "explicit"} or operation_id and operation_id.startswith("lt:"):
                self.anchors.enqueue(m, "habit", f"{key}:{revision}:{version}", 5)
        return version

    def _guard(self, m):
        return f"{self.db_id}:{self.teacher_id}:{m['generation']}:{m['invalidation']}:{m['change_id']}"

    def valid(self, guard):
        with self._transaction() as m:
            if guard.startswith("anchors:"):
                current = self.anchors.guard(m, self.anchors.meta())
                if self.anchors.pending_correction(m):
                    return False
            else:
                current = self._guard(m)
            return current == guard and self._boundary(m)[1] == m["change_id"]

    def reconcile(self, *, pages=None):
        """以实际 change_id 分页；每页清理与消费进度同事务提交。"""
        try:
            self._resume_anchor_sync()
        except (AnchorConflict, OSError):
            # 习惯资料可单独核验；若删除影响锚定，清理事务会明确失败。
            pass
        with self._transaction() as m:
            _, end = self._boundary(m)
            if end == m["change_id"]:
                return True
        return self._reconcile_changes(end, pages)

    def _reconcile_changes(self, end, pages=None):
        while pages is None or pages > 0:
            with self._transaction(True) as m:
                high, _ = self._boundary(m)
                cursor = m["change_id"]
                if cursor >= end:
                    return True
                events = change_page(self.history, cursor, min(500, end - cursor))
                purged_anchors = self.anchors.purge_sources(m, events, high)
                changed = set()
                for event in events:
                    reason = event["reason"]
                    if event["change_id"] != cursor + 1 or reason not in {"recall", "manual", "retention"}:
                        raise Conflict("变更记录不连续或未知")
                    cursor = event["change_id"]
                    # 部分撤回也改变整行 revision；旧版的分段须重新核验，不猜测剩余语境。
                    refs = {tuple(row) for row in self.db.execute(
                        """UPDATE evidence_refs SET invalid=?
                        WHERE seq=? AND source_revision=? AND invalid IS NULL RETURNING habit_id,revision""",
                        (reason, event["seq"], event["old_revision"]),
                    )}
                    refs.update(tuple(row) for row in self.db.execute(
                        """UPDATE feedback_links SET invalid=? WHERE seq=? AND source_revision=?
                            AND invalid IS NULL RETURNING habit_id,revision""",
                        (reason, event["seq"], event["old_revision"]),
                    ))
                    learning_refs = self.db.execute(
                        """UPDATE learning_refs SET invalid=?
                           WHERE generation=? AND seq=? AND source_revision=? AND invalid IS NULL
                           RETURNING object_type,object_id""",
                        (reason, m["generation"], event["seq"], event["old_revision"]),
                    ).fetchall()
                    affected_learning_objects = []
                    for ref_row in learning_refs:
                        if ref_row["object_type"] == "habit":
                            # 被评价的台词是删除依赖，不能把它当成老师的支持证据。
                            habit, revision = ref_row["object_id"].split(":")
                            refs.add((int(habit), int(revision)))
                            continue
                        affected_learning_objects.append(
                            (str(ref_row["object_type"]), str(ref_row["object_id"]))
                        )
                        if ref_row["object_type"] == "observation":
                            self.db.execute(
                                """UPDATE observations SET invalid=?,payload='{}',status='invalid'
                                   WHERE id=? AND invalid IS NULL""",
                                (reason, ref_row["object_id"]),
                            )
                        elif ref_row["object_type"] == "finding":
                            self.db.execute(
                                """UPDATE learning_findings SET invalid=?,payload='{}',status='invalid'
                                   WHERE id=? AND invalid IS NULL""",
                                (reason, ref_row["object_id"]),
                            )
                        self.db.execute(
                            """INSERT OR REPLACE INTO cleanup_pending
                               (generation,object_type,object_id,state,reason,created,updated)
                               VALUES(?,?,?,'pending',?,?,?)""",
                            (m["generation"], str(ref_row["object_type"]), str(ref_row["object_id"]),
                             reason, time.time(), time.time()),
                        )
                    for object_type, object_id in set(affected_learning_objects):
                        self._queue_learning_recall_tx(
                            m, event, object_type, object_id,
                            new_revision=event.get("new_revision"), high=high,
                        )
                    for cand in self.db.execute(
                        "SELECT id,evidence FROM feedback_candidates WHERE generation=? AND status!='invalid'",
                        (m["generation"],),
                    ).fetchall():
                        try:
                            evidence = json.loads(cand["evidence"])
                        except (TypeError, ValueError):
                            evidence = None
                        if not isinstance(evidence, list) or not evidence or any(
                            isinstance(e, dict)
                            and e.get("seq") == event["seq"]
                            and e.get("revision", e.get("source_revision")) == event["old_revision"]
                            for e in evidence
                        ):
                            self.db.execute(
                                "UPDATE feedback_candidates SET status='invalid',use_summary='',evidence='[]' WHERE id=?",
                                (cand["id"],),
                            )
                            self.db.execute(
                                """UPDATE anchor_jobs SET state='cancelled',claim=NULL WHERE generation=?
                                   AND source=? AND kind IN ('feedback','negative') AND state IN ('pending','running','failed')""",
                                (m["generation"], str(cand["id"])),
                            )
                    p = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
                    self.db.execute(
                        """UPDATE feedback_inputs SET state='invalid',reason=?,completed_at=?
                           WHERE generation=? AND seq=? AND source_revision=?
                           AND state IN ('pending','failed','running')""",
                        (reason, time.time(), m["generation"], event["seq"], event["old_revision"]),
                    )
                    self.db.execute(
                        """UPDATE learning_inputs SET state='invalid',reason=?,completed_at=?
                           WHERE generation=? AND seq=? AND source_revision=?""",
                        (reason, time.time(), m["generation"], event["seq"], event["old_revision"]),
                    )
                    new_rev = event.get("new_revision")
                    if (
                        new_rev is not None
                        and p is not None
                        and p["live_after_seq"] is not None
                        and event["seq"] > int(p["live_after_seq"])
                        and event["seq"] > m["reset_after_seq"]
                    ):
                        residual = self.history.execute(
                            "SELECT epoch,role,kind FROM dialogue_entries WHERE seq=? AND revision=?",
                            (event["seq"], new_rev),
                        ).fetchone()
                        if residual and residual["role"] == "user" and residual["kind"] == "speech":
                            self.db.execute(
                                """INSERT OR IGNORE INTO feedback_inputs
                                   (generation,seq,source_revision,epoch,job_id,state,reason,discovered_at)
                                   VALUES(?,?,?, ?,NULL,'pending','recall_residual',?)""",
                                (m["generation"], event["seq"], new_rev,
                                 int(residual["epoch"]), time.time()),
                            )
                            # 长期重审读取 recall 任务里的最新目标；只有确有依赖对象时才登记其输入。
                            if affected_learning_objects:
                                self.db.execute(
                                    """INSERT OR IGNORE INTO learning_inputs
                                       (generation,stream,seq,source_revision,epoch,state,reason,discovered_at)
                                       VALUES(?, 'recall', ?, ?, ?, 'pending', 'recall_residual', ?)""",
                                    (m["generation"], event["seq"], new_rev, int(residual["epoch"]), time.time()),
                                )
                    for habit, rev in refs:
                        if self._invalidate_revision(habit, rev, reason):
                            changed.add(habit)
                if not events:
                    raise Conflict("原始变更记录缺失")
                if changed:
                    self._commit(m, self._items(m["head"]), high, "system", "对话依据失效", invalidate=True)
                self.db.execute("UPDATE style_meta SET change_id=?,verified_high=?", (cursor, high))
                self._last = None
            if purged_anchors:
                self.checkpoint()
            log_style_event(
                "reconcile", progress=cursor, changed=len(changed), evidence=[e["seq"] for e in events]
            )
            if cursor >= end:
                return True
            if pages is not None:
                pages -= 1
        return False

    def _invalidate_revision(self, habit, revision, reason):
        return bool(self.db.execute(
            """UPDATE habit_revisions SET invalid=?,content=NULL,status='disabled'
               WHERE habit_id=? AND revision=? AND invalid IS NULL
                 AND (?='recall' OR summary=0 OR status='candidate')""",
            (reason, habit, revision, reason),
        ).rowcount)

    def _queue_learning_recall_tx(self, m, event, object_type, object_id,
                                  *, new_revision=None, high=None):
        """在对账事务内登记一次定向幸存证据重审。"""
        if object_type not in {"observation", "finding"}:
            return
        generation = int(m["generation"])
        period_key = f"{event['change_id']}:{object_type}:{object_id}"
        run_id = f"{generation}:recall:{period_key}"
        now = time.time()
        self.db.execute(
            """INSERT OR IGNORE INTO learning_runs
               (id,generation,kind,period_key,edition,window_start,window_end,high,change_id,
                prompt_version,state,created,updated)
               VALUES(?,?,?,?,1,NULL,NULL,?,?,?,'pending',?,?)""",
            (
                run_id, generation, "recall", period_key,
                int(high if high is not None else m["verified_high"]), int(event["change_id"]),
                "recall-v1", now, now,
            ),
        )
        target_refs = []
        if new_revision is not None:
            target_refs.append({"seq": int(event["seq"]), "revision": int(new_revision)})
        payload = {
            "object_type": object_type,
            "object_id": object_id,
            "target_refs": target_refs,
            "reason": str(event["reason"]),
        }
        self.db.execute(
            """INSERT OR IGNORE INTO learning_jobs
               (run_id,generation,kind,state,step,payload,dedupe,created,updated)
               VALUES(?,?, 'recall','pending',0,?,?,?,?)""",
            (
                run_id, generation, json.dumps(payload, ensure_ascii=False),
                f"{run_id}:recall", now, now,
            ),
        )

    def claim_learning_job_kind(self, kind, now=None):
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            row = self.db.execute(
                """SELECT * FROM learning_jobs WHERE generation=? AND kind=?
                   AND ((state='pending' AND next_attempt<=?) OR
                        (state='failed' AND next_attempt<=?))
                   ORDER BY id LIMIT 1""",
                (m["generation"], str(kind), now, now),
            ).fetchone()
            if row is None:
                return None
            self.db.execute(
                """UPDATE learning_jobs SET state='running',attempts=attempts+1,
                   claimed=?,updated=? WHERE id=?""",
                (now, now, row["id"]),
            )
            result = dict(self.db.execute("SELECT * FROM learning_jobs WHERE id=?", (row["id"],)).fetchone())
            result["payload"] = json.loads(result["payload"] or "{}")
            return result

    def learning_refs_for_object(self, object_type, object_id, *, valid_only=True):
        with self._transaction() as m:
            sql = """SELECT * FROM learning_refs
                     WHERE generation=? AND object_type=? AND object_id=?"""
            args = [m["generation"], str(object_type), str(object_id)]
            if valid_only:
                sql += " AND invalid IS NULL"
            sql += " ORDER BY seq,source_revision,part_index,id"
            return [dict(row) for row in self.db.execute(sql, args)]

    def finish_learning_recall(self, job_id, *, object_type, object_id,
                               result=None, error=None, failed=False):
        now = time.time()
        with self._transaction(True) as m:
            if failed:
                self.db.execute(
                    """UPDATE learning_jobs SET state='failed',error=?,claimed=NULL,
                       next_attempt=?,updated=? WHERE id=? AND generation=?""",
                    (str(error or "recall_failed")[:64], now + 5, now,
                     int(job_id), m["generation"]),
                )
                return
            self.db.execute(
                """UPDATE learning_jobs SET state='done',result=?,error=NULL,claimed=NULL,updated=?
                   WHERE id=? AND generation=?""",
                (json.dumps(result or {}, ensure_ascii=False), now, int(job_id), m["generation"]),
            )
            self.db.execute(
                """UPDATE learning_runs SET state='done',cursor=?,updated=?
                   WHERE id=(SELECT run_id FROM learning_jobs WHERE id=?) AND generation=?""",
                (str(result.get("high", 0) if result else 0), now, int(job_id), m["generation"]),
            )
            self.db.execute(
                """UPDATE cleanup_pending SET state='done',updated=?
                   WHERE generation=? AND object_type=? AND object_id=? AND NOT EXISTS (
                       SELECT 1 FROM learning_jobs j WHERE j.kind='recall' AND j.generation=cleanup_pending.generation
                       AND j.state NOT IN ('done','superseded') AND json_extract(j.payload,'$.object_type')=cleanup_pending.object_type
                       AND json_extract(j.payload,'$.object_id')=cleanup_pending.object_id)""",
                (now, m["generation"], str(object_type), str(object_id)),
            )
            # 同一残余行可能被几个对象共同重审；最后一个任务结束后才能推进。
            self.db.execute(
                """UPDATE learning_inputs AS i SET state='done',completed_at=? WHERE generation=? AND stream='recall'
                   AND state='pending' AND NOT EXISTS (
                       SELECT 1 FROM learning_jobs j, json_each(j.payload,'$.target_refs') t
                       WHERE j.kind='recall' AND j.generation=i.generation AND j.state NOT IN ('done','superseded')
                       AND json_extract(t.value,'$.seq')=i.seq AND json_extract(t.value,'$.revision')=i.source_revision)""",
                (now, m["generation"]),
            )

    def _current(self, m):
        high, cursor = self._boundary(m)
        if cursor != m["change_id"]:
            raise Conflict("对话依据已变化，须重新核对")
        return high

    @contextmanager
    def learning_result(self, job_id, change_id, *, base_version=None):
        """只原子提交本次取材的结果；远端等待不占写事务。"""
        try:
            with self._reserve_sources(), self._transaction(True) as m:
                self._current(m)
                job = self.db.execute("SELECT state FROM learning_jobs WHERE id=? AND generation=?",
                                      (job_id, m["generation"])).fetchone()
                if not job or job["state"] != "running" or m["change_id"] != change_id:
                    raise Conflict("长期任务或取材来源已变化")
                if base_version is not None and (m["head"] != base_version or m["paused"]):
                    raise Conflict("长期修订的发布版本或暂停状态已变化")
                yield
                self._current(m)
        except (sqlite3.Error, OSError, ValueError) as exc:
            # 若磁盘仍不可写，保留原异常；重启会重新领取无主 running 任务。
            try:
                self.fail_learning_job(job_id, "source_conflict" if isinstance(exc, Conflict) else "result_write_failed")
            except (sqlite3.Error, OSError):
                pass
            raise

    def _active_habits(self, version):
        return {key: row for key, row in self._items(version).items()
                if row["status"] == "active" and not row["invalid"]}

    def _habit_snapshot(self, m):
        guard = self._guard(m)
        try:
            contents = tuple(row["content"] for row in self._active_habits(m["head"]).values())
            result = StyleSnapshot(m["head"], guard, contents)
        except sqlite3.OperationalError as exc:
            # 缓存仅在同一发布号、代次和对话边界下有效。
            if self._last is None or self._last.version != m["head"] or self._last.guard != guard:
                raise
            result = self._last
            log_style_event("snapshot", error=exc, version=result.version)
        return result

    def snapshot(self):
        with self._transaction() as m:
            self._current(m)
            result = self._habit_snapshot(m)
            self._current(m)
            self._last = result
            return result

    def initialize_anchors(self, stage, loader):
        self.reconcile()
        with self._reserve_sources(), self._transaction(True) as m:
            self.anchors.sync_owner(m["generation"])
            result = self.anchors.seed(m, self._current(m), stage, loader)
            self._current(m)
            return result

    def planner_snapshot(self, stage):
        with self._transaction() as m:
            self._current(m)
            habits = self._habit_snapshot(m)
            try:
                result = PlannerSnapshot(habits, self.anchors.snapshot(m, stage))
            except (ValueError, sqlite3.Error, OSError, TypeError) as exc:
                log_style_event("anchor_snapshot", error=exc)
                result = PlannerSnapshot(habits)
            self._current(m)
            self._last = habits
            return result

    def status(self):
        with self._transaction() as m:
            return dict(m, high=self._current(m))

    def list(self, version=None):
        with self._transaction() as m:
            self._current(m)
            return self._items(m["head"] if version is None else version)

    def evidence(self, habit_id, revision):
        with self._transaction() as m:
            self._current(m)
            return [
                dict(r)
                for r in self.db.execute(
                    "SELECT * FROM evidence_refs WHERE habit_id=? AND revision=?", (habit_id, revision)
                )
            ]

    def history_of(self, habit_id):
        with self._transaction() as m:
            self._current(m)
            return [
                dict(r)
                for r in self.db.execute(
                    """SELECT p.version,p.parent,p.created,p.actor,p.reason,p.restored_from,
                d.through_seq,i.revision,h.created AS habit_created,hm.target_id AS merged_into
                FROM publication_items i JOIN publications p USING(version) JOIN habits h ON h.id=i.habit_id
                LEFT JOIN decisions d ON d.version=i.version AND d.habit_id=i.habit_id
                LEFT JOIN habit_merges hm ON hm.old_id=i.habit_id AND hm.version=i.version
                WHERE i.habit_id=? ORDER BY p.version""",
                    (habit_id,),
                )
            ]

    def _validate_refs(self, change, m, floor):
        support = False
        explicit = change.explicit_seq
        if explicit is not None and (change.source != "explicit" or type(explicit) is not int or explicit <= floor):
            raise Conflict("保护已有决定：缺少更新的明确老师输入")
        for ref in change.evidence:
            if (
                ref.db_id != self.db_id
                or type(ref.seq) is not int
                or type(ref.revision) is not int
                or type(ref.opposing) is not bool
                or ref.seq <= m["reset_after_seq"]
            ):
                raise Conflict("证据来自其他库或重置前")
            rows = read_entries(
                self.history, "seq=? AND revision=? AND kind='speech'", (ref.seq, ref.revision), parts=True
            )
            if (
                not rows
                or rows[0].role not in ("user", "assistant")
                or ref.message_id
                and not any(p["message_id"] == ref.message_id for p in rows[0].qq_parts)
            ):
                raise Conflict("证据版本或分段不可用")
            if change.summary and change.content == rows[0].content:
                raise Conflict("逐字引用不能标记为概括")
            if rows[0].role == "user" and ref.seq > floor and (
                not ref.opposing or change.op == "disable" or explicit == ref.seq
            ):
                support |= explicit is None or explicit == ref.seq
        if (change.source != "manual" or floor) and not support:
            raise Conflict("缺少可核验的新老师输入")

    def _revise(self, items, habit, change, synthetic):
        db = self.db
        now = time.time()
        if habit is None:
            habit = db.execute("INSERT INTO habits(created) VALUES(?)", (now,)).lastrowid
        rev = db.execute(
            "SELECT coalesce(max(revision),0)+1 FROM habit_revisions WHERE habit_id=?", (habit,)
        ).fetchone()[0]
        if change.op == "disable":
            old = items[habit]
            db.execute(
                """INSERT INTO habit_revisions SELECT habit_id,?,?,content,
                   CASE WHEN ?='explicit' THEN 'explicit' ELSE source END,'disabled',synthetic,summary,invalid
                FROM habit_revisions WHERE habit_id=? AND revision=?""",
                (rev, now, change.source, habit, old["revision"]),
            )
            db.execute(
                """INSERT INTO evidence_refs SELECT habit_id,?,seq,source_revision,message_id,opposing,observation_id,invalid
                FROM evidence_refs WHERE habit_id=? AND revision=?""",
                (rev, habit, old["revision"]),
            )
            # 停用保留旧正文，也继承它的逐字来源（含仅用于消歧的台词）。
            self._inherit_source_links(habit, old["revision"], rev)
            # 撤销要求本身也是老师证据，后续恢复必须看到这次明确决定。
            db.executemany(
                "INSERT OR IGNORE INTO evidence_refs VALUES(?,?,?,?,?,?,?,NULL)",
                [
                    (habit, rev, r.seq, r.revision, r.message_id, r.opposing, r.observation_id)
                    for r in change.evidence
                ],
            )
        else:
            db.execute(
                "INSERT INTO habit_revisions VALUES(?,?,?,?,?,?,?,?,NULL)",
                (
                    habit,
                    rev,
                    now,
                    validate_content(change.content),
                    change.source,
                    change.status,
                    synthetic,
                    change.summary,
                ),
            )
            db.executemany(
                "INSERT INTO evidence_refs VALUES(?,?,?,?,?,?,?,NULL)",
                [
                    (habit, rev, r.seq, r.revision, r.message_id, r.opposing, r.observation_id)
                    for r in change.evidence
                ],
            )
        items[habit] = dict(
            db.execute("SELECT * FROM habit_revisions WHERE habit_id=? AND revision=?", (habit, rev)).fetchone()
        )
        return habit

    def _inherit_source_links(self, habit, previous, revision):
        self.db.execute(
            """INSERT OR IGNORE INTO learning_refs SELECT lower(hex(randomblob(16))),generation,'habit',?,
               seq,source_revision,part_index,purpose,for_seq,start_offset,end_offset,invalid
               FROM learning_refs WHERE object_type='habit' AND object_id=?""",
            (f"{habit}:{revision}", f"{habit}:{previous}"),
        )
        self.db.execute(
            """INSERT OR IGNORE INTO feedback_links SELECT job_id,habit_id,?,generation,seq,source_revision,
               part_index,purpose,start_offset,end_offset,invalid FROM feedback_links WHERE habit_id=? AND revision=?""",
            (revision, habit, previous),
        )

    def _protected_teacher_decisions(self, *, generation, after_version=0, include_manual=False):
        """明确反馈和长期纠正共享发布边界；旧长期决定只能保守保护，不能当新证据。

        自动发布还必须遵守人工停用/合并/改写留下的决定，否则同一份旧来源可通过
        换 ID 恢复人工移除的条目。整版恢复属于人工重新确认，单独沿用原边界。
        """
        manual = (
            """ UNION SELECT d.habit_id,d.version,d.through_seq,'manual' FROM decisions d
                JOIN publications p ON p.version=d.version
                WHERE p.version>? AND p.actor='manual'"""
            if include_manual else ""
        )
        args = [generation, after_version, after_version]
        if include_manual:
            args.append(after_version)
        args.extend([generation, after_version])
        return self.db.execute(
            """SELECT habit_id,version,through_seq,op FROM feedback_decisions WHERE generation=? AND version>?
               UNION SELECT d.habit_id,d.version,d.through_seq,'explicit' FROM decisions d
                JOIN publication_items i USING(version,habit_id) JOIN habit_revisions r USING(habit_id,revision)
                WHERE d.version>? AND r.source='explicit'"""
            + manual + """
               UNION SELECT d.habit_id,p.version,d.through_seq,d.op FROM learning_decisions d
                JOIN publications p ON p.operation_id='lt:'||d.run_id
                WHERE d.generation=? AND p.version>? AND d.habit_id IS NOT NULL AND d.through_seq>0
                  AND (d.authority='explicit' OR (d.revision IS NULL AND d.reason_code='contradicted'))
               ORDER BY version DESC,habit_id""",
            args,
        ).fetchall()

    def _habit_decision_limits(self, m):
        limits = {row[0]: (row[1], False) for row in self.db.execute(
            "SELECT habit_id,max(through_seq) FROM decisions GROUP BY habit_id"
        )}
        for row in self._protected_teacher_decisions(generation=m["generation"], include_manual=True):
            habit = row["habit_id"]
            limits[habit] = (max(limits.get(habit, (0, False))[0], row["through_seq"]), True)
        return limits

    def _evidence_decision_limits(self, seqs, habit_limits):
        limits = {}
        seqs = sorted(set(seqs))
        for start in range(0, len(seqs), 400):
            page = seqs[start:start + 400]
            marks = ",".join("?" for _ in page)
            for seq, habit in self.db.execute(
                f"SELECT DISTINCT seq,habit_id FROM evidence_refs WHERE seq IN ({marks})", page,
            ):
                if habit in habit_limits:
                    old_floor, old_protected = limits.get(seq, (0, False))
                    floor, protected = habit_limits[habit]
                    limits[seq] = (max(old_floor, floor), old_protected or protected)
        return limits

    def _validate_automatic_change(self, change, habit_limits, targets):
        if change.source == "manual":
            raise Conflict("自动发布不能冒充手写")
        limits = [habit_limits[t] for t in targets if t in habit_limits]
        # 新建不同 ID 也不能绕过同一证据上的维护决定。
        seqs = (ref.seq for ref in change.evidence if type(ref.seq) is int)
        limits.extend(self._evidence_decision_limits(seqs, habit_limits).values())
        if change.source == "inferred" and any(protected for _, protected in limits):
            raise Conflict("保护已有老师纠正：本条修订须有更新的明确老师输入")
        return max((floor for floor, _ in limits), default=0)

    def _validate_change_targets(self, targets, items, changed):
        if len(set(targets)) != len(targets) or any(
            type(t) is not int or t not in items or t in changed for t in targets
        ):
            raise Conflict("目标不存在或重复修改")
        if any(self.db.execute("SELECT 1 FROM habit_merges WHERE old_id=?", (t,)).fetchone() for t in targets):
            raise Conflict("已合并的条目不能再次作为生效目标")

    def preflight_learning_revision(self, boundary, changes):
        """送去独立核验前，用发布的来源与决定规则核对同一版本。"""
        with self._transaction() as m:
            self._current(m)
            if m["paused"] or any(m[key] != boundary[key] for key in ("head", "generation", "change_id")):
                raise Conflict("修订取材已失效")
            items = self._items(m["head"])
            habit_limits = self._habit_decision_limits(m)
            changed = set()
            for change in changes:
                targets = ([change.target_id] if change.target_id is not None else []) + list(change.merged_ids)
                self._validate_change_targets(targets, items, changed)
                floor = self._validate_automatic_change(change, habit_limits, targets)
                self._validate_refs(change, m, floor)
                changed.update(targets)

    def publish(self, batch: ChangeSet, *, _hook=None):
        start = time.time()
        if not isinstance(batch.reason, str) or not batch.reason.strip() or not batch.changes:
            raise ValueError("必须提供操作原因和变更")
        if batch.synthetic and not self.path.resolve().is_relative_to(
            Path(__file__).resolve().parents[3] / ".temp"
        ):
            raise Conflict("虚构资料只能用于仓库 .temp 下的隔离库")
        self.reconcile()
        with self._reserve_sources(), self._transaction(True) as m:
            high = self._current(m)
            if batch.generation != m["generation"] or batch.automatic and m["paused"]:
                raise Conflict("重置代次已变或自动发布已暂停")
            if batch.operation_id:
                done = self.db.execute(
                    "SELECT version FROM publications WHERE operation_id=?", (batch.operation_id,)
                ).fetchone()
                if done:
                    if _hook is not None:
                        _hook(done[0], [])
                    return done[0]
            if m["head"] != batch.base_version:
                raise Conflict(f"当前版本为 {m['head']}，请重新查看差异")
            items = self._items(m["head"])
            old_ids = set(items)
            active_before = {k for k, item in items.items() if item["status"] == "active"}
            changed, merges, decisions = set(), [], {}
            batch_through = high if batch.decision_high is None else batch.decision_high
            habit_limits = self._habit_decision_limits(m) if batch.automatic else {}
            for c in batch.changes:
                k = c.target_id
                if (
                    c.op not in {"add", "edit", "disable", "merge"}
                    or (c.op == "add") != (k is None)
                    or c.status not in {"active", "candidate", "disabled"}
                    or c.source not in {"manual", "explicit", "inferred"}
                    or (c.op == "merge") != bool(c.merged_ids)
                    or type(c.summary) is not bool
                ):
                    raise ValueError("操作、目标或合并参数错误")
                targets = ([k] if k is not None else []) + list(c.merged_ids)
                self._validate_change_targets(targets, items, changed)
                floor = self._validate_automatic_change(c, habit_limits, targets) if batch.automatic else 0
                self._validate_refs(c, m, floor)
                if c.op == "disable" and items[k]["status"] == "disabled" and c.source != "explicit":
                    continue
                if (
                    c.op == "edit"
                    and not c.evidence
                    and not self.evidence_count(k, items[k]["revision"])
                    and all(items[k][a] == getattr(c, a) for a in ("content", "source", "status", "summary"))
                ):
                    continue
                k = self._revise(items, k, c, batch.synthetic)
                changed.add(k)
                if not batch.automatic or c.source == "explicit":
                    decisions[k] = c.explicit_seq if c.explicit_seq is not None else batch_through
                for old in c.merged_ids:
                    self._revise(items, old, Change("disable", old, source=c.source), batch.synthetic)
                    merges.append((old, k))
                    changed.add(old)
                    decisions[old] = c.explicit_seq if c.explicit_seq is not None else batch_through
            if not changed:
                if _hook is not None:
                    _hook(m["head"], [])
                return m["head"]
            version = self._commit(
                m,
                items,
                high,
                "automatic" if batch.automatic else "manual",
                batch.reason,
                operation_id=batch.operation_id,
                invalidate=any(items[k]["status"] != "active" for k in active_before & changed),
            )
            self.db.executemany("INSERT INTO habit_merges VALUES(?,?,?)", [(a, b, version) for a, b in merges])
            self.db.executemany("INSERT INTO decisions VALUES(?,?,?)", [(version, k, through) for k, through in decisions.items()])
            added = sorted(set(items) - old_ids)
            if _hook is not None:
                _hook(version, added)
            self._current(m)
        log_style_event(
            "publish",
            started=start,
            version=version,
            changed=len(changed),
            evidence=[r.seq for c in batch.changes for r in c.evidence],
        )
        return version

    def evidence_count(self, habit, rev):
        return self.db.execute(
            "SELECT count(*) FROM evidence_refs WHERE habit_id=? AND revision=?", (habit, rev)
        ).fetchone()[0]

    def restore(self, version, *, base_version, generation, reviewed_high, reason):
        self.reconcile()
        with self._reserve_sources(), self._transaction(True) as m:
            high = self._current(m)
            if (m["head"], m["generation"], high) != (
                base_version,
                generation,
                reviewed_high,
            ) or not reason.strip():
                raise Conflict("恢复前请复核当前版本与老师后续要求")
            if version <= 0:
                raise Conflict("只能恢复已发布的版本")
            current, target = self._items(base_version), self._items(version)
            explicit = {row["habit_id"] for row in self._protected_teacher_decisions(
                generation=m["generation"], after_version=version,
            )}
            if any(current.get(k) != target.get(k) for k in explicit):
                raise Conflict("后续已有明确要求，请按最新范围手动修订")
            for k, r in target.items():
                if r["status"] == "active" and r != current.get(k):
                    if (
                        r["invalid"]
                        or self.db.execute("SELECT 1 FROM habit_merges WHERE old_id=?", (k,)).fetchone()
                        or self.db.execute(
                            "SELECT 1 FROM evidence_refs WHERE habit_id=? AND revision=? AND invalid IS NOT NULL",
                            (k, r["revision"]),
                        ).fetchone()
                    ):
                        raise Conflict("历史版存在失效证据、合并或后续纠正，请手动修订")
            if any(r["invalid"] and not r["content"] and current.get(k) != r for k, r in target.items()):
                raise Conflict("已清除的修订无法恢复")
            if target == current:
                return base_version
            new = self._commit(m, target, high, "manual", reason, restored=version, invalidate=True)
            self.db.executemany(
                "INSERT INTO decisions VALUES(?,?,?)",
                [(new, k, high) for k in current.keys() | target.keys() if current.get(k) != target.get(k)],
            )
            if self._current(m) != high:
                raise Conflict("对话已变化，请重新核对")
        log_style_event("restore", version=new)
        return new

    def pause(self, paused):
        with self._transaction(True):
            self.db.execute("UPDATE style_meta SET paused=?", (bool(paused),))
        log_style_event("pause" if paused else "resume")

    # ---- 明确反馈任务队列 -------------------------------------------------
    def feedback_progress(self):
        with self._transaction() as m:
            row = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
            if row is None:
                raise Conflict("缺少反馈进度")
            return dict(row, generation=m["generation"], reset_after_seq=m["reset_after_seq"])

    def initialize_live_start(self, high, *, backfill_enabled=True):
        with self._transaction(True) as m:
            row = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
            if row is None:
                raise Conflict("缺少反馈进度")
            if row["live_after_seq"] is None:
                scope = self.db.execute("SELECT live_after_seq FROM learning_scope WHERE generation=?",
                                        (m["generation"],)).fetchone()
                start = max(int(scope[0] if scope else high), m["reset_after_seq"])
                self.db.execute(
                    """UPDATE feedback_progress SET live_after_seq=?,
                       discovered_seq=max(discovered_seq,?), completed_seq=max(completed_seq,?),
                       backfill_before_seq=CASE WHEN ? THEN backfill_before_seq ELSE ? END,
                       updated=? WHERE singleton=1""",
                    (start, start, start, bool(backfill_enabled), start, time.time()),
                )
            return dict(self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone())

    def mark_disabled_period(self, high):
        """记录明确关闭期间的序号范围；普通停机不会调用此入口。"""
        now = time.time()
        with self._transaction(True) as m:
            row = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
            if row is None or row["live_after_seq"] is None:
                return
            if row["disabled_open"]:
                return
            start = max(int(row["disabled_from_seq"] or 0), int(high) + 1)
            self.db.execute(
                """UPDATE feedback_progress SET disabled_from_seq=?,disabled_until_seq=?,disabled_open=1,
                   updated=? WHERE singleton=1""",
                (start, max(int(high), start - 1), now),
            )
            # 长期学习与实时反馈使用同一份关闭边界，且保留每一次关闭区间，
            # 避免再次关闭覆盖前一段后由回填或周月抽样绕过。
            self.db.execute(
                """INSERT OR IGNORE INTO learning_exclusions
                   (generation,after_seq,through_seq,reason,opened,closed)
                   VALUES(?,?,NULL,'disabled',?,NULL)""",
                (m["generation"], int(high), now),
            )

    def finish_disabled_period(self, high):
        now = time.time()
        with self._transaction(True) as m:
            row = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
            if row is None or not row["disabled_open"]:
                return
            until = max(int(high), int(row["disabled_from_seq"]) - 1)
            self.db.execute(
                """UPDATE feedback_progress SET disabled_until_seq=?,disabled_open=0,updated=?
                   WHERE singleton=1""",
                (until, now),
            )
            self.db.execute(
                """UPDATE learning_exclusions SET through_seq=?,closed=?
                   WHERE generation=? AND reason='disabled' AND through_seq IS NULL""",
                (until, now, m["generation"]),
            )

    def learning_exclusion_ranges(self) -> list[tuple[int, int]]:
        with self._transaction() as m:
            return [
                (int(row["after_seq"]),
                 int(row["through_seq"]) if row["through_seq"] is not None else 2**63 - 1)
                for row in self.db.execute(
                    "SELECT after_seq,through_seq FROM learning_exclusions "
                    "WHERE generation=? ORDER BY after_seq,id",
                    (m["generation"],),
                )
            ]

    def recover_feedback_jobs(self):
        with self._transaction(True):
            self.db.execute(
                "UPDATE feedback_jobs SET state='pending',claimed=NULL,updated=? WHERE state='running'",
                (time.time(),),
            )

    def requeue_feedback_jobs(self):
        with self._transaction(True):
            self.db.execute(
                "UPDATE feedback_jobs SET state='pending',claimed=NULL,attempts=0,next_attempt=0,updated=? "
                "WHERE state IN ('failed','dead')",
                (time.time(),),
            )

    def discover_feedback(self, high, *, limit=200):
        """登记新增原始行；只有有效老师发言会成为待学习输入。"""
        with self._transaction(True) as m:
            p = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
            if p is None or p["live_after_seq"] is None:
                return False, 0
            cursor = max(int(p["discovered_seq"] or 0), int(p["live_after_seq"]), m["reset_after_seq"])
            if cursor >= high:
                if p["discovered_seq"] != cursor:
                    self.db.execute("UPDATE feedback_progress SET discovered_seq=?,updated=? WHERE singleton=1", (cursor, time.time()))
                return False, 0
            rows = self.history.execute(
                """SELECT seq,revision,epoch,role,kind FROM dialogue_entries
                   WHERE seq>? AND seq<=? ORDER BY seq LIMIT ?""",
                (cursor, high, max(1, int(limit))),
            ).fetchall()
            now = time.time()
            added = 0
            last = cursor
            if not rows:
                # 已删除或序号空洞：确认范围内没有遗留行后推进发现位置。
                remaining = self.history.execute(
                    "SELECT seq FROM dialogue_entries WHERE seq>? AND seq<=? ORDER BY seq LIMIT 1",
                    (cursor, high),
                ).fetchone()
                if remaining is None:
                    self.db.execute(
                        "UPDATE feedback_progress SET discovered_seq=?,updated=? WHERE singleton=1",
                        (high, now),
                    )
                return False, 0
            for row in rows:
                seq = int(row["seq"])
                last = seq
                eligible = (
                    row["role"] == "user"
                    and row["kind"] == "speech"
                    and seq > int(p["live_after_seq"])
                    and seq > m["reset_after_seq"]
                    and not (
                        p["disabled_from_seq"] is not None
                        and p["disabled_until_seq"] is not None
                        and p["disabled_from_seq"] <= seq <= p["disabled_until_seq"]
                    )
                    and not (p["backfill_before_seq"] is not None and seq <= p["backfill_before_seq"])
                )
                state = "pending" if eligible else "skipped"
                reason = None if eligible else "not_learning_scope"
                cur = self.db.execute(
                    """INSERT OR IGNORE INTO feedback_inputs
                       (generation,seq,source_revision,epoch,job_id,state,reason,discovered_at)
                       VALUES(?,?,?,?,NULL,?,?,?)""",
                    (m["generation"], seq, row["revision"], row["epoch"], state, reason, now),
                )
                added += int(cur.rowcount or 0)
            more = last < high
            if not more:
                # 本批最后一页已到达界限；确认后面没有行后推进到 high。
                rest = self.history.execute(
                    "SELECT seq FROM dialogue_entries WHERE seq>? AND seq<=? ORDER BY seq LIMIT 1",
                    (last, high),
                ).fetchone()
                if rest is None:
                    last = high
            self.db.execute(
                "UPDATE feedback_progress SET discovered_seq=?,updated=? WHERE singleton=1", (last, now)
            )
            self._advance_feedback_tx(m)
            return more, added

    def discover_backfill_feedback(self, *, limit=200):
        """登记首次范围内尚未交给明确反馈队列的老师输入。

        实时发现始终从 live_after_seq 之后开始；历史回填使用独立的
        learning_progress 游标，避免关闭回填后再次扫描旧资料。
        """
        with self._transaction(True) as m:
            scope = self.db.execute(
                "SELECT * FROM learning_scope WHERE generation=?", (m["generation"],)
            ).fetchone()
            if scope is None or scope["backfill_state"] not in {"pending", "done"}:
                return False, 0
            # 长期观察和历史明确反馈由两个消费者独立读取。旧库无此进度时
            # 从授权起点补扫，现有 feedback_inputs 按来源版本去重。
            progress = self.ensure_learning_progress_stream("feedback_backfill", target_high=scope["started_high"])
            cursor = max(int(progress["discovered_seq"]), int(scope["reset_after_seq"]))
            high = int(scope["started_high"])
            if cursor >= high:
                if progress["state"] != "done":
                    self.update_learning_progress("feedback_backfill", completed=high, discovered=high, state="done")
                return False, 0
            rows = self.history.execute(
                """SELECT seq,revision,epoch,role,kind FROM dialogue_entries
                   WHERE seq>? AND seq<=? ORDER BY seq LIMIT ?""",
                (cursor, high, max(1, int(limit))),
            ).fetchall()
            if not rows:
                self.update_learning_progress("feedback_backfill", completed=high, discovered=high, state="done")
                return False, 0
            now = time.time()
            added = 0
            last = cursor
            exclusions = [
                (int(item[0]), int(item[1]) if item[1] is not None else 2**63 - 1)
                for item in self.db.execute(
                    "SELECT after_seq,through_seq FROM learning_exclusions WHERE generation=?",
                    (m["generation"],),
                )
            ]
            for row in rows:
                seq = int(row["seq"])
                last = seq
                eligible = (
                    row["role"] == "user" and row["kind"] == "speech"
                    and not any(after < seq <= through for after, through in exclusions)
                )
                if not eligible:
                    continue
                cur = self.db.execute(
                    """INSERT OR IGNORE INTO feedback_inputs
                       (generation,seq,source_revision,epoch,job_id,state,reason,discovered_at)
                       VALUES(?,?,?,?,NULL,'pending','backfill',?)""",
                    (m["generation"], seq, int(row["revision"]), int(row["epoch"]), now),
                )
                added += int(cur.rowcount or 0)
            more = last < high
            if not more:
                last = high
            self.update_learning_progress("feedback_backfill", discovered=last, completed=last, target_high=high,
                                          state="running" if more else "done", now=now)
            return more, added

    def queue_feedback_jobs(self, high):
        with self._transaction(True) as m:
            p = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
            if p is None or p["live_after_seq"] is None:
                return 0
            rows = self.db.execute(
                """SELECT seq,source_revision,epoch,seq>? AS live FROM feedback_inputs
                    WHERE generation=? AND state='pending' AND job_id IS NULL
                    ORDER BY live DESC,seq LIMIT 64""",
                (p["live_after_seq"], m["generation"]),
            ).fetchall()
            if not rows:
                return 0
            made = 0
            i = 0
            while i < len(rows):
                first = rows[i]
                batch = [first]
                i += 1
                while i < len(rows) and len(batch) < 8:
                    nxt = rows[i]
                    if nxt["live"] != first["live"] or nxt["epoch"] != first["epoch"] or nxt["seq"] > batch[-1]["seq"] + 8:
                        break
                    batch.append(nxt)
                    i += 1
                seqs = [int(r["seq"]) for r in batch]
                dedupe = hashlib.sha256(
                    json.dumps(
                        [m["generation"], "explicit_feedback", first["epoch"], seqs,
                         [[r["seq"], r["source_revision"]] for r in batch]],
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
                now = time.time()
                cur = self.db.execute(
                    """INSERT OR IGNORE INTO feedback_jobs
                       (generation,kind,state,seqs,base_version,created,updated,dedupe)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (m["generation"], "explicit_feedback", "pending", json.dumps(seqs),
                     m["head"], now, now, dedupe),
                )
                job = self.db.execute("SELECT id FROM feedback_jobs WHERE dedupe=?", (dedupe,)).fetchone()
                if job is not None:
                    for r in batch:
                        self.db.execute(
                            """UPDATE feedback_inputs SET job_id=?
                               WHERE generation=? AND seq=? AND source_revision=? AND job_id IS NULL""",
                            (job["id"], m["generation"], r["seq"], r["source_revision"]),
                        )
                    made += int(cur.rowcount or 0)
            return made

    def claim_feedback_job(self, now=None):
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            row = self.db.execute(
                """SELECT * FROM feedback_jobs WHERE generation=?
                   AND ((state='pending' AND next_attempt<=?)
                        OR (state='failed' AND attempts<3 AND next_attempt<=?))
                    ORDER BY (json_extract(seqs,'$[#-1]') >
                              (SELECT live_after_seq FROM feedback_progress WHERE singleton=1)) DESC,id LIMIT 1""",
                (m["generation"], now, now),
            ).fetchone()
            if row is None:
                return None
            self.db.execute(
                """UPDATE feedback_jobs SET state='running',attempts=attempts+1,claimed=?,updated=?
                   WHERE id=?""",
                (now, now, row["id"]),
            )
            job = dict(self.db.execute("SELECT * FROM feedback_jobs WHERE id=?", (row["id"],)).fetchone())
            job["seqs"] = json.loads(job["seqs"])
            job["generation"] = m["generation"]
            return job

    def fail_feedback_job(self, job_id, code, *, now=None):
        now = time.time() if now is None else float(now)
        with self._transaction(True):
            row = self.db.execute("SELECT attempts FROM feedback_jobs WHERE id=?", (job_id,)).fetchone()
            attempts = int(row["attempts"]) if row else 1
            delay = min(900, 5 * (2 ** max(0, attempts - 1)))
            state = "dead" if attempts >= 3 else "failed"
            self.db.execute(
                "UPDATE feedback_jobs SET state=?,error=?,next_attempt=?,updated=? WHERE id=?",
                (state, str(code or "failed")[:48], now + delay, now, job_id),
            )

    def _mark_inputs_done_tx(self, m, job_id, outcome):
        # 撤回后的同 seq 新修订可能已在排队；这里只结案该任务领取的来源。
        self.db.execute(
            """UPDATE feedback_inputs SET state='done',completed_at=?,reason=?
               WHERE generation=? AND job_id=? AND state='pending'""",
            (time.time(), outcome, m["generation"], job_id),
        )
        self._advance_feedback_tx(m)

    def _advance_feedback_tx(self, m):
        p = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
        if p is None or p["live_after_seq"] is None:
            return
        completed = int(p["completed_seq"] or 0)
        rows = self.db.execute(
            """SELECT seq,state FROM feedback_inputs WHERE generation=? AND seq>?
               ORDER BY seq""",
            (m["generation"], completed),
        ).fetchall()
        blocked = False
        for row in rows:
            if row["state"] in {"done", "skipped", "invalid"}:
                completed = max(completed, int(row["seq"]))
            else:
                blocked = True
                break
        if not blocked:
            completed = max(completed, int(p["discovered_seq"] or 0))
        self.db.execute(
            "UPDATE feedback_progress SET completed_seq=?,updated=? WHERE singleton=1",
            (completed, time.time()),
        )

    def check_source_change(self, expected):
        with self._transaction() as m:
            self._current(m)
            if expected is not None and expected != m["change_id"]:
                raise Conflict("模型取材期间对话来源已变化")

    def complete_feedback_noop(self, job_id, outcome, *, code=None, candidates=(), source_change=None):
        with self._reserve_sources(), self._transaction(True) as m:
            self._current(m)
            job = self.db.execute("SELECT * FROM feedback_jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise Conflict("任务不存在")
            if job["state"] == "done":
                return job["result_version"]
            self.check_source_change(source_change)
            now = time.time()
            self.db.execute(
                """UPDATE feedback_jobs SET state='done',outcome=?,result_version=?,error=?,updated=?
                   WHERE id=?""",
                (outcome, m["head"], code, now, job_id),
            )
            self._insert_candidates_tx(m, job_id, candidates)
            self._mark_inputs_done_tx(m, job_id, outcome)
            self._current(m)
            return m["head"]

    def _check_source_position(self, m, seq, revision, part):
        if seq <= m["reset_after_seq"] or not self.history.execute(
            """SELECT 1 FROM dialogue_entries e WHERE e.seq=? AND e.revision=? AND e.kind='speech'
               AND (?<0 OR EXISTS (SELECT 1 FROM dialogue_qq_parts p WHERE p.entry_seq=e.seq AND p.part_index=?))""",
            (seq, revision, part, part),
        ).fetchone():
            raise Conflict("原文版本或分段已失效")

    def _insert_candidates_tx(self, m, job_id, candidates):
        for item in candidates or ():
            for ref in item["evidence"]:
                part = ref.get("part")
                self._check_source_position(m, ref["seq"], ref["revision"], -1 if part is None else part)
            candidate_id = self.db.execute(
                """INSERT INTO feedback_candidates
                   (generation,job_id,kind,use_summary,evidence,status,habit_id,created)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (
                    m["generation"], job_id, item["kind"], item.get("use", ""),
                    json.dumps(item.get("evidence", []), ensure_ascii=False),
                    item.get("status", "candidate"), item.get("habit_id"), time.time(),
                ),
            ).lastrowid
            through = max((ref["seq"] for ref in item["evidence"] if ref.get("kind") == "support"), default=0)
            if through:
                self.anchors.enqueue_feedback(m, {"id": candidate_id, "kind": item["kind"]}, through)

    def commit_feedback(self, job_id, batch, *, links=(), candidates=(), decisions=(), source_change=None):
        def hook(version, added_ids):
            with self._transaction(True) as m:
                job = self.db.execute("SELECT * FROM feedback_jobs WHERE id=?", (job_id,)).fetchone()
                if job is None:
                    raise Conflict("任务不存在")
                if job["state"] == "done":
                    return
                self.check_source_change(source_change)
                now = time.time()
                added_ids = list(added_ids)

                def resolve(item):
                    if item.get("new_index") is not None:
                        idx = int(item["new_index"])
                        if idx < 0 or idx >= len(added_ids):
                            raise Conflict("新条目映射缺失")
                        return added_ids[idx]
                    return int(item["habit_id"])

                for link in links:
                    habit = resolve(link)
                    generation = m["generation"]
                    part = int(link.get("part_index", -1))
                    self._check_source_position(m, link["seq"], link["source_revision"], part)
                    self.db.execute(
                        """INSERT OR IGNORE INTO feedback_sources
                           (generation,seq,source_revision,part_index,role,message_id)
                           VALUES(?,?,?,?,?,?)""",
                        (generation, int(link["seq"]), int(link["source_revision"]), part,
                         str(link.get("role", "user")), str(link.get("message_id", ""))),
                    )
                    row = self.db.execute(
                        "SELECT revision FROM publication_items WHERE version=? AND habit_id=?",
                        (version, habit),
                    ).fetchone()
                    if row is None:
                        raise Conflict("证据链接目标缺失")
                    link_rev = int(row["revision"])
                    self.db.execute(
                        """INSERT OR IGNORE INTO feedback_links
                           (job_id,habit_id,revision,generation,seq,source_revision,part_index,
                            purpose,start_offset,end_offset)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (job_id, habit, link_rev, generation, int(link["seq"]),
                         int(link["source_revision"]), part, str(link.get("purpose", "support")),
                         int(link.get("start_offset", 0)), int(link.get("end_offset", 0))),
                    )
                for item in candidates or ():
                    item = dict(item)
                    if item.get("habit_id") is None and item.get("new_index") is not None:
                        item["habit_id"] = resolve(item)
                    self._insert_candidates_tx(m, job_id, (item,))
                for item in decisions or ():
                    item = dict(item)
                    if item.get("habit_id") is None and item.get("new_index") is not None:
                        item["habit_id"] = resolve(item)
                    habit = int(item["habit_id"])
                    superseded = item.get("superseded_by") or []
                    if not superseded and item.get("new_target_index") is not None:
                        superseded = [resolve({"new_index": item["new_target_index"]})]
                    self.db.execute(
                        """INSERT OR REPLACE INTO feedback_decisions
                           (generation,habit_id,version,through_seq,op,source_seqs,superseded_by)
                           VALUES(?,?,?,?,?,?,?)""",
                        (m["generation"], habit, version, int(item["through_seq"]),
                         str(item["op"]), json.dumps(item.get("source_seqs", [])),
                         json.dumps(superseded)),
                    )
                self.db.execute(
                    """UPDATE feedback_jobs SET state='done',outcome='published',
                       result_version=?,error=NULL,updated=? WHERE id=?""",
                    (version, now, job_id),
                )
                self._mark_inputs_done_tx(m, job_id, "published")

        return self.publish(batch, _hook=hook)

    def feedback_inputs_for_job(self, job_id):
        with self._transaction():
            return [
                dict(row)
                for row in self.db.execute(
                    "SELECT * FROM feedback_inputs WHERE job_id=? ORDER BY seq", (int(job_id),)
                )
            ]

    def feedback_candidate_count(self):
        with self._transaction():
            return self.db.execute(
                "SELECT count(*) FROM feedback_candidates WHERE status='candidate'"
            ).fetchone()[0]

    def feedback_links_for(self, habit_id, revision):
        with self._transaction():
            return [
                dict(row)
                for row in self.db.execute(
                    """SELECT seq,source_revision,part_index,purpose,start_offset,end_offset,invalid,
                       generation FROM feedback_links WHERE habit_id=? AND revision=? ORDER BY seq,source_revision""",
                    (int(habit_id), int(revision)),
                )
            ]

    def feedback_status(self):
        with self._transaction() as m:
            p = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
            data = dict(p) if p else {}
            data.update(
                failed=self.db.execute(
                    "SELECT count(*) FROM feedback_jobs WHERE state IN ('failed','dead')"
                ).fetchone()[0],
                pending=self.db.execute(
                    "SELECT count(*) FROM feedback_inputs WHERE generation=? AND state='pending'",
                    (m["generation"],),
                ).fetchone()[0],
                candidates=self.db.execute(
                    "SELECT count(*) FROM feedback_candidates WHERE status='candidate'"
                ).fetchone()[0],
                oldest=self.db.execute(
                    "SELECT min(discovered_at) FROM feedback_inputs WHERE generation=? AND state='pending'",
                    (m["generation"],),
                ).fetchone()[0],
                last_error=(
                    self.db.execute(
                        """SELECT error FROM feedback_jobs WHERE error IS NOT NULL
                           ORDER BY updated DESC LIMIT 1"""
                    ).fetchone() or [None]
                )[0],
            )
            data["learning"] = self.learning_status()
            return data

    # ---- 第四阶段：历史范围、周期进度和证据对象 ----------------------------
    def learning_scope(self):
        """返回当前代次的首次范围；不存在时返回 None。"""
        with self._transaction() as m:
            row = self.db.execute(
                "SELECT * FROM learning_scope WHERE generation=?", (m["generation"],)
            ).fetchone()
            return dict(row) if row else None

    def learning_min_seq(self, stream="observe"):
        with self._transaction() as m:
            scope = self.db.execute(
                "SELECT * FROM learning_scope WHERE generation=?", (m["generation"],)
            ).fetchone()
            if scope is None:
                return int(m["reset_after_seq"])
            minimum = int(scope["reset_after_seq"])
            if stream != "backfill" and scope["backfill_state"] in {
                "skipped_by_user", "stopped_by_user",
            }:
                minimum = max(minimum, int(scope["started_high"]))
            return minimum

    def initialize_learning_scope(self, high, change_id, *, backfill_enabled, now=None):
        """只在当前代次第一次调用时固定历史上界。

        `high` 必须来自 dialogue.db 的 sqlite_sequence。关闭回填只会留下排除边界，
        后续重新打开不能解封该范围。
        """
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            current = self.db.execute(
                "SELECT * FROM learning_scope WHERE generation=?", (m["generation"],)
            ).fetchone()
            if current:
                return dict(current)
            reset_after = int(m["reset_after_seq"])
            started_high = max(reset_after, int(high))
            feedback = self.db.execute(
                "SELECT * FROM feedback_progress WHERE singleton=1"
            ).fetchone()
            stored_live_after = None if feedback is None else feedback["live_after_seq"]
            live_after = max(
                reset_after,
                int(stored_live_after) if stored_live_after is not None else int(high),
            )
            state = "pending" if backfill_enabled else "skipped_by_user"
            self.db.execute(
                """INSERT INTO learning_scope
                (generation,db_id,teacher_id,created,started_at,started_high,started_change,
                 live_after_seq,reset_after_seq,backfill_enabled,backfill_state,backfill_before_seq,updated)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    m["generation"], self.db_id, self.teacher_id, now, now, started_high,
                    int(change_id), live_after, reset_after, bool(backfill_enabled),
                    state, None if backfill_enabled else started_high, now,
                ),
            )
            for stream in (
                "backfill", "observe", "weekly", "monthly", "weekly_sample",
                "monthly_review", "recall", "induce", "check_sources", "revise",
            ):
                self.db.execute(
                    """INSERT INTO learning_progress(generation,stream,target_high,updated)
                       VALUES(?,?,?,?)""",
                    (m["generation"], stream, started_high, now),
                )
            return dict(self.db.execute(
                "SELECT * FROM learning_scope WHERE generation=?", (m["generation"],)
            ).fetchone())

    def ensure_learning_streams(self, *, now=None):
        now = time.time() if now is None else float(now)
        streams = (
            "backfill", "observe", "weekly", "monthly", "weekly_sample",
            "monthly_review", "recall", "induce", "check_sources", "revise",
        )
        with self._transaction(True) as m:
            scope = self.db.execute(
                "SELECT started_high FROM learning_scope WHERE generation=?", (m["generation"],)
            ).fetchone()
            if scope is None:
                return
            for stream in streams:
                self.db.execute(
                    """INSERT OR IGNORE INTO learning_progress(generation,stream,target_high,updated)
                       VALUES(?,?,?,?)""",
                    (m["generation"], stream, int(scope["started_high"]), now),
                )

    def ensure_learning_progress_stream(self, stream, *, target_high=None, now=None):
        """为按周期隔离的抽样流建立独立进度行。"""
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            scope = self.db.execute(
                "SELECT started_high FROM learning_scope WHERE generation=?", (m["generation"],)
            ).fetchone()
            if scope is None:
                return None
            target = int(scope["started_high"] if target_high is None else target_high)
            self.db.execute(
                """INSERT OR IGNORE INTO learning_progress(generation,stream,target_high,updated)
                   VALUES(?,?,?,?)""",
                (m["generation"], str(stream), target, now),
            )
            return dict(self.db.execute(
                "SELECT * FROM learning_progress WHERE generation=? AND stream=?",
                (m["generation"], str(stream)),
            ).fetchone())

    def stop_learning_backfill(self, *, reason="user_disabled", now=None):
        """停止尚未完成的首次历史范围，并永久封住未完成前缀。"""
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            row = self.db.execute(
                "SELECT * FROM learning_scope WHERE generation=?", (m["generation"],)
            ).fetchone()
            if row is None or row["backfill_state"] != "pending":
                return dict(row) if row else None
            self.db.execute(
                """UPDATE learning_scope SET backfill_enabled=0,backfill_state='stopped_by_user',
                   backfill_before_seq=started_high,updated=? WHERE generation=?""",
                (now, m["generation"]),
            )
            self.db.execute(
                """UPDATE learning_progress SET state='skipped',
                   target_high=(SELECT started_high FROM learning_scope WHERE generation=?),
                   updated=? WHERE generation=? AND stream='backfill'""",
                (m["generation"], now, m["generation"]),
            )
            self.db.execute(
                """UPDATE learning_jobs SET state='superseded',error='backfill_disabled',
                   claimed=NULL,updated=? WHERE generation=? AND kind='observe'
                   AND state IN ('pending','failed','running')""",
                (now, m["generation"]),
            )
            return dict(self.db.execute(
                "SELECT * FROM learning_scope WHERE generation=?", (m["generation"],)
            ).fetchone())

    def learning_progress(self, stream=None):
        with self._transaction() as m:
            if stream is None:
                rows = self.db.execute(
                    "SELECT * FROM learning_progress WHERE generation=? ORDER BY stream",
                    (m["generation"],),
                ).fetchall()
                return [dict(row) for row in rows]
            row = self.db.execute(
                "SELECT * FROM learning_progress WHERE generation=? AND stream=?",
                (m["generation"], str(stream)),
            ).fetchone()
            return dict(row) if row else None

    def update_learning_progress(self, stream, *, discovered=None, completed=None,
                                 target_high=None, state=None, last_success_period=None,
                                 oldest_gap=None, now=None):
        now = time.time() if now is None else float(now)
        fields = ["updated=?"]
        values = [now]
        for name, value in (
            ("discovered_seq", discovered), ("completed_seq", completed),
            ("target_high", target_high), ("state", state),
            ("last_success_period", last_success_period), ("oldest_gap", oldest_gap),
        ):
            if value is not None:
                fields.append(f"{name}=?")
                values.append(value)
        values.extend([self.generation, str(stream)])
        with self._transaction(True):
            self.db.execute(
                f"UPDATE learning_progress SET {', '.join(fields)} WHERE generation=? AND stream=?",
                values,
            )

    def ensure_learning_run(self, *, kind, period_key, high, change_id,
                            window_start=None, window_end=None, prompt_version="v1",
                            random_seed=None, now=None):
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            row = self.db.execute(
                """SELECT * FROM learning_runs
                   WHERE generation=? AND kind=? AND period_key=?
                   ORDER BY edition DESC LIMIT 1""",
                (m["generation"], str(kind), str(period_key)),
            ).fetchone()
            if row:
                return dict(row)
            run_id = f"{m['generation']}:{kind}:{period_key}:1"
            self.db.execute(
                """INSERT INTO learning_runs
                (id,generation,kind,period_key,edition,window_start,window_end,high,change_id,
                 prompt_version,random_seed,state,created,updated)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id, m["generation"], str(kind), str(period_key), 1,
                    window_start, window_end, int(high), int(change_id), str(prompt_version),
                    random_seed, "pending", now, now,
                ),
            )
            return dict(self.db.execute("SELECT * FROM learning_runs WHERE id=?", (run_id,)).fetchone())

    def learning_run(self, run_id):
        with self._transaction() as m:
            row = self.db.execute(
                "SELECT * FROM learning_runs WHERE id=? AND generation=?", (str(run_id), m["generation"])
            ).fetchone()
            return dict(row) if row else None

    def learning_runs_for(self, kind=None):
        with self._transaction() as m:
            if kind is None:
                rows = self.db.execute(
                    "SELECT * FROM learning_runs WHERE generation=? ORDER BY kind,period_key,edition",
                    (m["generation"],),
                )
            else:
                rows = self.db.execute(
                    """SELECT * FROM learning_runs
                       WHERE generation=? AND kind=? ORDER BY period_key,edition""",
                    (m["generation"], str(kind)),
                )
            return [dict(row) for row in rows]

    def update_learning_run(self, run_id, *, state=None, cursor=None, coverage=None,
                            random_seed=None, result_version=None, error=None, now=None):
        now = time.time() if now is None else float(now)
        fields = ["updated=?"]
        values = [now]
        for name, value in (
            ("state", state), ("cursor", cursor), ("coverage", coverage),
            ("random_seed", random_seed),
            ("result_version", result_version), ("error", error),
        ):
            if value is not None:
                fields.append(f"{name}=?")
                values.append(value)
        values.append(str(run_id))
        with self._transaction(True):
            self.db.execute(f"UPDATE learning_runs SET {', '.join(fields)} WHERE id=?", values)

    def advance_learning_run(self, run_id, cursor, *, state=None, coverage=None, now=None):
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            row = self.db.execute(
                "SELECT cursor FROM learning_runs WHERE id=? AND generation=?",
                (str(run_id), m["generation"]),
            ).fetchone()
            if row is None:
                raise Conflict("长期周期不存在")
            old = row["cursor"]
            try:
                old_value = int(old) if str(old).strip() else -1
                new_value = int(cursor)
            except (TypeError, ValueError) as exc:
                raise Conflict("长期周期游标无效") from exc
            if new_value < old_value:
                raise Conflict("长期周期游标倒退")
            fields = ["cursor=?", "updated=?"]
            values = [str(new_value), now]
            if state is not None:
                fields.append("state=?")
                values.append(str(state))
            if coverage is not None:
                fields.append("coverage=?")
                values.append(str(coverage))
            values.append(str(run_id))
            self.db.execute(
                f"UPDATE learning_runs SET {', '.join(fields)} WHERE id=? AND generation=?",
                (*values, m["generation"]),
            )

    def fail_learning_job(self, job_id, code, *, now=None):
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            row = self.db.execute(
                "SELECT attempts FROM learning_jobs WHERE id=? AND generation=? AND state='running'",
                (int(job_id), m["generation"]),
            ).fetchone()
            if row is None:
                return
            attempts = int(row["attempts"] or 1)
            delay = min(900.0, 5.0 * (2 ** max(0, attempts - 1)))
            state = "dead" if attempts >= 3 else "failed"
            self.db.execute(
                """UPDATE learning_jobs SET state=?,error=?,next_attempt=?,claimed=NULL,updated=?
                   WHERE id=? AND generation=?""",
                (state, str(code or "failed")[:64], now + delay, now, int(job_id), m["generation"]),
            )

    def discover_learning_page(self, run_id, *, stream, after_seq, high,
                               start=None, end=None, limit=200, min_seq=None,
                               exclude_streams=("observe", "backfill"), only_targets=None,
                               now=None):
        """固定高水位按 seq 扫描一页，并登记可重放的目标段。

        页游标推进包含非 speech 行和时间窗外行；只有当前授权自然日内的双方
        speech 才进入 learning_inputs。这样空页、序号空洞和被清理的行都能安全
        结案，重启也不会把同一来源再算成一份新证据。
        """
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            run = self.db.execute(
                "SELECT * FROM learning_runs WHERE id=? AND generation=?",
                (str(run_id), m["generation"]),
            ).fetchone()
            if run is None:
                raise Conflict("长期周期不存在")
            frozen_high = min(int(high), int(run["high"]))
            lower_bound = int(m["reset_after_seq"])
            if min_seq is not None:
                lower_bound = max(lower_bound, int(min_seq))
            cursor = max(int(after_seq), lower_bound)
            excluded = tuple(str(item) for item in (exclude_streams or ()) if str(item))
            # 重试已发现的一页时沿用原来的目标集合和页尾。撤回/删除后
            # 由取材器重新核对 seq/revision，不能另建一页绕过仍待处理的输入。
            saved = self.db.execute(
                "SELECT * FROM learning_segments WHERE run_id=? AND stream=? AND json_extract(payload,'$.page_after')=?",
                (run_id, stream, cursor),
            ).fetchone()
            if saved:
                payload = json.loads(saved["payload"])
                if "page_end" in payload:
                    next_cursor = int(payload["page_end"])
                    targets = payload["targets"]
                else:
                    # v3/v4 旧页的页尾在稳定页 ID 中；生产任务已保存目标列表。
                    next_cursor = int(saved["id"].rsplit(":page:", 1)[1].split(":", 1)[0].split("-", 1)[1])
                    job = self.db.execute("SELECT payload FROM learning_jobs WHERE run_id=? AND dedupe=?",
                                          (run_id, f"{run_id}:observe:{saved['id']}")).fetchone()
                    targets = json.loads(job[0])["targets"] if job else [dict(row) for row in self.db.execute(
                        "SELECT seq,source_revision AS revision FROM learning_inputs WHERE segment_id=? ORDER BY seq",
                        (saved["id"],),
                    )]
                return {"run_id": run_id, "stream": stream, "after_seq": cursor, "next_seq": next_cursor,
                        "high": frozen_high, "more": next_cursor < frozen_high, "min_seq": lower_bound,
                        "segments": [dict(id=saved["id"], epoch=saved["epoch"], start_seq=saved["start_seq"],
                                          end_seq=saved["end_seq"], targets=targets)]}
            raw_rows = self.history.execute(
                """SELECT seq,revision,epoch,role,kind,occurred_at,turn_id,group_seq
                   FROM dialogue_entries WHERE seq>? AND seq<=? ORDER BY seq LIMIT ?""",
                (cursor, frozen_high, max(1, int(limit))),
            ).fetchall()
            next_cursor = int(raw_rows[-1]["seq"]) if raw_rows else frozen_high
            exclusions = [
                (int(row[0]), int(row[1]) if row[1] is not None else 2**63 - 1)
                for row in self.db.execute(
                    "SELECT after_seq,through_seq FROM learning_exclusions WHERE generation=?",
                    (m["generation"],),
                )
            ]
            rows = [
                row for row in raw_rows
                if not any(after < int(row["seq"]) <= through for after, through in exclusions)
            ]
            if excluded and raw_rows:
                marks = ",".join("?" for _ in raw_rows)
                seen = self.db.execute(
                    f"""SELECT seq,source_revision FROM learning_inputs
                        WHERE generation=? AND stream IN ({','.join('?' for _ in excluded)})
                          AND (seq,source_revision) IN ({','.join('(?,?)' for _ in raw_rows)})""",
                    [m["generation"], *excluded, *[
                        value for row in raw_rows for value in (int(row["seq"]), int(row["revision"]))
                    ]],
                ).fetchall()
                seen_keys = {(int(row["seq"]), int(row["source_revision"])) for row in seen}
                rows = [
                    row for row in raw_rows
                    if (int(row["seq"]), int(row["revision"])) not in seen_keys
                ]
            target_rows = []
            for row in rows:
                stamp = row["occurred_at"]
                in_window = (
                    (start is None or (stamp is not None and float(stamp) >= float(start)))
                    and (end is None or (stamp is not None and float(stamp) < float(end)))
                )
                if (
                    in_window
                    and row["kind"] == "speech"
                    and row["role"] in {"user", "assistant"}
                    and int(row["seq"]) > lower_bound
                    and (
                        only_targets is None
                        or int(only_targets.get(int(row["seq"]), 0)) == int(row["revision"])
                    )
                ):
                    target_rows.append(row)
            # 整页只推进一次游标，避免跳过同页另一个 epoch 的目标。
            first, last, segment_epoch = cursor + 1, next_cursor, -m["generation"]
            if target_rows:
                first, last = target_rows[0]["seq"], target_rows[-1]["seq"]
                epochs = {row["epoch"] for row in target_rows}
                segment_epoch = epochs.pop() if len(epochs) == 1 else -1
            segment_id = f"{run_id}:page:{cursor}-{next_cursor}:e{segment_epoch}"
            targets = [{"seq": row["seq"], "revision": row["revision"]} for row in target_rows]
            self.db.execute(
                """INSERT INTO learning_segments
                   (id,generation,stream,run_id,epoch,start_seq,end_seq,state,payload,created,updated)
                   VALUES(?,?,?,?,?,?,?,'pending',?,?,?)""",
                (segment_id, m["generation"], stream, run_id, segment_epoch, first, last,
                 json.dumps({"page_after": cursor, "page_high": frozen_high, "page_end": next_cursor, "targets": targets}), now, now),
            )
            self.db.executemany(
                """INSERT OR IGNORE INTO learning_inputs
                   (generation,stream,seq,source_revision,epoch,segment_id,state,reason,discovered_at)
                   VALUES(?,?,?,?,?,?,'pending','observation',?)""",
                [(m["generation"], stream, row["seq"], row["revision"], row["epoch"], segment_id, now) for row in target_rows],
            )
            self.db.execute(
                """UPDATE learning_progress SET discovered_seq=max(discovered_seq,?),
                   target_high=?,updated=? WHERE generation=? AND stream=?""",
                (next_cursor, frozen_high, now, m["generation"], stream),
            )
            return {
                "run_id": str(run_id), "stream": stream, "after_seq": cursor,
                "next_seq": next_cursor, "high": frozen_high, "more": next_cursor < frozen_high,
                "min_seq": lower_bound, "segments": [dict(id=segment_id, epoch=segment_epoch, start_seq=first,
                                                          end_seq=last, targets=targets)],
            }

    def create_learning_job(self, run_id, *, kind, step=0, payload=None, dedupe=None, now=None):
        now = time.time() if now is None else float(now)
        dedupe = dedupe or f"{run_id}:{kind}:{step}"
        with self._transaction(True) as m:
            run = self.db.execute(
                "SELECT generation FROM learning_runs WHERE id=? AND generation=?",
                (str(run_id), m["generation"]),
            ).fetchone()
            if run is None:
                raise Conflict("学习周期不存在")
            self.db.execute(
                """INSERT OR IGNORE INTO learning_jobs
                (run_id,generation,kind,state,step,payload,dedupe,created,updated)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    str(run_id), m["generation"], str(kind), "pending", int(step),
                    json.dumps(payload or {}, ensure_ascii=False), str(dedupe), now, now,
                ),
            )
            row = self.db.execute("SELECT * FROM learning_jobs WHERE dedupe=?", (str(dedupe),)).fetchone()
            return dict(row)

    def claim_learning_job(self, now=None):
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            row = self.db.execute(
                """SELECT * FROM learning_jobs WHERE generation=?
                   AND ((state='pending' AND next_attempt<=?) OR
                        (state='failed' AND next_attempt<=?))
                   ORDER BY id LIMIT 1""",
                (m["generation"], now, now),
            ).fetchone()
            if row is None:
                return None
            self.db.execute(
                """UPDATE learning_jobs SET state='running',attempts=attempts+1,
                   claimed=?,updated=? WHERE id=?""",
                (now, now, row["id"]),
            )
            result = dict(self.db.execute("SELECT * FROM learning_jobs WHERE id=?", (row["id"],)).fetchone())
            result["payload"] = json.loads(result["payload"] or "{}")
            return result

    def finish_learning_job(self, job_id, *, state="done", result=None, error=None, now=None):
        now = time.time() if now is None else float(now)
        with self._transaction(True):
            self.db.execute(
                """UPDATE learning_jobs SET state=?,result=?,error=?,claimed=NULL,updated=? WHERE id=?""",
                (str(state), json.dumps(result or {}, ensure_ascii=False), error, now, int(job_id)),
            )

    def recover_learning_jobs(self):
        with self._transaction(True):
            self.db.execute(
                "UPDATE learning_jobs SET state='pending',claimed=NULL,updated=? WHERE state='running'",
                (time.time(),),
            )

    def requeue_learning_jobs(self):
        with self._transaction(True):
            self.db.execute(
                """UPDATE learning_jobs SET state='pending',claimed=NULL,next_attempt=0,
                   error=NULL,updated=? WHERE state IN ('failed','dead','blocked')""",
                (time.time(),),
            )

    def retry_learning_job(self, job_id):
        with self._transaction(True) as m:
            row = self.db.execute(
                "SELECT * FROM learning_jobs WHERE id=? AND generation=?",
                (int(job_id), m["generation"]),
            ).fetchone()
            if row is None:
                raise Conflict("长期任务不存在")
            if row["state"] not in {"failed", "dead", "blocked", "superseded"}:
                raise Conflict("只能重试失败或被阻塞的长期任务")
            self.db.execute(
                """UPDATE learning_jobs SET state='pending',claimed=NULL,next_attempt=0,
                   error=NULL,updated=? WHERE id=? AND generation=?""",
                (time.time(), int(job_id), m["generation"]),
            )
            return dict(self.db.execute("SELECT * FROM learning_jobs WHERE id=?", (int(job_id),)).fetchone())

    def learning_jobs(self, *, failed_only=False, limit=100):
        with self._transaction() as m:
            states = ("failed", "dead", "blocked") if failed_only else None
            if states:
                marks = ",".join("?" for _ in states)
                rows = self.db.execute(
                    f"""SELECT * FROM learning_jobs WHERE generation=? AND state IN ({marks})
                        ORDER BY updated DESC,id DESC LIMIT ?""",
                    (m["generation"], *states, max(1, int(limit))),
                )
            else:
                rows = self.db.execute(
                    """SELECT * FROM learning_jobs WHERE generation=?
                       ORDER BY updated DESC,id DESC LIMIT ?""",
                    (m["generation"], max(1, int(limit))),
                )
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["payload"] = json.loads(item["payload"] or "{}")
                    item["result"] = json.loads(item["result"] or "{}")
                except (TypeError, ValueError):
                    item["payload"] = {}
                    item["result"] = {}
                result.append(item)
            return result

    def start_learning_job(self, job_id, *, now=None, prompt_version=None):
        """领取一个长期任务；重复调用不会增加尝试次数。"""
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            row = self.db.execute(
                "SELECT * FROM learning_jobs WHERE id=? AND generation=?",
                (int(job_id), m["generation"]),
            ).fetchone()
            if row is None:
                raise Conflict("长期任务不存在")
            if row["state"] == "done":
                return dict(row)
            if row["state"] == "running":
                # 领取者可能仍在另一消费者中；没有领取令牌时不能并行
                # 重发同一批模型请求。服务重启由 recover_learning_jobs()
                # 把无主 running 任务显式放回 pending。
                return None
            if row["state"] not in {"pending", "failed"} or float(row["next_attempt"] or 0) > now:
                return None
            self.db.execute(
                """UPDATE learning_jobs SET state='running',attempts=attempts+1,
                   claimed=?,updated=? WHERE id=?""",
                (now, now, int(job_id)),
            )
            if prompt_version is not None:
                self.db.execute("UPDATE learning_runs SET prompt_version=?,error=NULL WHERE id=?",
                                (prompt_version, row["run_id"]))
            return dict(self.db.execute("SELECT * FROM learning_jobs WHERE id=?", (int(job_id),)).fetchone())

    def ensure_learning_segment(self, *, run_id, generation, stream, epoch,
                                start_seq, end_seq, day_start=None, day_end=None,
                                payload=None, now=None):
        now = time.time() if now is None else float(now)
        segment_id = f"{run_id}:segment:{int(start_seq)}-{int(end_seq)}"
        with self._transaction(True) as m:
            if int(generation) != int(m["generation"]):
                raise Conflict("长期任务代次已变化")
            self.db.execute(
                """INSERT OR IGNORE INTO learning_segments
                   (id,generation,stream,run_id,epoch,start_seq,end_seq,day_start,day_end,
                    state,overlap,payload,created,updated)
                   VALUES(?,?,?,?,?,?,?,?,?,'pending',0,?,?,?)""",
                (
                    segment_id, int(generation), str(stream), str(run_id), int(epoch),
                    int(start_seq), int(end_seq), day_start, day_end,
                    json.dumps(payload or {}, ensure_ascii=False), now, now,
                ),
            )
            return dict(self.db.execute("SELECT * FROM learning_segments WHERE id=?", (segment_id,)).fetchone())

    def learning_segment(self, segment_id):
        with self._transaction() as m:
            row = self.db.execute(
                "SELECT * FROM learning_segments WHERE id=? AND generation=?",
                (str(segment_id), m["generation"]),
            ).fetchone()
            return dict(row) if row else None

    def finish_learning_page(self, job_id, *, segment_id, run_id, stream, cursor,
                             result=None, now=None):
        """在同一事务内结案页、来源输入、段和周期游标。"""
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            job = self.db.execute(
                "SELECT * FROM learning_jobs WHERE id=? AND generation=?",
                (int(job_id), m["generation"]),
            ).fetchone()
            if job is None:
                raise Conflict("长期任务不存在")
            if job["state"] == "done":
                return dict(job)
            self.db.execute(
                """UPDATE learning_inputs SET state='done',completed_at=?,job_id=?
                   WHERE generation=? AND stream=? AND segment_id=?
                     AND state IN ('pending','running')""",
                (now, int(job_id), m["generation"], str(stream), str(segment_id)),
            )
            self.db.execute(
                "UPDATE learning_segments SET state='done',updated=? WHERE id=? AND generation=?",
                (now, str(segment_id), m["generation"]),
            )
            self.db.execute(
                """UPDATE learning_jobs SET state='done',result=?,error=NULL,claimed=NULL,updated=?
                   WHERE id=? AND generation=?""",
                (json.dumps(result or {}, ensure_ascii=False), now, int(job_id), m["generation"]),
            )
            self.db.execute(
                "UPDATE learning_runs SET cursor=?,state='running',updated=? WHERE id=? AND generation=?",
                (str(cursor), now, str(run_id), m["generation"]),
            )
            return dict(self.db.execute("SELECT * FROM learning_jobs WHERE id=?", (int(job_id),)).fetchone())

    def learning_objects(self, table, *, run_id=None, generation=None):
        if table not in {"observations", "learning_findings"}:
            raise ValueError("不允许读取的长期对象表")
        with self._transaction() as m:
            generation = m["generation"] if generation is None else int(generation)
            where = ["generation=?", "invalid IS NULL"]
            args = [generation]
            if run_id is not None:
                where.append("run_id=?")
                args.append(str(run_id))
            return [
                dict(row)
                for row in self.db.execute(
                    f"SELECT * FROM {table} WHERE {' AND '.join(where)} ORDER BY created,id", args
                )
            ]

    def learning_refs_for(self, object_type, object_ids=(), *, generation=None):
        with self._transaction() as m:
            generation = m["generation"] if generation is None else int(generation)
            args = [generation, str(object_type)]
            sql = """SELECT * FROM learning_refs
                     WHERE generation=? AND object_type=? AND invalid IS NULL"""
            ids = [str(item) for item in object_ids]
            if ids:
                marks = ",".join("?" for _ in ids)
                sql += f" AND object_id IN ({marks})"
                args.extend(ids)
            sql += " ORDER BY seq,source_revision,part_index,id"
            return [dict(row) for row in self.db.execute(sql, args)]

    def learning_refs_for_habit(self, habit_id, revision=None):
        object_ids = [f"{int(habit_id)}:{int(revision)}"] if revision is not None else []
        with self._transaction() as m:
            sql = """SELECT * FROM learning_refs
                     WHERE generation=? AND object_type='habit' AND invalid IS NULL"""
            args = [m["generation"]]
            if object_ids:
                sql += " AND object_id IN (?)"
                args.append(object_ids[0])
            else:
                sql += " AND object_id LIKE ?"
                args.append(f"{int(habit_id)}:%")
            sql += " ORDER BY seq,source_revision,part_index,id"
            return [dict(row) for row in self.db.execute(sql, args)]

    def finish_learning_review(self, job_id, *, run_id, reviews=(), decisions=(),
                               result=None, now=None):
        now = time.time() if now is None else float(now)
        with self._transaction(True) as m:
            job = self.db.execute(
                "SELECT * FROM learning_jobs WHERE id=? AND generation=?",
                (int(job_id), m["generation"]),
            ).fetchone()
            if job is None:
                raise Conflict("长期复核任务不存在")
            if job["state"] == "done":
                return
            for item in reviews:
                self.db.execute(
                    """INSERT OR REPLACE INTO learning_reviews
                       (generation,run_id,habit_id,revision,result,refs,reason,created)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        m["generation"], str(run_id), int(item["id"]), int(item["revision"]),
                        str(item["result"]), json.dumps(item.get("refs", []), ensure_ascii=False),
                        str(item.get("reason", "")), now,
                    ),
                )
            for item in decisions:
                self.db.execute(
                    """INSERT INTO learning_decisions
                       (generation,habit_id,revision,run_id,authority,op,through_seq,reason_code,payload,created)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        m["generation"], item.get("habit_id"), item.get("revision"), str(run_id),
                        str(item.get("authority", "inferred")), str(item["op"]), int(item.get("through_seq", 0)),
                        str(item.get("reason_code", "")),
                        json.dumps(item.get("payload", {}), ensure_ascii=False), now,
                    ),
                )
            self.db.execute(
                """UPDATE learning_jobs SET state='done',result=?,error=NULL,claimed=NULL,updated=?
                   WHERE id=? AND generation=?""",
                (json.dumps(result or {}, ensure_ascii=False), now, int(job_id), m["generation"]),
            )
            self.db.execute(
                "UPDATE learning_runs SET state='done',updated=? WHERE id=? AND generation=?",
                (now, str(run_id), m["generation"]),
            )

    def commit_learning_revision(self, job_id, batch, *, reviews=(), decisions=(),
                                 links=(), result=None, now=None):
        """把长期修订的学习记录与现有版本发布挂在同一发布事务上。"""
        now = time.time() if now is None else float(now)

        def hook(version, added_ids):
            with self._transaction(True) as m:
                job = self.db.execute(
                    "SELECT * FROM learning_jobs WHERE id=? AND generation=?",
                    (int(job_id), m["generation"]),
                ).fetchone()
                if job is None:
                    raise Conflict("长期修订任务不存在")
                if job["state"] == "done":
                    return
                run_id = str(job["run_id"])
                for item in reviews:
                    self.db.execute(
                        """INSERT OR REPLACE INTO learning_reviews
                           (generation,run_id,habit_id,revision,result,refs,reason,created)
                           VALUES(?,?,?,?,?,?,?,?)""",
                        (
                            m["generation"], run_id, int(item["id"]), int(item["revision"]),
                            str(item["result"]), json.dumps(item.get("refs", []), ensure_ascii=False),
                            str(item.get("reason", "")), now,
                        ),
                    )
                for item in decisions:
                    current = self.db.execute(
                        "SELECT revision FROM publication_items WHERE version=? AND habit_id=?",
                        (version, item["habit_id"]),
                    ).fetchone()
                    if current is None:
                        raise Conflict("长期修订决定目标缺失")
                    self.db.execute(
                        """INSERT INTO learning_decisions
                           (generation,habit_id,revision,run_id,authority,op,through_seq,reason_code,payload,created)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (
                            m["generation"], item["habit_id"], current["revision"], run_id,
                            str(item.get("authority", "inferred")), str(item["op"]),
                            int(item.get("through_seq", 0)), str(item.get("reason_code", "")),
                            json.dumps(item.get("payload", {}), ensure_ascii=False), now,
                        ),
                    )
                resolved_ids = list(added_ids)
                for link in links:
                    habit_id = link.get("habit_id")
                    if habit_id is None:
                        index = int(link["new_index"])
                        if index < 0 or index >= len(resolved_ids):
                            raise Conflict("长期修订新条目映射缺失")
                        habit_id = resolved_ids[index]
                    row = self.db.execute(
                        "SELECT revision FROM publication_items WHERE version=? AND habit_id=?",
                        (version, int(habit_id)),
                    ).fetchone()
                    if row is None:
                        raise Conflict("长期修订引用目标缺失")
                    revision = int(row["revision"])
                    if "revision" in link and link["revision"] != revision:
                        raise Conflict("补证目标的修订号已变化")
                    for ref in link.get("refs", ()):
                        self._check_source_position(m, ref["seq"], ref["revision"], ref.get("part_index", -1))
                        self.db.execute(
                            """INSERT OR IGNORE INTO learning_refs
                               (id,generation,object_type,object_id,seq,source_revision,part_index,
                                purpose,for_seq,start_offset,end_offset,invalid)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)""",
                            (
                                uuid.uuid4().hex, m["generation"], "habit", f"{habit_id}:{revision}",
                                int(ref["seq"]), int(ref["revision"]), int(ref.get("part_index", -1)),
                                str(ref.get("purpose", "support")), ref.get("for_seq"),
                                int(ref.get("start_offset", 0)), int(ref.get("end_offset", 0)),
                            ),
                        )
                self.db.execute(
                    """UPDATE learning_jobs SET state='done',result=?,error=NULL,claimed=NULL,
                       updated=? WHERE id=? AND generation=?""",
                    (json.dumps(dict(result or {}, version=version), ensure_ascii=False),
                     now, int(job_id), m["generation"]),
                )
                self.db.execute(
                    "UPDATE learning_runs SET state='done',result_version=?,updated=? WHERE id=? AND generation=?",
                    (version, now, run_id, m["generation"]),
                )

        with self._transaction() as m:
            existing = self.db.execute(
                "SELECT version FROM publications WHERE operation_id=?", (batch.operation_id,)
            ).fetchone() if batch.operation_id else None
            if existing:
                return int(existing["version"])
            job = self.db.execute(
                "SELECT state FROM learning_jobs WHERE id=? AND generation=?",
                (int(job_id), m["generation"]),
            ).fetchone()
            if job is None or job["state"] == "done":
                raise Conflict("长期修订任务已结案或不存在")
        if not batch.changes and links:
            # 仅补证不改变注入正文，与学习结案一起提交到该修订。
            with self._reserve_sources(), self._transaction(True) as m:
                self._current(m)
                if batch.base_version != m["head"] or batch.generation != m["generation"] or m["paused"]:
                    raise Conflict("补证目标版本或代次已变化")
                hook(m["head"], [])
                return m["head"]
        return self.publish(batch, _hook=hook)

    def record_learning_object(self, table, *, object_id, generation=None, payload=None,
                               status="pending", run_id=None, segment_id=None, origin=None):
        """写入观察/归纳的结构化结果，不接受原始正文表名或动态列名。"""
        allowed = {"observations", "learning_findings"}
        if table not in allowed:
            raise ValueError("不允许的学习对象表")
        now = time.time()
        with self._transaction(True) as m:
            generation = m["generation"] if generation is None else int(generation)
            if table == "observations":
                self.db.execute(
                    """INSERT OR REPLACE INTO observations
                       (id,generation,run_id,segment_id,status,payload,created,invalid)
                       VALUES(?,?,?,?,?,?,?,NULL)""",
                    (str(object_id), generation, run_id, segment_id, str(status),
                     json.dumps(payload or {}, ensure_ascii=False), now),
                )
            else:
                self.db.execute(
                    """INSERT OR REPLACE INTO learning_findings
                       (id,generation,run_id,origin,status,payload,created,invalid)
                       VALUES(?,?,?,?,?,?,?,NULL)""",
                    (str(object_id), generation, run_id, str(origin or "observation"),
                     str(status), json.dumps(payload or {}, ensure_ascii=False), now),
                )

    def record_learning_ref(self, *, object_type, object_id, seq, source_revision,
                            part_index=-1, purpose="context", for_seq=None,
                            start_offset=0, end_offset=0, ref_id=None):
        ref_id = ref_id or uuid.uuid4().hex
        with self._transaction(True) as m:
            self.db.execute(
                """INSERT OR IGNORE INTO learning_refs
                (id,generation,object_type,object_id,seq,source_revision,part_index,
                 purpose,for_seq,start_offset,end_offset,invalid)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)""",
                (ref_id, m["generation"], str(object_type), str(object_id), int(seq),
                 int(source_revision), int(part_index), str(purpose),
                 None if for_seq is None else int(for_seq), int(start_offset), int(end_offset)),
            )
        return ref_id

    def learning_status(self):
        with self._transaction() as m:
            scope = self.db.execute(
                "SELECT * FROM learning_scope WHERE generation=?", (m["generation"],)
            ).fetchone()
            runs = self.db.execute(
                "SELECT state,count(*) AS count FROM learning_runs WHERE generation=? GROUP BY state",
                (m["generation"],),
            ).fetchall()
            jobs = self.db.execute(
                "SELECT state,count(*) AS count FROM learning_jobs WHERE generation=? GROUP BY state",
                (m["generation"],),
            ).fetchall()
            return {
                "scope": dict(scope) if scope else None,
                "progress": [dict(row) for row in self.db.execute(
                    "SELECT * FROM learning_progress WHERE generation=? ORDER BY stream", (m["generation"],)
                )],
                "runs": {row["state"]: row["count"] for row in runs},
                "jobs": {row["state"]: row["count"] for row in jobs},
                "observations": self.db.execute(
                    "SELECT count(*) FROM observations WHERE generation=? AND invalid IS NULL", (m["generation"],)
                ).fetchone()[0],
                "findings": self.db.execute(
                    "SELECT count(*) FROM learning_findings WHERE generation=? AND invalid IS NULL", (m["generation"],)
                ).fetchone()[0],
                "failed_jobs": self.db.execute(
                    """SELECT count(*) FROM learning_jobs WHERE generation=?
                       AND state IN ('failed','dead','blocked')""", (m["generation"],)
                ).fetchone()[0],
                "cleanup_pending": self.db.execute(
                    """SELECT count(*) FROM cleanup_pending WHERE generation=?
                       AND state NOT IN ('done','cancelled')""", (m["generation"],)
                ).fetchone()[0],
            }

    def reset(self, preview, *, anchor_serial=None):
        with self._transaction(True) as m:
            high = self._current(m)
            if dict(m, high=high) != preview:
                raise Conflict("重置范围已改变，请重新预览")
            anchor_meta = self.anchors.meta()
            if anchor_serial is not None and anchor_meta["serial"] != anchor_serial:
                raise Conflict("锚定资料在预览后已变化")
            self.anchors.reset(anchor_meta, high)
            for table in (
                "feedback_links",
                "feedback_candidates",
                "feedback_decisions",
                "feedback_sources",
                "feedback_jobs",
                "feedback_inputs",
                "preference_migrations",
                "cleanup_pending",
                "learning_reviews",
                "learning_decisions",
                "learning_refs",
                "learning_findings",
                "observations",
                "learning_inputs",
                "learning_segments",
                "learning_jobs",
                "learning_runs",
                "learning_progress",
                "learning_exclusions",
                "learning_scope",
                "decisions",
                "habit_merges",
                "evidence_refs",
                "publication_items",
                "habit_revisions",
                "habits",
                "publications",
            ):
                self.db.execute(f"DELETE FROM {table}")
            now = time.time()
            self.db.execute(
                """UPDATE style_meta SET head=0,generation=generation+1,invalidation=invalidation+1,
                               reset_after_seq=?,verified_high=?,reset_at=?""",
                (high, high, now),
            )
            self.db.execute(
                """UPDATE feedback_progress SET live_after_seq=?,discovered_seq=?,completed_seq=?,
                   backfill_before_seq=NULL,disabled_from_seq=NULL,disabled_until_seq=NULL,
                   disabled_open=0,updated=? WHERE singleton=1""",
                (high, high, high, now),
            )
        self._last = None
        self.checkpoint()
        log_style_event("reset", generation=m["generation"] + 1, progress=high)
