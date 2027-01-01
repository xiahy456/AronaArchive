# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""从所有已打分批次选一份 40 组的人工盲评，校验后揭盲。"""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
from random import Random

from style_learning_paths import ensure_stage_path, stage_location
from style_evaluation.sandbox import SEED, Blocked, digest, read_json, source_directory, write_json
from style_evaluation.scoring import AXES, CONTEXT
from style_evaluation.sources import COMPARE, JUDGE, Comparison, Judgment, comparison_settled, injection_difference

SIZE = 40
LABELS = ("自然度", "角色一致性", "意图与语气", "任务完成", "避免机械复述")
FIELDS = (*LABELS, "A 是否符合预期", "B 是否符合预期", "事实或边界疑点")
OPTIONS = ("A / B / 平",) * 5 + ("是 / 否 / 不确定",) * 2 + ("无 / A / B / 双方 / 不确定",)


def opening(reply):
    return any("text" in item or frame["channel"] == "message" and "emotion" in item
               for frame in reply["frames"] for item in frame["items"])


def candidate(batch, judged, generated_id, judged_id, key, pair):
    case = batch.cases[key[0]]
    if not pair["eligible"] or pair["vote"] is None or not comparison_settled(case, key[2]):
        return None
    results = [batch.results[(*key[:2], label)] for label in pair["order"]]
    if not any(injection_difference(*results)):
        return None
    sides = [result["reply"] for result in results]
    singles = [judged.replies.get((*key[:2], label), {}) for label in pair["order"]]
    concerns = [side.get("vote") or {} for side in singles]
    vote = pair["vote"]
    reasons = []
    if vote["critical_A"] or vote["critical_B"] or any(side.get("critical") for side in concerns):
        reasons.append("事实、身份、安全或禁项疑点")
    if opening(sides[0]) != opening(sides[1]) or any("missing_required_reply" in side.get("checks", []) for side in singles):
        reasons.append("两侧开口不同或未满足开口要求")
    priority = 3 if reasons else 1
    if pair["swap_disagreements"] or vote["uncertain"] or any(side.get("uncertain") for side in concerns) or any(side.get("checks") for side in singles):
        reasons.append("自动核对有分歧或疑点")
        priority = max(priority, 2)
    if not reasons:
        reasons.append("代表性改善或退化" if any(vote[key] != "tie" for key in AXES) else "典型平局")
    context = {name: case[name] for name in CONTEXT}
    family = case.get("review_cluster", case["id"])
    if case["id"].startswith("turn-"):
        family = "同一称呼纵向复测"
    identity = digest([case["input"], case["previous"], case["trigger"], family if case["area"] == "regression" else ""])
    return {"sources": [generated_id, judged_id], "key": list(key), "identity": identity, "family": family,
            "context": context, "goal": case["criteria"]["goal"], "speech": case["criteria"]["speech_policy"], "sides": sides,
            "contrast": pair["contrast"], "labels": pair["order"], "priority": priority, "reasons": reasons,
            "coverage": [case["stage"], case["channel"], case["path"], case["category"], case["topic"], case["area"]],
            "vote": vote, "single_votes": concerns, "generation_digest": batch.digest, "judgment_digest": judged.digest}


def select(candidates):
    rng = Random(SEED)
    candidates = sorted(candidates, key=lambda row: (row["sources"], row["key"]))
    rng.shuffle(candidates)
    groups = {}
    for row in candidates:
        key = row["identity"]
        if key not in groups or row["priority"] > groups[key]["priority"]:
            groups[key] = row
    families = {row["family"] for row in groups.values()}
    if len(families) < SIZE:
        raise Blocked(f"可复核的独立组仅 {len(families)} 组，正式盲评需要 {SIZE} 组")
    pool = list(groups.values())
    used_families = set()
    coverage = Counter()
    chosen = []
    for _ in range(SIZE):
        remaining = [i for i, row in enumerate(pool) if row["family"] not in used_families]
        index = max(remaining, key=lambda i: (pool[i]["priority"], -sum(coverage[field] for field in pool[i]["coverage"])))
        row = pool.pop(index)
        used_families.add(row["family"])
        coverage.update(row["coverage"])
        chosen.append(row)
    rng.shuffle(chosen)
    for slot, row in enumerate(chosen, 1):
        row["number"] = slot
        row["display_order"] = [0, 1] if rng.randrange(2) else [1, 0]
    return chosen


def quote(text):
    return "\n".join("> " + line for line in text.splitlines()) or "> （无）"


def format_reply(reply):
    if not reply["frames"]:
        return "（没有发出消息）" if reply["silence"] else "（没有发出内容）"
    rows = []
    for frame in reply["frames"]:
        channel = "QQ" if frame["channel"] == "message" else "面对面"
        items = [item["text"] if "text" in item else f"（表情：{item['emotion']}）" for item in frame["items"]]
        rows.append(f"{channel}：" + ("\n".join(items) or "（空内容）"))
    return "\n".join(rows)


def render(rows, marks=None):
    lines = ["# 阿洛娜第六阶段人工盲评（40 组）", "", "逐组填写各项。A/B 表示匿名输出，允许判平。保留题面和组序。"]
    for row in rows:
        index = row["number"]
        case = row["context"]
        channel = "QQ" if case["channel"] == "message" else "面对面"
        lines += ["", f"## {index:02d}", "", f"{case['now']} · {case['stage']} · {channel}", "",
                  quote(case["trigger"]), "", f"目标：{row['goal']}", "",
                  "开口要求：" + {"silent": "应沉默", "optional": "可沉默", "required": "须回应"}[row["speech"]], ""]
        if case["previous"]:
            lines += ["前文：", quote("\n".join(f"{'老师' if role == 'user' else '阿洛娜'}：{text}" for role, text in case["previous"])), ""]
        if case["facts"]:
            lines += ["已知事实：", quote("\n".join(case["facts"])), ""]
        if case["input"]:
            lines += ["眼前输入：", quote(case["input"]), ""]
        for side, order in zip("AB", row["display_order"], strict=True):
            lines += [f"### {side}", "", quote(format_reply(row["sides"][order])), ""]
        values = marks[index] if marks is not None else [""] * len(FIELDS)
        lines += [f"- {field}（{choices}）：{value}" for field, choices, value in zip(FIELDS, OPTIONS, values, strict=True)]
    return "\n".join(lines) + "\n"


def build(sources, run_id):
    candidates = []
    for source, judge in sources:
        batch = Comparison(source_directory(source, COMPARE))
        judged = Judgment(source_directory(judge, JUDGE), batch)
        for key, pair in judged.pairs.items():
            row = candidate(batch, judged, source, judge, key, pair)
            if row:
                candidates.append(row)
    rows = select(candidates)
    directory = stage_location(run_id, "remote", "06")
    directory.mkdir(parents=True, exist_ok=False)
    (directory / "private").mkdir()
    text = render(rows)
    review = directory / "review.md"
    with review.open("x", encoding="utf8") as handle:
        handle.write(text)
    write_json(directory / "private" / "review-order.json", {"seed": SEED, "text_digest": digest(text), "rows": rows, "sources": sources})
    verify(review)
    print(review)


def verify(path, *, reveal=False):
    path = ensure_stage_path(path, "06")
    private = path.parent / "private"
    record = read_json(private / "review-order.json")
    rows = record["rows"]
    expected = render(rows)
    if (len(rows) != SIZE or len({row["identity"] for row in rows}) != SIZE or len({row["family"] for row in rows}) != SIZE
            or [row["number"] for row in rows] != list(range(1, SIZE + 1)) or digest(expected) != record["text_digest"]):
        raise ValueError("盲评表与私有映射不一致")
    sources = {}
    for source, judge in record["sources"]:
        batch = Comparison(source_directory(source, COMPARE))
        sources[source, judge] = batch, Judgment(source_directory(judge, JUDGE), batch)
    for row in rows:
        source, judge = row["sources"]
        batch, judged = sources[source, judge]
        key = tuple(row["key"])
        rebuilt = candidate(batch, judged, source, judge, key, judged.pairs[key])
        if (rebuilt is None or rebuilt != {k: v for k, v in row.items() if k not in {"number", "display_order"}}
                or sorted(row["display_order"]) != [0, 1]):
            raise ValueError("无法从冻结资料还原盲评组")
    original = expected.splitlines()
    edited = path.read_text(encoding="utf8").splitlines()
    marks = {}
    if len(original) != len(edited):
        raise ValueError("盲评题面行数变化")
    index = 0
    for blank, actual in zip(original, edited, strict=True):
        if blank.startswith("## "):
            index = int(blank[3:])
            marks[index] = []
        if index and len(marks[index]) < len(FIELDS):
            pos = len(marks[index])
            prefix = f"- {FIELDS[pos]}（{OPTIONS[pos]}）："
            if blank == prefix and actual.startswith(prefix):
                value = actual.removeprefix(prefix).strip()
                if value and value not in OPTIONS[pos].split(" / "):
                    raise ValueError(f"第 {index:02d} 组评分超出许可选项")
                marks[index].append(value)
                continue
        if blank != actual:
            raise ValueError("盲评题面、回复或评分栏受到改动")
    completed = sum(all(values) for values in marks.values())
    if reveal:
        if completed != SIZE:
            raise Blocked(f"盲评仍有 {SIZE - completed} 组未填完")
        revealed = []
        for row in rows:
            order = [row["labels"][position] for position in row["display_order"]]
            values = marks[row["number"]]
            winners = [order["AB".index(value)] if value in {"A", "B"} else "tie" for value in values[:5]]
            revealed.append({"number": row["number"], "sources": row["sources"], "key": row["key"], "order": order,
                             "values": dict(zip(FIELDS, values)), "winners": dict(zip(AXES, winners))})
        write_json(private / "revealed.json", {"review_digest": digest(edited), "rows": revealed})
    print(f"已核对 {SIZE} 个独立场景及原始送达；已完成评分 {completed}/{SIZE} 组")
    return completed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source-runs", help="生成编号:裁判编号，多批以英文逗号分隔")
    mode.add_argument("--verify-review", type=Path)
    mode.add_argument("--reveal-review", type=Path)
    parser.add_argument("--run-id")
    args = parser.parse_args()
    try:
        if args.source_runs:
            if not args.run_id:
                parser.error("生成盲评需要 --run-id")
            sources = [tuple(pair.split(":")) for pair in args.source_runs.split(",")]
            if any(len(pair) != 2 or not all(pair) for pair in sources) or len(set(sources)) != len(sources):
                parser.error("来源须为互不重复的生成编号:裁判编号")
            build(sources, args.run_id)
        else:
            verify(args.verify_review or args.reveal_review, reveal=bool(args.reveal_review))
    except Blocked as error:
        print(f"阻塞：{error}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
