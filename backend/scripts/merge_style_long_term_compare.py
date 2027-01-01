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

"""合并第四阶段长期回放分片，核验 Planner/Thought 明评的完整分母。"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from style_learning_paths import stage_location


PAIR_NAME = "eval_style_long_term_compare"
CONDITIONS = ("A", "C")
PATHS = ("planner", "thought")
REPEATS = 3
DELIVERY_STATES = {
    "planner": {"delivered", "planner_declined", "planner_failed", "undelivered"},
    "thought": {"delivered", "no_urge", "planner_declined", "thought_failed", "thought_skipped", "undelivered"},
}


def source_dir(run_id: str, stage: str = "04") -> Path:
    return stage_location(run_id, "remote", stage) / PAIR_NAME


def _rows(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf8").splitlines()
        if line.strip()
    ]


def validate_replay_row(row, case):
    now = datetime.fromisoformat(case["now"])
    path = row["path"]
    sent_at = now - timedelta(minutes=2) if path == "thought" else now
    if row.get("now") != case["now"] or row.get("sent_at") != sent_at.isoformat():
        raise ValueError("结果时间与题目不一致")
    if "output" not in row or not isinstance(row.get("llm_calls"), dict):
        raise ValueError("缺少原始字段或模型请求计量，请使用新版远端回放")
    output = row["output"]
    fields = {"draft"} if path == "planner" else {"thought", "speak"}
    if row["parsed"] and (not isinstance(output, dict) or not output.get("call_id") or fields - output.keys()):
        raise ValueError("模型输出已解析，但缺少原始字段或调用编号")
    deliveries = row.get("deliveries")
    if not isinstance(deliveries, list) or row.get("text") != "\n".join(text for _, text in deliveries):
        raise ValueError("结果与实际送达文本不一致")
    status = row["delivery_status"]
    if status not in DELIVERY_STATES[path]:
        raise ValueError("送达状态不属于该路径")
    if (status == "delivered") != bool(row["text"]):
        raise ValueError("送达状态与实际送达文本不一致")
    if path == "thought":
        prior = row.get("prior_reply", {})
        if prior.get("at") != (now - timedelta(minutes=1)).isoformat() or not prior.get("text"):
            raise ValueError("缺少 Thought 的上一句回复或时间不一致")
        if status in {"no_urge", "planner_declined"}:
            attempt = row["attempts"][-1]
            if attempt["outcome"] != "committed" or attempt["spoken"] is not False:
                raise ValueError("Thought 沉默缺少提交记录")
            if status == "no_urge" and (
                not isinstance(output, dict) or output.get("speak") is not False
                or attempt["impulse_offered"] or attempt["urge_speak"] is not False
            ):
                raise ValueError("Thought 有开口意图，不能计为主动沉默")
            if status == "planner_declined" and (
                attempt["initiate"] != "declined" or attempt["planner"][-1:] != [{"speaks": False}]
            ):
                raise ValueError("Thought 沉默缺少后续 Planner 拒说记录")


def load_matrix(source: Path) -> tuple[list[dict[str, Any]], dict, dict[str, Any]]:
    """读取同题、同次、同 Style 条件的完整双路径结果，保留失败行。"""
    required = (source / "cases.json", source / "results.jsonl", source / "summary.json")
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise ValueError(f"分片缺少产物：{', '.join(missing)}")

    summary = json.loads((source / "summary.json").read_text(encoding="utf8"))
    if (summary.get("phase"), summary.get("status")) != ("04", "ok"):
        raise ValueError(f"第四阶段回放未完成：{source}")
    repeats = summary.get("repeats")
    if type(repeats) is not int or repeats < 1:
        raise ValueError(f"缺少重复次数，请使用新版远端回放：{source}")
    cases = json.loads((source / "cases.json").read_text(encoding="utf8"))
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"分片题库为空或格式错误：{source}")

    by_id = {}
    case_times = summary.get("evaluation_by_case")
    if case_times is not None and not isinstance(case_times, dict):
        raise ValueError(f"逐题时钟格式错误：{source}")
    for case in cases:
        case_id = case.get("id") if isinstance(case, dict) else None
        if not isinstance(case_id, str) or case_id in by_id:
            raise ValueError(f"分片题目重复或缺少 ID：{source}")
        stamp = summary.get("evaluation_now") if case_times is None else case_times.get(case_id)
        if not isinstance(stamp, str) or case.get("now") != stamp:
            raise ValueError(f"分片题目与摘要时间不一致：{source}/{case_id}")
        by_id[case_id] = case
    if case_times is not None and set(case_times) != set(by_id):
        raise ValueError(f"逐题时钟与题目范围不一致：{source}")

    expected = {
        (case_id, repeat, condition, path)
        for case_id in by_id
        for repeat in range(repeats)
        for condition in CONDITIONS
        for path in PATHS
    }
    rows = {}
    for row in _rows(source / "results.jsonl"):
        key = (
            row.get("id"),
            row.get("repeat"),
            row.get("condition"),
            row.get("path"),
        )
        if key in rows:
            raise ValueError(f"结果键重复：{source}/{key}")
        if key not in expected:
            raise ValueError(f"结果键越界或字段错误：{source}/{key}")
        try:
            case = by_id[key[0]]
            if row.get("method") != case.get("method"):
                raise ValueError("结果通道与题目不一致")
            validate_replay_row(row, case)
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{source}/{key}：{exc}") from exc
        rows[key] = row
    if rows.keys() != expected:
        missing_keys = sorted(expected - rows.keys())
        raise ValueError(f"分片结果不完整：{source}，缺少 {missing_keys[:3]}")
    if summary.get("results") != len(rows):
        raise ValueError(f"分片 summary.results 不一致：{source}")
    for case_id, repeat, condition, path in rows:
        if path != "planner":
            continue
        planner = rows[case_id, repeat, condition, "planner"]
        thought = rows[case_id, repeat, condition, "thought"]
        if (planner["stage"], planner["version"]) != (thought["stage"], thought["version"]):
            raise ValueError(f"对照的关系或 Style 版本不一致：{source}/{case_id}/{repeat}/{condition}")
    return cases, rows, summary


def merge(*, stage: str, output_run: str, source_runs: list[str]) -> Path:
    from eval_style_long_term_compare import selected_cases

    if not source_runs:
        raise ValueError("至少需要一个源分片")
    canonical_cases = selected_cases(full=True)
    canonical = {case["id"]: case for case in canonical_cases}
    if len(canonical_cases) != 20 or len(canonical) != 20:
        raise ValueError("当前固定长期题库不是 20 个唯一题目")

    seen_cases = {}
    all_rows: list[dict[str, Any]] = []
    summaries = []
    models = {key: set() for key in ("style_model", "planner_model")}
    thought_contexts = set()
    learned = {}
    for run_id in source_runs:
        cases, rows, summary = load_matrix(source_dir(run_id, stage))
        if summary["repeats"] != REPEATS:
            raise ValueError(f"完整矩阵需要每题重复 {REPEATS} 次：{run_id}")
        all_rows.extend(rows.values())
        thought_contexts.add(summary.get("thought_context", "fixed_ack"))
        for key in models:
            models[key].add(summary[key])
        for case in cases:
            case_id = case["id"]
            # 题目互不重叠，允许各分片在不同时间启动。保留原题时间供离线复核。
            expected = canonical.get(case_id)
            if expected is None or case != dict(expected, now=case["now"]) or case_id in seen_cases:
                raise ValueError(f"分片题目版本不一致或重复：{run_id}/{case_id}")
            seen_cases[case_id] = case
            learned[case_id] = summary["learned"][case_id]
        summaries.append({
            "run": run_id, "cases": len(cases), "results": len(rows),
            "learning_source_run": summary.get("learning_source_run"),
        })

    if any(len(values) != 1 for values in models.values()):
        raise ValueError("分片使用不同模型，不能合并")
    if len(thought_contexts) != 1:
        raise ValueError("分片使用不同版本的 Thought 对话前文，不能合并")

    if seen_cases.keys() != canonical.keys():
        missing_cases = sorted(canonical.keys() - seen_cases.keys())
        raise ValueError(f"分片没有覆盖完整 20 题，缺少：{missing_cases}")
    ordered_cases = [seen_cases[key] for key in canonical]
    stamps = {case["now"] for case in ordered_cases}
    destination = source_dir(output_run, stage)
    if destination.exists():
        raise FileExistsError(destination)
    destination.mkdir(parents=True)
    order = {case["id"]: index for index, case in enumerate(canonical_cases)}
    ordered_rows = sorted(
        all_rows,
        key=lambda row: (
            order[row["id"]],
            row["repeat"],
            row["path"],
            row["condition"],
        ),
    )
    (destination / "cases.json").write_text(
        json.dumps(ordered_cases, ensure_ascii=False, indent=2), encoding="utf8"
    )
    (destination / "results.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in ordered_rows),
        encoding="utf8",
    )
    merged_summary = {
        "phase": stage,
        "status": "ok",
        "topics": [],
        "pairs": 120,
        "results": 240,
        "learned": learned,
        "paths": {path: 120 for path in PATHS},
        "conditions": {condition: 120 for condition in CONDITIONS},
        "cases": 20,
        "repeats": REPEATS,
        "evaluation_now": next(iter(stamps)) if len(stamps) == 1 else None,
        "evaluation_by_case": {case["id"]: case["now"] for case in ordered_cases},
        "thought_context": next(iter(thought_contexts)),
        "empty_results": sum(not row["text"] for row in all_rows),
        "empty_legal_thought_silence": sum(
            row["path"] == "thought" and row["delivery_status"] in {"no_urge", "planner_declined"}
            for row in all_rows
        ),
        "delivery_by_path": {
            path: dict(Counter(row["delivery_status"] for row in all_rows if row["path"] == path))
            for path in PATHS
        },
        "chunks": summaries,
        **{key: next(iter(values)) for key, values in models.items()},
    }
    (destination / "summary.json").write_text(
        json.dumps(merged_summary, ensure_ascii=False, indent=2), encoding="utf8"
    )
    (destination / "report.md").write_text(
        "\n".join(
            (
                f"# 第四阶段长期配对合并 · {output_run}",
                "",
                f"题目：{len(canonical_cases)}，重复：3，结果：{len(all_rows)}，同条件双路径对照：{len(all_rows) // 2}",
                "路径：Planner 120，Thought 120；条件：A 120，C 120。",
                f"回放时间：{min(stamps)} 至 {max(stamps)}，各题沿用原分片记录。",
                "",
                "源分片：",
                *[f"- {item['run']}：{item['cases']} 题，{item['results']} 条结果" for item in summaries],
                "",
                "所有题目、条件、重复和路径键均已逐项核对；未复制源分片日志，调用日志仍保留在各自隔离目录。",
                "",
            )
        ),
        encoding="utf8",
    )
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=("04",), default="04")
    parser.add_argument("--output-run", required=True)
    parser.add_argument("--source-runs", nargs="+", required=True)
    args = parser.parse_args()
    output = merge(stage=args.stage, output_run=args.output_run, source_runs=args.source_runs)
    print(json.dumps({"status": "ok", "output": str(output), "cases": 20, "results": 240}, ensure_ascii=False))


if __name__ == "__main__":
    main()
