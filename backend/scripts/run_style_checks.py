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


def modes(stage: str) -> dict[str, list[str]]:
    offline = [
        *OFFLINE,
        "test_renderer_disabled.py",
        *sorted(
            p.name
            for pattern in ("test_dialogue_*_unit.py", "test_style_*_unit.py")
            for p in (ROOT / "scripts").glob(pattern)
            if p.name not in OFFLINE
            and not (stage == "02" and p.name == "test_style_client_unit.py")
            and not (stage not in {"03", "04"} and p.name in STAGE03_TESTS)
            and not (stage not in {"03", "04"} and p.name in STAGE04_TESTS)
            and not (stage != "04" and p.name in STAGE04_DRILLS)
        ),
    ]
    remote = [*REMOTE, "eval_style_pairs.py", "eval_style_thought.py", "eval_style_replay.py"]
    if stage in {"02.5", "03"}:
        remote.append("eval_style_thinking.py")
    if stage == "03":
        for name in (
            "eval_style_feedback.py", "eval_style_migration.py", "eval_style_memory_v2.py",
            "eval_style_feedback_compare.py",
        ):
            if (ROOT / "scripts" / name).is_file():
                remote.append(name)
    if stage == "04":
        for name in (
            "eval_style_thinking.py",
            "eval_style_long_term.py",
            "eval_style_long_term_backfill.py",
            "eval_style_long_term_pairs.py",
            "eval_style_long_term_compare.py",
            "eval_style_long_term_publish.py",
            "eval_style_long_term_boundaries.py",
        ):
            if (ROOT / "scripts" / name).is_file():
                remote.append(name)
    return {
        "baseline": ["test_style_baseline_unit.py"],
        "offline": offline,
        "renderer": ["check_dialogue_renderer.py", "check_style_renderer.py"],
        "portable": ["check_dialogue_portable.py"],
        "remote": remote,
        "blind": ["eval_style_blind.py"],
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
    parser.add_argument("--holdout", action="store_true", help="仅生成角色一致性追加样本")
    args = parser.parse_args()
    if args.stage == "04" and args.mode == "blind":
        parser.error("第四阶段使用 build_style_path_review.py --source-run-id <运行编号> 生成明评表")
    modes_for_stage = modes(args.stage)
    try:
        dest = location(args.run_id, args.mode, args.stage)
    except ValueError as exc:
        parser.error(str(exc))
    scripts = args.only or modes_for_stage[args.mode]
    if args.holdout:
        if args.mode != "remote" or args.only:
            parser.error("--holdout 仅与独立 remote 模式一起使用")
        scripts = ["eval_style_pairs.py"]
    if args.stage == "03" and args.mode in {"blind", "remote"} and args.pairs_source:
        if args.mode != "blind":
            parser.error("--pairs-source 只用于 blind")
    if set(scripts) - set(modes_for_stage[args.mode]):
        parser.error("指定脚本不属于该模式")
    pairs = None
    if args.mode == "blind":
        try:
            pair_name = (args.pairs_source or "eval_style_pairs") if args.stage == "03" else "eval_style_pairs"
            pairs = location(args.source_run_id, "remote", args.stage) / pair_name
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
    failed = False
    arguments: tuple[str, ...] = ()
    if args.holdout:
        arguments = ("--holdout",)
    elif args.mode == "blind" and args.stage == "02.5":
        arguments = ("--scores-only",)
    for script in scripts:
        start = time.monotonic()
        code = run(
            script,
            dest / Path(script).stem,
            args.mode in {"remote", "blind"},
            pairs_dir=pairs,
            arguments=arguments,
            extra_env={"ARONA_STYLE_STAGE": args.stage},
        )
        line = f"- python scripts/{script}：退出码 {code}，{time.monotonic() - start:.2f}s"
        print(line, flush=True)
        failed |= bool(code)
        report.append(line)
    after = fingerprint()
    failed |= before != after
    report.extend([f"结束后摘要：{after}", "失败" if failed else "脚本执行完成，模型行为须单独判定。"])
    (dest / "report.md").write_text("\n".join(report) + "\n", encoding="utf8")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
