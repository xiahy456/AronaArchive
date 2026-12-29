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

"""D/E 同批比较，另分别与历史 C 换位评阅。只对 D/E 做新的单条诊断。"""

from __future__ import annotations

import argparse
import asyncio
import random
from pathlib import Path

from eval_planner_de import archived, build_spec
from eval_planner_dialogue import base, read
from judge_planner_dialogue import ORAL, RUBRIC, judge_input, oral_jobs, render, run_judge_tasks
from judge_planner_rule23 import blind_sheet

MATCHES = ("DE", "CD", "CE")
ORDERS = tuple(order for match in MATCHES for order in (match, match[::-1]))


def prepare(run: dict, *, partial: bool = False) -> dict:
    spec = run["manifest"]
    if spec != build_spec(spec["concurrency"]):
        raise ValueError("实验输入与历史对照不匹配")
    old = archived("judge.json")
    if old["rubric"] != RUBRIC or archived("oral.json")["rubric"] != ORAL:
        raise ValueError("请核对评审量表")
    if not partial and len(run["records"]) != 1320:
        raise ValueError("需要 660 组 D/E 回复")
    pairs = {}
    for case in spec["cases"]:
        cid = case["id"]
        if partial and not all(f"{cid}-{v}" in run["records"] for v in "DE"):
            continue
        frozen = old["pairs"][cid]
        if (case["user"], case["expect"]) != (frozen["user"], frozen["expect"]):
            raise ValueError(f"场景 {cid} 与历史 C 不同")
        replies = {"C": frozen["replies"]["C"]}
        for v in "DE":
            record = run["records"][f"{cid}-{v}"]
            if (record["id"], record["variant"]) != (cid, v):
                raise ValueError(f"样本标签不匹配：{cid}-{v}")
            replies[v] = render(record, case["method"])
        pairs[cid] = dict(user=case["user"], expect=case["expect"], replies=replies)
    return pairs


def blind_keys() -> dict:
    rng = random.Random(202612295)
    keys = {}
    for g in range(10):
        methods = list("dddddmmmmm")
        orders = ["DE", "ED"] * 5
        rng.shuffle(methods)
        rng.shuffle(orders)
        for i, (method, order) in enumerate(zip(methods, orders), 1):
            scene = f"N{g*10+i:03}"
            keys[scene] = [f"{scene}-{method}{rng.randint(1, 3)}", order]
    return keys


async def first_batch(out: Path, concurrency: int) -> None:
    """生成阶段可提前评审已落盘的配对。最终合并时逐项核对输入。"""
    spec = read(out / "manifest.json")
    paths = [out / f"{c['id']}-{v}.json" for c in spec["cases"] for v in "DE"]
    partial = {"manifest": spec, "records": {p.stem: read(p) for p in paths if p.is_file()}}
    pairs = prepare(partial, partial=True)
    jobs = {f"{cid}-{order}": judge_input(pair, order) for cid, pair in pairs.items() for order in ORDERS}
    snapshot = dict(rubric=RUBRIC, params=archived("judge.json")["params"], pairs=pairs)
    print("先行评审", len(pairs), "组", flush=True)
    await run_judge_tasks(out, "initial", jobs, snapshot, concurrency, oral=False)


def reuse_initial(out: Path, snapshot: dict) -> None:
    src = out / "initial"
    if not (src / "snapshot.json").is_file():
        return
    early = read(src / "snapshot.json")
    if early["rubric"] != snapshot["rubric"] or early["params"] != snapshot["params"]:
        raise ValueError("先行评审量表或参数不一致")
    dst = out / "judge"
    dst.mkdir(exist_ok=True)
    for cid, pair in early["pairs"].items():
        if pair != snapshot["pairs"][cid]:
            raise ValueError("先行评审的候选台词已改变：" + cid)
        for order in ORDERS:
            name = f"{cid}-{order}.json"
            if (src / name).exists() and not (dst / name).exists():
                base.save(dst / name, read(src / name))
    if (src / "errors.jsonl").exists() and not (dst / "errors.jsonl").exists():
        (dst / "errors.jsonl").write_bytes((src / "errors.jsonl").read_bytes())


async def judge(out: Path, concurrency: int) -> None:
    run = read(out / "run.json")
    pairs = prepare(run)
    keys = blind_keys()
    base.save(out / "key.json", keys)
    (out / "blind.txt").write_text(blind_sheet(pairs, keys), encoding="utf-8")
    jobs = {f"{cid}-{order}": judge_input(pair, order) for cid, pair in pairs.items() for order in ORDERS}
    snapshot = dict(rubric=RUBRIC, params=archived("judge.json")["params"], pairs=pairs)
    reuse_initial(out, snapshot)
    await run_judge_tasks(out, "judge", jobs, snapshot, concurrency, oral=False)
    tasks = oral_jobs(run, "DE")
    snapshot = dict(rubric=ORAL, params=archived("oral.json")["params"], tasks=tasks)
    await run_judge_tasks(out, "oral", tasks, snapshot, concurrency, oral=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--initial", action="store_true", help="可选：在生成期间先评审已完成的配对，结束后再运行完整评审")
    parser.add_argument("--concurrency", type=int, default=20, choices=range(1, 25))
    args = parser.parse_args()
    asyncio.run((first_batch if args.initial else judge)(args.out, args.concurrency))
