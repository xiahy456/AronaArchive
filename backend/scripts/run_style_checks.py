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

"""逐个启动隔离脚本，沿用第一阶段的网络审计、目录指纹与请求计量。"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from run_dialogue_checks import OFFLINE, REMOTE, ROOT, fingerprint, run
from style_learning_paths import STAGES, stage_location


STAGE03_TESTS = {
    "test_style_feedback_unit.py",
    "test_style_feedback_store_unit.py",
    "test_style_migration_unit.py",
    "test_style_feedback_loop_unit.py",
    "test_style_memory_v2_unit.py",
}

STAGE04_DRILLS = {
    "test_style_learning_faults_unit.py",
    "test_style_learning_cleanup_unit.py",
    "test_style_learning_backfill_unit.py",
}

STAGE04_TESTS = {
        "test_style_learning_upgrade_unit.py",
        "test_style_learning_scope_unit.py",
        "test_style_learning_prompt_unit.py",
        "test_style_learning_schedule_unit.py",
        "test_style_learning_cycle_unit.py",
        "test_style_learning_recall_unit.py",
}

EVALUATION_SUITES = ("smoke", "history", "interactive", "compare")
EVALUATION_REMOTE = "eval_style_evaluation.py"
EVALUATION_COMPARE = "eval_style_checkpoint_compare.py"
EVALUATION_BLIND = "eval_style_evaluation_blind.py"


def modes(stage: str) -> dict[str, list[str]]:
    if stage == "06":
        return {
            "offline": sorted(path.name for path in (ROOT / "scripts").glob("test_style_evaluation_*_unit.py")),
            "remote": [EVALUATION_REMOTE, EVALUATION_COMPARE],
            "blind": [EVALUATION_BLIND],
        }
    offline = [
        *OFFLINE,
        "test_renderer_disabled.py",
        *sorted(
            p.name
            for pattern in ("test_dialogue_*_unit.py", "test_style_*_unit.py")
            for p in (ROOT / "scripts").glob(pattern)
            if p.name not in OFFLINE
            and not (stage == "02" and p.name == "test_style_client_unit.py")
            and not (stage not in STAGES[2:] and p.name in STAGE03_TESTS)
            and not (stage not in STAGES[3:] and p.name in STAGE04_TESTS | STAGE04_DRILLS)
            and not (stage != "05" and p.name.startswith("test_style_anchor_"))
            and not p.name.startswith("test_style_evaluation_")
        ),
    ]
    remote = [*REMOTE, "eval_style_pairs.py", "eval_style_thought.py", "eval_style_replay.py"]
    if stage in {"02.5", "03"}:
        remote.append("eval_style_thinking.py")
    if stage in {"03", "05"}:
        remote.extend((
            "eval_style_feedback.py", "eval_style_migration.py", "eval_style_memory_v2.py",
            "eval_style_feedback_compare.py",
        ))
    if stage in STAGES[3:]:
        remote.extend((
            "eval_style_thinking.py",
            "eval_style_long_term.py",
            "eval_style_long_term_backfill.py",
            "eval_style_long_term_pairs.py",
            "eval_style_long_term_compare.py",
            "eval_style_long_term_publish.py",
            "eval_style_long_term_boundaries.py",
        ))
    if stage == "05":
        remote.extend(("eval_style_anchor_learning.py", "eval_style_anchor_compare.py"))
    return {
        "baseline": ["test_style_baseline_unit.py"],
        "offline": offline,
        "renderer": ["check_dialogue_renderer.py", "check_style_renderer.py"],
        "portable": ["check_dialogue_portable.py"],
        "remote": remote,
        "blind": ["eval_style_anchor_blind.py" if stage == "05" else "eval_style_blind.py"],
    }


def location(run_id, mode, stage="02"):
    return stage_location(run_id, mode, stage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("baseline", "offline", "renderer", "portable", "remote", "blind"))
    parser.add_argument("--stage", choices=STAGES, default="02")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--source-run-id", default="")
    parser.add_argument("--pairs-source", default="")
    parser.add_argument("--only", nargs="+")
    parser.add_argument("--holdout", action="store_true", help="只运行本阶段的留出题")
    parser.add_argument("--suite", choices=EVALUATION_SUITES)
    parser.add_argument("--learning-runs", nargs="+")
    parser.add_argument("--shard", default="")
    parser.add_argument("--timeline", help="第六阶段只运行指定的合成时间线")
    parser.add_argument("--resume-from", default="")
    parser.add_argument("--probe", action="store_true", help="只做第六阶段同题链路探针")
    parser.add_argument("--calibration", action="store_true", help="只运行第六阶段用量对照")
    parser.add_argument("--calibration-prefix", help="校准轨迹首周前后，格式为 方式/增长轨迹名")
    parser.add_argument("--case-id", help="第六阶段 compare 单题诊断，按冻结题号取材")
    args = parser.parse_args()
    if args.stage == "04" and args.mode == "blind":
        parser.error("第四阶段使用 build_style_path_review.py --source-run-id <运行编号> 生成明评表")
    modes_for_stage = modes(args.stage)
    if args.mode not in modes_for_stage:
        parser.error("第六阶段只运行自己的 offline、remote 和 blind；已签收结果从各阶段报告引用")
    task_args = ()
    if args.stage == "06" and args.mode == "remote":
        if not args.suite:
            parser.error("第六阶段远端运行需要 --suite")
        if args.only:
            parser.error("第六阶段 --only 只用于选择本阶段的离线用例")
        if args.suite == "compare":
            if not args.learning_runs or args.resume_from or args.timeline:
                parser.error("compare 需要 --learning-runs，不能指定 --resume-from 或 --timeline")
            modes_for_stage["remote"] = [EVALUATION_COMPARE]
            task_args = ("--learning-runs", *args.learning_runs)
            if args.holdout:
                task_args += ("--holdout",)
            if args.probe:
                task_args += ("--probe",)
            if args.calibration:
                if args.probe or args.holdout:
                    parser.error("--calibration 不能与 --probe 或 --holdout 同用")
                task_args += ("--calibration",)
            if args.calibration_prefix:
                if not args.calibration or args.shard or args.case_id:
                    parser.error("--calibration-prefix 仅用于无分片的用量运行")
                task_args += ("--calibration-prefix", args.calibration_prefix)
            if args.case_id:
                if args.shard:
                    parser.error("--case-id 不能与 --shard 同用")
                task_args += ("--case-id", args.case_id)
        else:
            if args.learning_runs or args.holdout or args.probe or args.case_id or args.calibration or args.calibration_prefix:
                parser.error("学习来源、主评留出、单题探针及用量参数仅用于 compare")
            modes_for_stage["remote"] = [EVALUATION_REMOTE]
            task_args = ("--suite", args.suite)
            if args.timeline:
                if args.shard or args.suite == "smoke":
                    parser.error("--timeline 只能在 history 或 interactive 下替代 --shard")
                task_args += ("--timeline", args.timeline)
            if args.resume_from:
                task_args += ("--resume-from", args.resume_from)
        if args.shard:
            task_args += ("--shard", args.shard)
    elif (args.suite or args.learning_runs or args.shard or args.resume_from or args.probe or args.case_id
          or args.timeline or args.calibration or args.calibration_prefix):
        parser.error("专项参数仅用于第六阶段 remote")
    if args.stage == "06" and args.holdout and args.suite != "compare":
        parser.error("第六阶段 --holdout 只用于 compare")
    if args.stage == "06" and (args.pairs_source or (args.source_run_id and args.mode != "blind")):
        parser.error("第六阶段只在 blind 模式通过 --source-run-id 指定生成来源")
    try:
        dest = location(args.run_id, args.mode, args.stage)
    except ValueError as exc:
        parser.error(str(exc))
    scripts = args.only or modes_for_stage[args.mode]
    if args.holdout and args.stage != "06":
        if args.mode != "remote" or args.only:
            parser.error("--holdout 仅与独立 remote 模式一起使用")
        scripts = ["eval_style_anchor_compare.py" if args.stage == "05" else "eval_style_pairs.py"]
    if args.stage == "03" and args.mode in {"blind", "remote"} and args.pairs_source:
        if args.mode != "blind":
            parser.error("--pairs-source 只用于 blind")
    if set(scripts) - set(modes_for_stage[args.mode]):
        parser.error("指定脚本不属于该模式")
    pairs = None
    if args.mode == "blind":
        try:
            pair_name = (args.pairs_source or "eval_style_pairs") if args.stage == "03" else "eval_style_pairs"
            if args.stage == "05":
                pair_name = "eval_style_anchor_compare"
            if args.stage == "06":
                pair_name = EVALUATION_COMPARE
            pairs = location(args.source_run_id, "remote", args.stage) / Path(pair_name).stem
        except ValueError as exc:
            parser.error(str(exc))
        if not (pairs / "results.jsonl").exists():
            parser.error("缺少远端配对结果")
    try:
        dest.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        parser.error("运行编号目录已存在")
    before = fingerprint()
    version = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    report = [
        f"# {args.stage} · {args.mode} · {args.run_id}",
        f"{version}，Python {sys.version.split()[0]}，SQLite {sqlite3.sqlite_version}，{time.tzname}",
        f"启动前摘要：{before}",
    ]
    codes = []
    arguments: tuple[str, ...] = task_args
    environment = {"ARONA_STYLE_STAGE": args.stage}
    if args.holdout and args.stage == "05":
        environment["ARONA_ANCHOR_COMPARE_SUITE"] = "holdout"
    elif args.holdout and args.stage != "06":
        arguments = ("--holdout",)
    elif args.mode == "blind" and args.stage == "02.5":
        arguments = ("--scores-only",)
    executions = []
    for script in scripts:
        start = time.monotonic()
        folder = Path(script).stem
        if not (ROOT / "scripts" / script).is_file():
            parser.error(f"缺少必测入口 {script}")
        code = run(
            script,
            dest / folder,
            args.mode in {"remote", "blind"},
            pairs_dir=pairs,
            arguments=arguments,
            extra_env=environment,
        )
        line = f"- python scripts/{script}：退出码 {code}，{time.monotonic() - start:.2f}s"
        print(line, flush=True)
        codes.append(code)
        report.append(line)
        executions.append({"script": script, "directory": folder, "code": code, "elapsed_sec": time.monotonic() - start})
    after = fingerprint()
    failed = before != after or any(codes)
    report.extend([f"结束后摘要：{after}", "失败" if failed else "脚本执行完成，模型行为须单独判定。"])
    (dest / "report.md").write_text("\n".join(report) + "\n", encoding="utf8")
    if args.stage == "06":
        (dest / "execution.json").write_text(json.dumps({"run_id": args.run_id, "mode": args.mode, "suite": args.suite,
            "head": version, "unchanged": before == after, "scripts": executions}, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    if args.stage == "06" and before == after and any(codes) and all(code in (0, 2) for code in codes):
        return 2
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
