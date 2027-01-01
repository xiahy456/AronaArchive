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

"""锚定库操作。读写共用 StyleStore 的连接、证据边界和事务。"""

from __future__ import annotations

import hashlib
import json
import time
import unicodedata
import uuid

from ..stance.stance_schema import STAGES
from .inject import anchor_line, validate_content
from .schema import AnchorExample, AnchorSnapshot


class AnchorConflict(ValueError):
    """无法证明锚定的身份、兼容性或版本。"""


def create_catalog(db, db_id, teacher_id):
    db.execute(
        "INSERT INTO anchor_meta(singleton,db_id,teacher_id,catalog_id,owner_from) VALUES(1,?,?,?,'null')",
        (db_id, teacher_id, uuid.uuid4().hex),
    )


def floor(meta):
    return {key: meta[key] for key in (
        "db_id", "catalog_id", "usage", "serial", "first_at", "first_stage", "seed_count", "seed_version",
    )}


def stage_list(value):
    if not isinstance(value, (list, tuple)) or any(stage not in STAGES for stage in value):
        raise ValueError("示例的适用关系不合法")
    if len(set(value)) != len(value):
        raise ValueError("示例的适用关系重复")
    return tuple(value)


def maintenance_reason(value):
    reason = validate_content(value.strip() if isinstance(value, str) else value)
    if len(reason) > 80 or any(char in reason for char in "「」『』"):
        raise ValueError("维护原因只写简短说明，不引用原文")
    return reason


def utterance_key(utterance):
    normalized = unicodedata.normalize("NFKC", utterance).casefold()
    key = "".join(char for char in normalized if char.isalnum()) or normalized
    return hashlib.sha256(key.encode()).hexdigest()


class AnchorStore:
    def __init__(self, store):
        self.store = store
        self.db = store.db

    def meta(self, *, check_owner=True):
        row = self.db.execute("SELECT * FROM anchor_meta WHERE singleton=1").fetchone()
        if row is None or (row["db_id"], row["teacher_id"]) != (self.store.db_id, self.store.teacher_id):
            raise AnchorConflict("锚定身份标记缺失或不匹配")
        m = dict(row)
        if any(type(m[key]) is not int or m[key] < 0 for key in ("serial", "head", "clear_after_seq")):
            raise AnchorConflict("锚定版本与清空边界不合法")
        if m["usage"] == "seeded":
            valid_first = (m["first_at"] is not None and m["first_stage"] in STAGES
                           and type(m["seed_count"]) is int and m["seed_count"] >= 0
                           and type(m["seed_version"]) is int and m["seed_version"] > 0)
        else:
            valid_first = ((m["first_at"] is None) == (m["usage"] == "unused")
                           and all(m[key] is None for key in ("first_stage", "seed_count", "seed_version")))
        if not valid_first or m["head"] != self.db.execute(
            "SELECT coalesce(max(version),0) FROM anchor_publications"
        ).fetchone()[0]:
            raise AnchorConflict("锚定首次使用记录或发布头不一致")
        if m["usage"] == "unused" and (
            m["head"] or m["serial"] or m["clear_after_seq"] or self.db.execute(
                "SELECT 1 FROM anchors UNION ALL SELECT 1 FROM anchor_decisions LIMIT 1"
            ).fetchone()
        ):
            raise AnchorConflict("未使用标记与实际锚定历史冲突")
        if check_owner:
            actual = self.store._owner_data().get("anchor_floor")
            pending = m["owner_from"]
            if pending is not None:
                if not self.store._anchor_owner_dirty or actual not in (json.loads(pending), floor(m)):
                    raise AnchorConflict("锚定恢复标记尚未同步")
            elif actual != floor(m):
                raise AnchorConflict("锚定恢复标记不匹配")
        return m

    def touch(self, meta):
        self.db.execute(
            "UPDATE anchor_meta SET serial=serial+1,owner_from=coalesce(owner_from,?)",
            (json.dumps(floor(meta), ensure_ascii=False),),
        )
        self.store._anchor_owner_dirty = True

    def sync_owner(self, generation):
        meta = self.meta(check_owner=False)
        owner = self.store._owner_data()
        if str(uuid.UUID(str(owner.get("teacher_id")))) != self.store.teacher_id:
            raise AnchorConflict("拒绝更新其他老师的锚定恢复标记")
        previous = owner.get("anchor_floor")
        current = floor(meta)
        pending = meta["owner_from"]
        if pending is None:
            if previous != current:
                raise AnchorConflict("锚定恢复标记缺失或库早于备份记录")
            return
        if previous != current and previous != json.loads(pending):
            raise AnchorConflict("拒绝覆盖较新或身份不同的锚定恢复标记")
        if owner["generation"] > generation:
            raise AnchorConflict("锚定资料早于最近一次重置")
        if previous != current or owner["generation"] != generation:
            self.store._write_owner(dict(owner, generation=generation, anchor_floor=current))
        self.db.execute("UPDATE anchor_meta SET owner_from=NULL")

    def items(self, version):
        if not version:
            return {}
        pub = self.db.execute("SELECT count FROM anchor_publications WHERE version=?", (version,)).fetchone()
        if pub is None:
            raise AnchorConflict("锚定版本不存在")
        rows = self.db.execute(
            """SELECT r.*,i.position,i.stages AS compatible,i.checked_habit_version
               FROM anchor_items i JOIN anchor_revisions r USING(anchor_id,revision)
               WHERE i.version=? ORDER BY i.position""", (version,),
        ).fetchall()
        if len(rows) != pub["count"] or any(row["position"] != position for position, row in enumerate(rows)):
            raise AnchorConflict("锚定发布不完整")
        return {row["anchor_id"]: dict(row) for row in rows}

    def revise(self, m, *, scene, utterance, stages, origin, form, target=None, source_stage=None):
        anchor_line(scene, utterance)
        stages = stage_list(stages)
        if not stages:
            raise ValueError("至少指定一个适用关系")
        now = time.time()
        if target is None:
            target = self.db.execute(
                "INSERT INTO anchors(generation,created) VALUES(?,?)", (m["generation"], now),
            ).lastrowid
        revision = self.db.execute(
            "SELECT coalesce(max(revision),0)+1 FROM anchor_revisions WHERE anchor_id=?", (target,),
        ).fetchone()[0]
        self.db.execute(
            """INSERT INTO anchor_revisions
               (anchor_id,revision,scene,utterance,origin,form,source_stage,stages,created) VALUES(?,?,?,?,?,?,?,?,?)""",
            (target, revision, scene, utterance, origin, form, source_stage, json.dumps(stages, ensure_ascii=False), now),
        )
        return target, revision

    def publish(self, m, meta, items, high, actor, reason, *, restored=None, operation_id=None, habit_version=None):
        version = self.db.execute(
            """INSERT INTO anchor_publications(parent,restored_from,generation,habit_version,through_seq,
               operation_id,actor,reason,count,created) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (meta["head"], restored, m["generation"], m["head"] if habit_version is None else habit_version,
             high, operation_id, actor, reason, len(items), time.time()),
        ).lastrowid
        self.db.executemany(
            "INSERT INTO anchor_items VALUES(?,?,?,?,?,?)",
            [(version, anchor_id, item["revision"], position, item["compatible"], item["checked_habit_version"])
             for position, (anchor_id, item) in enumerate(items.items())],
        )
        self.db.execute("UPDATE anchor_meta SET head=?", (version,))
        self.touch(meta)
        return version

    def mark_used(self, meta):
        if meta["usage"] == "unused":
            self.touch(meta)
            self.db.execute("UPDATE anchor_meta SET usage='used',first_at=? WHERE usage='unused'", (time.time(),))

    def seed(self, m, high, stage, loader):
        meta = self.meta()
        if meta["usage"] != "unused":
            return None
        if stage not in STAGES:
            raise ValueError("首次导入缺少可信的关系阶段")
        rows = loader(stage)
        has_habits = self.store._active_habits(m["head"])
        protected = self.store._protected_teacher_decisions(generation=m["generation"], include_manual=True)
        checked = not has_habits and not protected and not self.pending_correction(m)
        items = {}
        for scene, utterance in rows:
            anchor_id, revision = self.revise(m, scene=scene, utterance=utterance, stages=(stage,),
                                              origin="stance_seed", form="original", source_stage=stage)
            items[anchor_id] = dict(revision=revision, **compatibility((stage,) if checked else (), m["head"] if checked else None))
        version = self.publish(m, meta, items, high, "system", "stance_seed")
        changed = self.db.execute(
            "UPDATE anchor_meta SET usage='seeded',first_at=?,first_stage=?,seed_count=?,seed_version=? WHERE usage='unused'",
            (time.time(), stage, len(rows), version),
        ).rowcount
        if changed != 1:
            raise AnchorConflict("首次使用状态已变化")
        return version, len(rows)

    def snapshot(self, m, stage):
        meta = self.meta()
        if meta["usage"] == "unused":
            return AnchorSnapshot()
        if self.pending_correction(m):
            return AnchorSnapshot(meta["head"])
        habits = {key: row["revision"] for key, row in self.store._active_habits(m["head"]).items()}
        examples = []
        for item in self.items(meta["head"]).values():
            compatible = stage_list(json.loads(item["compatible"]))
            if not set(compatible) <= set(stage_list(json.loads(item["stages"]))):
                raise AnchorConflict("锚定发布的适用范围超出已审核修订")
            if (item["invalid"] is None and item["checked_habit_version"] == m["head"] and stage in compatible
                    and self.habits_current(item, habits)):
                examples.append(AnchorExample(item["scene"], item["utterance"], item["origin"]))
        guard = self.guard(m, meta) if examples else ""
        return AnchorSnapshot(meta["head"], guard, tuple(examples))

    def guard(self, m, meta):
        return (f"anchors:{self.store._guard(m)}:{meta['catalog_id']}:{meta['serial']}:"
                f"{meta['head']}:{m['head']}")

    def reset(self, meta, high):
        for table in ("anchor_jobs", "anchor_decisions", "anchor_refs", "anchor_habit_refs", "anchor_parents", "anchor_items",
                      "anchor_revisions", "anchors", "anchor_publications"):
            self.db.execute(f"DELETE FROM {table}")
        self.touch(meta)
        self.db.execute(
            """UPDATE anchor_meta SET head=0,clear_after_seq=?,usage=CASE usage WHEN 'unused' THEN 'used' ELSE usage END,
               first_at=coalesce(first_at,?)""", (high, time.time()),
        )

    def refs(self, anchor_id, revision):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM anchor_refs WHERE anchor_id=? AND revision=? ORDER BY seq,part_index,start_offset",
            (anchor_id, revision),
        )]

    def habit_refs(self, anchor_id, revision):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM anchor_habit_refs WHERE anchor_id=? AND revision=? ORDER BY habit_id",
            (anchor_id, revision),
        )]

    def habits_current(self, item, revisions):
        return all(revisions.get(ref["habit_id"]) == ref["habit_revision"]
                   for ref in self.habit_refs(item["anchor_id"], item["revision"]))

    def attach(self, anchor_id, revision, refs, habits, habit_version):
        self.db.executemany(
            "INSERT OR IGNORE INTO anchor_refs VALUES(?,?,?,?,?,?,?,?,?,?)",
            [(anchor_id, revision, ref["seq"], ref["source_revision"], ref["part_index"], ref["message_id"],
              ref["start_offset"], ref["end_offset"], ref["purpose"], ref.get("for_seq") or 0) for ref in refs],
        )
        self.db.executemany(
            "INSERT OR IGNORE INTO anchor_habit_refs VALUES(?,?,?,?,?)",
            [(anchor_id, revision, ref["id"], ref["revision"], habit_version) for ref in habits],
        )

    def link_parents(self, anchor_id, revision, parents):
        self.db.executemany(
            "INSERT OR IGNORE INTO anchor_parents VALUES(?,?,?,?)",
            [(anchor_id, revision, parent["anchor_id"], parent["revision"]) for parent in parents],
        )

    def scrub(self, revisions, reason):
        """擦除目标及转写、合并的后继；版本保留无正文的失效指针。"""
        self.db.executemany(
            """WITH RECURSIVE affected(anchor_id,revision) AS (
                   SELECT ?,? UNION SELECT p.anchor_id,p.revision FROM anchor_parents p
                   JOIN affected a ON p.parent_id=a.anchor_id AND p.parent_revision=a.revision
               ) UPDATE anchor_revisions SET scene=NULL,utterance=NULL,invalid=?
                 WHERE (anchor_id,revision) IN (SELECT anchor_id,revision FROM affected)""",
            [(anchor_id, revision, reason) for anchor_id, revision in revisions],
        )

    def quarantine(self, m, high, *, reason, habit_version=None, revisions=None, unchanged=False):
        """发布未确认组合；习惯版本变化期间不能从旧缓存借用例句。"""
        try:
            meta = self.meta()
        except AnchorConflict:
            return
        try:
            items = {key: item for key, item in self.items(meta["head"]).items() if not item["invalid"]}
        except AnchorConflict:
            # 锚定结构不能独立核实时读端会隐藏它，不拖住无关的习惯修订。
            return
        if not items and reason != "teacher_correction":
            return
        # 直接依赖已失效的条目保留审计指针，不能被旧版恢复或重新核准。
        if revisions is not None:
            items = {key: item for key, item in items.items() if self.habits_current(item, revisions)}
        new_head = m["head"] if habit_version is None else habit_version
        for item in items.values():
            stages = json.loads(item["compatible"]) if unchanged and item["checked_habit_version"] == m["head"] else ()
            item.update(compatibility(stages, new_head if stages else None))
        version = self.publish(m, meta, items, high, "system", reason, habit_version=new_head)
        if reason == "teacher_correction":
            self.decision(m, version, {}, high, "explicit", "correction")

    def pending_correction(self, m):
        return self.db.execute(
            """SELECT 1 FROM feedback_candidates c LEFT JOIN anchor_jobs j
                   ON j.generation=c.generation AND j.kind='negative' AND j.source=cast(c.id AS TEXT)
               WHERE c.generation=? AND c.kind='anchor_negative' AND c.status='candidate'
                   AND (j.id IS NULL OR j.state IN ('pending','running')) LIMIT 1""", (m["generation"],),
        ).fetchone() is not None

    def purge_sources(self, m, events, high):
        affected = set()
        for event in events:
            key = (event["seq"], event["old_revision"])
            affected.update(tuple(row) for row in self.db.execute(
                """SELECT a.anchor_id,a.revision FROM anchor_refs a JOIN anchor_revisions r USING(anchor_id,revision)
                   WHERE a.seq=? AND a.source_revision=? AND r.invalid IS NULL""", key,
            ))
            # 即使原习惯的概括得以保留，也不能保留可还原其来源的例句。
            for table in ("evidence_refs", "feedback_links"):
                affected.update(tuple(row) for row in self.db.execute(
                    f"""SELECT a.anchor_id,a.revision FROM anchor_habit_refs a JOIN {table} e
                        ON a.habit_id=e.habit_id AND a.habit_revision=e.revision
                        WHERE e.seq=? AND e.source_revision=?""", key,
                ))
            affected.update(tuple(row) for row in self.db.execute(
                """SELECT a.anchor_id,a.revision FROM anchor_habit_refs a JOIN learning_refs r
                   ON r.object_type='habit' AND r.object_id=a.habit_id||':'||a.habit_revision
                   WHERE r.seq=? AND r.source_revision=?""", key,
            ))
        if not affected:
            return False
        meta = self.meta()
        self.scrub(sorted(affected), "source_changed")
        items = {key: item for key, item in self.items(meta["head"]).items() if not item["invalid"]}
        self.publish(m, meta, items, high, "system", "source_changed")
        return True

    def enqueue(self, m, kind, source, priority):
        try:
            meta = self.meta()
        except AnchorConflict:
            return False
        if meta["usage"] == "unused":
            return False
        return bool(self.db.execute(
            """INSERT INTO anchor_jobs(generation,kind,source,priority) SELECT ?,?,?,?
               WHERE NOT EXISTS(SELECT 1 FROM anchor_jobs WHERE generation=? AND kind=? AND source=?)""",
            (m["generation"], kind, str(source), priority, m["generation"], kind, str(source)),
        ).rowcount)

    def enqueue_feedback(self, m, candidate, high):
        if candidate["kind"] not in {"anchor", "alternative", "anchor_negative"}:
            return
        negative = candidate["kind"] == "anchor_negative"
        try:
            meta = self.meta()
        except AnchorConflict:
            return
        if meta["clear_after_seq"] and high <= meta["clear_after_seq"] and not negative:
            return
        if self.enqueue(m, "negative" if negative else "feedback", candidate["id"], 0 if negative else 2) and negative:
            self.quarantine(m, high, reason="teacher_correction")

    def discover(self, m, meta):
        # 优先登记纠正；一份过早的正例不能抢在待处理的明确否定之前发布。
        candidates = self.db.execute(
            """SELECT c.id,c.kind,c.evidence FROM feedback_candidates c WHERE c.generation=? AND c.status='candidate'
               AND c.kind IN ('anchor','alternative','anchor_negative') AND NOT EXISTS (
                 SELECT 1 FROM anchor_jobs j WHERE j.generation=c.generation AND j.source=cast(c.id AS TEXT)
                   AND j.kind IN ('negative','feedback'))
               ORDER BY (c.kind='anchor_negative') DESC,c.id LIMIT 100""", (m["generation"],),
        ).fetchall()
        for candidate in candidates:
            try:
                through = max((ref["seq"] for ref in json.loads(candidate["evidence"]) if ref.get("kind") == "support"), default=0)
            except (ValueError, TypeError, KeyError, AttributeError):
                through = 0
            if through and (candidate["kind"] == "anchor_negative" or not meta["clear_after_seq"] or through > meta["clear_after_seq"]):
                self.enqueue_feedback(m, candidate, through)
            else:
                self.db.execute("UPDATE feedback_candidates SET status='invalid',use_summary='',evidence='[]' WHERE id=?",
                                (candidate["id"],))
        # 导入已完成的查源+修订周期，包括习惯没有变化的周期。
        findings = self.db.execute(
            """SELECT f.id FROM learning_findings f JOIN learning_runs run ON f.run_id=run.id
               WHERE f.generation=? AND f.invalid IS NULL AND run.kind='induce'
               AND EXISTS(SELECT 1 FROM learning_runs rr JOIN learning_jobs j ON j.run_id=rr.id
                     WHERE rr.period_key=run.period_key AND rr.generation=run.generation AND rr.kind='revise'
                      AND j.kind='revise' AND j.state='done' AND json_extract(j.result,'$.rejected') IS NULL
                      AND json_extract(j.payload,'$.finding_run_id')=run.id)
               AND EXISTS(SELECT 1 FROM learning_runs sr JOIN learning_jobs j ON j.run_id=sr.id,
                     json_each(j.result,'$.supported_topics') t
                      WHERE sr.period_key=run.period_key AND sr.generation=run.generation AND sr.kind='check_sources'
                      AND j.kind='check_sources' AND j.state='done' AND t.value=f.id
                      AND json_extract(j.payload,'$.finding_run_id')=run.id)
               AND EXISTS(SELECT 1 FROM learning_refs r WHERE r.object_type='finding' AND r.object_id=f.id
                     AND r.invalid IS NULL AND r.purpose IN ('support','explicit_support') GROUP BY r.object_id
                     HAVING count(DISTINCT r.seq)>=2)
               AND NOT EXISTS(SELECT 1 FROM anchor_jobs a WHERE a.generation=f.generation AND a.kind='finding' AND a.source=f.id)
               ORDER BY f.created,f.id LIMIT 100""", (m["generation"],),
        ).fetchall()
        for finding in findings:
            # 先让双方用过的说法参与整理，再从概括习惯生成补充例句。
            self.enqueue(m, "finding", finding["id"], 4)
        latest = self.meta()
        correction = self.db.execute(
            "SELECT coalesce(max(version),0) FROM anchor_decisions WHERE generation=? AND op='correction'",
            (m["generation"],),
        ).fetchone()[0]
        for anchor_id, item in self.items(latest["head"]).items():
            if not item["invalid"] and item["checked_habit_version"] != m["head"]:
                self.enqueue(m, "review", f"{anchor_id}:{item['revision']}:{m['head']}:{correction}", 3)

    def claim(self):
        self.store.reconcile()
        with self.store._transaction(True) as m:
            self.store._current(m)
            meta = self.meta()
            if m["paused"] or meta["usage"] == "unused":
                return None
            self.discover(m, meta)
            blocked = self.pending_correction(m)
            now = time.time()
            job = self.db.execute(
                """SELECT * FROM anchor_jobs WHERE generation=? AND state IN ('pending','running') AND due<=?
                   AND (?=0 OR kind='negative') ORDER BY priority, CASE WHEN kind='negative' THEN -id ELSE id END LIMIT 1""",
                (m["generation"], now, blocked),
            ).fetchone()
            if not job:
                return None
            claim = uuid.uuid4().hex
            self.db.execute(
                "UPDATE anchor_jobs SET state='running',claim=?,attempts=attempts+1,due=? WHERE id=?",
                (claim, now + 900, job["id"]),
            )
            return dict(job, claim=claim, attempts=job["attempts"] + 1)

    def jobs(self, failed=False):
        with self.store._transaction() as m:
            self.meta()
            return [dict(row) for row in self.db.execute(
                """SELECT id,kind,state,attempts,error,result_version FROM anchor_jobs
                   WHERE generation=? AND (?=0 OR state IN ('failed','defer')) ORDER BY id DESC LIMIT 100""",
                (m["generation"], failed),
            )]

    def retry(self, job_id):
        self.store.reconcile()
        with self.store._reserve_sources(), self.store._transaction(True) as m:
            self.meta()
            high = self.store._current(m)
            job = self.db.execute("SELECT kind FROM anchor_jobs WHERE id=? AND generation=?", (job_id, m["generation"])).fetchone()
            if not self.db.execute(
                """UPDATE anchor_jobs SET state='pending',attempts=0,due=0,claim=NULL
                   WHERE id=? AND generation=? AND state IN ('failed','defer')""", (job_id, m["generation"]),
            ).rowcount:
                raise AnchorConflict("未找到失败或暂缓的锚定任务")
            if job["kind"] == "negative":
                self.quarantine(m, high, reason="teacher_correction")

    def job_done(self, job, state, error=None, version=None):
        delay = min(300, 2 ** min(job["attempts"], 8)) if state == "pending" else 0
        self.db.execute(
            """UPDATE anchor_jobs SET state=?,error=?,result_version=?,due=?,claim=NULL
               WHERE id=? AND generation=? AND state='running' AND claim=?""",
            (state, error, version, time.time() + delay, job["id"], job["generation"], job["claim"]),
        )

    def fail(self, job, error, *, permanent=False):
        with self.store._transaction(True):
            self.job_done(job, "failed" if permanent or job["attempts"] >= 5 else "pending", error=error)

    def release_claim(self, job):
        # 正常停机归还尚未使用的领取凭据；晚到的旧凭据不能动已完成或已重新领取的任务。
        with self.store._transaction(True):
            self.db.execute(
                """UPDATE anchor_jobs SET state='pending',claim=NULL,due=0,attempts=attempts-1
                   WHERE id=? AND generation=? AND state='running' AND claim=?""",
                (job["id"], job["generation"], job["claim"]),
            )

    def source_unavailable(self, job):
        with self.store._transaction(True):
            self.job_done(job, "failed" if job["kind"] == "negative" else "obsolete", "source_unavailable")

    def decision(self, m, version, item, high, actor, operation):
        self.db.execute(
            """INSERT INTO anchor_decisions(generation,version,anchor_id,revision,through_seq,authority,op,utterance_key)
               VALUES(?,?,?,?,?,?,?,?)""",
            (m["generation"], version, item.get("anchor_id"), item.get("revision"), high, actor, operation,
             utterance_key(item["utterance"]) if item.get("utterance") else None),
        )

    def protected_sources(self, m, refs, habits, through):
        decisions = """FROM anchor_decisions d WHERE d.generation=? AND d.through_seq>=?
                       AND d.op IN ('disable','delete','merge','edit','replace')"""
        args = (m["generation"], through)
        for seq in {ref["seq"] for ref in refs if ref["purpose"] in {"support", "object"}}:
            if self.db.execute(
                f"""SELECT 1 {decisions} AND EXISTS(SELECT 1 FROM anchor_refs r
                    WHERE r.anchor_id=d.anchor_id AND r.revision=d.revision AND r.seq=?) LIMIT 1""", (*args, seq),
            ).fetchone():
                return True
        for ref in habits:
            if self.db.execute(
                f"""SELECT 1 {decisions} AND EXISTS(SELECT 1 FROM anchor_habit_refs r
                    WHERE r.anchor_id=d.anchor_id AND r.revision=d.revision AND r.habit_id=? AND r.habit_revision=?) LIMIT 1""",
                (*args, ref["id"], ref["revision"]),
            ).fetchone():
                return True
        return False

    def status(self):
        with self.store._transaction() as m:
            self.store._current(m)
            meta = self.meta()
            items = self.items(meta["head"])
            revisions = {key: row["revision"] for key, row in self.store._active_habits(m["head"]).items()}
            visible = 0 if self.pending_correction(m) else sum(
                bool(stage_list(json.loads(item["compatible"]))) and item["checked_habit_version"] == m["head"]
                and not item["invalid"] and self.habits_current(item, revisions) for item in items.values()
            )
            return {**{key: meta[key] for key in ("usage", "first_at", "first_stage", "seed_count", "seed_version",
                                                   "head", "serial", "clear_after_seq")},
                    "count": len(items), "compatible": visible,
                    "jobs": dict(self.db.execute(
                        "SELECT state,count(*) FROM anchor_jobs WHERE generation=? GROUP BY state", (m["generation"],),
                    ))}

    def listing(self, version=None):
        self.store.reconcile()
        with self.store._transaction() as m:
            self.store._current(m)
            meta = self.meta()
            if meta["usage"] != "unused":
                return self.items(meta["head"] if version is None else version)
        with self.store._transaction(True) as m:
            self.store._current(m)
            meta = self.meta()
            items = self.items(meta["head"] if version is None else version)
            self.mark_used(meta)
            return items

    def show(self, anchor_id, evidence=False):
        self.listing()
        with self.store._transaction() as m:
            self.store._current(m)
            self.meta()
            revisions = [dict(row) for row in self.db.execute(
                "SELECT * FROM anchor_revisions WHERE anchor_id=? ORDER BY revision DESC", (anchor_id,),
            )]
            if not revisions:
                raise ValueError("未找到锚定条目")
            if evidence:
                for revision in revisions:
                    revision["refs"] = self.refs(anchor_id, revision["revision"])
                    revision["habits"] = self.habit_refs(anchor_id, revision["revision"])
                    revision["parents"] = [dict(row) for row in self.db.execute(
                        "SELECT parent_id,parent_revision FROM anchor_parents WHERE anchor_id=? AND revision=?",
                        (anchor_id, revision["revision"]),
                    )]
                    revision["publications"] = [dict(row) for row in self.db.execute(
                        """SELECT p.version,p.actor,p.reason,p.restored_from,i.stages FROM anchor_items i
                           JOIN anchor_publications p USING(version)
                           WHERE i.anchor_id=? AND i.revision=? ORDER BY p.version""",
                        (anchor_id, revision["revision"]),
                    )]
                return revisions
            return revisions[0]

    def all_revisions(self):
        self.listing()
        with self.store._transaction() as m:
            self.store._current(m)
            self.meta()
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM anchor_revisions ORDER BY anchor_id,revision DESC",
            )]

    def maintain(self, operation, *, high, base, target=None, revision=None, draft=None,
                 expected_generation=None, expected_serial=None, expected_habit_version=None, reason=None):
        if reason is not None:
            reason = maintenance_reason(reason)
        self.store.reconcile()
        with self.store._reserve_sources(), self.store._transaction(True) as m:
            meta = self.meta()
            if (self.store._current(m) != high or meta["head"] != base
                    or expected_generation is not None and expected_generation != m["generation"]
                    or expected_serial is not None and expected_serial != meta["serial"]
                    or expected_habit_version is not None and expected_habit_version != m["head"]):
                raise AnchorConflict("锚定资料已变化，请重新预览")
            items = self.items(base)
            selected = items.get(target) if target is not None else None
            if operation == "delete" and selected is None:
                row = self.db.execute("SELECT * FROM anchor_revisions WHERE anchor_id=? ORDER BY revision DESC LIMIT 1",
                                      (target,)).fetchone()
                selected = dict(row) if row and row["invalid"] is None else None
            if operation in {"edit", "disable", "delete"} and (not selected or selected["revision"] != revision):
                raise AnchorConflict("锚定条目或修订已变化")
            self.mark_used(meta)
            if operation in {"add", "edit"}:
                anchor_id, new_revision = self.revise(m, **draft, origin="manual", form="original", target=target)
                items[anchor_id] = dict(revision=new_revision, **compatibility((), None))
                if selected:
                    self.link_parents(anchor_id, new_revision, [selected])
            elif operation in {"disable", "delete"}:
                items.pop(target, None)
                if operation == "delete":
                    revisions = self.db.execute("SELECT anchor_id,revision FROM anchor_revisions WHERE anchor_id=?",
                                                (target,)).fetchall()
                    self.scrub(revisions, "manual_delete")
                    remaining = self.items(base)
                    items = {key: item for key, item in remaining.items() if key != target and not item["invalid"]}
            elif operation == "clear":
                items = {}
                self.db.execute("UPDATE anchor_meta SET clear_after_seq=?", (high,))
                self.db.execute("UPDATE anchor_revisions SET scene=NULL,utterance=NULL,invalid='manual_clear'")
                self.db.execute("""UPDATE anchor_jobs SET state='cancelled',claim=NULL
                                   WHERE kind!='negative' AND state IN ('pending','running','failed','defer')""")
                self.db.execute("""UPDATE feedback_candidates SET status='cleared',use_summary='',evidence='[]'
                                   WHERE kind IN ('anchor','alternative') AND status='candidate'""")
            elif operation == "restore":
                items = self._restorable(m, meta, target)
            else:
                raise ValueError("未知的锚定维护操作")
            version = self.publish(m, meta, items, high, "manual", reason or operation,
                                   restored=target if operation == "restore" else None)
            if operation in {"edit", "disable", "delete", "clear"}:
                self.decision(m, version, selected or {}, high, "manual", operation)
            if operation in {"add", "edit"}:
                self.decision(m, version, dict(anchor_id=anchor_id, revision=new_revision), high, "manual", "approve")
        if operation in {"delete", "clear"}:
            self.store.checkpoint()
        return version

    def _restorable(self, m, meta, target):
        row = self.db.execute("SELECT * FROM anchor_publications WHERE version=?", (target,)).fetchone()
        if row is None or row["generation"] != m["generation"] or (meta["clear_after_seq"] and (
                row["through_seq"] < meta["clear_after_seq"])):
            raise AnchorConflict("只能恢复本代次仍有效的锚定发布")
        if self.db.execute(
            "SELECT 1 FROM anchor_decisions WHERE generation=? AND version>? AND op='clear' LIMIT 1",
            (m["generation"], target),
        ).fetchone():
            raise AnchorConflict("该版本早于清空决定")
        habits = {key: row["revision"] for key, row in self.store._active_habits(m["head"]).items()}
        items = self.items(target)
        current = self.items(meta["head"])
        for anchor_id, item in items.items():
            if item["invalid"] or not self.habits_current(item, habits) or (
                item["checked_habit_version"] != m["head"] or not json.loads(item["compatible"])
            ) or self.db.execute(
                """SELECT 1 FROM anchor_decisions WHERE generation=? AND version>? AND (anchor_id=? OR anchor_id IS NULL)
                   AND op IN ('disable','delete','merge','replace','edit','clear','correction') LIMIT 1""",
                (m["generation"], target, anchor_id),
            ).fetchone():
                raise AnchorConflict("旧版含失效、未经核定或后来被更正的条目")
        for anchor_id in current:
            if anchor_id not in items and self.db.execute(
                """SELECT 1 FROM anchor_decisions WHERE generation=? AND version>? AND anchor_id=?
                   AND authority IN ('manual','explicit') AND op='approve'""",
                (m["generation"], target, anchor_id),
            ).fetchone():
                raise AnchorConflict("恢复会移除后续已经明确认可的条目")
        return items


def compatibility(stages, habit_version):
    return dict(compatible=json.dumps(stages, ensure_ascii=False), checked_habit_version=habit_version)
