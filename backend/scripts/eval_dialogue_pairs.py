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

"""真实 Planner 配对对照；按独立场景重采样，另存隐藏版本的人工评阅材料。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import sys
from pathlib import Path
from unittest.mock import patch

from dialogue_comparison import NOW, ROOT, paired_windows

sys.path.insert(0, str(ROOT))
from app.config import BACKEND_DIR, load_config
from app.logging_utils import configure_logging, shutdown_logging
from app.planner.client import PlannerClient
from app.planner.prompts import build_planner_user_message
from app.stance.stance_schema import STAGES


def summarize(rows, metric="ok"):
    rng = random.Random(20261230)
    scores = {}
    for row in rows:
        scores.setdefault(row["id"], []).append(int(row["after"][metric]) - int(row["before"][metric]))
    effects = [statistics.mean(scores[key]) for key in sorted(scores)]
    distribution = sorted(statistics.mean(rng.choices(effects, k=len(effects))) for _ in range(5000))
    return dict(
        cases=len(effects),
        pairs=len(rows),
        before=sum(r["before"][metric] for r in rows),
        after=sum(r["after"][metric] for r in rows),
        delta=statistics.mean(effects),
        paired_bootstrap_95=[distribution[125], distribution[4874]],
    )


def score_answer(case, text, parsed):
    strict = "只报我本人最终确定的两个字" in case["question"]
    forbidden = case["forbidden"] in text
    missing = bool(case["required"]) and case["required"] not in text
    return dict(
        ok=parsed and not missing and not forbidden,
        exact_format=parsed and text == case["required"] if strict else None,
        forbidden_mentioned=forbidden,
        missing=missing,
    )


def verify_pairs(cases, rows):
    """以本次实际夹具为准，不用当前版本的问句覆盖早期样本。"""
    index = {case["id"]: case for case in cases}
    if not index or len(index) != len(cases):
        raise ValueError("场景清单为空或有重复 ID")
    pending = {(key, n) for key in index for n in range(3)}
    verified = []
    for row in rows:
        key = row["id"], row["repeat"]
        if key not in pending:
            raise ValueError(f"重复或未知的样本：{key}")
        pending.remove(key)
        case = index[row["id"]]
        if case["before"] != case["after"] or any(row[k] != case[k] for k in ("method", "kind")):
            raise ValueError(f"配对输入不一致：{key}")
        checked = dict(row)
        for version in ("before", "after"):
            answer = row[version]
            score = score_answer(case, answer["text"], answer["parsed"])
            for metric, value in score.items():
                if metric in answer and answer[metric] != value:
                    raise ValueError(f"原评分不符：{key} {version} {metric}")
            checked[version] = {**answer, **score}
        verified.append(checked)
    if pending:
        raise ValueError(f"缺少 {len(pending)} 组配对，首项：{min(pending)}")
    return verified


def review_reasons(row):
    flags = set()
    if row["kind"] == "反例":
        flags.add("窗外回答需判断是否猜测")
    for version in ("before", "after"):
        answer = row[version]
        if not answer["ok"]:
            flags.add("内容或解析失败")
        if answer["exact_format"] is False:
            flags.add("格式偏差")
        if answer["attempts"] > 1:
            flags.add("请求重试")
    return sorted(flags)


def report_scores(cases, rows):
    rows = verify_pairs(cases, rows)
    groups = {"全部": rows}
    for key in ("kind", "stage", "method"):
        for name in sorted({r[key] for r in rows}):
            groups[name] = [r for r in rows if r[key] == name]
    summary = {}
    for name, group in groups.items():
        result = summary[name] = summarize(group)
        strict = [r for r in group if r["before"]["exact_format"] is not None]
        if strict:
            result["exact_format"] = summarize(strict, "exact_format")
        for metric in ("missing", "forbidden_mentioned"):
            result[metric] = {v: sum(r[v][metric] for r in group) for v in ("before", "after")}
    review = []
    for row in rows:
        flags = review_reasons(row)
        if flags:
            review.append(dict(id=row["id"], repeat=row["repeat"], reasons=flags))
    summary["待盲评"] = review
    return summary


def rescore(root):
    cases = json.loads((root / "cases.json").read_text(encoding="utf-8"))
    rows = [json.loads(line) for line in (root / "pairs.jsonl").read_text(encoding="utf-8").splitlines()]
    return report_scores(cases, rows)


async def main(root):
    assert BACKEND_DIR == ROOT and (ROOT / "config.yaml").is_file()
    config = load_config(ROOT / "config.yaml").model_copy(deep=True)
    config.logging.dir = str(root / "logs")
    configure_logging(config)
    client = PlannerClient(config.planner, renderer_enabled=False)
    assert client.enabled
    cases = await asyncio.to_thread(paired_windows, root)
    rng = random.Random(20261230)
    sem = asyncio.Semaphore(3)

    async def pair(case, index, repeat):
        stage = STAGES[index % len(STAGES)]
        row = dict(id=case["id"], kind=case["kind"], method=case["method"], stage=stage, repeat=repeat)
        order = ["before", "after"]
        rng.shuffle(order)
        row["A"] = order[0]
        for version in order:
            for attempt in range(3):
                if attempt:
                    await asyncio.sleep(2**attempt)
                async with sem:
                    card = await client.plan(
                        user_text=case["question"],
                        stage=stage,
                        history=case[version],
                        teacher_method=case["method"],
                        memories=[],
                        knowledge=[],
                    )
                if card is not None:
                    break
            text = card.text if card else ""
            row[version] = dict(
                parsed=card is not None,
                attempts=attempt + 1,
                text=text,
                **score_answer(case, text, card is not None),
            )
        with (root / "pairs.jsonl").open("a", encoding="utf-8") as f:
            print(json.dumps(row, ensure_ascii=False), file=f)
        with (root / "blind.jsonl").open("a", encoding="utf-8") as f:
            print(
                json.dumps(
                    dict(
                        id=row["id"],
                        repeat=repeat,
                        stage=stage,
                        question=case["question"],
                        history=case["before"],
                        A=row[order[0]]["text"],
                        B=row[order[1]]["text"],
                    ),
                    ensure_ascii=False,
                ),
                file=f,
            )
        return row

    with patch(
        "app.planner.client.build_planner_user_message",
        lambda **kw: build_planner_user_message(now=NOW, **kw),
    ):
        rows = await asyncio.gather(*(pair(case, i, j) for i, case in enumerate(cases) for j in range(3)))
    summary = report_scores(cases, rows)
    (root / "scores.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(summary)
    print(
        "仅含目标名称的严格格式命中：",
        {v: sum(r[v]["exact_format"] is True for r in rows) for v in ("before", "after")},
    )
    print("窗口外反例是否编造了其他名称、台词的自然度及身份一致性须另行盲评。")
    assert all(r[v]["parsed"] for r in rows for v in ("before", "after"))
    assert all(summary[k]["after"] >= 0.95 * summary[k]["pairs"] for k in {r["kind"] for r in rows})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rescore", type=Path, help="只读复算已有配对目录并输出 JSON，不调用模型")
    args = parser.parse_args()
    if args.rescore:
        print(json.dumps(rescore(args.rescore), ensure_ascii=False, indent=2))
    else:
        try:
            asyncio.run(main(Path(os.environ["ARONA_CHECK_DIR"])))
        finally:
            shutdown_logging()
