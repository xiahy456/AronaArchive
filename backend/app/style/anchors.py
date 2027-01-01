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

"""锚定学习材料、发布契约以及来源的最终核对。"""

from __future__ import annotations

import json

from ..stance.overlay_loader import load_overlay_sections
from ..stance.stance_schema import STAGES
from .anchor_store import AnchorConflict, compatibility, stage_list, utterance_key
from .feedback import locate_quote, raw_rows
from .inject import anchor_line
from .prompts import build_dialogue_material


ORIGINS = {"anchor": "approved_reply", "alternative": "teacher_suggestion", "shared": "shared",
           "habit_generated": "habit_generated"}
PROPOSAL_FIELDS = {"anchor_version", "habit_version", "op", "targets", "scene", "utterance", "form", "stages",
                   "refs", "habit_refs", "reason"}
REASONS = {"supported", "distinct", "duplicate", "corrected", "conflict", "boundary", "uncertain", "insufficient", "unchanged"}
VERIFY_CODES = {"evidence", "ambiguity", "scope", "duplicate", "conflict", "superseded", "privacy", "boundary", "wording", "dependency"}


class SourceUnavailable(ValueError):
    """原始位置或条目已经不再适用。"""


def _candidate_row(store, generation, candidate_id):
    return store.db.execute(
        "SELECT * FROM feedback_candidates WHERE generation=? AND id=? AND status='candidate'",
        (generation, candidate_id),
    ).fetchone()


def _feedback_refs(candidate):
    return [dict(seq=item["seq"], source_revision=item["revision"], part_index=-1 if item["part"] is None else item["part"],
                 start_offset=item.get("start", -1), end_offset=item.get("end", -1), purpose=item["kind"],
                 for_seq=item.get("for_seq") or 0)
            for item in json.loads(candidate["evidence"])]


def _habit_pointer(ref):
    return {"id": ref["habit_id"], "revision": ref["habit_revision"]}


def _source_material(store, m, job, items, habits):
    source = job["source"]
    kind = job["kind"]
    if kind in {"feedback", "negative"}:
        candidate = _candidate_row(store, m["generation"], source)
        if candidate is None:
            raise SourceUnavailable("线索已撤回")
        return dict(kind=candidate["kind"], use=candidate["use_summary"], subject=None, habit_refs=[]), _feedback_refs(candidate)
    if kind == "finding":
        finding = store.db.execute(
            """SELECT f.*,run.high AS source_high FROM learning_findings f JOIN learning_runs run ON f.run_id=run.id
               WHERE f.id=? AND f.generation=? AND f.invalid IS NULL""", (source, m["generation"]),
        ).fetchone()
        if not finding:
            raise SourceUnavailable("跨期来源已失效")
        payload = json.loads(finding["payload"])
        refs = store.learning_refs_for_object("finding", source)
        return dict(kind="shared", use=payload.get("content", ""), subject=None, habit_refs=[],
                    source_high=finding["source_high"]), refs
    if kind == "habit":
        habit_id, revision, version = map(int, source.split(":"))
        if habits.get(habit_id, {}).get("revision") != revision:
            raise SourceUnavailable("习惯已修订")
        publication = store.db.execute("SELECT through_seq FROM decisions WHERE version=? AND habit_id=?", (version, habit_id)).fetchone()
        head = store.db.execute("SELECT high FROM publications WHERE version=?", (version,)).fetchone()
        if head is None:
            raise SourceUnavailable("习惯发布已失效")
        origin_high = publication[0] if publication is not None else head[0]
        return dict(kind="habit_generated", use="", subject=None,
                    habit_refs=[{"id": habit_id, "revision": revision}], origin_high=origin_high), []
    anchor_id, revision, *_ = map(int, source.split(":"))
    item = items.get(anchor_id)
    if not item or item["revision"] != revision or item["invalid"] or item["checked_habit_version"] == m["head"]:
        raise SourceUnavailable("锚定修订已变更或已核验")
    if not store.anchors.habits_current(item, {key: row["revision"] for key, row in habits.items()}):
        raise SourceUnavailable("依赖的习惯修订已失效")
    return dict(kind="review", use="", subject={"id": anchor_id, "revision": revision},
                habit_refs=[_habit_pointer(ref) for ref in store.anchors.habit_refs(anchor_id, revision)]), store.anchors.refs(anchor_id, revision)


def _resolve_refs(refs, by_seq, order_known, *, floor, high, excluded):
    resolved = []
    for ref in refs:
        seq = ref["seq"]
        row = by_seq.get(seq)
        if (not row or row["revision"] != ref["source_revision"] or not floor < seq <= high
                or any(start < seq <= end for start, end in excluded)):
            raise SourceUnavailable("锚定来源超出有效范围")
        part_index = ref["part_index"]
        parts = row["parts"]
        part = next((item for item in parts if item["part"] == part_index), None)
        if part is None and part_index != -1:
            raise SourceUnavailable("锚定分段不存在")
        if part is None and parts:
            # v5 允许以整行引用只有一个分段的 QQ 消息；只接受正文完全一致的情况。
            if len(parts) != 1 or parts[0]["text"] != row["content"]:
                raise SourceUnavailable("锚定需要确切的 QQ 分段")
            part = parts[0]
            part_index = part["part"]
        text = part["text"] if part else row["content"]
        start, end = ref["start_offset"], ref["end_offset"]
        if not 0 <= start < end <= len(text):
            raise SourceUnavailable("锚定引文位置无效")
        quote = text[start:end]
        if locate_quote(row, part_index if part else None, quote)[:2] != (start, end):
            raise SourceUnavailable("锚定引文不能唯一定位")
        message_id = part["message_id"] if part else ""
        if ref.get("message_id") and ref["message_id"] != message_id:
            raise SourceUnavailable("锚定分段身份变化")
        purpose = ref["purpose"].removeprefix("explicit_")
        if purpose not in {"support", "counter", "context", "object"}:
            purpose = "context"
        if purpose in {"support", "counter"} and row["role"] != "user":
            purpose = "context"
        for_seq = ref.get("for_seq") or 0
        if purpose == "object":
            teacher = by_seq.get(for_seq)
            if (row["role"] != "assistant" or not teacher or teacher["role"] != "user" or seq >= for_seq
                    or teacher["epoch"] != row["epoch"] or not {seq, for_seq} <= order_known):
                raise SourceUnavailable("无法确认被评价片段的收发先后")
        resolved.append(dict(seq=seq, source_revision=row["revision"], part_index=part_index, message_id=message_id,
                             start_offset=start, end_offset=end, purpose=purpose, for_seq=for_seq, quote=quote))
    return resolved


def _interaction_groups(by_seq, refs, order_known):
    """被评价的已发台词与其反馈属于同一次互动，即使反馈启动了新一轮。"""
    turns = {seq: (row["epoch"], row["turn_id"] or row["group_seq"] or seq)
             for seq, row in by_seq.items() if seq in order_known}
    parents = {}

    def root(turn):
        while turn in parents:
            turn = parents[turn]
        return turn

    for ref in refs:
        if ref["purpose"] == "object":
            left, right = root(turns[ref["seq"]]), root(turns[ref["for_seq"]])
            if left != right:
                parents[right] = left
    groups = {}
    return {seq: groups.setdefault(root(turn), len(groups) + 1) for seq, turn in sorted(turns.items())}


def build_material(store, history, job):
    with store._transaction() as m:
        high = store._current(m)
        meta = store.anchors.meta()
        habit_items = store._items(m["head"])
        habits = {key: item for key, item in habit_items.items() if item["status"] == "active" and not item["invalid"]}
        protected_habits = {row["habit_id"] for row in store._protected_teacher_decisions(
            generation=m["generation"], include_manual=True,
        )}
        # 已停用习惯的原意仅用于排除冲突，不是可生成例句的习惯。
        withdrawn_habits = [dict(id=key, revision=item["revision"], content=item["content"])
                            for key, item in habit_items.items()
                            if item["status"] == "disabled" and item["content"] and not item["invalid"]
                            and (key in protected_habits or item["source"] == "explicit")]
        items = {key: item for key, item in store.anchors.items(meta["head"]).items() if not item["invalid"]}
        candidate, candidate_refs = _source_material(store, m, job, items, habits)
        # 清空示例不会允许重新学习旧例句，也不会取消老师已经明确提出的限制。
        source_floor = store.learning_min_seq()
        if job["kind"] in {"feedback", "negative"}:
            source_floor = max(source_floor, store.feedback_progress()["backfill_before_seq"] or 0)
        floor = source_floor if job["kind"] == "negative" else max(source_floor, meta["clear_after_seq"])
        source_high = candidate.pop("source_high", high)
        origin_high = candidate.pop("origin_high", None)
        if origin_high is not None and meta["clear_after_seq"] and origin_high <= meta["clear_after_seq"]:
            raise SourceUnavailable("习惯来源早于资料清空")
        exclusions = store.learning_exclusion_ranges()
        # 已核验反馈中尚可读取的否定继续约束今后的提议，包括不对应习惯的否定。
        restrictions = store.db.execute(
            "SELECT * FROM feedback_candidates WHERE generation=? AND status='candidate' AND kind='anchor_negative' ORDER BY id",
            (m["generation"],),
        ).fetchall()
        counter_refs = []
        restriction_groups = []
        for restriction in restrictions:
            group = []
            for ref in _feedback_refs(restriction):
                if source_floor < ref["seq"] <= high and not any(start < ref["seq"] <= end for start, end in exclusions):
                    group.append(dict(ref, purpose="counter" if ref["purpose"] == "support" else ref["purpose"]))
            counter_refs.extend(group)
            restriction_groups.append(group)
        all_refs = candidate_refs + counter_refs
        seqs = sorted({ref["seq"] for ref in all_refs} | {ref["for_seq"] for ref in all_refs if ref.get("for_seq")})
        rows = []
        for start in range(0, len(seqs), 400):
            rows.extend(raw_rows(history, seqs=seqs[start:start + 400], after_seq=source_floor, before_seq=high + 1))
        rows = [row for row in rows if not any(start < row["seq"] <= end for start, end in exclusions)]
        by_seq = {row["seq"]: row for row in rows}
        messages = build_dialogue_material(rows)
        order_known = {row["seq"] for row in messages if row["order_known"]}
        bounds = dict(floor=floor, high=high, excluded=exclusions)
        primary = _resolve_refs(candidate_refs, by_seq, order_known, **dict(bounds, high=min(high, source_high)))
        counters = []
        unresolved_restriction = False
        for group in restriction_groups:
            try:
                resolved = _resolve_refs(group, by_seq, order_known, **dict(bounds, floor=source_floor))
                if not any(ref["purpose"] == "counter" for ref in resolved):
                    raise SourceUnavailable("较早的明确纠正已无法复核")
                counters.extend(resolved)
            except ValueError:
                unresolved_restriction = True
        support = {ref["seq"] for ref in primary if ref["purpose"] == "support"}
        objects = [ref for ref in primary if ref["purpose"] == "object"]
        if candidate["kind"] in {"anchor", "alternative", "anchor_negative"} and (
            not support or any(ref["for_seq"] not in support for ref in objects)
            or candidate["kind"] == "anchor" and not objects
        ):
            raise SourceUnavailable("老师反馈与被评价对象不能确认")
        groups = _interaction_groups(by_seq, primary, order_known)
        support_groups = {groups[seq] for seq in support & groups.keys()}
        if candidate["kind"] == "shared" and (len(support_groups) < 2 or not any(
            by_seq[ref["seq"]]["role"] == "assistant" and ref["seq"] in order_known for ref in primary
        )):
            raise SourceUnavailable("缺少可独立核对的双方交流")
        ref_map = {f"r{n}": ref for n, ref in enumerate(primary + counters, 1)}
        candidate["refs"] = list(ref_map)[:len(primary)]
        candidate["original_refs"] = [key for key in candidate["refs"]
                                      if (candidate["kind"], ref_map[key]["purpose"]) in {
                                              ("anchor", "object"), ("alternative", "support")
                                          } or (candidate["kind"] == "shared" and ref_map[key]["seq"] in groups
                                                and by_seq[ref_map[key]["seq"]]["role"] == "assistant")]
        allowed_stages = STAGES
        if candidate["subject"] is not None:
            item = items[candidate["subject"]["id"]]
            allowed_stages = stage_list(json.loads(item["stages"]))
        decisions = [dict(row) for row in store.db.execute(
            """SELECT version,anchor_id AS id,revision,through_seq,authority,op FROM anchor_decisions
               WHERE generation=? ORDER BY version DESC,id DESC""", (m["generation"],),
        )]
        latest_correction = max((item["through_seq"] for item in decisions if item["op"] == "correction"), default=0)
        if (job["kind"] != "negative" and unresolved_restriction and latest_correction
                and max(support, default=0) <= latest_correction):
            raise SourceUnavailable("较新的老师纠正已不可复核")
        if job["kind"] in {"feedback", "finding"} and support and max(support) <= latest_correction and not counters:
            raise SourceUnavailable("较新的老师纠正已不可复核")
        # 停用的例句只能作保护范围的资料，永远不从它们生成新例句。
        protected = [dict(row) for row in store.db.execute(
            """SELECT DISTINCT r.anchor_id AS id,r.revision,r.scene,r.utterance,r.stages FROM anchor_revisions r
               JOIN anchor_decisions d ON d.anchor_id=r.anchor_id AND d.revision=r.revision
               WHERE d.generation=? AND d.op IN ('disable','delete','merge','edit','replace') AND r.invalid IS NULL""",
            (m["generation"],),
        )]
        boundaries = []
        for stage in allowed_stages:
            overlay = load_overlay_sections(stage)
            boundaries.append(dict(stage=stage, voice=overlay["口吻"], personality=overlay["性格"]))
        material = dict(
            anchor_version=meta["head"], habit_version=m["head"],
            mode="review" if candidate["subject"] else "learn", candidate=candidate,
            messages=messages, refs=[dict(id=key, seq=ref["seq"], revision=ref["source_revision"],
                                         part=ref["part_index"] if ref["part_index"] >= 0 else None,
                                         for_seq=ref["for_seq"] or None, purpose=ref["purpose"], quote=ref["quote"],
                                         speaker="老师" if by_seq[ref["seq"]]["role"] == "user" else "阿洛娜",
                                         group=groups.get(ref["seq"])) for key, ref in ref_map.items()],
            habits=[dict(id=key, revision=row["revision"], content=row["content"]) for key, row in habits.items()],
            habit_restrictions=withdrawn_habits,
            anchors=[dict(id=key, revision=row["revision"], scene=row["scene"], utterance=row["utterance"],
                          origin=row["origin"], form=row["form"], stages=json.loads(row["stages"]),
                          habit_refs=[_habit_pointer(ref) for ref in store.anchors.habit_refs(key, row["revision"])])
                     for key, row in items.items()],
            decisions=decisions, protected=protected,
            boundaries=boundaries,
        )
        if store._current(m) != high:
            raise AnchorConflict("锚定取材期间对话发生变化")
        return material, dict(generation=m["generation"], change_id=m["change_id"], serial=meta["serial"]), ref_map


def _pointers(values):
    if not isinstance(values, list) or any(
        not isinstance(value, dict) or value.keys() != {"id", "revision"}
        or any(type(value[key]) is not int or value[key] <= 0 for key in value) for value in values
    ):
        raise ValueError("引用必须指向有效的编号及修订")
    pairs = {(item["id"], item["revision"]) for item in values}
    if len(pairs) != len(values):
        raise ValueError("引用重复")
    return pairs


def validate_proposal(proposal, material):
    if not isinstance(proposal, dict) or proposal.keys() != PROPOSAL_FIELDS or any(
        type(proposal[key]) is not int or proposal[key] != material[key] for key in ("anchor_version", "habit_version")
    ):
        raise ValueError("锚定提议结构或版本错误")
    operations = {"add": 0, "replace": 1, "merge": 2, "disable": 1, "keep": 1, "skip": 0, "defer": 0}
    operation = proposal["op"]
    if operation not in operations or proposal["reason"] not in REASONS:
        raise ValueError("锚定操作或理由无效")
    candidate = material["candidate"]
    targets = _pointers(proposal["targets"])
    multiple = operation == "merge" or operation == "disable" and candidate["kind"] == "anchor_negative"
    wrong_count = len(targets) < operations[operation] if multiple else len(targets) != operations[operation]
    if wrong_count or not targets <= {(item["id"], item["revision"]) for item in material["anchors"]}:
        raise ValueError("锚定操作目标无效")
    if material["mode"] == "review" and (operation not in {"keep", "disable", "defer"}
            or operation != "defer" and proposal["targets"] != [candidate["subject"]]):
        raise ValueError("复核越过当前条目")
    if material["mode"] != "review" and operation == "keep":
        raise ValueError("复用现行版本无需重新核准旧条目")
    if candidate["kind"] == "anchor_negative" and operation not in {"disable", "skip", "defer"}:
        raise ValueError("明确否定不能支持新增例句")
    stages = stage_list(proposal["stages"])
    if not set(stages) <= {item["stage"] for item in material["boundaries"]}:
        raise ValueError("锚定范围越界")
    refs = proposal["refs"]
    if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs) or len(set(refs)) != len(refs):
        raise ValueError("锚定引文编号无效")
    refs_by_id = {ref["id"]: ref for ref in material["refs"]}
    if not set(refs) <= refs_by_id.keys():
        raise ValueError("不能使用未提供的锚定来源")
    dependencies = _pointers(proposal["habit_refs"])
    if not dependencies <= {(habit["id"], habit["revision"]) for habit in material["habits"]}:
        raise ValueError("依赖了未提供的习惯")
    if operation == "disable" and material["mode"] != "review" and not any(
        ref in candidate["refs"] and refs_by_id[ref]["purpose"] == "support" for ref in refs
    ):
        raise ValueError("学习不能在没有老师依据时停用旧例句")
    if operation in {"add", "replace", "merge"}:
        anchor_line(proposal["scene"], proposal["utterance"])
        form = proposal["form"]
        if not stages or form not in {"original", "rewrite", "generated"}:
            raise ValueError("缺少适用范围或表达来源")
        kind = candidate["kind"]
        if kind == "habit_generated":
            if form != "generated" or not _pointers(candidate["habit_refs"]) <= dependencies:
                raise ValueError("生成示例缺少指定习惯依赖")
        else:
            evidence = [refs_by_id[ref] for ref in refs if ref in candidate["refs"]]
            if form == "generated" or not any(ref["purpose"] == "support" for ref in evidence):
                raise ValueError("发布缺少老师一侧的依据")
            if kind == "anchor":
                confirmed = {ref["seq"] for ref in evidence if ref["purpose"] == "support"}
                evidence = [ref for ref in evidence if ref["purpose"] == "object" and ref["for_seq"] in confirmed]
                if not evidence:
                    raise ValueError("发布没有相应的被认可台词")
            if kind == "shared" and (len({ref["group"] for ref in evidence if ref["purpose"] == "support" and ref["group"]}) < 2
                                     or not any(ref["id"] in candidate["original_refs"] for ref in evidence)):
                raise ValueError("共同用语缺少独立的双向互动")
            if form == "original" and not any(
                ref["id"] in candidate["original_refs"]
                and proposal["utterance"] in ref["quote"] for ref in evidence
            ):
                raise ValueError("原句必须是引文中逐字可核对的一段")
    elif any(proposal[key] != "" for key in ("scene", "utterance", "form")) or bool(stages) != (operation == "keep"):
        raise ValueError("非正文操作不得提供新正文")


def validate_verdict(result):
    if (not isinstance(result, dict) or result.keys() != {"accepted", "code"} or type(result["accepted"]) is not bool
        or (result["code"] != "ok" if result["accepted"] else result["code"] not in VERIFY_CODES)):
        raise ValueError("锚定核验结果无效")


def commit_result(store, job, material, boundary, ref_map, proposal, verdict):
    anchors = store.anchors
    with store._reserve_sources(), store._transaction(True) as m:
        high = store._current(m)
        meta = anchors.meta()
        current_job = store.db.execute("SELECT state,claim FROM anchor_jobs WHERE id=? AND generation=?",
                                       (job["id"], m["generation"])).fetchone()
        if (m["paused"] or (m["generation"], m["change_id"], m["head"], meta["serial"], meta["head"]) != (
            boundary["generation"], boundary["change_id"], material["habit_version"], boundary["serial"], material["anchor_version"]
        ) or not current_job or tuple(current_job) != ("running", job["claim"])
                or job["kind"] != "negative" and anchors.pending_correction(m)):
            raise AnchorConflict("锚定任务、资料或来源已变化")
        if not verdict["accepted"]:
            anchors.job_done(job, "failed" if job["kind"] == "negative" else "rejected", verdict["code"])
            return None
        operation = proposal["op"]
        if operation in {"skip", "defer"}:
            state = "failed" if operation == "defer" and job["kind"] == "negative" else operation
            anchors.job_done(job, state, proposal["reason"])
            return None
        all_refs = list(ref_map.values())
        exclusions = store.learning_exclusion_ranges()
        for ref in all_refs:
            if any(start < ref["seq"] <= end for start, end in exclusions):
                raise AnchorConflict("锚定来源已进入排除区间")
            store._check_source_position(m, ref["seq"], ref["source_revision"], ref["part_index"])
        items = anchors.items(meta["head"])
        targets = [items[item["id"]] for item in proposal["targets"]]
        candidate = material["candidate"]
        # 来源自己的上下文是删除依赖，即使模型只列了简短依据。
        # 单纯用于对照的其他反例，只有被本次提议引用才成为该示例的依赖。
        used_refs = set(candidate["refs"]) | set(proposal["refs"])
        refs = [ref for key, ref in ref_map.items() if key in used_refs]
        authority = "explicit" if candidate["kind"] in {"anchor", "alternative", "anchor_negative"} else "automatic"
        through = max((ref_map[key]["seq"] for key in candidate["refs"] if ref_map[key]["purpose"] == "support"), default=0)
        if operation in {"add", "replace", "merge"} and anchors.protected_sources(m, refs, proposal["habit_refs"], through):
            raise SourceUnavailable("该示例只能由独立的新依据重新支持")
        for item in targets:
            if operation != "keep":
                newer = store.db.execute(
                    """SELECT max(through_seq) FROM anchor_decisions WHERE anchor_id=?
                       AND authority IN ('manual','explicit')""", (item["anchor_id"],),
                ).fetchone()[0]
                if newer is not None and (authority != "explicit" or newer >= through) and operation != "disable":
                    raise SourceUnavailable("已有明确决定，不能用旧依据或推断替换")
                if operation == "disable" and authority == "explicit" and newer is not None and newer >= through:
                    raise SourceUnavailable("已有较新或同期决定，不能用旧依据停用")
        if operation == "keep":
            item = targets[0]
            item.update(compatibility(proposal["stages"], m["head"]))
        elif operation == "disable":
            for item in targets:
                del items[item["anchor_id"]]
        else:
            protected = store.db.execute(
                """SELECT 1 FROM anchor_decisions WHERE generation=? AND utterance_key=?
                   AND op IN ('disable','delete','merge','edit','replace') LIMIT 1""",
                (m["generation"], utterance_key(proposal["utterance"])),
            ).fetchone()
            same = any(item["scene"] == proposal["scene"] and item["utterance"] == proposal["utterance"]
                       and set(json.loads(item["stages"])) == set(proposal["stages"]) for item in items.values())
            if protected:
                raise SourceUnavailable("自动任务不能恢复被停用或合并的原句")
            if same and operation == "add":
                anchors.job_done(job, "skip", "duplicate")
                return None
            inherited_habits = {(ref["id"], ref["revision"]) for ref in proposal["habit_refs"]}
            for item in targets:
                refs.extend(anchors.refs(item["anchor_id"], item["revision"]))
                inherited_habits.update((ref["habit_id"], ref["habit_revision"])
                                        for ref in anchors.habit_refs(item["anchor_id"], item["revision"]))
            active_habits = store._active_habits(m["head"])
            if any(active_habits.get(key, {}).get("revision") != revision for key, revision in inherited_habits):
                raise SourceUnavailable("合并或替换的旧依赖已失效")
            target = targets[0]["anchor_id"] if targets else None
            anchor_id, revision = anchors.revise(m, scene=proposal["scene"], utterance=proposal["utterance"],
                                                stages=proposal["stages"], origin=ORIGINS[candidate["kind"]],
                                                form=proposal["form"], target=target)
            anchors.attach(anchor_id, revision, refs, [dict(id=i, revision=r) for i, r in sorted(inherited_habits)], m["head"])
            anchors.link_parents(anchor_id, revision, targets)
            items[anchor_id] = dict(revision=revision, **compatibility(proposal["stages"], m["head"]))
            for item in targets[1:]:
                del items[item["anchor_id"]]
        version = anchors.publish(m, meta, items, high, authority, proposal["reason"], operation_id=f"anchor:{job['id']}")
        if operation not in {"keep", "add"}:
            for item in targets:
                anchors.decision(m, version, item, through, authority, operation)
        if authority == "explicit" and operation in {"add", "replace", "merge"}:
            anchors.decision(m, version, dict(anchor_id=anchor_id, revision=revision), through, authority, "approve")
        anchors.job_done(job, "done", version=version)
        store._current(m)
        return version
