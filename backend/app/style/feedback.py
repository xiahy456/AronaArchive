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

"""原始对话取材、严格提议校验和发布转换。不执行网络和数据库写入。"""

from __future__ import annotations

import json
from typing import Any, Callable

from .inject import validate_content
from .prompts import build_dialogue_material


class ProposalError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code


def _is_int(value: object) -> bool:
    return type(value) is int


def _keys(obj: object, expected: set[str], code: str = "shape") -> dict[str, Any]:
    if not isinstance(obj, dict) or set(obj) != expected:
        raise ProposalError(code)
    return obj


def raw_rows(
    history: Any,
    *,
    seqs: list[int] | None = None,
    epoch: int | None = None,
    after_seq: int | None = None,
    before_seq: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """按稳定 seq 读取原始发言及 QQ 分段号，不合并逻辑行。"""
    clauses = ["kind='speech'", "role IN ('user','assistant')"]
    args: list[Any] = []
    if seqs is not None:
        if not seqs:
            return []
        marks = ",".join("?" for _ in seqs)
        clauses.append(f"seq IN ({marks})")
        args.extend(int(seq) for seq in seqs)
    if epoch is not None:
        clauses.append("epoch=?")
        args.append(int(epoch))
    if after_seq is not None:
        clauses.append("seq>?")
        args.append(int(after_seq))
    if before_seq is not None:
        clauses.append("seq<?")
        args.append(int(before_seq))
    sql = "SELECT * FROM dialogue_entries WHERE " + " AND ".join(clauses) + " ORDER BY seq"
    if limit is not None:
        sql += " LIMIT ?"
        args.append(int(limit))
    with history._store.transaction() as db:
        entries = [dict(row) for row in db.execute(sql, args)]
        if not entries:
            return []
        ids = [int(row["seq"]) for row in entries]
        marks = ",".join("?" for _ in ids)
        parts: dict[int, list[dict[str, Any]]] = {}
        for row in db.execute(
            f"SELECT entry_seq,part_index,message_id,text FROM dialogue_qq_parts WHERE entry_seq IN ({marks}) ORDER BY entry_seq,part_index",
            ids,
        ):
            parts.setdefault(int(row["entry_seq"]), []).append(
                {"part": int(row["part_index"]), "message_id": str(row["message_id"]), "text": str(row["text"])}
            )
    result = []
    for row in entries:
        row["parts"] = parts.get(int(row["seq"]), [])
        result.append(row)
    return result


def _context_rows(history: Any, targets: list[dict[str, Any]], *, after_seq: int,
                  high: int) -> list[dict[str, Any]]:
    if not targets:
        return []
    epoch = int(targets[0]["epoch"])
    lo = min(int(row["seq"]) for row in targets)
    hi = max(int(row["seq"]) for row in targets)
    with history._store.transaction() as db:
        before_ids = [
            int(row[0])
            for row in db.execute(
                "SELECT seq FROM dialogue_entries WHERE seq>? AND seq<? AND epoch=? AND kind='speech' "
                "AND role IN ('user','assistant') ORDER BY seq DESC LIMIT 12",
                (after_seq, lo, epoch),
            )
        ]
        batch_ids = [
            int(row[0])
            for row in db.execute(
                "SELECT seq FROM dialogue_entries WHERE seq BETWEEN ? AND ? AND epoch=? AND kind='speech' "
                "AND role IN ('user','assistant') ORDER BY seq",
                (lo, hi, epoch),
            )
        ]
        after_ids = [
            int(row[0])
            for row in db.execute(
                "SELECT seq FROM dialogue_entries WHERE seq>? AND seq<=? AND epoch=? AND kind='speech' "
                "AND role IN ('user','assistant') ORDER BY seq LIMIT 12",
                (hi, high, epoch),
            )
        ]
    return raw_rows(history, seqs=before_ids + batch_ids + after_ids, epoch=epoch,
                    after_seq=after_seq, before_seq=high + 1)


def _habit_material(store: Any, head: int) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]]]:
    result = []
    by_id: dict[int, dict[str, Any]] = {}
    with store._transaction() as m:
        items = store._items(head)
        for habit_id, item in sorted(items.items()):
            revision = int(item["revision"])
            through = store.db.execute(
                "SELECT coalesce(max(through_seq),0) FROM decisions WHERE habit_id=?", (habit_id,)
            ).fetchone()[0]
            refs = [
                {"seq": int(row["seq"]), "revision": int(row["source_revision"])}
                for row in store.db.execute(
                    "SELECT seq,source_revision FROM evidence_refs WHERE habit_id=? AND revision=? AND invalid IS NULL "
                    "ORDER BY seq,source_revision",
                    (habit_id, revision),
                )
            ]
            row = {
                "id": habit_id,
                "revision": revision,
                "status": item["status"],
                "source": item["source"],
                "content": item["content"] or "",
                "through_seq": int(through or 0),
                "refs": refs,
            }
            result.append(row)
            by_id[habit_id] = row
    return result, by_id


def _decision_material(store: Any, generation: int) -> list[dict[str, Any]]:
    rows = []
    with store._transaction():
        for row in store.db.execute(
            """SELECT habit_id,version,through_seq,op,source_seqs,superseded_by
               FROM feedback_decisions WHERE generation=? ORDER BY version DESC,habit_id LIMIT 40""",
            (generation,),
        ):
            rows.append(
                {
                    "habit_id": int(row["habit_id"]),
                    "version": int(row["version"]),
                    "through_seq": int(row["through_seq"]),
                    "op": row["op"],
                    "source_seqs": json.loads(row["source_seqs"]),
                    "superseded_by": json.loads(row["superseded_by"]),
                }
            )
        protected = store._protected_teacher_decisions(generation=generation)[:40]
        old = store.db.execute(
            "SELECT version,habit_id,through_seq FROM decisions ORDER BY version DESC LIMIT 20"
        ).fetchall()
    seen = {(r["habit_id"], r["version"]) for r in rows}
    for row in [*protected, *old]:
        key = (row["habit_id"], row["version"])
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "habit_id": row["habit_id"], "version": row["version"], "through_seq": row["through_seq"],
            "op": row["op"] if "op" in row.keys() else "manual", "source_seqs": [], "superseded_by": [],
        })
    return rows


def build_feedback_material(store: Any, history: Any, *, inputs: list[dict[str, Any]], job_id: int) -> dict[str, Any]:
    m = store.status()
    scope = store.learning_scope()
    feedback = store.feedback_progress()
    floor = max(store.learning_min_seq(), feedback["backfill_before_seq"] or 0)
    high = m["high"]
    if scope and inputs and all(row["seq"] <= scope["live_after_seq"] for row in inputs):
        # 历史明确反馈可以回看同批前后文，但不能把 H0 后的新纠正混入旧请求。
        high = min(high, scope["started_high"])
    targets = raw_rows(history, seqs=[int(row["seq"]) for row in inputs], after_seq=floor, before_seq=high + 1)
    target_map = []
    for inp in inputs:
        matched = next(
            (r for r in targets if int(r["seq"]) == int(inp["seq"]) and int(r["revision"]) == int(inp["source_revision"])),
            None,
        )
        if matched is None:
            raise ProposalError("source_missing")
        target_map.append({"seq": int(inp["seq"]), "revision": int(inp["source_revision"])})
    rows = _context_rows(history, targets, after_seq=floor, high=high)
    excluded = store.learning_exclusion_ranges()
    target_keys = {(item["seq"], item["revision"]) for item in target_map}
    rows = [
        row for row in rows
        if (int(row["seq"]), int(row["revision"])) in target_keys
        or not any(after < int(row["seq"]) <= through for after, through in excluded)
    ]
    material = build_dialogue_material(rows)
    habits, habit_map = _habit_material(store, m["head"])
    return {
        "base_version": int(m["head"]),
        "generation": int(m["generation"]),
        "change_id": int(m["change_id"]),
        "targets": target_map,
        "messages": material,
        "raw_by_key": {(int(r["seq"]), int(r["revision"])): r for r in rows},
        "habits": habits,
        "habit_map": habit_map,
        "decisions": _decision_material(store, m["generation"]),
        "job_id": int(job_id),
    }


def _find_row(material: dict[str, Any], seq: int, revision: int) -> dict[str, Any]:
    return material["raw_by_key"].get((int(seq), int(revision))) or {}


def locate_quote(row: dict[str, Any], part: Any, quote: Any) -> tuple[int, int, int, str]:
    if not isinstance(quote, str) or not quote or quote.strip() != quote:
        raise ProposalError("evidence_quote")
    content = str(row.get("content") or "")
    parts = row.get("parts") or []
    if part is None:
        hay = content
        part_index = -1
        message_id = parts[0]["message_id"] if len(parts) == 1 else ""
    elif _is_int(part):
        found = [p for p in parts if int(p.get("part", p.get("part_index", -1))) == part]
        if not found:
            raise ProposalError("evidence_part")
        hay = str(found[0].get("text") or "")
        part_index = part
        message_id = str(found[0].get("message_id") or "")
    else:
        raise ProposalError("evidence_part")
    if hay.count(quote) != 1:
        raise ProposalError("evidence_quote")
    start = hay.index(quote)
    return start, start + len(quote), part_index, message_id


def _validate_evidence(
    evidence: Any,
    *,
    material: dict[str, Any],
    target_keys: set[tuple[int, int]],
) -> dict[str, Any]:
    item = _keys(evidence, {"seq", "revision", "part", "kind", "for_seq", "quote"}, "evidence_shape")
    if not _is_int(item["seq"]) or not _is_int(item["revision"]) or not _is_int(item["for_seq"]):
        raise ProposalError("evidence_shape")
    key = (item["seq"], item["revision"])
    row = _find_row(material, *key)
    if not row:
        raise ProposalError("evidence_missing")
    for_seq = item["for_seq"]
    if not any(seq == for_seq for seq, _ in target_keys):
        raise ProposalError("evidence_target")
    target = next(r for (seq, rev), r in material["raw_by_key"].items() if seq == for_seq and (seq, rev) in target_keys)
    if item["kind"] == "support":
        if key not in target_keys or for_seq != item["seq"] or row.get("role") != "user":
            raise ProposalError("evidence_role")
    elif item["kind"] == "object":
        if row.get("role") != "assistant" or int(row["seq"]) >= for_seq:
            raise ProposalError("evidence_role")
        if int(row["epoch"]) != int(target["epoch"]):
            raise ProposalError("evidence_order")
        ordered = {r["seq"] for r in material["messages"] if r.get("order_known")}
        if int(row["seq"]) not in ordered or for_seq not in ordered:
            raise ProposalError("evidence_order")
    elif item["kind"] == "context":
        pass
    else:
        raise ProposalError("evidence_kind")
    start, end, part_index, message_id = locate_quote(row, item["part"], item["quote"])
    return {
        "seq": int(item["seq"]),
        "revision": int(item["revision"]),
        "part": item["part"],
        "kind": item["kind"],
        "for_seq": int(item["for_seq"]),
        "quote": item["quote"],
        "start_offset": start,
        "end_offset": end,
        "part_index": part_index,
        "message_id": message_id,
        "role": row.get("role"),
    }


def validate_proposal(
    parsed: Any,
    material: dict[str, Any],
    *,
    allow_change: bool = True,
    allow_candidates: bool = True,
) -> dict[str, Any]:
    obj = _keys(parsed, {"base_version", "examined", "changes", "candidates"})
    if not _is_int(obj["base_version"]) or obj["base_version"] != material["base_version"]:
        raise ProposalError("base_version")
    examined = obj["examined"]
    if not isinstance(examined, list) or len(examined) != len(material["targets"]):
        raise ProposalError("examined")
    for raw, target in zip(examined, material["targets"]):
        item = _keys(raw, {"seq", "revision"}, "examined")
        if not _is_int(item["seq"]) or not _is_int(item["revision"]) or item != target:
            raise ProposalError("examined")
    target_keys = {(int(t["seq"]), int(t["revision"])) for t in material["targets"]}
    if not isinstance(obj["changes"], list) or not isinstance(obj["candidates"], list):
        raise ProposalError("shape")
    if not allow_change and obj["changes"]:
        raise ProposalError("migration_change")
    if not allow_candidates and obj["candidates"]:
        raise ProposalError("migration_candidate")
    habit_map = material["habit_map"]
    changes = []
    used_targets = set()
    for raw in obj["changes"]:
        change = _keys(raw, {"op", "target_id", "merged_ids", "content", "evidence", "retain", "reason"})
        op = change["op"]
        if op not in {"add", "update", "disable", "merge"}:
            raise ProposalError("operation")
        target_id = change["target_id"]
        merged = change["merged_ids"]
        if op == "add":
            if target_id is not None:
                raise ProposalError("target")
        elif not _is_int(target_id) or target_id not in habit_map:
            raise ProposalError("target")
        if not isinstance(merged, list) or any(not _is_int(x) for x in merged):
            raise ProposalError("merged")
        if op == "merge":
            if not merged or len(set(merged)) != len(merged) or target_id in merged:
                raise ProposalError("merged")
            if any(x not in habit_map for x in merged):
                raise ProposalError("merged")
        elif merged:
            raise ProposalError("merged")
        touched = ([target_id] if target_id is not None else []) + list(merged)
        if any(x in used_targets for x in touched):
            raise ProposalError("conflict")
        used_targets.update(touched)
        content = change["content"]
        if not isinstance(content, str):
            raise ProposalError("content")
        if op == "disable":
            if content != "":
                raise ProposalError("content")
        else:
            try:
                validate_content(content)
            except ValueError as exc:
                raise ProposalError("content") from exc
        if not isinstance(change["reason"], str) or not change["reason"].strip():
            raise ProposalError("reason")
        if not isinstance(change["evidence"], list) or not isinstance(change["retain"], list):
            raise ProposalError("evidence_shape")
        evidence = [
            _validate_evidence(e, material=material, target_keys=target_keys) for e in change["evidence"]
        ]
        if not any(e["kind"] == "support" for e in evidence):
            raise ProposalError("evidence_missing")
        retain = []
        for raw_retain in change["retain"]:
            r = _keys(raw_retain, {"id", "revision", "refs"}, "retain")
            if not _is_int(r["id"]) or not _is_int(r["revision"]) or not isinstance(r["refs"], list):
                raise ProposalError("retain")
            refs = []
            for raw_ref in r["refs"]:
                ref = _keys(raw_ref, {"seq", "revision"}, "retain")
                if not _is_int(ref["seq"]) or not _is_int(ref["revision"]):
                    raise ProposalError("retain")
                if not _is_int(r["id"]) or not _is_int(r["revision"]):
                    raise ProposalError("retain")
                refs.append({"seq": ref["seq"], "revision": ref["revision"]})
            retain.append({"id": r["id"], "revision": r["revision"], "refs": refs})
        changes.append(
            {
                "op": op,
                "target_id": target_id,
                "merged_ids": list(merged),
                "content": content,
                "evidence": evidence,
                "retain": retain,
                "reason": change["reason"].strip(),
            }
        )
    candidates = []
    for raw in obj["candidates"]:
        cand = _keys(raw, {"kind", "use", "evidence"}, "candidate")
        if cand["kind"] not in {"anchor", "alternative", "anchor_negative", "unresolved"} or not isinstance(cand["use"], str):
            raise ProposalError("candidate")
        if not isinstance(cand["evidence"], list) or not cand["evidence"]:
            raise ProposalError("candidate")
        evidence = [
            _validate_evidence(e, material=material, target_keys=target_keys) for e in cand["evidence"]
        ]
        support = {e["seq"] for e in evidence if e["kind"] == "support"}
        objects = [e for e in evidence if e["kind"] == "object"]
        if not support or any(e["for_seq"] not in support for e in objects):
            raise ProposalError("candidate")
        if cand["kind"] == "anchor" and not objects:
            raise ProposalError("candidate")
        candidates.append({"kind": cand["kind"], "use": cand["use"].strip(), "evidence": evidence})
    return {"base_version": obj["base_version"], "changes": changes, "candidates": candidates}


def proposal_for_verify(resolved: dict[str, Any]) -> dict[str, Any]:
    changes = []
    for c in resolved["changes"]:
        item = {
            "op": c["op"],
            "target_id": c["target_id"],
            "merged_ids": c["merged_ids"],
            "content": c["content"],
            "evidence": [
                {
                    "seq": e["seq"],
                    "revision": e["revision"],
                    "part": e["part"],
                    "kind": e["kind"],
                    "for_seq": e["for_seq"],
                    "quote": e["quote"],
                }
                for e in c["evidence"]
            ],
            "retain": c["retain"],
        }
        changes.append(item)
    candidates = [
        {
            "kind": c["kind"],
            "use": c["use"],
            "evidence": [
                {
                    "seq": e["seq"],
                    "revision": e["revision"],
                    "part": e["part"],
                    "kind": e["kind"],
                    "for_seq": e["for_seq"],
                    "quote": e["quote"],
                }
                for e in c["evidence"]
            ],
        }
        for c in resolved["candidates"]
    ]
    return {"base_version": resolved["base_version"], "changes": changes, "candidates": candidates}


def validate_verify(parsed: Any, *, change_count: int) -> dict[str, Any]:
    obj = _keys(parsed, {"accepted", "code", "summaries"})
    if type(obj["accepted"]) is not bool or not isinstance(obj["code"], str):
        raise ProposalError("verify_shape")
    allowed = {"ok", "evidence", "ambiguity", "scope", "omission", "duplicate",
               "superseded", "boundary", "wording", "split"}
    if obj["code"] not in allowed:
        raise ProposalError("verify_shape")
    summaries = obj["summaries"]
    if not isinstance(summaries, list) or any(type(x) is not bool for x in summaries):
        raise ProposalError("verify_shape")
    if obj["accepted"]:
        if obj["code"] != "ok" or len(summaries) != int(change_count):
            raise ProposalError("verify_shape")
    else:
        if obj["code"] == "ok" or summaries:
            raise ProposalError("verify_shape")
    return obj


def validate_split(parsed: Any, value: str) -> list[dict[str, str]]:
    obj = _keys(parsed, {"fragments"})
    if not isinstance(obj["fragments"], list):
        raise ProposalError("split")
    result = []
    used: list[tuple[int, int]] = []
    for raw in obj["fragments"]:
        item = _keys(raw, {"quote", "meaning"}, "split")
        quote, meaning = item["quote"], item["meaning"]
        if not isinstance(quote, str) or not quote or not isinstance(meaning, str) or not meaning.strip():
            raise ProposalError("split")
        if value.count(quote) != 1:
            raise ProposalError("split")
        start = value.index(quote)
        end = start + len(quote)
        if any(not (end <= a or start >= b) for a, b in used):
            raise ProposalError("split")
        used.append((start, end))
        result.append({"quote": quote, "meaning": meaning.strip()})
    return sorted(result, key=lambda x: value.index(x["quote"]))


def validate_match(
    parsed: Any,
    material: dict[str, Any],
    *,
    fragment_count: int | None = None,
) -> list[dict[str, Any]]:
    obj = _keys(parsed, {"matches"})
    if not isinstance(obj["matches"], list):
        raise ProposalError("match")
    target_keys = {(int(t["seq"]), int(t["revision"])) for t in material["targets"]}
    fields = {"relation", "seq", "revision", "part", "quote", "context"}
    if fragment_count is not None:
        fields.add("fragment_index")
    result = []
    for raw in obj["matches"]:
        item = _keys(raw, fields, "match")
        fragment_index = None
        if fragment_count is not None:
            if (
                not _is_int(item["fragment_index"])
                or item["fragment_index"] < 0
                or item["fragment_index"] >= int(fragment_count)
            ):
                raise ProposalError("match")
            fragment_index = int(item["fragment_index"])
        if item["relation"] not in {"support", "narrow", "correct", "cancel", "uncertain"}:
            raise ProposalError("match")
        if not _is_int(item["seq"]) or not _is_int(item["revision"]):
            raise ProposalError("match")
        key = (item["seq"], item["revision"])
        row = _find_row(material, *key)
        if not row or row.get("role") != "user" or key not in target_keys:
            raise ProposalError("match")
        if not isinstance(item["context"], list):
            raise ProposalError("match")
        start, end, part_index, message_id = locate_quote(row, item["part"], item["quote"])
        contexts = []
        for raw_ctx in item["context"]:
            ctx = _keys(raw_ctx, {"seq", "revision", "part", "quote"}, "match")
            if not _is_int(ctx["seq"]) or not _is_int(ctx["revision"]):
                raise ProposalError("match")
            crow = _find_row(material, ctx["seq"], ctx["revision"])
            if not crow:
                raise ProposalError("match")
            locate_quote(crow, ctx["part"], ctx["quote"])
            contexts.append(ctx)
        entry = {
            "relation": item["relation"],
            "seq": int(item["seq"]),
            "revision": int(item["revision"]),
            "part": item["part"],
            "quote": item["quote"],
            "start_offset": start,
            "end_offset": end,
            "part_index": part_index,
            "message_id": message_id,
            "context": contexts,
        }
        if fragment_index is not None:
            entry["fragment_index"] = fragment_index
        result.append(entry)
    return result


def validate_reuse(parsed: Any, habits: list[dict[str, Any]]) -> int | None:
    obj = _keys(parsed, {"target_id"})
    target = obj["target_id"]
    if target is None:
        return None
    if not _is_int(target):
        raise ProposalError("reuse")
    allowed = {
        int(h["id"])
        for h in habits
        if h.get("status") == "active" and h.get("content")
    }
    if target not in allowed:
        raise ProposalError("reuse")
    return int(target)
