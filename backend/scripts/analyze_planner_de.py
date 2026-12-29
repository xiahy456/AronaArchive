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

"""离线比较 C、D、E，分别报告 JSON 的位置、修改、自检标记和口语偏好。"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

import numpy as np

import analyze_planner_dialogue as ab
import analyze_planner_rule23 as rule
from analyze_planner_reasoning import reasoning_candidates
from eval_planner_de import DEST, archived
from eval_planner_dialogue import base, read
from judge_planner_de import MATCHES, ORDERS, blind_keys, blind_sheet, prepare

VERSIONS = "CDE"


def check_marker(text: str) -> bool:
    return any(w in text.lower() for w in ("检查", "自检", "核对", "复核", "check", "verify", "review"))


def batch_ids(records: dict) -> dict:
    """按全部至少十分钟的请求间隔分段，支持多次暂停和恢复。"""
    seq = sorted((datetime.fromisoformat(r["started_at"]), key) for key, r in records.items())
    previous, phase = None, 1
    labels = {}
    for dt, key in seq:
        if previous is not None and (dt - previous).total_seconds() >= 600:
            phase += 1
        labels[key] = f"batch_{phase}"
        previous = dt
    return labels


def errors(path: Path) -> list:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def measure(record: dict, case: dict, emotions: dict) -> dict:
    result = rule.measurements(record, case, emotions)
    text = record["reasoning_content"] or ""
    objects, _ = reasoning_candidates(text)
    result["broad_check"] = check_marker(text)
    result["after_broad"] = bool(objects) and check_marker(text[objects[-1][2]:])
    result["copy_after_broad"] = result["after_broad"] and result["same_literal"]
    result["checked_copy_and_pass"] = result["copy_after_check_marker"] and result["checks_ok"]
    result["thinking_marker_in_content"] = "<｜end▁of▁thinking｜>" in (record.get("content") or "")
    result["check_between"] = any(check_marker(text[a[2]:b[2] - len(b[1])])
                                  for a, b in zip(objects, objects[1:]))
    result["check_then_final_copy"] = result["check_between"] and result["exact_at_end"]
    return result


def rows_for(out: Path) -> list[dict]:
    current, prior = read(out / "run.json"), archived()
    judge = read(out / "judge.json")
    pairs = prepare(current)
    if judge["pairs"] != pairs or len(judge["results"]) != len(ORDERS) * len(pairs):
        raise ValueError("换位评审范围不完整或输入不同")
    if read(out / "key.json") != blind_keys() or (out / "blind.txt").read_text(encoding="utf-8") != blind_sheet(pairs, blind_keys()):
        raise ValueError("抽评卷与实际回复不匹配")
    records = {**prior["records"], **current["records"]}
    batches = batch_ids(current["records"])
    failures = {entry[1] for entry in errors(out / "errors.jsonl")}
    tags = rule.diagnostic_tags(prior, archived("oral.json"), "C")
    tags.update(rule.diagnostic_tags(current, read(out / "oral.json"), "DE"))
    rows = []
    spec = current["manifest"]
    for case in sorted(spec["cases"], key=lambda c: c["id"]):
        cid = case["id"]
        row = {**case, "replies": pairs[cid]["replies"], "oral": {}}
        phases = {batches[f"{cid}-{v}"] for v in "DE"}
        row["batch"] = phases.pop() if len(phases) == 1 else "mixed"
        row["retried"] = any(f"{cid}-{v}" in failures for v in "DE")
        row["observed_order"] = "".join(sorted("DE", key=lambda v: records[f"{cid}-{v}"]["started_at"]))
        for v in VERSIONS:
            row[v] = measure(records[f"{cid}-{v}"], case, spec["emotions"])
            row["oral"][v] = tags.get(f"{cid}-{v}")
        votes = {order: json.loads(judge["results"][f"{cid}-{order}"]["content"]) for order in ORDERS}
        for match in MATCHES:
            row[match] = rule.compare(row, votes, *match)
        rows.append(row)
    return rows


def summarize(rows: list[dict], detail: bool = False, *, variants: str = VERSIONS,
              matches: tuple[str, ...] = MATCHES, contrasts: tuple[str, ...] = MATCHES) -> dict:
    result = rule.summarize(rows, detail=detail, variants=variants, matches=matches, contrasts=contrasts)
    result["candidate_order"] = {}
    for v in variants:
        subset = [r for r in rows if r[v]["full_json"]]
        position = Counter(("before" if r[v]["check_before_json"] else "-") + "/" +
                           ("after" if r[v]["check_after_json"] else "-") for r in subset)
        result["candidate_order"][v] = {"positions": dict(position),
            "scenes": len({r["scene"] for r in subset}), "n": len(subset),
            "after_copy": sum(r[v]["copy_after_check_marker"] for r in subset),
            "after_different": sum(r[v]["check_after_json"] and not r[v]["same_literal"] for r in subset),
            "end_different": sum(r[v]["json_at_end"] and not r[v]["same_literal"] for r in subset)}
        if detail:
            result["candidate_order"][v]["ids"] = {key: [r["id"] for r in subset if r[v][key]] for key in (
                "full_json", "multiple_json", "same_literal", "copy_after_check_marker", "exact_at_end",
                "strict_copy_and_pass", "changed_text", "changed_emotion")}
    return result


def review_rows(rows: list[dict], source: Path, *, keys: dict | None = None, match: str = "DE") -> dict:
    if keys is None:
        keys = blind_keys()
    scores = read(source)
    if set(scores) != set(keys):
        raise ValueError("独立评阅缺少样本")
    lookup = {r["id"]: r for r in rows}
    result = {}
    for scene, (cid, order) in keys.items():
        q, n, note = scores[scene]
        if sorted(order) != sorted(match) or not isinstance(note, str) or not note.strip():
            raise ValueError("抽评版本或理由错误：" + scene)
        result[scene] = dict(id=cid, order=order, quality=ab.unblind(q, order), natural=ab.unblind(n, order),
                             note=note, replies={v: lookup[cid]["replies"][v] for v in match})
    return result


def comparisons(rows: list[dict], reviewed: dict, *, variants: str = VERSIONS,
                matches: tuple[str, ...] = MATCHES, historical: str = "C") -> str:
    labels = {**{v: v for v in variants}, "U": "不一致", "T": "平"}
    lines = ["# " + "、".join(variants) + " 全部台词", "", "[返回评测报告](README.md)", "",
             "d 表示面对面，m 表示 QQ，末位表示采样轮次。各组偏好按质量 / 口语排列。"
             f"斜线为原分段，QQ 贴图显示名称。{'、'.join(historical)} 取自历史归档。自检词按「检查 / 自检」统计。", ""]
    for scene, group in ab.by(rows, "scene").items():
        c = group[0]
        lines.extend([f"## {scene}", "", f"{c['group']} · {c['now']}", ""])
        for m in c.get("history", []):
            lines.extend([f"> {'老师' if m['role'] == 'user' else '阿洛娜'}：{m['content']}", ""])
        lines.extend([f"**老师：{c['input']}**", "", "核验点：" + c["expect"], ""])
        for row in group:
            cid = row["id"]
            notes = [m + "：" + " / ".join(labels[row[m][a]] for a in ab.AXES) for m in matches]
            notes.append(f"推理 token（{'/'.join(variants)}）：" + " / ".join(str(row[v]["reasoning_tokens"]) for v in variants))
            lines.extend([f"### {cid}", "", " · ".join(notes), ""])
            for v in variants:
                text = row["replies"][v].replace("\n", " ／ ") or "（无台词或贴图）"
                lines.extend([f"> **{v}**　{text}", ""])
            for v in variants:
                t = row[v]
                if not t["has_reasoning"]:
                    lines.extend([f"{v} 接口未返回可见推理。", ""])
                if not t["json_object"]:
                    extra = "，正文混入推理结束标记" if t["thinking_marker_in_content"] else ""
                    lines.extend([f"{v} 正文无法解析为单一 JSON 对象{extra}。", ""])
                if t["full_json"]:
                    pos = "末尾" if t["json_at_end"] else "非末尾"
                    match = "逐字一致" if t["same_literal"] else "与正文不同"
                    after = "，对象后有自检词" if t["check_after_json"] else ""
                    count = "多个完整 JSON，取最后一个" if t["multiple_json"] else "完整 JSON"
                    protocol = "通过基础检查" if t["checks_ok"] else "未通过基础检查"
                    lines.extend([f"{v} 推理含{count}（{pos}，{match}{after}），正文{protocol}。", ""])
            note = reviewed.get(scene)
            if note and note["id"] == cid:
                l, r = note["order"]
                lines.extend([f"独立抽评（左 {l}、右 {r}）：质量 {labels[note['quality']]}、"
                              f"口语 {labels[note['natural']]}。{note['note']}", ""])
    return "\n".join(lines)


def report(out: Path, review: Path) -> None:
    rows = rows_for(out)
    main = [r for r in rows if r["scene"].startswith("N")]
    old = [r for r in rows if r["scene"].startswith("R")]
    if len(main) != 600 or len(old) != 60:
        raise ValueError("样本规模与历史实验不匹配")
    result = dict(main=summarize(main, True), previous=summarize(old, True),
                  oral=rule.oral_stats(main, VERSIONS, MATCHES))
    for key in ("method", "repeat", "group", "order"):
        result[key] = {name: summarize(group) for name, group in ab.by(main, key).items()}
    result["actual_order"] = {"counts": dict(Counter(r["observed_order"] for r in main)),
                              "changed": [r["id"] for r in main if r["order"] != r["observed_order"]]}
    result["batches"] = {}
    subsets = ab.by(main, "batch")
    subsets["same_batch_no_failures"] = [r for r in main if not r["retried"] and r["batch"] != "mixed"]
    for label, group in subsets.items():
        if not group:
            continue
        # 中断前后的场景样本数不平衡，按配对直接计数，不沿用等权场景的净差。
        result["batches"][label] = {
            "pairs": len(group), "scenes": len({r["scene"] for r in group}),
            **{axis: dict(Counter(r["DE"][axis] for r in group)) for axis in ab.AXES},
            **{k: {v: sum(r[v][k] for r in group) for v in "DE"} for k in (
                "full_json", "copy_after_check_marker", "exact_at_end", "same_literal", "strict_copy_and_pass",
                "checks_ok", "reasoning_tokens")},
        }
    for name, group in ab.by(main, "group").items():
        result["group"][name]["oral"] = rule.oral_stats(group, VERSIONS, MATCHES)
    contexts = ab.by([{**r, "context": r["id"][:-1]} for r in main], "context")
    result["repeat_wins"] = {axis: {v: [name for name, group in contexts.items()
                                        if sum(r["DE"][axis] == v for r in group) >= 2] for v in "DE"}
                             for axis in ab.AXES}
    reviewed = review_rows(main, review)
    result["review"] = {}
    sample = np.random.default_rng(ab.SEED).integers(100, size=(10000, 100))
    for axis in ab.AXES:
        counts = Counter(r[axis] for r in reviewed.values())
        scores = [{"D": -1, "E": 1, "T": 0}[r[axis]] for r in reviewed.values()]
        result["review"][axis] = {**counts, "ci": ab.interval(scores, sample)}
    result["usage"] = {}
    for name in ("run", "judge", "oral"):
        data = read(out / (name + ".json"))
        entries = list(data["records" if name == "run" else "results"].values())
        result["usage"][name] = {"records": len(entries), "tokens": sum(r["usage"]["total_tokens"] for r in entries),
                                 "stops": sum(r["finish_reason"] == "stop" for r in entries),
                                 "logged_errors": len(errors((out if name == 'run' else out / name) / 'errors.jsonl'))}
    base.save(out / "summary.json", result)
    base.save(out / "review.json", reviewed)
    base.save(out / "details.json", {r["id"]: r for r in rows})
    (out / "comparisons.md").write_text(comparisons(rows, reviewed), encoding="utf-8")
    print(result["usage"], result["review"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--review", type=Path, default=DEST / "blind_review.json")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--export", type=Path, help="保存本轮 D/E 采样和判分证据")
    group.add_argument("--restore", type=Path, help="在空目录解压归档并离线复核")
    args = parser.parse_args()
    if args.restore:
        ab.restore(args.restore, args.out)
    report(args.out, args.review)
    if args.export:
        ab.export(args.out, args.export)
