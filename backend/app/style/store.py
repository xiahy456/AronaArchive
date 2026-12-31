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
from .inject import validate_content
from .schema import (
    APPLICATION_ID,
    SCHEMA,
    V1_SCHEMA,
    V2_STATEMENTS,
    VERSION,
    Change,
    ChangeSet,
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
        self._last = None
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
            self.files = [(p, p.stat().st_ino) for p in (path, dialogue)]
            self._upgrade_v1()
            self._check_schema()
            self.db.execute("PRAGMA secure_delete=ON")
            self.db.execute("PRAGMA synchronous=FULL")
            with self._transaction() as current:
                meta = current
            if meta["generation"] < self.generation:
                raise Conflict("Style 库早于最近一次重置，请核对备份")
            if meta["generation"] > self.generation:
                # 上次重置已提交，但更新外部防回滚标记前退出。
                self._save_generation(meta["generation"])
        except BaseException:
            self.close()
            raise

    def _create(self, high, cursor):
        if any(
            p.exists()
            for p in (self.path, self.owner, Path(str(self.path) + "-wal"), Path(str(self.path) + "-shm"))
        ):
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
            db.commit()
        with self.owner.open("x", encoding="utf-8") as f:
            json.dump(dict(teacher_id=teacher, account=self.account, generation=1), f)
        log_style_event("init", progress=cursor)

    def _identity(self):
        data = json.loads(self.owner.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("account") != self.account:
            raise Conflict("老师账号绑定变化，请核对资料目录")
        generation = data.get("generation")
        if type(generation) is not int or generation < 1:
            raise Conflict("缺少有效的资料重置标记")
        return str(uuid.UUID(str(data.get("teacher_id")))), generation

    def _save_generation(self, generation):
        temp = self.owner.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            with temp.open("x", encoding="utf-8") as handle:
                json.dump(dict(teacher_id=self.teacher_id, account=self.account, generation=generation), handle)
                handle.flush()
                os.fsync(handle.fileno())
            temp.replace(self.owner)
            self.generation = generation
        finally:
            temp.unlink(missing_ok=True)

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

    def _upgrade_v1(self):
        """只升级经过严格验证的 v1，先做一致性备份，任何失败保持原库。"""
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version == VERSION:
            return
        app_id = self.db.execute("PRAGMA application_id").fetchone()[0]
        if version != 1 or app_id != APPLICATION_ID:
            raise Conflict("Style 库结构、版本或完整性异常")
        with closing(sqlite3.connect(":memory:")) as expected:
            expected.executescript(V1_SCHEMA)
            expected_sql = dict(
                expected.execute("SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")
            )
        actual_sql = dict(
            self.db.execute("SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")
        )
        meta = self.db.execute("SELECT * FROM style_meta WHERE singleton=1").fetchone()
        if (
            actual_sql != expected_sql
            or meta is None
            or meta["db_id"] != self.db_id
            or meta["teacher_id"] != self.teacher_id
            or meta["generation"] > self.generation
            or meta["head"] != self.db.execute("SELECT coalesce(max(version),0) FROM publications").fetchone()[0]
            or self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
            or self.db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise Conflict("旧版 Style 库不完整或绑定不一致，未升级")
        backup_dir = self.path.parent / "style-backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / f"{self.path.stem}-v1-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.db"
        with closing(sqlite3.connect(backup_path)) as dst:
            self.db.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise Conflict("旧版 Style 备份校验失败，未升级")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for statement in V2_STATEMENTS:
                self.db.execute(statement)
            self.db.execute(
                "INSERT INTO feedback_progress(singleton,discovered_seq,completed_seq,updated) VALUES(1,0,0,?)",
                (time.time(),),
            )
            self.db.execute(f"PRAGMA user_version={VERSION}")
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        log_style_event("upgrade", version=2)

    def close(self):
        with self.lock:
            self._last = None
            if hasattr(self, "db"):
                self.db.close()
            self.history.close()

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
                    self.db.execute(f"ROLLBACK TO {savepoint}")
                    self.db.execute(f"RELEASE {savepoint}")
                    raise
                return
            self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield self._meta()
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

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
        return version

    def _guard(self, m):
        return f"{self.db_id}:{self.teacher_id}:{m['generation']}:{m['invalidation']}:{m['change_id']}"

    def valid(self, guard):
        with self._transaction() as m:
            return self._guard(m) == guard and self._boundary(m)[1] == m["change_id"]

    def reconcile(self, *, pages=None):
        """以实际 change_id 分页；每页清理与消费进度同事务提交。"""
        with self._transaction() as m:
            _, end = self._boundary(m)
            if end == m["change_id"]:
                return True
        while pages is None or pages > 0:
            with self._transaction(True) as m:
                high, _ = self._boundary(m)
                cursor = m["change_id"]
                if cursor >= end:
                    return True
                events = change_page(self.history, cursor, min(500, end - cursor))
                changed = set()
                for event in events:
                    reason = event["reason"]
                    if event["change_id"] != cursor + 1 or reason not in {"recall", "manual", "retention"}:
                        raise Conflict("变更记录不连续或未知")
                    cursor = event["change_id"]
                    # 部分撤回也改变整行 revision；旧版的分段须重新核验，不猜测剩余语境。
                    refs = self.db.execute(
                        """UPDATE evidence_refs SET invalid=?
                        WHERE seq=? AND source_revision=? AND invalid IS NULL RETURNING habit_id,revision""",
                        (reason, event["seq"], event["old_revision"]),
                    ).fetchall()
                    self.db.execute(
                        """UPDATE feedback_links SET invalid=? WHERE seq=? AND source_revision=?
                           AND invalid IS NULL""",
                        (reason, event["seq"], event["old_revision"]),
                    )
                    for cand in self.db.execute(
                        "SELECT id,evidence FROM feedback_candidates WHERE generation=? AND status='candidate'",
                        (m["generation"],),
                    ).fetchall():
                        try:
                            evidence = json.loads(cand["evidence"])
                        except (TypeError, ValueError):
                            evidence = []
                        if any(
                            isinstance(e, dict)
                            and e.get("seq") == event["seq"]
                            and e.get("revision", e.get("source_revision")) == event["old_revision"]
                            for e in evidence
                        ):
                            self.db.execute(
                                "UPDATE feedback_candidates SET status='invalid' WHERE id=?",
                                (cand["id"],),
                            )
                    p = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
                    self.db.execute(
                        """UPDATE feedback_inputs SET state='invalid',reason=?,completed_at=?
                           WHERE generation=? AND seq=? AND source_revision=?
                           AND state IN ('pending','failed','running')""",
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
                        self.db.execute(
                            """INSERT OR IGNORE INTO feedback_inputs
                               (generation,seq,source_revision,epoch,job_id,state,reason,discovered_at)
                               SELECT ?,?,?,?,NULL,'pending','recall_residual',? FROM dialogue_entries
                               WHERE seq=? AND revision=? AND role='user' AND kind='speech'""",
                            (m["generation"], event["seq"], new_rev,
                             self.history.execute(
                                 "SELECT epoch FROM dialogue_entries WHERE seq=?", (event["seq"],)
                             ).fetchone()[0] if self.history.execute(
                                 "SELECT epoch FROM dialogue_entries WHERE seq=?", (event["seq"],)
                             ).fetchone() else 0,
                             time.time(), event["seq"], new_rev),
                        )
                    for habit, rev in refs:
                        if self.db.execute(
                            """UPDATE habit_revisions SET invalid=?,content=NULL,status='disabled'
                                WHERE habit_id=? AND revision=? AND invalid IS NULL
                                AND (?='recall' OR summary=0 OR status='candidate')""",
                            (reason, habit, rev, reason),
                        ).rowcount:
                            changed.add(habit)
                if not events:
                    raise Conflict("原始变更记录缺失")
                if changed:
                    self._commit(m, self._items(m["head"]), high, "system", "对话依据失效", invalidate=True)
                self.db.execute("UPDATE style_meta SET change_id=?,verified_high=?", (cursor, high))
            log_style_event(
                "reconcile", progress=cursor, changed=len(changed), evidence=[e["seq"] for e in events]
            )
            if cursor >= end:
                return True
            if pages is not None:
                pages -= 1
        return False

    def _current(self, m):
        high, cursor = self._boundary(m)
        if cursor != m["change_id"]:
            raise Conflict("对话依据已变化，须重新核对")
        return high

    def snapshot(self):
        with self._transaction() as m:
            self._current(m)
            guard = self._guard(m)
            try:
                items = self._items(m["head"])
                contents = tuple(
                    r["content"] for r in items.values() if r["status"] == "active" and not r["invalid"]
                )
                # 即使最后一条被停用，guard 也必须变化，让在途草稿和思考失效。
                result = StyleSnapshot(m["head"], guard, contents)
            except sqlite3.OperationalError as exc:
                # 仅在读事务内已核实同一发布号、代次和对话边界时，才能使用上次完整结果。
                if self._last is None or self._last.version != m["head"] or self._last.guard != guard:
                    raise
                result = self._last
                log_style_event("snapshot", error=exc, version=result.version)
            self._current(m)
            self._last = result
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
            if not ref.opposing and rows[0].role == "user" and ref.seq > floor:
                support = True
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
                """INSERT INTO habit_revisions SELECT habit_id,?,?,content,source,'disabled',synthetic,summary,invalid
                FROM habit_revisions WHERE habit_id=? AND revision=?""",
                (rev, now, habit, old["revision"]),
            )
            db.execute(
                """INSERT INTO evidence_refs SELECT habit_id,?,seq,source_revision,message_id,opposing,observation_id,invalid
                FROM evidence_refs WHERE habit_id=? AND revision=?""",
                (rev, habit, old["revision"]),
            )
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

    def publish(self, batch: ChangeSet, *, _hook=None):
        start = time.time()
        if not isinstance(batch.reason, str) or not batch.reason.strip() or not batch.changes:
            raise ValueError("必须提供操作原因和变更")
        if batch.synthetic and not self.path.resolve().is_relative_to(
            Path(__file__).resolve().parents[3] / ".temp"
        ):
            raise Conflict("虚构资料只能用于仓库 .temp 下的隔离库")
        self.reconcile()
        with self._transaction(True) as m:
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
            changed, merges, decisions = set(), [], set()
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
                if len(set(targets)) != len(targets) or any(
                    type(t) is not int or t not in items or t in changed for t in targets
                ):
                    raise Conflict("目标不存在或重复修改")
                if any(
                    self.db.execute("SELECT 1 FROM habit_merges WHERE old_id=?", (t,)).fetchone() for t in targets
                ):
                    raise Conflict("已合并的条目不能再次作为生效目标")
                floor = 0
                if batch.automatic:
                    if c.source == "manual":
                        raise Conflict("自动发布不能冒充手写")
                    floor = max(
                        (
                            self.db.execute(
                                "SELECT coalesce(max(through_seq),0) FROM decisions WHERE habit_id=?", (t,)
                            ).fetchone()[0]
                            for t in targets
                        ),
                        default=0,
                    )
                    # 新建不同 ID 也不能绕过同一证据上的维护决定。
                    for ref in c.evidence:
                        protected = self.db.execute(
                            """SELECT max(d.through_seq) FROM evidence_refs e
                            JOIN decisions d ON d.habit_id=e.habit_id WHERE e.seq=? AND e.source_revision=?""",
                            (ref.seq, ref.revision),
                        ).fetchone()[0]
                        floor = max(floor, protected or 0)
                self._validate_refs(c, m, floor)
                if c.op == "disable" and items[k]["status"] == "disabled":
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
                    decisions.add(k)
                for old in c.merged_ids:
                    self._revise(items, old, Change("disable", old), batch.synthetic)
                    merges.append((old, k))
                    changed.add(old)
                    decisions.add(old)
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
            through = high if batch.decision_high is None else batch.decision_high
            self.db.executemany("INSERT INTO decisions VALUES(?,?,?)", [(version, k, through) for k in decisions])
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
        with self._transaction(True) as m:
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
            explicit = self.db.execute(
                """SELECT DISTINCT d.habit_id FROM decisions d JOIN publication_items i
                ON d.habit_id=i.habit_id AND d.version=i.version JOIN habit_revisions r
                ON i.habit_id=r.habit_id AND i.revision=r.revision WHERE d.version>? AND r.source='explicit'""",
                (version,),
            )
            if any(current.get(k) != target.get(k) for (k,) in explicit):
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
                start = max(int(high), m["reset_after_seq"])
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
        with self._transaction(True):
            row = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
            if row is None or row["live_after_seq"] is None:
                return
            if row["disabled_open"]:
                return
            start = max(int(row["disabled_from_seq"] or 0), int(high) + 1)
            self.db.execute(
                """UPDATE feedback_progress SET disabled_from_seq=?,disabled_until_seq=?,disabled_open=1,
                   updated=? WHERE singleton=1""",
                (start, max(int(high), start - 1), time.time()),
            )

    def finish_disabled_period(self, high):
        with self._transaction(True):
            row = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
            if row is None or not row["disabled_open"]:
                return
            self.db.execute(
                """UPDATE feedback_progress SET disabled_until_seq=?,disabled_open=0,updated=?
                   WHERE singleton=1""",
                (max(int(high), int(row["disabled_from_seq"]) - 1), time.time()),
            )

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

    def queue_feedback_jobs(self, high):
        with self._transaction(True) as m:
            p = self.db.execute("SELECT * FROM feedback_progress WHERE singleton=1").fetchone()
            if p is None or p["live_after_seq"] is None:
                return 0
            rows = self.db.execute(
                """SELECT seq,source_revision,epoch FROM feedback_inputs
                   WHERE generation=? AND state='pending' AND job_id IS NULL
                   ORDER BY seq LIMIT 64""",
                (m["generation"],),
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
                    if nxt["epoch"] != first["epoch"] or nxt["seq"] > batch[-1]["seq"] + 8:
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
                   ORDER BY id LIMIT 1""",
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

    def _mark_inputs_done_tx(self, m, seqs, outcome):
        now = time.time()
        for seq in seqs:
            self.db.execute(
                """UPDATE feedback_inputs SET state='done',completed_at=?,reason=?
                   WHERE generation=? AND seq=? AND state='pending'""",
                (now, outcome, m["generation"], int(seq)),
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

    def complete_feedback_noop(self, job_id, outcome, *, code=None, candidates=()):
        with self._transaction(True) as m:
            job = self.db.execute("SELECT * FROM feedback_jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise Conflict("任务不存在")
            seqs = json.loads(job["seqs"])
            now = time.time()
            self.db.execute(
                """UPDATE feedback_jobs SET state='done',outcome=?,result_version=?,error=?,updated=?
                   WHERE id=?""",
                (outcome, m["head"], code, now, job_id),
            )
            self._insert_candidates_tx(m, job_id, candidates)
            self._mark_inputs_done_tx(m, seqs, outcome)
            return m["head"]

    def _insert_candidates_tx(self, m, job_id, candidates):
        for item in candidates or ():
            self.db.execute(
                """INSERT INTO feedback_candidates
                   (generation,job_id,kind,use_summary,evidence,status,habit_id,created)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (
                    m["generation"], job_id, item["kind"], item.get("use", ""),
                    json.dumps(item.get("evidence", []), ensure_ascii=False),
                    item.get("status", "candidate"), item.get("habit_id"), time.time(),
                ),
            )

    def commit_feedback(self, job_id, batch, *, links=(), candidates=(), decisions=()):
        def hook(version, added_ids):
            with self._transaction(True) as m:
                job = self.db.execute("SELECT * FROM feedback_jobs WHERE id=?", (job_id,)).fetchone()
                if job is None:
                    raise Conflict("任务不存在")
                if job["state"] == "done":
                    return
                seqs = json.loads(job["seqs"])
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
                self._mark_inputs_done_tx(m, seqs, "published")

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
            return data

    def reset(self, preview):
        with self._transaction(True) as m:
            high = self._current(m)
            if dict(m, high=high) != preview:
                raise Conflict("重置范围已改变，请重新预览")
            for table in (
                "feedback_links",
                "feedback_candidates",
                "feedback_decisions",
                "feedback_sources",
                "feedback_jobs",
                "feedback_inputs",
                "preference_migrations",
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
        self._save_generation(m["generation"] + 1)
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        log_style_event("reset", generation=m["generation"] + 1, progress=high)
