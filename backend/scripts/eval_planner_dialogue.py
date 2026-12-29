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

"""固定两版历史提示词，跨通道、跨轮次采样对话，并独立复测先前的 20 题。"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from datetime import datetime, timedelta
from pathlib import Path

import eval_planner_reasoning as base

ROOT = base.BACKEND / "eval" / "planner_dialogue"
SEED = 20261229


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def expanded_cases() -> list[dict]:
    groups = read(ROOT / "cases.json")
    if len(groups) != 10 or any(len(rows) != 10 for rows in groups.values()):
        raise ValueError("需要十类各十个场景")
    cases = []
    for group, (label, rows) in enumerate(groups.items()):
        for index, (clock, text, expect, *context) in enumerate(rows, start=1):
            now = datetime.fromisoformat(f"2026-12-27T{clock}:00")
            number = group * 10 + index
            history = [dict(role=role, content=content, time=(now - timedelta(minutes=2-i)).isoformat())
                       for i, (role, content) in enumerate(zip(["user", "assistant"], context))]
            if len(context) not in (0, 2):
                raise ValueError(text)
            for method in ("direct", "message"):
                cases.append(dict(scene=f"N{number:03}", group=label, input=text, now=now.isoformat(),
                                  history=history, expect=expect, method=method))
    if len({c["input"] for c in cases}) != 100:
        raise ValueError("主样本中有重复输入")
    for old in read(base.CASES):
        cases.append(dict(**old, scene="R" + old["id"], group="旧题复测"))
    return cases


def build_spec(concurrency: int) -> dict:
    snapshot = read(base.CASES.with_name("run.json"))["manifest"]
    cases = expanded_cases()
    rng = random.Random(SEED)
    expanded = []
    for repeat in range(1, 4):
        batch = []
        for case in cases:
            method = case["method"]
            scene = case["scene"]
            order = "AB" if (int(scene[1:]) + repeat + (method == "message")) % 2 == 0 else "BA"
            batch.append({**case, "id": f"{scene}-{method[0]}{repeat}", "repeat": repeat,
                          "order": order, "user": base.user_prompt(case)})
        rng.shuffle(batch)
        expanded.extend(batch)
    return {**snapshot, "concurrency": concurrency, "cases": expanded, "seed": SEED}


async def sample(out: Path, concurrency: int) -> None:
    config = base.load_config()
    planner = base.PlannerClient(config.planner, renderer_enabled=config.model.enabled)
    spec = build_spec(concurrency)
    if not planner.enabled or base.generation(planner) != spec["generation"] or planner.renderer_enabled:
        raise SystemExit("Planner 参数与第一轮不符")
    out.mkdir(exist_ok=True, parents=True)
    path = out / "manifest.json"
    if path.exists():
        if read(path) != spec:
            raise SystemExit("参数或输入已变化，请换目录")
    elif any(out.iterdir()):
        raise SystemExit("目录非空，请换目录")
    else:
        base.save(path, spec)
    print(out, len(spec["cases"]) * 2, flush=True)
    for attempt in range(3):
        await base.collect(out, spec, planner, progress_every=100)
        missing = [c["id"] for c in spec["cases"] for v in "AB" if not (out / f"{c['id']}-{v}.json").exists()]
        if not missing:
            base.archive(out, spec)
            print(out / "run.json")
            return
        if len(missing) > len(spec["cases"]) or attempt == 2:
            raise SystemExit(f"缺少 {len(missing)} 条，请查阅 errors.jsonl")
        print(f"重试 {len(missing)} 条请求失败的记录", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--concurrency", type=int, default=12, choices=range(1, 25))
    args = parser.parse_args()
    asyncio.run(sample(args.out, args.concurrency))
