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

"""第四阶段的原始材料、日观察和周期任务骨架。

本模块只负责固定范围、调用观察模型和保存结构化观察。观察本身不会修改
生效习惯；后续归纳/修订任务必须再次核对原文后才能进入发布事务。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from .feedback import ProposalError, _decision_material, _habit_material, locate_quote, raw_rows
from .prompts import (
    LONG_TERM_CHECK_SOURCES_SYSTEM,
    LONG_TERM_INDUCE_SYSTEM,
    LONG_TERM_OBSERVE_SYSTEM,
    LONG_TERM_REVISION_VERIFY_SYSTEM,
    LONG_TERM_REVISE_SYSTEM,
    long_term_check_sources_user,
    long_term_induce_user,
    long_term_observe_user,
    long_term_revision_verify_user,
    long_term_revise_user,
    build_dialogue_material,
)
from .schema import Change, ChangeSet, EvidenceRef
from .store import Conflict


LONG_TERM_MAX_TOKENS = 32_768
INDUCTION_PROMPT_VERSION = "induce-v2"
SOURCE_PROMPT_VERSION = "sources-v4"
REVISION_PROMPT_VERSION = "revise-v5"


class LongTermError(ValueError):
    """历史任务材料或模型结果不能安全使用。"""


def _strict_dict(value: object, keys: set[str], code: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise LongTermError(code)
    return value


def validate_induction_result(parsed: Any, *, item_ids: list[str], ref_ids: set[str],
                              interactions: dict[str, str] | None = None) -> dict[str, Any]:
    obj = _strict_dict(parsed, {"examined", "findings"}, "induce_shape")
    if obj["examined"] != item_ids or not isinstance(obj["findings"], list):
        raise LongTermError("induce_examined")
    findings = []
    seen = set()
    for raw in obj["findings"]:
        item = _strict_dict(
            raw, {"id", "content", "scope", "alternative", "groups", "counter", "context"},
            "finding_shape",
        )
        if (
            not isinstance(item["id"], str) or not item["id"].strip() or item["id"].strip() in seen
            or not isinstance(item["content"], str) or not item["content"].strip()
            or not isinstance(item["scope"], str) or not item["scope"].strip()
            or (item["alternative"] is not None and not isinstance(item["alternative"], str))
            or not isinstance(item["groups"], list) or not item["groups"]
            or not isinstance(item["counter"], list) or not isinstance(item["context"], list)
        ):
            raise LongTermError("finding_shape")
        groups = []
        counted = set()
        counted_interactions = set()
        for group in item["groups"]:
            if not isinstance(group, list) or not group or any(not isinstance(ref, str) or ref not in ref_ids for ref in group):
                raise LongTermError("finding_refs")
            if len(set(group)) != len(group) or counted.intersection(group):
                raise LongTermError("finding_duplicate_source")
            if interactions is not None:
                group_interactions = {interactions[ref] for ref in group}
                if counted_interactions.intersection(group_interactions):
                    raise LongTermError("finding_duplicate_interaction")
                counted_interactions.update(group_interactions)
            counted.update(group)
            groups.append(list(group))
        for key in ("counter", "context"):
            if any(not isinstance(ref, str) or ref not in ref_ids for ref in item[key]):
                raise LongTermError("finding_refs")
        seen.add(item["id"].strip())
        findings.append({
            "id": item["id"].strip(), "content": item["content"].strip(),
            "scope": item["scope"].strip(), "alternative": item["alternative"],
            "groups": groups, "counter": list(item["counter"]), "context": list(item["context"]),
        })
    return {"examined": list(item_ids), "findings": findings}


def _row_order_known(row: dict[str, Any]) -> bool:
    if str(row.get("method") or "") != "message":
        return True
    direction = row.get("direction")
    role = str(row.get("role") or "")
    if direction is None:
        return False
    if role == "user":
        return direction == "in"
    if role == "assistant":
        return direction == "out"
    return False


def _source_id(seq: int, part: int | None, *, segmented: bool) -> str:
    if part is None and segmented:
        return f"{seq}:whole"  # 旧库可能已有合并行引用，始终与真实分段区分。
    # 整行和第一段采用该行的同一个编号，避免再让模型在两套编号间换算。
    return f"{seq}:{part}" if part else str(seq)


def _reference_messages(rows, *, refs=None):
    """查源给每个可引用文本编号；修订只标注已经登记的来源。"""
    messages = build_dialogue_material(rows)
    for message in messages:
        message.pop("part_no")
        parts = message.pop("parts")
        sources = [dict(text=piece["text"], ref=_source_id(message["seq"], piece["part"], segmented=True))
                   for piece in parts]
        whole = _source_id(message["seq"], None, segmented=bool(parts))
        if not parts or (refs is not None and whole in refs):
            sources.insert(0, dict(text=message["text"], ref=whole))
        del message["text"]
        if refs is not None:
            for source in sources:
                if source["ref"] not in refs:
                    del source["ref"]
        if len(sources) == 1:
            message.update(sources[0])
        else:
            message["parts"] = sources
    return messages


def _source_quote(sources, ref_id, quote):
    if not isinstance(ref_id, str) or ref_id not in sources:
        raise LongTermError("source_ref_missing")
    row, part = sources[ref_id]
    try:
        start, end, part_index, message_id = locate_quote(row, part, quote)
    except ProposalError as exc:
        raise LongTermError(exc.code) from exc
    return row, dict(seq=row["seq"], revision=row["revision"], part=part, quote=quote,
                     start_offset=start, end_offset=end, part_index=part_index, message_id=message_id)


def _validate_source_context(
    value: object,
    sources: dict[str, tuple[dict[str, Any], int | None]],
    *,
    target_row: dict[str, Any],
):
    item = _strict_dict(value, {"ref", "quote", "kind"}, "source_context")
    if item["kind"] not in {"context", "object"}:
        raise LongTermError("source_context_kind")
    row, location = _source_quote(sources, item["ref"], item["quote"])
    if item["kind"] == "object":
        if row.get("role") != "assistant":
            raise LongTermError("source_context_role")
        if (
            int(row.get("epoch") or 0) != int(target_row.get("epoch") or 0)
            or int(row.get("seq") or 0) >= int(target_row.get("seq") or 0)
            or not _row_order_known(row)
            or not _row_order_known(target_row)
        ):
            raise LongTermError("source_context_order")
    if item["kind"] == "context" and row.get("role") not in {"user", "assistant"}:
        raise LongTermError("source_context_role")
    return dict(location, kind=item["kind"])


def validate_source_result(parsed: Any, *, topic_ids: list[str], targets: list[dict[str, Any]],
                           rows: list[dict[str, Any]]) -> dict[str, Any]:
    obj = _strict_dict(parsed, {"examined", "matches"}, "source_shape")
    if obj["examined"] != topic_ids or not isinstance(obj["matches"], list):
        raise LongTermError("source_examined")
    target_keys = {(int(row["seq"]), int(row["revision"])) for row in targets}
    sources = {
        _source_id(row["seq"], part, segmented=part is not None): (row, part)
        for row in rows for part in ([piece["part"] for piece in row.get("parts", [])] or [None])
    }
    matches = []
    for raw in obj["matches"]:
        item = _strict_dict(
            raw, {"topic", "relation", "explicit", "ref", "quote", "context"},
            "source_match_shape",
        )
        if (
            item["topic"] not in topic_ids
            or item["relation"] not in {"support", "counter", "narrow", "correct", "cancel", "uncertain"}
            or type(item["explicit"]) is not bool
            or not isinstance(item["context"], list)
        ):
            raise LongTermError("source_match_shape")
        row, location = _source_quote(sources, item["ref"], item["quote"])
        if (row["seq"], row["revision"]) not in target_keys:
            raise LongTermError("source_match_target")
        if row.get("role") != "user":
            raise LongTermError("source_match_role")
        context = [
            _validate_source_context(context, sources, target_row=row)
            for context in item["context"]
        ]
        matches.append(dict(location, topic=item["topic"], relation=item["relation"],
                            explicit=item["explicit"], context=context))
    return {"examined": list(topic_ids), "matches": matches}


def validate_revision_result(parsed: Any, *, base_version: int, subjects: list[dict[str, Any]],
                             ref_ids: set[str], habit_ids: set[int], mode: str = "") -> dict[str, Any]:
    obj = _strict_dict(parsed, {"base_version", "reviews", "changes", "links", "explicit_refs"}, "revise_shape")
    if type(obj["base_version"]) is not int or obj["base_version"] != int(base_version):
        raise LongTermError("revise_base_version")
    if not isinstance(obj["reviews"], list) or not isinstance(obj["changes"], list):
        raise LongTermError("revise_shape")
    expected_subjects = [(int(item["id"]), int(item["revision"])) for item in subjects]
    reviews = []
    seen_reviews = set()
    for raw in obj["reviews"]:
        item = _strict_dict(raw, {"id", "revision", "result", "refs"}, "review_shape")
        key = (item["id"], item["revision"]) if type(item["id"]) is int and type(item["revision"]) is int else None
        if key not in expected_subjects or item["result"] not in {
            "keep", "no_opportunity", "insufficient", "revise", "merge", "disable"
        } or key in seen_reviews:
            raise LongTermError("review_shape")
        if not isinstance(item["refs"], list) or any(not isinstance(ref, str) or ref not in ref_ids for ref in item["refs"]):
            raise LongTermError("review_refs")
        seen_reviews.add(key)
        reviews.append({"id": int(item["id"]), "revision": int(item["revision"]),
                        "result": item["result"], "refs": list(item["refs"])})
    if len(seen_reviews) != len(expected_subjects):
        raise LongTermError("review_missing")
    changes = []
    touched = set()
    for raw in obj["changes"]:
        item = _strict_dict(
            raw, {"op", "target_id", "merged_ids", "content", "support", "counter", "context", "retain", "reason_code"},
            "revision_change_shape",
        )
        op = item["op"]
        target = item["target_id"]
        if op not in {"add", "update", "merge", "disable"}:
            raise LongTermError("revision_operation")
        if mode == "recall" and op == "add":
            raise LongTermError("recall_add")
        if op == "add":
            if target is not None:
                raise LongTermError("revision_target")
        elif type(target) is not int or target not in habit_ids:
            raise LongTermError("revision_target")
        merged = item["merged_ids"]
        if not isinstance(merged, list) or any(type(value) is not int or value not in habit_ids for value in merged):
            raise LongTermError("revision_merge")
        if (op == "merge") != bool(merged) or len(set(merged)) != len(merged):
            raise LongTermError("revision_merge")
        keys = ([target] if target is not None else []) + merged
        if len(set(keys)) != len(keys) or any(value in touched for value in keys):
            raise LongTermError("revision_duplicate")
        touched.update(keys)
        for key in ("support", "counter", "context"):
            if not isinstance(item[key], list) or any(not isinstance(ref, str) or ref not in ref_ids for ref in item[key]):
                raise LongTermError("revision_refs")
        if op != "disable" and (not isinstance(item["content"], str) or not item["content"].strip()):
            raise LongTermError("revision_content")
        if op == "disable" and item["content"] != "":
            raise LongTermError("revision_content")
        if op in {"add", "update", "merge"} and not item["support"]:
            raise LongTermError("revision_support")
        if op == "disable" and not item["counter"]:
            raise LongTermError("revision_counter")
        if item["reason_code"] not in {"new", "clarify", "exception", "duplicate", "misattributed", "contradicted", "survivor"}:
            raise LongTermError("revision_reason")
        retain = []
        if not isinstance(item["retain"], list) or (op == "disable" and item["retain"]):
            raise LongTermError("revision_retain")
        for retained in item["retain"]:
            retained = _strict_dict(retained, {"id", "revision", "refs"}, "revision_retain")
            if (
                type(retained["id"]) is not int or type(retained["revision"]) is not int
                or (retained["id"], retained["revision"]) not in expected_subjects
                or not isinstance(retained["refs"], list)
                or any(not isinstance(ref, str) or ref not in ref_ids for ref in retained["refs"])
            ):
                raise LongTermError("revision_retain")
            retain.append({"id": retained["id"], "revision": retained["revision"], "refs": list(retained["refs"])})
        changes.append({
            "op": op, "target_id": target, "merged_ids": list(merged),
            "content": item["content"], "support": list(item["support"]),
            "counter": list(item["counter"]), "context": list(item["context"]),
            "retain": retain, "reason_code": item["reason_code"],
        })
    links = []
    if not isinstance(obj["links"], list) or not isinstance(obj["explicit_refs"], list):
        raise LongTermError("revise_links")
    for raw in obj["links"]:
        item = _strict_dict(raw, {"id", "revision", "support", "counter", "context"}, "revision_link")
        if (
            type(item["id"]) is not int or type(item["revision"]) is not int
            or (item["id"], item["revision"]) not in expected_subjects or item["id"] in touched
            or any(not isinstance(item[key], list)
                   or any(not isinstance(ref, str) or ref not in ref_ids for ref in item[key])
                   for key in ("support", "counter", "context"))
        ):
            raise LongTermError("revision_link")
        links.append({"id": item["id"], "revision": item["revision"],
                      "support": list(item["support"]), "counter": list(item["counter"]),
                      "context": list(item["context"])})
    if any(not isinstance(ref, str) or ref not in ref_ids for ref in obj["explicit_refs"]):
        raise LongTermError("revision_explicit_refs")
    return {"base_version": int(base_version), "reviews": reviews, "changes": changes,
            "links": links, "explicit_refs": list(obj["explicit_refs"])}


def validate_revision_verify_result(parsed: Any, *, change_count: int, link_count: int) -> dict[str, Any]:
    obj = _strict_dict(parsed, {"accepted", "code", "summaries"}, "revision_verify_shape")
    allowed = {
        "ok", "evidence", "ambiguity", "scope", "omission", "duplicate",
        "superseded", "boundary", "wording",
    }
    if type(obj["accepted"]) is not bool or obj["code"] not in allowed:
        raise LongTermError("revision_verify_shape")
    if not isinstance(obj["summaries"], list) or any(type(item) is not bool for item in obj["summaries"]):
        raise LongTermError("revision_verify_shape")
    if obj["accepted"]:
        if obj["code"] != "ok" or len(obj["summaries"]) != change_count:
            raise LongTermError("revision_verify_shape")
    elif obj["code"] == "ok" or obj["summaries"]:
        raise LongTermError("revision_verify_shape")
    if change_count == 0 and link_count == 0 and obj["accepted"]:
        raise LongTermError("revision_verify_empty")
    return obj


def _midnight(day: date, tz: tzinfo | None = None) -> float:
    return datetime.combine(day, datetime.min.time(), tzinfo=tz).timestamp()


def local_day_window(day: date, *, tz: tzinfo | None = None) -> tuple[float, float]:
    """返回一个本地自然日的半开时间窗。"""
    return _midnight(day, tz), _midnight(day + timedelta(days=1), tz)


def period_window(kind: str, end_day: date, *, tz: tzinfo | None = None) -> tuple[float, float]:
    """构造 daily/weekly/monthly 的建议窗口，不把窗口长度当学习阈值。"""
    if kind == "daily":
        return local_day_window(end_day - timedelta(days=1), tz=tz)
    elif kind == "weekly":
        start_day = end_day - timedelta(days=30)
    elif kind == "monthly":
        start_day = end_day - timedelta(days=90)
    else:
        raise ValueError("未知长期学习周期")
    return _midnight(start_day, tz), _midnight(end_day, tz)


def _is_excluded(seq: int, ranges: tuple[tuple[int, int], ...] | list[tuple[int, int]]) -> bool:
    return any(after < int(seq) <= through for after, through in ranges)


def _rows_between(history: Any, start: float | None, end: float | None, *, high: int,
                  min_seq: int = 0, include_unknown: bool = False,
                  excluded_ranges: tuple[tuple[int, int], ...] | list[tuple[int, int]] = ()) -> list[dict[str, Any]]:
    """按原始 seq 和真实时间取有效双方发言，固定上界防止读入未来消息。"""
    with history._store.transaction() as db:
        rows = [
            dict(row)
            for row in db.execute(
                """SELECT * FROM dialogue_entries
                   WHERE seq>? AND seq<=? AND kind='speech' AND role IN ('user','assistant')
                     AND (((? IS NULL OR occurred_at>=?) AND (? IS NULL OR occurred_at<?))
                          OR (? AND occurred_at IS NULL))
                   ORDER BY seq""",
                (int(min_seq), int(high), start, start, end, end, include_unknown),
            )
        ]
        rows = [row for row in rows if not _is_excluded(int(row["seq"]), excluded_ranges)]
        if not rows:
            return []
        ids = [int(row["seq"]) for row in rows]
        marks = ",".join("?" for _ in ids)
        parts: dict[int, list[dict[str, Any]]] = {}
        for part in db.execute(
            f"""SELECT entry_seq,part_index,message_id,text
                FROM dialogue_qq_parts WHERE entry_seq IN ({marks})
                ORDER BY entry_seq,part_index""",
            ids,
        ):
            parts.setdefault(int(part["entry_seq"]), []).append({
                "part": int(part["part_index"]),
                "message_id": str(part["message_id"]),
                "text": str(part["text"]),
            })
    for row in rows:
        row["parts"] = parts.get(int(row["seq"]), [])
    return rows


def _rows_for_targets(history: Any, targets: list[dict[str, Any]], *, high: int,
                      radius: int = 12, min_seq: int = 0,
                      start: float | None = None, end: float | None = None,
                      excluded_ranges: tuple[tuple[int, int], ...] | list[tuple[int, int]] = ()) -> list[dict[str, Any]]:
    """读取冻结目标及同一 epoch、时间窗内的有限上下文。

    目标行自身必须保留；相邻行只有在请求声明的时间范围内才可充当语境，
    防止补跑较早周期时把后来发生的对话带入观察，或让月度盲读越过窗口。
    """
    if not targets:
        return []
    target_seqs = [int(row["seq"]) for row in targets]
    lo = max(min_seq + 1, min(target_seqs) - int(radius))
    hi = min(int(high), max(target_seqs) + int(radius))
    with history._store.transaction() as db:
        target_epochs = {
            int(row["epoch"])
            for row in db.execute(
                f"SELECT epoch FROM dialogue_entries WHERE seq IN ({','.join('?' for _ in target_seqs)})",
                target_seqs,
            )
        }
        rows = [
            dict(row)
            for row in db.execute(
                """SELECT * FROM dialogue_entries
                   WHERE seq BETWEEN ? AND ? AND kind='speech'
                     AND role IN ('user','assistant') AND seq<=?
                   ORDER BY seq""",
                (lo, hi, int(high)),
            )
        ]
        target_set = set(target_seqs)
        rows = [
            row for row in rows
            if int(row["epoch"]) in target_epochs
            and not _is_excluded(int(row["seq"]), excluded_ranges)
            and (
                int(row["seq"]) in target_set or (
                    (start is None and end is None) or (
                        (start is None or row.get("occurred_at") is not None
                         and float(row["occurred_at"]) >= float(start))
                        and (end is None or row.get("occurred_at") is not None
                             and float(row["occurred_at"]) < float(end))
                    )
                )
            )
        ]
        if not rows:
            return []
        ids = [int(row["seq"]) for row in rows]
        marks = ",".join("?" for _ in ids)
        parts: dict[int, list[dict[str, Any]]] = {}
        for part in db.execute(
            f"SELECT entry_seq,part_index,message_id,text FROM dialogue_qq_parts "
            f"WHERE entry_seq IN ({marks}) ORDER BY entry_seq,part_index", ids
        ):
            parts.setdefault(int(part["entry_seq"]), []).append({
                "part": int(part["part_index"]),
                "message_id": str(part["message_id"]),
                "text": str(part["text"]),
            })
    for row in rows:
        row["parts"] = parts.get(int(row["seq"]), [])
    return rows


def observation_material(history: Any, *, start: float, end: float, high: int,
                          targets: list[dict[str, Any]] | None = None,
                          segments: list[dict[str, Any]] | None = None, min_seq: int = 0,
                          context_start: float | None = None,
                          context_end: float | None = None,
                          excluded_ranges: tuple[tuple[int, int], ...] | list[tuple[int, int]] = ()) -> dict[str, Any]:
    rows = _rows_between(
        history, start, end, high=high, min_seq=min_seq, excluded_ranges=excluded_ranges,
    ) if targets is None else _rows_for_targets(
        history, targets, high=high, min_seq=min_seq,
        start=start if context_start is None else context_start,
        end=end if context_end is None else context_end,
        excluded_ranges=excluded_ranges,
    )
    target_rows = targets or rows
    if targets is not None:
        target_keys = {(int(row["seq"]), int(row["revision"])) for row in targets}
        target_rows = [
            row for row in rows if (int(row["seq"]), int(row["revision"])) in target_keys
        ]
    target_keys = {(int(row["seq"]), int(row["revision"])) for row in target_rows}
    selected = [
        row for row in rows
        if (int(row["seq"]), int(row["revision"])) in target_keys
    ]
    if segments is None:
        grouped: dict[int, list[dict[str, int]]] = {}
        for row in selected:
            grouped.setdefault(int(row.get("epoch") or 0), []).append({
                "seq": int(row["seq"]), "revision": int(row["revision"])
            })
        segments = [
            {"segment": f"s{index}", "targets": grouped[epoch]}
            for index, epoch in enumerate(sorted(grouped), 1)
        ] or [{"segment": "s1", "targets": []}]
    normalized_segments = []
    for index, segment in enumerate(segments, 1):
        normalized_segments.append({
            "segment": str(segment.get("segment") or f"s{index}"),
            "targets": [
                {"seq": int(item["seq"]), "revision": int(item["revision"])}
                for item in segment.get("targets", [])
                if (int(item["seq"]), int(item["revision"])) in target_keys
            ],
        })
    return {
        "targets": [
            {"seq": int(row["seq"]), "revision": int(row["revision"])}
            for row in selected
        ],
        "segments": normalized_segments,
        "messages": build_dialogue_material(rows),
        "raw_rows": rows,
    }


def _window_info(rows: list[dict[str, Any]], start: float | None, end: float | None, *, mode: str) -> dict[str, Any]:
    stamps = [row.get("occurred_at") for row in rows]
    days = {
        datetime.fromtimestamp(stamp).date()
        for stamp in stamps if stamp is not None
        and (start is None or start <= stamp) and (end is None or stamp < end)
    }
    gaps = []
    if mode in {"weekly", "monthly"} and start is not None and end is not None:
        day = datetime.fromtimestamp(start).date()
        last = datetime.fromtimestamp(end - 1).date()
        while day <= last:
            if day in days:
                day += timedelta(days=1)
                continue
            first = day
            while day <= last and day not in days:
                day += timedelta(days=1)
            gaps.append({"start": first.isoformat(), "end_exclusive": day.isoformat()})
    return {
        "start": start,
        "end": end,
        "available_days": [day.isoformat() for day in sorted(days)],
        "gaps": gaps,
        "unknown_time": stamps.count(None),
    }


def _source_bundle(store, history, *, object_ids=(), object_types=("observation", "finding"),
                   min_seq: int, high: int, excluded_ranges=()):
    """将长期对象的行级来源映射为对应消息旁的引用编号。

    引用编号只在一次请求内有效；数据库中仍只保存 seq/revision/part，避免把原文
    或模型响应写入 Style 库。
    """
    refs = []
    ids = [str(item) for item in object_ids]
    if ids:
        for object_type in object_types:
            refs.extend(store.learning_refs_for(object_type, ids))
    source_rows = [
        row for row in raw_rows(history, seqs=sorted({ref["seq"] for ref in refs}),
                                after_seq=min_seq, before_seq=high + 1)
        if not _is_excluded(int(row["seq"]), excluded_ranges)
    ]
    row_map = {(int(row["seq"]), int(row["revision"])): row for row in source_rows}
    ref_ids: dict[tuple[int, int, int], str] = {}
    ref_catalog: dict[str, dict[str, Any]] = {}
    interaction_alias: dict[tuple[int, str], str] = {}
    for ref in refs:
        key = (int(ref["seq"]), int(ref["source_revision"]), int(ref["part_index"]))
        row = row_map.get((key[0], key[1]))
        if row is None:
            continue
        purpose = str(ref.get("purpose") or "context")
        explicit = purpose in {"explicit_support", "explicit_counter"} and row.get("role") == "user"
        kind = purpose.removeprefix("explicit_")
        if kind not in {"support", "counter", "object", "context"}:
            kind = "context"
        part = None if key[2] < 0 else key[2]
        ref_id = ref_ids.setdefault(key, _source_id(key[0], part, segmented=bool(row["parts"])))
        previous = ref_catalog.get(ref_id)
        priority = {"context": 0, "object": 1, "support": 2, "counter": 3}
        if previous and (bool(previous.get("explicit")), priority[previous["kind"]]) >= (explicit, priority[kind]):
            continue
        interaction_key = (int(row.get("epoch") or 0), str(row.get("turn_id") or row.get("group_seq") or row["seq"]))
        interaction = interaction_alias.setdefault(interaction_key, f"i{len(interaction_alias) + 1}")
        day = None
        if row.get("occurred_at") is not None:
            day = datetime.fromtimestamp(float(row["occurred_at"])).date().isoformat()
        entry = {
            "id": ref_id,
            "seq": key[0],
            "revision": key[1],
            "part": part,
            "kind": kind,
            "for_seq": ref.get("for_seq"),
            "interaction": interaction,
            "day": day,
            "channel": "QQ" if str(row.get("method") or "") == "message" else "面对面",
            "speaker": "老师" if row.get("role") == "user" else "阿洛娜",
            "start_offset": int(ref.get("start_offset") or 0),
            "end_offset": int(ref.get("end_offset") or 0),
            "part_index": key[2],
            "message_id": str(ref.get("message_id") or ""),
        }
        if explicit:
            entry["explicit"] = True
        ref_catalog[ref_id] = entry
    return {
        "refs": sorted(ref_catalog.values(), key=lambda item: (item["seq"], item["part_index"])),
        "ref_catalog": ref_catalog,
        "key_to_id": ref_ids,
        "messages": _reference_messages(source_rows, refs=ref_catalog),
        "raw_rows": source_rows,
    }


def _scoped_objects(store, history, objects, *, object_type, min_seq, high, excluded_ranges=()):
    """摘要可能复述被排除的来源；不能只裁掉它的引用、把摘要照发。"""
    if not objects:
        return []
    refs_by_id = {}
    for ref in store.learning_refs_for(object_type, [row["id"] for row in objects]):
        refs_by_id.setdefault(ref["object_id"], []).append(ref)
    sources = [
        row for row in raw_rows(
            history, seqs=sorted({ref["seq"] for refs in refs_by_id.values() for ref in refs}),
            after_seq=min_seq, before_seq=high + 1,
        ) if not _is_excluded(int(row["seq"]), excluded_ranges)
    ]
    row_map = {(row["seq"], row["revision"]): row for row in sources}
    scoped = []
    for obj in objects:
        refs = refs_by_id.get(obj["id"], [])
        keys = {(ref["seq"], ref["source_revision"]) for ref in refs}
        if keys and keys <= row_map.keys():
            scoped.append((obj, refs, [row_map[key] for key in sorted(keys)]))
    return scoped


def _object_ref_ids(item: dict[str, Any], bundle: dict[str, Any]) -> list[str]:
    result = []
    for ref in item.get("source_refs", []):
        key = (int(ref["seq"]), int(ref["source_revision"]), int(ref["part_index"]))
        ref_id = bundle["key_to_id"].get(key)
        if ref_id is not None and ref_id not in result:
            result.append(ref_id)
    return result


def _decision_limit(floor, requires_explicit):
    return {"through_seq": floor, "requires_explicit": requires_explicit}


def _prompt_refs(bundle, limits=None):
    refs = []
    for source in bundle["refs"]:
        ref = {key: value for key, value in source.items()
               if key not in {"start_offset", "end_offset", "part", "part_index", "message_id"}}
        if limits is not None and source["seq"] in limits and source["speaker"] == "老师":
            ref["decision_limit"] = _decision_limit(*limits[source["seq"]])
        refs.append(ref)
    return refs


def _evidence_from_ref(db_id, ref, source_rows, *, opposing=False) -> EvidenceRef:
    seq, revision = int(ref["seq"]), int(ref["revision"])
    message_id = ""
    if ref["part"] is not None:
        # learning_refs 保存的是分段号。发布时从该版本的原始行恢复消息 ID，
        # 不能把 QQ 分段引用降成整行，也不需要把真实消息 ID 送给模型。
        row = source_rows[seq, revision]
        part = next((item for item in row["parts"] if item["part"] == ref["part"]), None)
        if part is None:
            raise LongTermError("revision_evidence_part")
        message_id = part["message_id"]
    return EvidenceRef(db_id, seq, revision, message_id, opposing=opposing)


def _register_ref(bundle: dict[str, Any], row: dict[str, Any], ref, *, kind: str, for_seq=None) -> str:
    """用已经核对的原文位置登记本次查源结果。"""
    key = (ref["seq"], ref["revision"], ref["part_index"])
    ref_id = bundle["key_to_id"].get(key)
    if ref_id is not None:
        current = bundle["ref_catalog"][ref_id]
        if current.get("kind") == "context" and kind != "context":
            current["kind"] = kind
        if current.get("for_seq") is None and for_seq is not None:
            current["for_seq"] = int(for_seq)
        return ref_id
    stamp = row.get("occurred_at")
    ref_id = _source_id(ref["seq"], ref["part"], segmented=bool(row["parts"]))
    entry = {
        "id": ref_id, "seq": int(row["seq"]), "revision": int(row["revision"]),
        "part": ref["part"], "kind": kind,
        "for_seq": for_seq, "interaction": f"i{int(row.get('epoch') or 0)}-{row.get('turn_id') or row['seq']}",
        "day": datetime.fromtimestamp(float(stamp)).date().isoformat() if stamp is not None else None,
        "channel": "QQ" if str(row.get("method") or "") == "message" else "面对面",
        "speaker": "老师" if row.get("role") == "user" else "阿洛娜",
        "start_offset": ref["start_offset"], "end_offset": ref["end_offset"],
        "part_index": ref["part_index"], "message_id": ref["message_id"],
    }
    bundle["key_to_id"][key] = ref_id
    bundle["ref_catalog"][ref_id] = entry
    bundle["refs"].append(entry)
    return ref_id


def _object_payload(row: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = json.loads(row.get("payload") or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _finding_items(store, history, *, start, end, high, min_seq, observation_run_id=None,
                   observation_ids=None, include_unknown=False, excluded_ranges=()):
    rows = store.learning_objects("observations", run_id=observation_run_id)
    objects = []
    if observation_ids is not None:
        allowed_ids = set(observation_ids)
        rows = [row for row in rows if row["id"] in allowed_ids]
    for row, refs, source_rows in _scoped_objects(
        store, history, rows, object_type="observation", min_seq=min_seq, high=high,
        excluded_ranges=excluded_ranges,
    ):
        payload = _object_payload(row)
        if start is not None or end is not None:
            if not any(
                include_unknown if stamp is None else (start is None or start <= stamp) and (end is None or stamp < end)
                for stamp in (source.get("occurred_at") for source in source_rows)
            ):
                continue
        objects.append({
            "id": str(row["id"]), "origin": "observation",
            "description": {key: payload.get(key) for key in (
                "segment", "fact", "teacher", "arona", "possible", "alternative", "scene"
            ) if key in payload},
            "source_refs": refs,
        })
    return objects


async def induce_period(store, history, client, *, period_key: str, start: float | None,
                        end: float | None, high: int, change_id: int, mode: str,
                        batch: str | None = None, max_tokens: int = LONG_TERM_MAX_TOKENS,
                        run_id: str | None = None,
                        observation_run_id: str | None = None,
                        observation_ids: list[str] | None = None):
    """跨期归纳；模型只看到已校验观察摘要和引用编号。"""
    source_change = store.status()["change_id"]
    run = store.ensure_learning_run(
        kind="induce", period_key=f"{mode}:{period_key}", high=high, change_id=change_id,
        window_start=start, window_end=end, prompt_version=INDUCTION_PROMPT_VERSION,
    )
    job = store.create_learning_job(
        run["id"], kind="induce", payload={"mode": mode}, dedupe=f"{run['id']}:induce:0",
    )
    claimed = store.start_learning_job(job["id"], prompt_version=INDUCTION_PROMPT_VERSION)
    if claimed is None:
        return {"run": run["id"], "pending": True, "findings": 0}
    if claimed["state"] == "done":
        return {"run": run["id"], "done": True, "findings": json.loads(claimed["result"] or "{}").get("findings", 0)}
    high = int(run["high"])
    start, end = run["window_start"], run["window_end"]
    min_seq = store.learning_min_seq("backfill" if mode == "initial" else mode)
    exclusions = store.learning_exclusion_ranges()
    items = _finding_items(
        store, history, start=start, end=end, high=high, min_seq=min_seq,
        observation_run_id=observation_run_id, observation_ids=observation_ids,
        include_unknown=mode == "initial", excluded_ranges=exclusions,
    )
    if not items:
        with store.learning_result(job["id"], source_change):
            store.finish_learning_job(job["id"], result={"findings": 0, "empty": True})
            store.update_learning_run(run["id"], state="done", cursor=str(high), coverage='{"findings":0,"empty":true}')
        return {"run": run["id"], "findings": 0, "empty": True, "items": []}
    bundle = _source_bundle(
        store, history, object_ids=[item["id"] for item in items], object_types=("observation",),
        min_seq=min_seq, high=high, excluded_ranges=exclusions,
    )
    prompt_items = [
        {
            "id": item["id"], "origin": item["origin"], "description": item["description"],
            "refs": _object_ref_ids(item, bundle),
        }
        for item in items
    ]
    window_rows = (_rows_between(
        history, start, end, high=high, min_seq=min_seq, excluded_ranges=exclusions,
    ) if mode in {"weekly", "monthly"} and start is not None and end is not None else bundle["raw_rows"])
    window = _window_info(window_rows, start, end, mode=mode)
    user = long_term_induce_user(window=window, items=prompt_items, refs=_prompt_refs(bundle))
    try:
        result = await client.complete(
            task="style_induce", system=LONG_TERM_INDUCE_SYSTEM, user=user,
            max_tokens=max_tokens, batch=batch or run["id"],
        )
        if not result.ok:
            raise LongTermError(f"induce_call_{result.status.value}")
        checked = validate_induction_result(
            result.value, item_ids=[item["id"] for item in prompt_items],
            ref_ids=set(bundle["ref_catalog"]),
            interactions={ref["id"]: ref["interaction"] for ref in bundle["refs"]},
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        code = str(getattr(exc, "args", ["induce_failed"])[0])[:64]
        store.fail_learning_job(job["id"], code)
        store.update_learning_run(run["id"], state="blocked", error=code)
        raise
    count = len(checked["findings"])
    with store.learning_result(job["id"], source_change):
        _save_findings(store, run, checked["findings"], bundle)
        store.finish_learning_job(job["id"], result={"findings": count, "mode": mode})
        store.update_learning_run(run["id"], state="done", cursor=str(high), coverage=json.dumps({"findings": count}))
    return {"run": run["id"], "findings": count, "items": items, "bundle": bundle}


def _save_findings(store, run, findings, bundle):
    for finding in findings:
        object_id = f"finding:{run['id']}:{finding['id']}"
        store.record_learning_object(
            "learning_findings", object_id=object_id, run_id=run["id"], origin="observation",
            status="valid", payload=finding,
        )
        ref_purposes = {}
        for group in finding["groups"]:
            for ref_id in group:
                ref_purposes[ref_id] = "support"
        for ref_id in finding["counter"]:
            ref_purposes[ref_id] = "counter"
        for ref_id in finding["context"]:
            ref_purposes.setdefault(ref_id, "context")
        for ref_id, purpose in ref_purposes.items():
            ref = bundle["ref_catalog"][ref_id]
            store.record_learning_ref(
                object_type="finding", object_id=object_id, seq=ref["seq"],
                source_revision=ref["revision"], part_index=ref["part_index"],
                purpose=purpose, for_seq=ref.get("for_seq"),
                start_offset=ref.get("start_offset", 0), end_offset=ref.get("end_offset", 0),
            )


async def check_sources_period(store, history, client, *, period_key: str, start: float | None,
                               end: float | None, high: int, change_id: int,
                               batch: str | None = None, max_tokens: int = LONG_TERM_MAX_TOKENS,
                               finding_run_id: str, mode: str):
    """对归纳候选回查老师原文和反例；摘要不能直接成为发布证据。"""
    source_change = store.status()["change_id"]
    run = store.ensure_learning_run(
        kind="check_sources", period_key=f"{mode}:{period_key}", high=high, change_id=change_id,
        window_start=start, window_end=end, prompt_version=SOURCE_PROMPT_VERSION,
    )
    job = store.create_learning_job(
        run["id"], kind="check_sources", payload={"finding_run_id": finding_run_id}, dedupe=f"{run['id']}:sources:0",
    )
    claimed = store.start_learning_job(job["id"], prompt_version=SOURCE_PROMPT_VERSION)
    if claimed is None:
        return {"run": run["id"], "pending": True, "matches": [], "bundle": {"refs": []}}
    if claimed["state"] == "done":
        return {"run": run["id"], "done": True, "matches": [], "bundle": {"refs": []}}
    high = int(run["high"])
    start, end = run["window_start"], run["window_end"]
    min_seq = store.learning_min_seq("backfill" if mode == "initial" else mode)
    exclusions = store.learning_exclusion_ranges()
    findings = _scoped_objects(
        store, history, store.learning_objects("learning_findings", run_id=finding_run_id),
        object_type="finding", min_seq=min_seq, high=high, excluded_ranges=exclusions,
    )
    if not findings:
        with store.learning_result(job["id"], source_change):
            store.finish_learning_job(job["id"], result={"matches": 0, "empty": True})
            store.update_learning_run(run["id"], state="done", cursor=str(high), coverage='{"matches":0,"empty":true}')
        return {"run": run["id"], "matches": [], "empty": True, "bundle": {"refs": []}}
    object_ids = [row["id"] for row, _, _ in findings]
    bundle = _source_bundle(
        store, history, object_ids=object_ids, object_types=("finding",), min_seq=min_seq,
        high=high, excluded_ranges=exclusions,
    )
    window_rows = _rows_between(
        history, start, end, high=high, min_seq=min_seq, include_unknown=mode == "initial",
        excluded_ranges=exclusions,
    ) if mode != "recall" else []
    if window_rows:
        merged = {
            (int(row["seq"]), int(row["revision"])): row
            for row in bundle["raw_rows"]
        }
        merged.update({(int(row["seq"]), int(row["revision"])): row for row in window_rows})
        bundle["raw_rows"] = list(sorted(merged.values(), key=lambda row: int(row["seq"])))
    row_map = {(int(row["seq"]), int(row["revision"])): row for row in bundle["raw_rows"]}
    topics = []
    target_keys = {(row["seq"], row["revision"]) for row in window_rows if row["role"] == "user"}
    for row, refs, _ in findings:
        payload = _object_payload(row)
        teacher_refs = [
            ref for ref in refs
            if row_map.get((int(ref["seq"]), int(ref["source_revision"])), {}).get("role") == "user"
        ]
        for ref in teacher_refs:
            target_keys.add((int(ref["seq"]), int(ref["source_revision"])))
        topics.append({
            "id": str(row["id"]),
            "claim": "；".join(
                str(payload.get(key) or "") for key in ("content", "scope", "alternative")
            ).strip("；") or "待核相处倾向",
        })
    targets = [
        {"seq": seq, "revision": revision}
        for seq, revision in sorted(target_keys)
    ]
    messages = _reference_messages(bundle["raw_rows"])
    try:
        result = await client.complete(
            task="style_check_sources", system=LONG_TERM_CHECK_SOURCES_SYSTEM,
            user=long_term_check_sources_user(topics=topics, targets=targets, messages=messages),
            max_tokens=max_tokens, batch=batch or run["id"],
        )
        if not result.ok:
            raise LongTermError(f"sources_call_{result.status.value}")
        checked = validate_source_result(
            result.value, topic_ids=[item["id"] for item in topics],
            targets=targets, rows=bundle["raw_rows"],
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        code = str(exc)[:64] if isinstance(exc, LongTermError) else "sources_failed"
        store.fail_learning_job(job["id"], code)
        store.update_learning_run(run["id"], state="blocked", error=code)
        raise
    with store.learning_result(job["id"], source_change):
        matches = _save_source_matches(store, checked, bundle, row_map)
        supported_topics = sorted({str(item["topic"]) for item in matches if item["relation"] == "support"})
        store.finish_learning_job(job["id"], result={"matches": len(matches), "supported_topics": supported_topics})
        store.update_learning_run(run["id"], state="done", cursor=str(high), coverage=json.dumps({"matches": len(matches)}))
    bundle["messages"] = _reference_messages(bundle["raw_rows"], refs=bundle["ref_catalog"])
    return {"run": run["id"], "matches": matches, "bundle": bundle, "topics": topics}


def _save_source_matches(store, checked, bundle, row_map):
    matches = []
    for match in checked["matches"]:
        row = row_map[(int(match["seq"]), int(match["revision"]))]
        purpose = "support" if match["relation"] == "support" else (
            "counter" if match["relation"] in {"counter", "narrow", "correct", "cancel"} else "context"
        )
        ref_id = _register_ref(bundle, row, match, kind=purpose)
        context_ids = []
        for context in match["context"]:
            context_row = row_map[(int(context["seq"]), int(context["revision"]))]
            context_ids.append(_register_ref(
                bundle, context_row, context, kind=context["kind"],
                for_seq=match["seq"] if context["kind"] == "object" else None,
            ))
        finding_id = str(match["topic"])
        # 明确性来自已校验的查源结果，和引用位置一起持久化以便中断后恢复。
        stored_purpose = f"explicit_{purpose}" if match["explicit"] and purpose in {"support", "counter"} else purpose
        store.record_learning_ref(
            object_type="finding", object_id=finding_id, seq=match["seq"],
            source_revision=match["revision"],
            part_index=match["part_index"],
            purpose=stored_purpose, for_seq=None, start_offset=match["start_offset"],
            end_offset=match["end_offset"],
        )
        for context in match["context"]:
            context_purpose = str(context["kind"])
            store.record_learning_ref(
                object_type="finding", object_id=finding_id,
                seq=context["seq"], source_revision=context["revision"],
                part_index=context["part_index"],
                purpose=context_purpose, for_seq=match["seq"] if context_purpose == "object" else None,
                start_offset=context["start_offset"], end_offset=context["end_offset"],
            )
        matches.append(dict(match, ref_id=ref_id, context_refs=context_ids))
    return matches


def _habit_history_material(store, boundary, refs):
    with store._transaction() as m:
        if any(m[key] != boundary[key] for key in ("head", "generation", "change_id")):
            raise Conflict("修订取材已失效")
        habits = []
        histories = []
        habit_limits = store._habit_decision_limits(m)
        source_limits = store._evidence_decision_limits((ref["seq"] for ref in refs), habit_limits)
        merged = {row[0]: row[1] for row in store.db.execute("SELECT old_id,target_id FROM habit_merges")}
        newest_teacher = newest_explicit = 0
        for ref in refs:
            floor, protected = source_limits.get(ref["seq"], (0, False))
            if ref["speaker"] != "老师" or ref["seq"] <= floor:
                continue
            if ref.get("explicit"):
                newest_explicit = max(newest_explicit, ref["seq"])
            elif not protected:
                newest_teacher = max(newest_teacher, ref["seq"])
        for habit_id, item in store._items(m["head"]).items():
            floor, protected = habit_limits.get(habit_id, (0, False))
            eligible_high = newest_explicit if protected else max(newest_teacher, newest_explicit)
            habits.append({
                "id": habit_id, "revision": int(item["revision"]), "status": item["status"],
                "source": item["source"], "content": item["content"] or "",
                "decision_limit": _decision_limit(floor, protected),
                "can_revise": eligible_high > floor and habit_id not in merged,
                "merged_into": merged.get(habit_id),
            })
            histories.extend(
                {**row, "habit_id": int(habit_id)} for row in store.history_of(habit_id)
            )
        decisions = _decision_material(store, m["generation"])
    return habits, histories, decisions, source_limits


def _publication_changes(store, proposed, bundle):
    evidence_lookup = bundle["ref_catalog"]
    source_rows = {(row["seq"], row["revision"]): row for row in bundle["raw_rows"]}
    changes = []
    for item in proposed:
        evidence = {}
        explicit_seq = None
        for purpose in ("support", "counter"):
            for ref_id in item[purpose]:
                ref = evidence_lookup[ref_id]
                if ref["speaker"] != "老师":
                    raise LongTermError("revision_evidence_role")
                source = _evidence_from_ref(store.db_id, ref, source_rows, opposing=purpose == "counter")
                evidence.setdefault((source.seq, source.revision, source.message_id), source)
                if ref.get("explicit") and (item["op"] != "add" or (ref["kind"], purpose) == ("support", "support")):
                    explicit_seq = max(explicit_seq or 0, source.seq)
        for retained in item["retain"]:
            for ref_id in retained["refs"]:
                ref = evidence_lookup[ref_id]
                if ref["speaker"] == "老师":
                    source = _evidence_from_ref(store.db_id, ref, source_rows)
                    evidence.setdefault((source.seq, source.revision, source.message_id), source)
        changes.append(Change(
            op={"add": "add", "update": "edit", "merge": "merge", "disable": "disable"}[item["op"]],
            target_id=item["target_id"], content=item["content"], source="explicit" if explicit_seq is not None else "inferred",
            status="active", evidence=tuple(evidence.values()), merged_ids=tuple(item["merged_ids"]),
            explicit_seq=explicit_seq,
        ))
    return changes


async def revise_period(store, history, client, *, mode: str, period_key: str,
                        start: float | None, end: float | None, high: int, change_id: int,
                        batch: str | None = None, max_tokens: int = LONG_TERM_MAX_TOKENS,
                        finding_run_id: str | None = None,
                        review_observation_run_id: str | None = None):
    """归纳结果经查源和二次核验后，提交最小的现有 Style ChangeSet。"""
    boundary = store.status()
    run = store.ensure_learning_run(
        kind="revise", period_key=f"{mode}:{period_key}", high=high, change_id=change_id,
        window_start=start, window_end=end, prompt_version=REVISION_PROMPT_VERSION,
    )
    job = store.create_learning_job(
        run["id"], kind="revise", payload={"mode": mode, "finding_run_id": finding_run_id}, dedupe=f"{run['id']}:revise:0",
    )
    claimed = store.start_learning_job(job["id"], prompt_version=REVISION_PROMPT_VERSION)
    if claimed is None:
        return {"run": run["id"], "pending": True}
    if claimed["state"] == "done":
        saved = json.loads(claimed["result"] or "{}")
        return {"run": run["id"], "done": True, "changed": saved.get("changes", 0),
                "version": saved.get("version", boundary["head"])}
    high = int(run["high"])
    start, end = run["window_start"], run["window_end"]
    min_seq = store.learning_min_seq("backfill" if mode == "initial" else mode)
    exclusions = store.learning_exclusion_ranges()
    findings = _scoped_objects(
        store, history, store.learning_objects("learning_findings", run_id=finding_run_id),
        object_type="finding", min_seq=min_seq, high=high, excluded_ranges=exclusions,
    ) if finding_run_id else []
    review_observations = _scoped_objects(
        store, history, store.learning_objects("observations", run_id=review_observation_run_id),
        object_type="observation", min_seq=min_seq, high=high, excluded_ranges=exclusions,
    ) if review_observation_run_id is not None else []
    object_ids = [row["id"] for row, _, _ in findings + review_observations]
    bundle = _source_bundle(
        store, history, object_ids=object_ids,
        min_seq=min_seq, high=high, excluded_ranges=exclusions,
    )
    prompt_findings = []
    for row, refs, _ in findings:
        payload = _object_payload(row)
        # 归纳的旧编号不能直接用于修订；从持久化位置重建本次编号。
        prompt_findings.append({
            "id": row["id"],
            **{key: payload.get(key) for key in ("content", "scope", "alternative")},
            "refs": _object_ref_ids({"source_refs": refs}, bundle),
        })
    try:
        habits, histories, decisions, source_limits = _habit_history_material(store, boundary, bundle["refs"])
    except Conflict:
        store.fail_learning_job(job["id"], "source_conflict")
        store.update_learning_run(run["id"], state="blocked", error="source_conflict")
        raise
    subjects = [{"id": item["id"], "revision": item["revision"]} for item in habits]
    refs_for_prompt = _prompt_refs(bundle, source_limits)
    window_rows = (_rows_between(
        history, start, end, high=high, min_seq=min_seq, excluded_ranges=exclusions,
    ) if mode in {"weekly", "monthly"} and start is not None and end is not None else bundle["raw_rows"])
    window = _window_info(window_rows, start, end, mode=mode)
    if mode == "monthly":
        # 即使盲读没有发现值得记录的现象，复核也能看到本窗实际出现过哪些场景。
        context = {row["seq"]: row for row in window_rows}
        context.update({row["seq"]: row for row in bundle["raw_rows"]})
        bundle["messages"] = _reference_messages(list(context.values()), refs=bundle["ref_catalog"])
    user = long_term_revise_user(
        mode=mode, window=window, base_version=boundary["head"],
        subjects=subjects, findings=prompt_findings, refs=refs_for_prompt,
        messages=bundle["messages"], habits=habits, history=histories, decisions=decisions,
    )
    try:
        result = await client.complete(
            task="style_revise", system=LONG_TERM_REVISE_SYSTEM, user=user,
            max_tokens=max_tokens, batch=batch or run["id"],
        )
        if not result.ok:
            raise LongTermError(f"revise_call_{result.status.value}")
        checked = validate_revision_result(
            result.value, base_version=boundary["head"], subjects=subjects,
            ref_ids=set(bundle["ref_catalog"]), habit_ids={item["id"] for item in subjects}, mode=mode,
        )
        changes = _publication_changes(store, checked["changes"], bundle)
        store.preflight_learning_revision(boundary, changes)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        code = (str(exc) or "revise_failed")[:64]
        store.fail_learning_job(job["id"], code)
        store.update_learning_run(run["id"], state="blocked", error=code)
        raise

    if not checked["changes"] and not checked["links"]:
        with store.learning_result(job["id"], boundary["change_id"], base_version=boundary["head"]):
            store.finish_learning_review(job["id"], run_id=run["id"], reviews=checked["reviews"], result={"no_change": True})
        return {"run": run["id"], "version": int(store.status()["head"]), "changed": 0}

    proposal = {
        "reviews": checked["reviews"],
        "changes": [dict(item, explicit_seq=change.explicit_seq)
                    for item, change in zip(checked["changes"], changes, strict=True)],
        "links": checked["links"],
    }
    verify_user = long_term_revision_verify_user(
        mode=mode, window=window, base_version=boundary["head"], subjects=subjects,
        refs=refs_for_prompt, messages=bundle["messages"], habits=habits, history=histories,
        decisions=decisions, proposal=proposal,
    )
    verify = await client.complete(
        task="style_revision_verify", system=LONG_TERM_REVISION_VERIFY_SYSTEM,
        # 短 JSON 仍需核查整份证据；思考与正文共用同一个输出预算。
        user=verify_user, max_tokens=max_tokens, batch=batch or run["id"],
    )
    if not verify.ok:
        store.fail_learning_job(job["id"], f"revision_verify_{verify.status.value}")
        raise LongTermError(f"revision_verify_{verify.status.value}")
    try:
        decision = validate_revision_verify_result(
            verify.value, change_count=len(checked["changes"]), link_count=len(checked["links"])
        )
    except LongTermError as exc:
        store.fail_learning_job(job["id"], exc.args[0])
        raise
    if not decision["accepted"]:
        with store.learning_result(job["id"], boundary["change_id"], base_version=boundary["head"]):
            store.finish_learning_review(job["id"], run_id=run["id"], reviews=checked["reviews"],
                                         result={"rejected": decision["code"]})
        return {"run": run["id"], "version": int(store.status()["head"]), "changed": 0,
                "rejected": decision["code"]}

    evidence_lookup = bundle["ref_catalog"]
    changes = [replace(change, summary=change.op != "disable" and summary)
               for change, summary in zip(changes, decision["summaries"], strict=True)]
    operation_id = f"lt:{run['id']}"
    batch_change = ChangeSet(
        base_version=int(checked["base_version"]), generation=boundary["generation"],
        reason=f"长期修订 {mode} {period_key}", changes=tuple(changes), automatic=True,
        operation_id=operation_id, decision_high=max(
            [ref["seq"] for item in checked["changes"]
             for ref_id in item["support"] + item["counter"]
             for ref in [evidence_lookup[ref_id]]] or [0]
        ),
    )
    link_payload = []
    new_index = 0
    for item in checked["changes"] + checked["links"]:
        habit_id = item.get("id", item.get("target_id"))
        target = {"habit_id": habit_id}
        if "revision" in item:
            target["revision"] = item["revision"]
        if habit_id is None:
            target["new_index"] = new_index
            new_index += 1
        refs = []
        for purpose in ("support", "counter", "context"):
            for ref_id in item[purpose]:
                ref = evidence_lookup[ref_id]
                link_purpose = purpose if ref["speaker"] == "老师" else "context"
                refs.append({"seq": ref["seq"], "revision": ref["revision"], "part_index": ref["part_index"],
                             "purpose": link_purpose, "for_seq": ref.get("for_seq"), "start_offset": ref["start_offset"],
                             "end_offset": ref["end_offset"]})
        link_payload.append(dict(target, refs=refs))
    decisions_payload = [
        {
            "habit_id": change.target_id, "op": change.op,
            "through_seq": change.explicit_seq or max((ref.seq for ref in change.evidence), default=0),
            "payload": {"source_seqs": sorted({ref.seq for ref in change.evidence})}, "authority": change.source,
            "reason_code": checked["changes"][index]["reason_code"],
        }
        for index, change in enumerate(changes) if change.target_id is not None
    ]
    with store.learning_result(job["id"], boundary["change_id"], base_version=boundary["head"]):
        version = store.commit_learning_revision(
            job["id"], batch_change, reviews=checked["reviews"], decisions=decisions_payload,
            links=link_payload, result={"mode": mode, "changes": len(changes)},
        )
    return {"run": run["id"], "version": version, "changed": len(changes)}


def _validate_ref(ref: object, rows: dict[tuple[int, int], dict[str, Any]], targets: set[tuple[int, int]]):
    if not isinstance(ref, dict) or set(ref) != {"seq", "revision", "part", "kind", "for_seq", "quote"}:
        raise LongTermError("observation_ref_shape")
    if type(ref["seq"]) is not int or type(ref["revision"]) is not int:
        raise LongTermError("observation_ref_id")
    key = (ref["seq"], ref["revision"])
    row = rows.get(key)
    if row is None or not isinstance(ref["quote"], str) or not ref["quote"].strip():
        raise LongTermError("observation_ref_missing")
    part = ref["part"]
    if part is None:
        text = str(row.get("content") or "")
    elif type(part) is int:
        matches = [p for p in row.get("parts", []) if int(p.get("part", -1)) == part]
        if len(matches) != 1:
            raise LongTermError("observation_ref_part")
        text = str(matches[0].get("text") or "")
    else:
        raise LongTermError("observation_ref_part")
    if text.count(ref["quote"]) != 1:
        raise LongTermError("observation_ref_quote")
    kind = ref["kind"]
    if kind not in {"support", "counter", "object", "context"}:
        raise LongTermError("observation_ref_kind")
    if kind == "object":
        if row.get("role") != "assistant" or type(ref.get("for_seq")) is not int:
            raise LongTermError("observation_ref_object")
        target = next((rows[key] for key in targets if key[0] == ref["for_seq"]), None)
        if target is None or target.get("role") != "user":
            raise LongTermError("observation_ref_target")
        if (row["seq"] >= target["seq"] or row["epoch"] != target["epoch"]
                or not _row_order_known(row) or not _row_order_known(target)):
            raise LongTermError("observation_ref_order")
    elif kind in {"support", "counter"}:
        if row.get("role") != "user":
            raise LongTermError("observation_ref_teacher")
    elif kind == "context" and row.get("role") not in {"user", "assistant"}:
        raise LongTermError("observation_ref_context_role")
    try:
        start, end, part_index, message_id = locate_quote(row, part, ref["quote"])
    except ProposalError as exc:
        raise LongTermError(exc.code) from exc
    return {
        "seq": int(ref["seq"]),
        "revision": int(ref["revision"]),
        "part": part,
        "kind": kind,
        "for_seq": ref.get("for_seq"),
        "quote": ref["quote"],
        "start_offset": start,
        "end_offset": end,
        "part_index": part_index,
        "message_id": message_id,
        "role": row.get("role"),
    }


def validate_observation_result(parsed: Any, material: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(parsed, dict) or set(parsed) != {"examined", "scenes", "observations"}:
        raise LongTermError("observation_shape")
    expected = material["targets"]
    if parsed["examined"] != expected or not isinstance(parsed["observations"], list):
        raise LongTermError("observation_examined")
    rows = {(int(row["seq"]), int(row["revision"])): row for row in material["raw_rows"]}
    targets = {(int(row["seq"]), int(row["revision"])) for row in expected}
    expected_segments = [str(item["segment"]) for item in material.get("segments", [])]
    if not isinstance(parsed["scenes"], list) or len(parsed["scenes"]) != len(expected_segments):
        raise LongTermError("observation_scenes")
    scenes = []
    for raw_scene, expected_segment in zip(parsed["scenes"], expected_segments):
        if not isinstance(raw_scene, dict) or set(raw_scene) != {"segment", "scene"}:
            raise LongTermError("observation_scene_shape")
        if raw_scene["segment"] != expected_segment or (
            raw_scene["scene"] is not None and not isinstance(raw_scene["scene"], str)
        ):
            raise LongTermError("observation_scene_shape")
        scenes.append({"segment": expected_segment, "scene": raw_scene["scene"]})
    segment_targets = {
        str(item["segment"]): {(int(target["seq"]), int(target["revision"]))
                               for target in item.get("targets", [])}
        for item in material.get("segments", [])
    }
    observations = []
    for raw in parsed["observations"]:
        if not isinstance(raw, dict) or set(raw) != {
            "segment", "fact", "teacher", "arona", "possible", "alternative", "refs"
        }:
            raise LongTermError("observation_item_shape")
        if not isinstance(raw["segment"], str) or not isinstance(raw["refs"], list):
            raise LongTermError("observation_item_shape")
        refs = [_validate_ref(ref, rows, targets) for ref in raw["refs"]]
        if not refs:
            raise LongTermError("observation_without_refs")
        if not any((ref["seq"], ref["revision"]) in segment_targets.get(raw["segment"], set()) for ref in refs):
            raise LongTermError("observation_without_target_ref")
        observations.append({
            "segment": raw["segment"],
            "fact": raw["fact"] if isinstance(raw["fact"], str) else None,
            "teacher": raw["teacher"] if isinstance(raw["teacher"], str) else None,
            "arona": raw["arona"] if isinstance(raw["arona"], str) else None,
            "possible": raw["possible"] if isinstance(raw["possible"], str) else None,
            "alternative": raw["alternative"] if isinstance(raw["alternative"], str) else None,
            "refs": refs,
        })
    return {"examined": expected, "scenes": scenes, "observations": observations}


async def observe_period(store, history, client, *, kind: str, period_key: str,
                         start: float, end: float, high: int, change_id: int,
                         batch: str | None = None, max_tokens: int = LONG_TERM_MAX_TOKENS):
    source_change = store.status()["change_id"]
    run = store.ensure_learning_run(
        kind=kind, period_key=period_key, high=high, change_id=change_id,
        window_start=start, window_end=end, prompt_version="observe-v1",
    )
    high = int(run["high"])
    material = observation_material(
        history, start=run["window_start"], end=run["window_end"], high=high,
        min_seq=store.learning_min_seq(kind),
        excluded_ranges=store.learning_exclusion_ranges(),
    )
    job = store.create_learning_job(
        run["id"], kind="observe", payload={"targets": material["targets"]},
        dedupe=f"{run['id']}:observe:0",
    )
    claimed = store.start_learning_job(job["id"])
    if claimed is None:
        return {"run": run["id"], "observations": 0, "pending": True, "empty": False}
    if claimed["state"] == "done":
        return {"run": run["id"], "observations": 0, "done": True, "empty": False}
    observations, materials = await _observe_batched(
        store, history, client, targets=material["targets"], job=job,
        batch=batch or run["id"], max_tokens=max_tokens,
        start=run["window_start"], end=run["window_end"], high=high,
        min_seq=store.learning_min_seq(kind), context_start=None, context_end=None,
        model_segment="s1",
    )
    with store.learning_result(job["id"], source_change):
        count = _save_observations(store, run["id"], f"obs:{run['id']}:0", observations)
        if not material["targets"]:
            store.record_learning_object(
                "observations", object_id=f"empty:{run['id']}", run_id=run["id"],
                status="empty", payload={"examined": [], "scenes": materials[0]["segments"], "observations": []},
            )
        store.finish_learning_job(job["id"], result={"observations": count})
        store.update_learning_run(run["id"], state="done", cursor=str(high), coverage=json.dumps({"observations": count}))
        store.update_learning_progress(kind if kind in {"observe", "weekly", "monthly"} else "observe",
                                       completed=high, discovered=high, target_high=high,
                                       state="done", last_success_period=period_key)
    return {"run": run["id"], "observations": count, "empty": not material["targets"]}


OBSERVE_TARGET_BATCH = 40


def _target_chunks(targets: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    if not targets:
        return [[]]
    return [
        targets[index:index + OBSERVE_TARGET_BATCH]
        for index in range(0, len(targets), OBSERVE_TARGET_BATCH)
    ]


async def _observe_batched(store, history, client, *, targets, job, batch, max_tokens,
                           start, end, high, min_seq, context_start, context_end,
                           model_segment):
    """按最多 40 条新发言拆分观察输入，逐批校验后合并结果。

    观察输出要求原样回显 examined 与每条场景。历史回填的一页最多有 200 条，
    将整个页塞进一次调用会让输出预算被长列表耗尽；拆分后仍使用同一固定
    来源页、同一事务提交，批次失败不会留下半份观察。
    """
    observations = []
    materials = []
    chunks = _target_chunks(targets)
    for index, chunk in enumerate(chunks):
        segment_name = model_segment if len(chunks) == 1 else f"{model_segment}-b{index + 1}"
        material = observation_material(
            history, start=start, end=end, high=high, targets=chunk,
            segments=[{"segment": segment_name, "targets": chunk}], min_seq=min_seq,
            context_start=context_start,
            context_end=context_end,
            excluded_ranges=store.learning_exclusion_ranges(),
        )
        materials.append(material)
        observations.extend(
            await _observe(store, client, material, job, batch or job["run_id"], max_tokens)
        )
    return observations, materials


async def _observe(store, client, material, job, batch, max_tokens):
    if not material["targets"]:
        return []
    try:
        result = await client.complete(
            task="style_observe", system=LONG_TERM_OBSERVE_SYSTEM,
            user=long_term_observe_user(targets=material["targets"], messages=material["messages"],
                                        segments=material["segments"]), max_tokens=max_tokens, batch=batch,
        )
        if not result.ok:
            raise LongTermError(f"observe_call_{result.status.value}")
        return validate_observation_result(result.value, material)["observations"]
    except Exception as exc:
        code = str(exc)[:64] if isinstance(exc, LongTermError) else "observe_failed"
        store.fail_learning_job(job["id"], code)
        store.update_learning_run(job["run_id"], state="blocked", error=code)
        raise


def _save_observations(store, run_id, prefix, observations, *, segment_id=None):
    """调用者在事务内保存一批观察、全部来源和领取进度。"""
    for index, item in enumerate(observations):
        object_id = f"{prefix}:{index}"
        store.db.execute("DELETE FROM learning_refs WHERE generation=? AND object_type='observation' AND object_id=?",
                         (store.generation, object_id))
        store.record_learning_object("observations", object_id=object_id, run_id=run_id, segment_id=segment_id,
                                     status="valid", payload={k: v for k, v in item.items() if k != "refs"})
        for ref in item["refs"]:
            store.record_learning_ref(
                object_type="observation", object_id=object_id,
                seq=ref["seq"], source_revision=ref["revision"],
                part_index=-1 if ref["part"] is None else ref["part"],
                purpose=ref["kind"], for_seq=ref.get("for_seq"),
                start_offset=ref.get("start_offset", 0), end_offset=ref.get("end_offset", 0),
            )
    return len(observations)


async def observe_segment(store, history, client, *, run: dict[str, Any], segment: dict[str, Any],
                          kind: str, start: float | None, end: float | None, high: int,
                          period_key: str, batch: str | None = None, max_tokens: int = LONG_TERM_MAX_TOKENS):
    """处理一个固定来源页；所有副作用按 segment/job 幂等。"""
    source_change = store.status()["change_id"]
    run_id = str(run["id"])
    segment_id = str(segment["id"])
    dedupe = f"{run_id}:observe:{segment_id}"
    job = store.create_learning_job(
        run_id, kind="observe", step=int(segment.get("end_seq", 0)),
        payload={"segment_id": segment_id, "targets": segment.get("targets", [])}, dedupe=dedupe,
    )
    claimed = store.start_learning_job(job["id"])
    if claimed is None:
        return {"pending": True, "observations": 0}
    if claimed["state"] == "done":
        return {"done": True, "observations": 0}
    targets = [
        {"seq": int(item["seq"]), "revision": int(item["revision"])}
        for item in segment.get("targets", [])
    ]
    model_segment = str(segment.get("model_segment") or f"s{segment.get('start_seq', 0)}-{segment.get('end_seq', 0)}")
    # 每日反馈可能次日才指向昨天已发出的台词：仅每日窗口额外允许回看一个
    # 等长自然日。周、月抽样仍只读取本窗口内的必要语境。
    context_start = start
    if kind == "observe" and start is not None and end is not None:
        context_start = float(start) - (float(end) - float(start))
    observations, materials = await _observe_batched(
        store, history, client, targets=targets, job=job, batch=batch or run_id,
        max_tokens=max_tokens,
        start=start if start is not None else -62135596800.0,
        end=end if end is not None else 253402300799.0, high=high,
        min_seq=store.learning_min_seq(kind),
        context_start=context_start if start is not None else None,
        context_end=end if end is not None else None,
        model_segment=model_segment,
    )
    with store.learning_result(job["id"], source_change):
        count = _save_observations(store, run_id, f"obs:{segment_id}", observations, segment_id=segment_id)
        if not targets:
            store.record_learning_object(
                "observations", object_id=f"empty:{segment_id}", run_id=run_id,
                segment_id=segment_id, status="empty",
                payload={"examined": [], "scenes": materials[0]["segments"], "observations": []},
            )
        store.finish_learning_page(
            job["id"], segment_id=segment_id, run_id=run_id, stream=kind,
            cursor=int(segment.get("page_end", segment.get("end_seq", 0))),
            result={"empty": not targets, "observations": count, "period": period_key},
        )
    return {"empty": not targets, "observations": count}


SAMPLE_SEED = 20270101


def _sample_plan(store, history, *, high: int, start: float | None, end: float | None,
                 min_seq: int, seed: int, limit: int = 16) -> dict[str, Any]:
    """从未被有效观察引用的普通发言中按日期与通道确定性补抽。

    场景无法仅凭原文可靠分类，统一标为 unknown 并记录；不把模型摘要当作
    抽样的唯一依据。原始行仍由 seq/revision 校验，窗口和授权起点均固定。
    """
    rows = _rows_between(
        history, start, end, high=high, min_seq=min_seq,
        excluded_ranges=store.learning_exclusion_ranges(),
    )
    with store._transaction() as m:
        marked = {
            (int(row["seq"]), int(row["source_revision"]))
            for row in store.db.execute(
                """SELECT r.seq,r.source_revision FROM learning_refs r
                   JOIN observations o ON o.generation=r.generation AND o.id=r.object_id
                   WHERE r.generation=? AND r.object_type='observation'
                     AND r.invalid IS NULL AND o.invalid IS NULL""",
                (m["generation"],),
            )
        }
    unmarked = [row for row in rows if (int(row["seq"]), int(row["revision"])) not in marked]
    strata: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    unknown = 0
    for row in unmarked:
        stamp = row.get("occurred_at")
        if stamp is None:
            unknown += 1
            day = "unknown"
        else:
            day = datetime.fromtimestamp(float(stamp)).date().isoformat()
        channel = str(row.get("method") or "unknown")
        # 未标记的普通对话没有可验证场景标签，单列而不是猜测。
        strata[(day, channel, "unknown")].append(row)
    rng = random.Random(seed)
    chosen: list[tuple[str, str, str, dict[str, Any]]] = []
    keys = sorted(strata)
    rng.shuffle(keys)
    for key in keys:
        candidates = sorted(strata[key], key=lambda row: int(row["seq"]))
        rng.shuffle(candidates)
        for row in candidates[:1]:
            chosen.append((*key, row))
            if len(chosen) >= limit:
                break
        if len(chosen) >= limit:
            break
    chosen.sort(key=lambda item: int(item[3]["seq"]))
    selected = [
        {
            "seq": int(row["seq"]), "revision": int(row["revision"]),
            "day": day, "channel": channel, "scene": scene,
        }
        for day, channel, scene, row in chosen
    ]
    return {
        "method": "date_channel_hash_seeded_v1", "seed": int(seed),
        "algorithm": hashlib.sha256(b"style-weekly-sample-v1").hexdigest()[:16],
        "eligible": len(rows), "marked": len(marked), "unmarked": len(unmarked),
        "unknown_time": unknown, "limit": int(limit), "selected": selected,
    }


async def observe_period_paged(store, history, client, *, kind: str, period_key: str,
                               start: float | None, end: float | None, high: int, change_id: int,
                               stream: str | None = None, page_size: int = 200,
                               batch: str | None = None,
                               exclude_streams=("observe", "backfill")):
    """以固定高水位推进一个周期，返回 pending 时不伪造完成。"""
    stream = stream or kind
    run = store.ensure_learning_run(
        kind=kind, period_key=period_key, high=high, change_id=change_id,
        window_start=start, window_end=end, prompt_version="observe-v2",
        random_seed=SAMPLE_SEED if stream == "weekly_sample" else None,
    )
    if run["state"] == "done":
        return {"run": run["id"], "done": True, "observations": 0}
    start, end = run["window_start"], run["window_end"]
    total = 0
    only_targets = None
    while True:
        current = store.learning_run(run["id"]) or run
        try:
            cursor = int(current["cursor"] or 0)
        except (TypeError, ValueError):
            cursor = 0
        if stream == "weekly_sample":
            seed = int(current["random_seed"] or SAMPLE_SEED)
            if current["random_seed"] != seed:
                store.update_learning_run(run["id"], random_seed=seed)
                current = store.learning_run(run["id"]) or current
            try:
                coverage = json.loads(current["coverage"] or "{}")
            except (TypeError, ValueError):
                coverage = {}
            plan = coverage.get("sample")
            if not isinstance(plan, dict):
                plan = _sample_plan(
                    store, history, high=int(run["high"]), start=start, end=end,
                    min_seq=store.learning_min_seq(stream), seed=seed,
                )
                store.update_learning_run(run["id"], coverage=json.dumps({"sample": plan}, ensure_ascii=False))
            only_targets = {
                int(item["seq"]): int(item["revision"]) for item in plan.get("selected", [])
            }
        page = store.discover_learning_page(
            run["id"], stream=stream, after_seq=cursor, high=int(run["high"]),
            start=start, end=end, limit=page_size, min_seq=store.learning_min_seq(stream),
            exclude_streams=exclude_streams,
            only_targets=only_targets,
        )
        for segment in page["segments"]:
            segment["page_end"] = page["next_seq"]
            segment["model_segment"] = (
                f"s{segment['start_seq']}-{segment['end_seq']}-e{segment['epoch']}"
            )
            result = await observe_segment(
                store, history, client, run=run, segment=segment, kind=stream,
                start=start, end=end, high=int(run["high"]), period_key=period_key, batch=batch,
            )
            total += int(result.get("observations", 0))
            if result.get("pending"):
                return {"run": run["id"], "observations": total, "pending": True}
        if not page["more"]:
            with store._transaction(True):
                store.update_learning_run(run["id"], state="done", cursor=str(page["next_seq"]))
                store.update_learning_progress(
                    stream, completed=int(run["high"]), discovered=int(run["high"]),
                    target_high=int(run["high"]), state="done", last_success_period=period_key,
                )
            return {"run": run["id"], "observations": total, "empty": total == 0}


async def review_recalled_job(store, history, client, job: dict[str, Any], *,
                              max_tokens: int = LONG_TERM_MAX_TOKENS):
    """撤回后的定向幸存证据复核。

    失效对象永远不原地复活。若还有可回放的来源，建立新的观察对象；之后的
    归纳/修订必须以这个新对象为输入，避免在途旧结果覆盖老师的新边界。
    """
    source_change = store.status()["change_id"]
    payload = job.get("payload") or {}
    object_type = str(payload.get("object_type") or "")
    object_id = str(payload.get("object_id") or "")
    if object_type not in {"observation", "finding"} or not object_id:
        store.finish_learning_recall(
            int(job["id"]), object_type=object_type or "unknown", object_id=object_id,
            result={"status": "invalid_payload"},
        )
        return {"status": "invalid_payload"}
    refs = store.learning_refs_for_object(object_type, object_id)
    floor = store.learning_min_seq("recall")
    target_keys = {(int(ref["seq"]), int(ref["source_revision"])) for ref in refs if int(ref["seq"]) > floor}
    target_keys.update((int(ref["seq"]), int(ref["revision"])) for ref in payload.get("target_refs", [])
                       if int(ref["seq"]) > floor)
    rows = raw_rows(history, seqs=sorted({seq for seq, _ in target_keys}))
    targets = [
        {"seq": int(row["seq"]), "revision": int(row["revision"])}
        for row in rows if (int(row["seq"]), int(row["revision"])) in target_keys
    ]
    if not targets:
        store.finish_learning_recall(
            int(job["id"]), object_type=object_type, object_id=object_id,
            result={"status": "no_surviving_source", "high": 0},
        )
        return {"status": "no_surviving_source"}
    high = max(int(item["seq"]) for item in targets)
    material = observation_material(
        history, start=-62135596800.0, end=253402300799.0, high=high,
        targets=targets, segments=[{"segment": "recall", "targets": targets}], min_seq=floor,
        excluded_ranges=store.learning_exclusion_ranges(),
    )
    try:
        result = await client.complete(
            task="style_observe", system=LONG_TERM_OBSERVE_SYSTEM,
            user=long_term_observe_user(
                targets=material["targets"], messages=material["messages"],
                segments=material["segments"],
            ), max_tokens=max_tokens, batch=f"recall:{job['id']}",
        )
        if not result.ok:
            raise LongTermError(f"recall_call_{result.status.value}")
        checked = validate_observation_result(result.value, material)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        store.finish_learning_recall(
            int(job["id"]), object_type=object_type, object_id=object_id,
            error=str(getattr(exc, "args", ["recall_failed"])[0]), failed=True,
        )
        raise
    new_prefix = f"obs:recall:{job['id']}"
    with store.learning_result(job["id"], source_change):
        count = _save_observations(store, job["run_id"], new_prefix, checked["observations"])
    observation_ids = [f"{new_prefix}:{index}" for index in range(count)]
    downstream = {"findings": 0, "changed": 0}
    run = store.learning_run(job["run_id"]) or {}
    change_id = int(run.get("change_id") or 0)
    try:
        if observation_ids:
            period_key = f"recall:{job['id']}"
            induced = await induce_period(
                store, history, client, period_key=period_key,
                start=None, end=None, high=high, change_id=change_id,
                mode="recall", batch=f"recall:{job['id']}", max_tokens=max_tokens,
                observation_ids=observation_ids,
            )
            if induced.get("pending"):
                raise LongTermError("recall_induce_pending")
            downstream["findings"] = int(induced.get("findings", 0))
            if downstream["findings"]:
                checked = await check_sources_period(
                    store, history, client, period_key=period_key,
                    start=None, end=None, high=high, change_id=change_id,
                    finding_run_id=induced["run"], batch=f"recall:{job['id']}",
                    max_tokens=max_tokens, mode="recall",
                )
                if checked.get("pending"):
                    raise LongTermError("recall_sources_pending")
                revised = await revise_period(
                    store, history, client, mode="recall", period_key=period_key,
                    start=None, end=None, high=high, change_id=change_id,
                    finding_run_id=induced["run"], batch=f"recall:{job['id']}", max_tokens=max_tokens,
                )
                if revised.get("pending"):
                    raise LongTermError("recall_revision_pending")
                downstream["changed"] = int(revised.get("changed", 0))
        result = {"status": "reobserved", "observations": count, "high": high, **downstream}
        store.finish_learning_recall(
            int(job["id"]), object_type=object_type, object_id=object_id, result=result,
        )
        return result
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        store.finish_learning_recall(
            int(job["id"]), object_type=object_type, object_id=object_id,
            error=str(getattr(exc, "args", ["recall_downstream_failed"])[0]), failed=True,
        )
        raise

