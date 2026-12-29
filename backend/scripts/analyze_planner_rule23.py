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

"""从上一轮归档和本轮 C 的记录中离线复算第三版提示词实验。"""

from __future__ import annotations

import argparse
import json
import statistics as st
from collections import Counter
from pathlib import Path

import numpy as np

import analyze_planner_dialogue as ab
from analyze_planner_reasoning import inspect_record, reasoning_candidates, text_parts
from eval_planner_rule23 import REPORT, base, baseline, read
from judge_planner_rule23 import ORDERS, blind_keys, blind_sheet, oral_jobs, prepare


def order_features(reasoning: str) -> dict:
    objects, _ = reasoning_candidates(reasoning)
    if objects:
        _, literal, end = objects[-1]
        before = reasoning[:end - len(literal)]
        after = reasoning[end:]
    else:
        before = after = ""
    check_before = any(w in before for w in ("检查", "自检"))
    check_after = any(w in after for w in ("检查", "自检"))
    return dict(check_before_json=check_before, check_after_json=check_after,
                multiple_json=len(objects) > 1)


def measurements(record: dict, case: dict, emotions: dict) -> dict:
    inspected = inspect_record(record, case, emotions)
    result = ab.features(record, case, emotions)
    for key in ("json_at_end", "same_values", "exact_at_end", "array_only", "array_only_match",
                "stop", "has_reasoning", "has_content", "json_object", "checks_ok", "reasoning_chars",
                "prompt_tokens", "completion_tokens", "total_tokens"):
        result[key] = inspected[key]
    result.update(order_features(record.get("reasoning_content") or ""))
    try:
        obj = json.loads(record.get("content") or "")
    except ValueError:
        obj = None
    result["wrapper"] = isinstance(obj, dict) and ("response" in obj or "responce" in obj) and "draft" not in obj
    result["extra_reasoning"] = isinstance(obj, dict) and any(k in obj for k in ("reasoning", "reasoning_content"))
    result["copy_after_check_marker"] = result["check_after_json"] and result["same_literal"]
    result["copy_and_pass"] = result["same_literal"] and inspected["checks_ok"]
    result["strict_copy_and_pass"] = result["exact_at_end"] and inspected["checks_ok"]
    result["changed_text"] = result["changed_emotion"] = result["changed_method"] = False
    if result["full_json"] and isinstance(obj, dict) and isinstance(obj.get("draft"), list):
        draft = reasoning_candidates(record["reasoning_content"])[0][-1][0]
        result["changed_text"] = text_parts(draft) != text_parts(obj)
        result["changed_method"] = draft["method"] != obj.get("method")
        def emotions_at(data: dict) -> list:
            return [(i, d["emotion"]) for i, d in enumerate(data["draft"]) if isinstance(d, dict) and "emotion" in d]
        result["changed_emotion"] = emotions_at(draft) != emotions_at(obj)
    return result


def compare(row: dict, votes: dict, control: str, candidate: str = "C") -> dict:
    result = {}
    for axis in ab.AXES:
        marks = [ab.unblind(votes[order][axis], order) for order in (control + candidate, candidate + control)]
        empty = row[control]["empty"] or row[candidate]["empty"]
        same = row["replies"][control] == row["replies"][candidate]
        neutral = same or (axis == "natural" and empty)
        result[axis] = "T" if neutral else marks[0] if marks[0] == marks[1] else "U"
        result[axis + "_votes"] = "".join(marks)
        result[axis + "_avg"] = 0 if neutral else (marks.count(candidate) - marks.count(control)) / 2
    return result


def oral_stats(rows: list[dict], variants: str = "ABC", contrasts: tuple[str, ...] = ("AC",)) -> dict:
    valid = [r for r in rows if None not in r["oral"].values()]
    groups = list(ab.by(valid, "scene").values())
    sample = np.random.default_rng(ab.SEED).integers(len(groups), size=(10000, len(groups)))
    size = np.asarray(list(map(len, groups)))[sample].sum(axis=1)
    result = {"n": len(valid)}
    for tag in (*ab.TAGS, "any"):
        counts = {}
        for v in variants:
            counts[v] = np.asarray([sum(any(tag == "any" or p["tag"] == tag for p in r["oral"][v])
                                        for r in group) for group in groups])
        result[tag] = {v: int(counts[v].sum()) for v in variants}
        for left, right in contrasts:
            delta = (counts[right] - counts[left])[sample].sum(axis=1) / size
            key = "ci" if len(contrasts) == 1 else f"{right}_minus_{left}_ci"
            result[tag][key] = np.quantile(delta, [0.025, 0.975]).round(5).tolist()
    return result


def diagnostic_tags(run: dict, oral: dict, variants: str) -> dict:
    if oral_jobs(run, variants) != oral["tasks"] or set(oral["results"]) != set(oral["tasks"]):
        raise ValueError("单条诊断的文本或范围不匹配")
    tags = {}
    for key, item in oral["results"].items():
        text = oral["tasks"][key].split("【候选台词】\n")[-1]
        tags[key] = [p for p in json.loads(item["content"])["problems"]
                     if p.get("tag") in ab.TAGS and p.get("why") and p.get("quote") and p["quote"] in text]
    return tags


def rows_for(out: Path) -> list[dict]:
    old, current = baseline(), read(out / "run.json")
    judge = read(out / "judge.json")
    pairs = prepare(current)
    if pairs != judge["pairs"] or len(judge["results"]) != 4 * len(pairs):
        raise ValueError("评审与归档不匹配")
    if read(out / "key.json") != blind_keys() or (out / "blind.txt").read_text(encoding="utf-8") != blind_sheet(pairs, blind_keys()):
        raise ValueError("抽评卷与实际台词不一致")
    records = {**old["records"], **current["records"]}
    tags = diagnostic_tags(old, baseline("oral.json"), "AB")
    tags.update(diagnostic_tags(current, read(out / "oral.json"), "C"))
    rows = []
    spec = current["manifest"]
    for case in sorted(spec["cases"], key=lambda c: c["id"]):
        cid = case["id"]
        row = {**case, "replies": pairs[cid]["replies"], "oral": {}}
        for v in "ABC":
            row[v] = measurements(records[f"{cid}-{v}"], case, spec["emotions"])
            row["oral"][v] = tags.get(f"{cid}-{v}")
        votes = {order: json.loads(judge["results"][cid + "-" + order]["content"]) for order in ORDERS}
        for control in "AB":
            row[control + "C"] = compare(row, votes, control)
        rows.append(row)
    return rows


def preference(rows: list[dict], control: str, sample: np.ndarray, candidate: str = "C") -> dict:
    result = {}
    groups = list(ab.by(rows, "scene").values())
    key = control + candidate
    signs = {control: -1, candidate: 1, "U": 0, "T": 0}
    for axis in ab.AXES:
        counts = Counter(row[key][axis] for row in rows)
        scores = [st.mean(signs[r[key][axis]] for r in group) for group in groups]
        avg = [st.mean(r[key][axis + "_avg"] for r in group) for group in groups]
        result[axis] = {**{v: counts[v] for v in signs}, "net": round(st.mean(scores), 6),
                        "ci": ab.interval(scores, sample), "avg": round(st.mean(avg), 6),
                        "avg_ci": ab.interval(avg, sample),
                        "both_pass": dict(Counter(r[key][axis] for r in rows
                                                   if r[control]["checks_ok"] and r[candidate]["checks_ok"]))}
    return result


def summarize(rows: list[dict], *, detail: bool = False, variants: str = "ABC",
              matches: tuple[str, ...] = ("AC", "BC"), contrasts: tuple[str, ...] = ("AC",)) -> dict:
    groups = list(ab.by(rows, "scene").values())
    sample = np.random.default_rng(ab.SEED).integers(len(groups), size=(10000, len(groups)))
    result = dict(n=len(rows), scenes=len(groups))
    for control, candidate in matches:
        result[control + candidate] = preference(rows, control, sample, candidate)
    columns = rows[0][variants[0]] if detail else ("reasoning_tokens", "chars", "checks_ok", "full_json", "same_literal")
    result["metrics"] = {}
    for k in columns:
        values = {v: [row[v][k] for row in rows] for v in variants}
        stats = {v: {"sum": round(sum(nums), 4), "mean": round(st.mean(nums), 6),
                     "median": st.median(nums)} for v, nums in values.items()}
        for left, right in contrasts:
            deltas = [st.mean(r[right][k] - r[left][k] for r in g) for g in groups]
            stats[f"{right}_minus_{left}"] = {"mean": round(st.mean(deltas), 6), "ci": ab.interval(deltas, sample)}
        result["metrics"][k] = stats
    return result


def review_rows(rows: list[dict], path: Path) -> dict:
    keys, scores = blind_keys(), read(path)
    if set(scores) != set(keys):
        raise ValueError("请完成本次 100 对抽评，并提供对应文件")
    lookup = {r["id"]: r for r in rows}
    reviewed = {}
    for scene, (cid, order) in keys.items():
        q, n, note = scores[scene]
        reviewed[scene] = dict(id=cid, order=order, quality=ab.unblind(q, order),
                               natural=ab.unblind(n, order), note=note,
                               replies={v: lookup[cid]["replies"][v] for v in "AC"})
    return reviewed


def comparisons(rows: list[dict], reviewed: dict) -> str:
    labels = {"A": "A", "B": "B", "C": "C", "U": "不一致", "T": "平"}
    lines = ["# A、B、C 台词对照", "", "[返回报告](README.md)", "",
             "d 为面对面，m 为 QQ，编号末尾 1–3 为轮次。每组偏好顺序为质量、自然度。"
             "台词按项目解析方式显示，斜线分隔片段，QQ 贴图显示名称。A、B 取自上轮归档。", ""]
    for scene, group in ab.by(rows, "scene").items():
        c = group[0]
        lines.extend([f"## {scene}", "", f"{c['group']} · {c['now']}", ""])
        for m in c.get("history", []):
            lines.extend([f"> {'老师' if m['role'] == 'user' else '阿洛娜'}：{m['content']}", ""])
        lines.extend([f"**老师：{c['input']}**", "", "核验点：" + c["expect"], ""])
        for row in group:
            cid = row["id"]
            notes = [f"{key}：" + " / ".join(labels[row[key][a]] for a in ab.AXES) for key in ("AC", "BC")]
            notes.append("推理 token：" + " / ".join(str(row[v]["reasoning_tokens"]) for v in "ABC"))
            lines.extend([f"### {cid}", "", " · ".join(notes), ""])
            for v in "ABC":
                text = row["replies"][v].replace("\n", " ／ ") or "（无台词或贴图）"
                lines.extend([f"> **{v}**　{text}", ""])
            if row["C"]["full_json"]:
                trace = row["C"]
                position = "末尾" if trace["json_at_end"] else "非末尾"
                match = "逐字一致" if trace["same_literal"] else "与最终正文不同"
                lines.extend([f"C 推理含完整 JSON（{position}，{match}）。", ""])
            note = reviewed.get(scene)
            if note and note["id"] == cid:
                left, right = note["order"]
                lines.extend([f"独立抽评（左 {left}、右 {right}）：质量 {labels[note['quality']]}、"
                              f"口语 {labels[note['natural']]}。{note['note']}", ""])
    return "\n".join(lines)


def report(out: Path, review: Path) -> None:
    rows = rows_for(out)
    main = [r for r in rows if r["scene"].startswith("N")]
    old = [r for r in rows if r["scene"].startswith("R")]
    if len(main) != 600 or len(old) != 60:
        raise ValueError("采样数量不一致")
    result = dict(main=summarize(main, detail=True), previous=summarize(old, detail=True),
                  oral=oral_stats(main))
    for k in ("method", "group", "repeat"):
        result[k] = {label: summarize(group) for label, group in ab.by(main, k).items()}
    for label, group in ab.by(main, "group").items():
        result["group"][label]["oral"] = oral_stats(group)
    reviewed = review_rows(rows, review)
    sample = np.random.default_rng(ab.SEED).integers(100, size=(10000, 100))
    result["review"] = {}
    for axis in ab.AXES:
        counts = Counter(r[axis] for r in reviewed.values())
        scores = [{"A": -1, "C": 1, "T": 0}[r[axis]] for r in reviewed.values()]
        result["review"][axis] = {**counts, "ci": ab.interval(scores, sample)}
    result["usage"] = {}
    for name in ("run", "judge", "oral"):
        data = read(out / (name + ".json"))
        records = list(data["records" if name == "run" else "results"].values())
        result["usage"][name] = dict(records=len(records), tokens=sum(r["usage"]["total_tokens"] for r in records),
                                     stops=sum(r["finish_reason"] == "stop" for r in records))
    result["candidate_ids"] = [r["id"] for r in main if r["C"]["full_json"]]
    result["candidate_order"] = dict(Counter(
        ("before" if r["C"]["check_before_json"] else "-") + "/" + ("after" if r["C"]["check_after_json"] else "-")
        for r in main if r["C"]["full_json"]))
    contexts = ab.by([{**r, "ctx": r["id"][:-1]} for r in main], "ctx")
    result["repeat_wins"] = {axis: {v: [key for key, group in contexts.items()
                                        if sum(r["AC"][axis] == v for r in group) >= 2] for v in "AC"}
                             for axis in ab.AXES}
    base.save(out / "summary.json", result)
    base.save(out / "review.json", reviewed)
    base.save(out / "details.json", {r["id"]: r for r in rows})
    (out / "comparisons.md").write_text(comparisons(rows, reviewed), encoding="utf-8")
    print(json.dumps(result["usage"], ensure_ascii=False), result["review"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--review", type=Path, default=REPORT / "blind_review.json")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--export", type=Path, help="打包本轮的 C 原文与评审记录")
    group.add_argument("--restore", type=Path, help="将本轮归档解压到空目录后离线复算")
    args = parser.parse_args()
    if args.restore:
        ab.restore(args.restore, args.out)
    report(args.out, args.review)
    if args.export:
        ab.export(args.out, args.export)
