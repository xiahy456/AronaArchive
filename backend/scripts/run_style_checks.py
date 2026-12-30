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

BASE = ROOT.parent / ".temp/style-learning/02"
MODES = {
    "baseline": ["test_style_baseline_unit.py"],
    "offline": [
        *OFFLINE,
        "test_renderer_disabled.py",
        *sorted(
            p.name
            for pattern in ("test_dialogue_*_unit.py", "test_style_*_unit.py")
            for p in (ROOT / "scripts").glob(pattern)
            if p.name not in OFFLINE
        ),
    ],
    "renderer": ["check_dialogue_renderer.py", "check_style_renderer.py"],
    "portable": ["check_dialogue_portable.py"],
    "remote": [*REMOTE, "eval_style_pairs.py", "eval_style_thought.py", "eval_style_replay.py"],
    "blind": ["eval_style_blind.py"],
}


def location(run_id, mode):
    if not run_id.replace("-", "").replace("_", "").isalnum():
        raise ValueError("非法编号")
    path = BASE / run_id / mode
    if path.resolve() != path:
        raise ValueError("拒绝目录别名")
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--source-run-id", default="")
    parser.add_argument("--only", nargs="+")
    parser.add_argument("--holdout", action="store_true", help="仅生成角色一致性追加样本")
    args = parser.parse_args()
    dest = location(args.run_id, args.mode)
    scripts = args.only or MODES[args.mode]
    if args.holdout:
        if args.mode != "remote" or args.only:
            parser.error("--holdout 仅与独立 remote 模式一起使用")
        scripts = ["eval_style_pairs.py"]
    if set(scripts) - set(MODES[args.mode]):
        parser.error("指定脚本不属于该模式")
    pairs = None
    if args.mode == "blind":
        pairs = location(args.source_run_id, "remote") / "eval_style_pairs"
        if not (pairs / "results.jsonl").exists():
            parser.error("缺少远端配对结果")
    dest.mkdir(parents=True, exist_ok=False)
    before = fingerprint()
    version = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    report = [
        f"# {args.mode} · {args.run_id}",
        f"{version}，Python {sys.version.split()[0]}，SQLite {sqlite3.sqlite_version}，{time.tzname}",
        f"启动前摘要：{before}",
    ]
    failed = False
    for script in scripts:
        start = time.monotonic()
        code = run(
            script,
            dest / Path(script).stem,
            args.mode in {"remote", "blind"},
            pairs_dir=pairs,
            arguments=("--holdout",) if args.holdout else (),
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
