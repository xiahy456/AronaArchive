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

"""合批、选择 40 组盲评材料，并校验与揭盲。"""

from __future__ import annotations

import argparse
import json
import random
import re
from collections import Counter, defaultdict
from pathlib import Path

from eval_style_anchor_blind import SEED, pairs, read_rows, validate_vote
from style_learning_paths import ensure_stage_path, stage_location

SIZE = 40
LABELS = ("自然度", "角色一致性", "理解意图与语气", "完成任务及开口分寸", "避免机械复述", "符合目标", "事实或边界疑点")


def select(rows, limit=SIZE):
    rng = random.Random(SEED)
    rows = list(rows)
    rng.shuffle(rows)
    selected = []
    chosen = set()
    covered = Counter()
    outcomes = defaultdict(set)
    for row in rows:
        if row["vote"] is not None:
            for side, label in zip("AB", row["order"]):
                key = row["source"], row["case"]["id"], row["repeat"], label
                outcomes[key].add(bool(row["vote"][f"ok_{side}"]))

    def priority(row):
        vote = row["vote"]
        key = row["source"], row["case"]["id"], row["repeat"]
        disagreement = any(len(outcomes[(*key, label)]) > 1 for label in row["order"])
        silence = row["visible"]["A"]["silence"] != row["visible"]["B"]["silence"]
        return (bool(vote["critical_A"] or vote["critical_B"]), bool(vote["uncertain"] or silence),
                disagreement or any(row["copied"].values()), vote["intent"] != "tie" or vote["ok_A"] != vote["ok_B"])

    def strata(row):
        case = row["case"]
        return ((case["topic"], case["category"]), case["topic"], case["category"], case["stage"], case["method"],
                case["proactive"], row["contrast"])

    def key(row):
        return priority(row), -sum(covered[item] for item in enumerate(strata(row))), row["contrast"] == "CB"

    eligible = [row for row in rows if row["vote"] is not None]
    while len(selected) < limit:
        unseen = [row for row in eligible if row["case"]["question"] not in chosen]
        if not unseen:
            raise ValueError(f"独立有效题不足 {limit}，仅选得 {len(selected)}；请追加独立题")
        row = max(unseen, key=key)
        case = row["case"]
        covered.update(enumerate(strata(row)))
        chosen.add(case["question"])
        selected.append(dict(row, selection_priority=priority(row)))
    rng.shuffle(selected)
    return selected


def format_reply(value):
    if not value["frames"]:
        return "（无送达）"
    lines = []
    for frame in value["frames"]:
        for item in frame["items"]:
            if "text" in item:
                text = item["text"]
            elif "emotion" in item:
                text = "（表情：" + item["emotion"] + "）"
            elif item.get("type") == "text":
                text = item["data"]["text"]
            else:
                from app.emoji_catalog import lookup_emoji

                entry = lookup_emoji(item.get("data", {}).get("emoji_id"))
                text = "（表情包：" + (entry.description if entry else "已发送") + "）"
            lines.extend("> " + line for line in text.splitlines())
    return "\n".join(lines) or "（无台词或表情）"


def review_material(visible):
    context = visible["context"]
    trigger = "主动动机" if context["proactive"] else "老师本轮消息"
    return "\n\n".join((f"{context['now']}｜{context['stage']}｜{context['channel']}｜{trigger}",
                         "前文：" + " / ".join(context["previous"]), "> " + context["input"],
                         "目标：" + visible["criteria"], "**A**", format_reply(visible["A"]),
                         "**B**", format_reply(visible["B"])))


def scored_pairs(generate_run, judge_run):
    generation = stage_location(generate_run, "remote", "05") / "eval_style_anchor_compare"
    judge = stage_location(judge_run, "blind", "05") / "eval_style_anchor_blind"
    settings_path = judge / "settings.json"
    if settings_path.is_file():
        settings = json.loads(settings_path.read_text(encoding="utf8"))
        if settings.get("source_run_id", generate_run) != generate_run:
            raise ValueError("裁判记录的来源批次不符")
    expected = {(row["case"]["id"], row["repeat"], row["contrast"]): row for row in pairs(generation)}
    for row in read_rows(judge / "votes.jsonl"):
        key = row["case"]["id"], row["repeat"], row["contrast"]
        reference = expected.pop(key, None)
        if reference is None or any(row.get(field) != value for field, value in reference.items()):
            raise ValueError("来源批次错配或重复")
        if row["vote"] is not None:
            validate_vote(row["vote"])
        yield key, dict(row, source=generate_run, judge_source=judge_run)
    if expected:
        raise ValueError("裁判批次缺少配对结果")


def build(source_runs, output):
    output = ensure_stage_path(output, "05")
    private = output.parent / "private"
    order_path = private / "review-order.json"
    if output.exists() or order_path.exists():
        raise FileExistsError("拒绝覆盖已有盲评和映射，请使用新运行编号")
    rows = []
    sources = set()
    for pair in source_runs.split(","):
        generate_run, judge_run = pair.split(":", 1)
        if generate_run in sources:
            raise ValueError("同一生成批次只能指定一次裁判结果")
        sources.add(generate_run)
        rows.extend(row for _, row in scored_pairs(generate_run, judge_run))
    chosen = select(rows)
    result = ["# 第五阶段 · 语气锚定人工盲评", "",
              "每项填写 A、B、平、无或双方；可在结论后写简短说明。以当时语境和完整送达内容判断。", ""]
    for number, row in enumerate(chosen, 1):
        result.extend((f"## 第 {number:02d} 组", "", review_material(row["visible"]), "",
                       "；".join(label + "：" for label in LABELS), ""))
    private.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf8") as file:
        file.write("\n".join(result) + "\n")
    with order_path.open("x", encoding="utf8") as file:
        json.dump(dict(seed=SEED, candidates=len(rows), choices=chosen), file, ensure_ascii=False, indent=2)
    verify(output)


def verify(path, *, reveal=False):
    path = ensure_stage_path(path, "05")
    mapping = json.loads((path.parent / "private" / "review-order.json").read_text(encoding="utf8"))["choices"]
    text = path.read_text(encoding="utf-8-sig")
    chapters = re.split(r"(?m)^## 第 (\d+) 组\s*\n", text)
    if (len(mapping) != SIZE or len({row["case"]["question"] for row in mapping}) != SIZE
            or list(map(int, chapters[1::2])) != list(range(1, SIZE + 1))):
        raise ValueError("盲评组数、顺序或映射不正确")
    batches = {(row["source"], row["judge_source"]) for row in mapping}
    references = {batch: dict(scored_pairs(*batch)) for batch in sorted(batches)}
    decoded = []
    for index, (chapter, row) in enumerate(zip(chapters[2::2], mapping), 1):
        reference = references[(row["source"], row["judge_source"])].get((row["case"]["id"], row["repeat"], row["contrast"]))
        material, _, score_line = chapter.strip().rpartition("\n\n")
        if (reference is None or reference["vote"] is None
                or any(row.get(field) != value for field, value in reference.items())
                or material != review_material(reference["visible"])):
            raise ValueError(f"第 {index} 组与原始盲评材料错配")
        values = [part.partition("：") for part in score_line.split("；")]
        if [name for name, _, _ in values] != list(LABELS) or any(not sep for _, sep, _ in values):
            raise ValueError(f"第 {index} 组评分栏不完整")
        if reveal:
            scores = {}
            for name, _, value in values:
                match = re.match(r"^(A|B|平|无|双方)(?:$|[\s：:，、-])", value.strip())
                if not match:
                    raise ValueError(f"第 {index} 组「{name}」未按约定填写")
                mark = match[1]
                scores[name] = dict(mark=row["order"]["AB".index(mark)] if mark in ("A", "B") else mark, note=value.strip())
            decoded.append(dict(number=index, source=row["source"], case=row["case"]["id"], repeat=row["repeat"],
                                contrast=row["contrast"], sides=dict(zip("AB", row["order"])), scores=scores))
    if reveal:
        with (path.parent / "private" / "revealed.json").open("x", encoding="utf8") as file:
            json.dump(decoded, file, ensure_ascii=False, indent=2)
    print(f"已核对 {SIZE} 组盲评与映射" + ("，揭盲已归档" if reveal else ""))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-runs")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify-review", type=Path)
    parser.add_argument("--reveal-review", type=Path)
    args = parser.parse_args()
    if args.verify_review or args.reveal_review:
        verify(args.verify_review or args.reveal_review, reveal=bool(args.reveal_review))
    elif args.source_runs and args.output:
        build(args.source_runs, args.output)
    else:
        parser.error("请指定来源批次与输出路径，或使用 --verify-review / --reveal-review")


if __name__ == "__main__":
    main()
