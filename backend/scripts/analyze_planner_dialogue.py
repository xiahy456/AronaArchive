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

"""离线还原盲评、按场景聚类估计差异，生成阅读版配对明细。"""

from __future__ import annotations

import argparse
import itertools
import json
import statistics as st
from collections import Counter, defaultdict
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import numpy as np

from analyze_planner_reasoning import inspect_record
from eval_planner_dialogue import ROOT, SEED, base, read
from judge_planner_dialogue import TAGS, oral_jobs, prepare
from app.draft import text_values
from app.planner.schema import parse_and_gate_intent

AXES = ("quality", "natural")
SIGNS = {"A": -1, "B": 1, "T": 0, "U": 0}


def unblind(value: str, order: str) -> str:
    return {"L": order[0], "R": order[1], "T": "T"}[value]


def features(record: dict, case: dict, emotions: dict) -> dict:
    metrics = inspect_record(record, case, emotions)
    card = parse_and_gate_intent(record.get("content") or "")
    items = card.items if card else []
    parts = text_values(items)
    text = "".join(parts)
    return {
        "chars": len(text), "segments": len(parts), "single": len(parts) == 1,
        "longest": max(map(len, parts), default=0),
        "four_plus": len(parts) >= 4, "empty": not parts,
        "question": any(q in text for q in "?？"),
        "teacher": "老师" in text, "dear": "亲爱的" in text, "name": "阿洛娜" in text,
        "polite": "您" in text, "tilde": any(q in text for q in "~～"),
        "ellipsis": "…" in text or "..." in text,
        "particle": any(p.rstrip("~～。？！?!…").endswith(tuple("呀啦哦嘛呢哟哒啊吧")) for p in parts),
        "reminder": any(s in text for s in ("记得", "别忘", "记住", "可别", "一定要")),
        "sticker": case["method"] == "message" and any(i.kind == "emotion" for i in items),
        "format_errors": bool(metrics["issues"]), "emotion_error": "emotion" in metrics["issues"],
        "schema_error": not metrics["schema_ok"], "wrong_method": not metrics["method_ok"],
        "punctuation_error": "punctuation" in metrics["issues"],
        "reasoning_tokens": metrics["reasoning_tokens"], "latency_sec": metrics["latency_sec"],
        "mentions_check": metrics["mentions_check"], "mentions_split": metrics["mentions_split"],
        "full_json": metrics["full_json"], "same_literal": metrics["same_literal"],
        "all_texts_in_order": metrics["all_texts_in_order"],
    }


def pair_rows(run: dict, judged: dict) -> list[dict]:
    if prepare(run) != judged["pairs"]:
        raise ValueError("判分输入和对话不匹配，请核对表情表、程序与输入文件")
    rows = []
    for case in sorted(run["manifest"]["cases"], key=lambda c: c["id"]):
        cid = case["id"]
        replies = judged["pairs"][cid]["replies"]
        votes = {order: json.loads(judged["results"][f"{cid}-{order}"]["content"])
                 for order in ("AB", "BA")}
        row = {k: case[k] for k in ("id", "scene", "group", "method", "repeat", "order", "input")}
        row["same"] = replies["A"] == replies["B"]
        row["replies"] = replies
        row["notes"] = [v.get("note", "") for v in votes.values()]
        for v in "AB":
            row[v] = features(run["records"][f"{cid}-{v}"], case, run["manifest"]["emotions"])
        for axis in AXES:
            left, right = [unblind(v[axis], order) for order, v in votes.items()]
            # 评审偶尔违背缺台词判平的约定；保留原票，按预先定义的口径处理。
            neutral = row["same"] or (axis == "natural" and (row["A"]["empty"] or row["B"]["empty"]))
            row[axis] = "T" if neutral else left if left == right else "U"
            row[axis + "_votes"] = left + right
            row[axis + "_avg"] = 0 if neutral else (SIGNS[left] + SIGNS[right]) / 2
        rows.append(row)
    return rows


def by(rows: list[dict], key: str) -> dict:
    grouped = defaultdict(list)
    for row in rows:
        grouped[row[key]].append(row)
    return grouped


def interval(values: list[float], samples: np.ndarray) -> list[float]:
    means = np.asarray(values)[samples].mean(axis=1)
    return np.quantile(means, [0.025, 0.975]).round(5).tolist()


def summarize(rows: list[dict], detailed: bool = False) -> dict:
    groups = list(by(rows, "scene").values())
    sample = np.random.default_rng(SEED).integers(len(groups), size=(10000, len(groups)))
    summary = dict(n=len(rows), scenes=len(groups), identical=sum(r["same"] for r in rows))
    for axis in AXES:
        count = Counter(r[axis] for r in rows)
        nets = [st.mean(SIGNS[r[axis]] for r in group) for group in groups]
        alt = [st.mean(r[axis + "_avg"] for r in group) for group in groups]
        summary[axis] = {**{k: count[k] for k in SIGNS}, "net": round(st.mean(nets), 5),
                         "ci": interval(nets, sample), "avg_vote": round(st.mean(alt), 5),
                         "avg_ci": interval(alt, sample), "scene_B": sum(x > 0 for x in nets),
                         "scene_A": sum(x < 0 for x in nets),
                         "raw_votes": dict(Counter(r[axis + "_votes"] for r in rows))}
    if detailed:
        indicators = {}
        for k in rows[0]["A"]:
            ab = {v: [r[v][k] for r in rows] for v in "AB"}
            based = [st.mean(r["B"][k] - r["A"][k] for r in g) for g in groups]
            indicators[k] = {v: round(st.mean(values), 5) for v, values in ab.items()}
            indicators[k].update(delta=round(st.mean(based), 5), ci=interval(based, sample),
                                 sums=[round(sum(values), 4) for values in ab.values()])
        summary["style"] = indicators
        summary["distinct"] = {v: len({(r["scene"], r["method"], r["replies"][v]) for r in rows})
                               for v in "AB"}
        summary["median_reasoning"] = {v: st.median(r[v]["reasoning_tokens"] for r in rows) for v in "AB"}
        summary["median_chars"] = {v: st.median(r[v]["chars"] for r in rows) for v in "AB"}
        summary["B_longer_reasoning"] = sum(r["B"]["reasoning_tokens"] > r["A"]["reasoning_tokens"] for r in rows)
        summary["reasoning_by_winner"] = {}
        for axis in AXES:
            decided = [r for r in rows if r[axis] in ("A", "B")]
            summary["reasoning_by_winner"][axis] = dict(Counter(
                "longer" if r[r[axis]]["reasoning_tokens"] > r["A" if r[axis] == "B" else "B"]["reasoning_tokens"]
                else "same" if r["A"]["reasoning_tokens"] == r["B"]["reasoning_tokens"] else "shorter"
                for r in decided))
    return summary


def independent(rows: list[dict], key: dict, review: dict) -> list[dict]:
    if sorted(key) != sorted(review) or len(key) != 100:
        raise ValueError("盲评必须覆盖全部 100 个新场景")
    indexed = {r["id"]: r for r in rows}
    result = []
    for scene, (cid, order) in key.items():
        quality, natural, note = review[scene]
        row = indexed[cid]
        result.append({**row, "review_note": note, "review_order": order,
                       **{axis: unblind(choice, order) for axis, choice in zip(AXES, (quality, natural))}})
    return result


def oral_report(run: dict, oral: dict, main: list[dict]) -> dict:
    tasks = oral_jobs(run)
    if tasks != oral["tasks"] or set(tasks) != set(oral["results"]):
        raise ValueError("口语诊断没有覆盖所有有效台词")
    rejected = []
    tags = {}
    for key, item in oral["results"].items():
        text = tasks[key].split("【候选台词】\n")[-1]
        tags[key] = {}
        for problem in json.loads(item["content"])["problems"]:
            tag, quote = problem.get("tag"), problem.get("quote", "")
            if tag in TAGS and quote and quote in text and problem.get("why"):
                tags[key][tag] = problem
            else:
                rejected.append(key)
    for row in main:
        row["oral"] = {v: tags.get(f"{row['id']}-{v}") for v in "AB"}
    # 完整配对逐条计数，按场景重抽分子与分母，避免把无文字视为无问题。
    complete = [row for row in main if None not in row["oral"].values()]
    groups = list(by(complete, "scene").values())
    sample = np.random.default_rng(SEED).integers(len(groups), size=(10000, len(groups)))
    denominators = np.array(list(map(len, groups)))[sample].sum(axis=1)
    summary = {"total": len(tasks), "invalid_quotes_or_tags": rejected, "complete": len(complete)}
    for tag in (*TAGS, "any"):
        def marked(r: dict, v: str) -> bool:
            return bool(r["oral"][v]) if tag == "any" else tag in r["oral"][v]

        counts = {v: sum(marked(r, v) for r in complete) for v in "AB"}
        net = np.array([sum(marked(r, "B") - marked(r, "A") for r in g) for g in groups])
        delta = net[sample].sum(axis=1) / denominators
        summary[tag] = {**counts, "ci": np.quantile(delta, [0.025, 0.975]).round(5).tolist()}
    return summary


def paired_review(rows: list[dict]) -> dict:
    result = {}
    for axis in AXES:
        scores = [SIGNS[r[axis]] for r in rows]
        sample = np.random.default_rng(SEED).integers(len(rows), size=(10000, len(rows)))
        result[axis] = {"counts": dict(Counter(r[axis] for r in rows)), "ci": interval(scores, sample)}
    return result


def comparison_text(rows: list[dict], spec: dict, reviewed: list[dict]) -> str:
    """为每道题保留全部轮次，避免只看到选择性举例。"""
    labels = {"A": "A", "B": "B", "T": "平", "U": "不一致"}
    notes = {x["id"]: x for x in reviewed}
    cases = {x["id"]: x for x in spec["cases"]}
    lines = ["# 全部配对台词", "", "[返回评测报告](README.md)", "",
             "各场景按面对面（d）、QQ（m）和第 1–3 次采样排列。斜线分隔连续片段，括号标识 QQ 贴图。"
             "偏好来自换位评审，平包含自然度不可比的空台词。不一致表示两次评审未选同一结果。"
             "独立盲评保留原卷左右顺序，标签已经换算成版本名。", ""]
    for scene, group in by(rows, "scene").items():
        c = cases[group[0]["id"]]
        lines.extend([f"## {scene}", "", f"**{c['group']}** · {c['now'].replace('T', ' ')}", ""])
        for msg in c.get("history", []):
            speaker = "老师" if msg["role"] == "user" else "阿洛娜"
            lines.extend([f"> {speaker}：{msg['content']}", ""])
        lines.extend([f"**老师：{c['input']}**", "", "核验点：" + c["expect"], ""])
        for row in group:
            cid = row["id"]
            lines.extend([f"### {cid}", "", f"质量：{labels[row['quality']]} · 口语：{labels[row['natural']]}"
                          f" · 推理 token（A/B）：{row['A']['reasoning_tokens']} / {row['B']['reasoning_tokens']}", ""])
            for v in "AB":
                text = row["replies"][v].replace("\n", " ／ ") or "（无台词或贴图）"
                lines.extend([f"> **{v}**　{text}", ""])
            if cid in notes:
                note = notes[cid]
                left, right = note["review_order"]
                lines.extend([f"独立盲评（左 {left}、右 {right}）：质量 {labels[note['quality']]}、"
                              f"口语 {labels[note['natural']]}。{note['review_note']}", ""])
    return "\n".join(lines)


def report(out: Path, review: Path) -> None:
    run = read(out / "run.json")
    judged = read(out / "judge.json")
    rows = pair_rows(run, judged)
    main = [r for r in rows if r["scene"].startswith("N")]
    old = [r for r in rows if r["scene"].startswith("R")]
    if len(main) != 600 or len(old) != 60 or len(set(r["id"] for r in rows)) != 660:
        raise ValueError("评测样本缺失或重复")
    summary = {"main": summarize(main, True), "previous": summarize(old, True)}
    summary["oral"] = oral_report(run, read(out / "oral.json"), main)
    summary["both_pass"] = {axis: dict(Counter(r[axis] for r in main
                                              if not r["A"]["format_errors"] and not r["B"]["format_errors"]))
                            for axis in AXES}
    contexts = by([{**r, "context": r["id"][:-1]} for r in main], "context")
    summary["mean_absolute_gap"] = {
        field: {**{v: round(st.mean(abs(a[v][field] - b[v][field]) for group in contexts.values()
                                    for a, b in itertools.combinations(group, 2)), 5) for v in "AB"},
                "between": round(st.mean(abs(r["A"][field] - r["B"][field]) for r in main), 5)}
        for field in ("chars", "segments", "reasoning_tokens")
    }
    summary["repeat_wins"] = {
        axis: {v: [k for k, group in contexts.items() if sum(r[axis] == v for r in group) >= 2]
               for v in "AB"} for axis in AXES
    }
    for k in ("method", "group", "repeat", "order"):
        summary[k] = {label: summarize(g, k == "method") for label, g in by(main, k).items()}
    for label, group in by(main, "group").items():
        summary["group"][label]["length"] = summarize(group, True)["style"]["chars"]
        summary["group"][label]["B_longer_scenes"] = sum(
            sum(x["B"]["chars"] - x["A"]["chars"] for x in g) > 0 for g in by(group, "scene").values())
        valid = [r for r in group if None not in r["oral"].values()]
        summary["group"][label]["oral_pairs"] = len(valid)
        summary["group"][label]["tail"] = [sum("tail" in r["oral"][v] for r in valid) for v in "AB"]
    independent_rows = independent(main, read(out / "key.json"), read(review))
    lookup = {r["id"]: r for r in main}
    summary["independent"] = paired_review(independent_rows)
    for axis in AXES:
        matches = Counter(a[axis] + lookup[a["id"]][axis] for a in independent_rows)
        summary["independent"][axis]["cross"] = dict(matches)
    summary["independent_by_channel"] = {label: paired_review(g) for label, g in by(independent_rows, "method").items()}
    (out / "comparisons.md").write_text(comparison_text(rows, run["manifest"], independent_rows), encoding="utf-8")
    base.save(out / "summary.json", summary)
    base.save(out / "pairs.json", {r["id"]: r for r in rows})
    base.save(out / "review.json", {r["scene"]: {k: r[k] for k in ("id", "input", "replies", "review_order", *AXES, "review_note")}
                                    for r in independent_rows})
    print(json.dumps({k: summary["main"][k] for k in AXES}, ensure_ascii=False))


ARCHIVE_FILES = ("run.json", "judge.json", "key.json", "blind.txt", "oral.json")
ERROR_FILES = ("errors.jsonl", "judge/errors.jsonl", "oral/errors.jsonl")


def export(out: Path, destination: Path) -> None:
    with ZipFile(destination, "x", ZIP_DEFLATED, compresslevel=9) as archive:
        for name in ARCHIVE_FILES:
            archive.write(out / name, name)
        for name in ERROR_FILES:
            if (out / name).exists():
                archive.write(out / name, name)


def restore(source: Path, out: Path) -> None:
    out.mkdir(exist_ok=True, parents=True)
    if any(out.iterdir()):
        raise ValueError("请用新的空目录复核，避免覆盖实验记录")
    with ZipFile(source) as archive:
        for name in ARCHIVE_FILES:
            (out / name).write_bytes(archive.read(name))
        for name in ERROR_FILES:
            if name in archive.namelist():
                (out / name).parent.mkdir(exist_ok=True)
                (out / name).write_bytes(archive.read(name))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--review", type=Path, default=ROOT / "blind_review.json")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--export", type=Path, help="把原始采样、评审和盲评卷打包为新 zip")
    group.add_argument("--restore", type=Path, help="从 zip 还原后离线复算，out 必须为空")
    args = parser.parse_args()
    if args.restore:
        restore(args.restore, args.out)
    report(args.out, args.review)
    if args.export:
        export(args.out, args.export)
