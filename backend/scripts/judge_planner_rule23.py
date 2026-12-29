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

"""复用历史台词与口语诊断，C 分别与 A、B 做匿名换位评审。"""

from __future__ import annotations

import argparse
import asyncio
import random
from pathlib import Path

from eval_planner_rule23 import base, baseline, build_spec, read
from judge_planner_dialogue import ORAL, RUBRIC, judge_input, oral_jobs, render, run_judge_tasks

SEED = 230029
ORDERS = ("AC", "CA", "BC", "CB")


def validate(run: dict) -> None:
    spec = run["manifest"]
    if spec != build_spec(baseline(), spec["concurrency"]):
        raise ValueError("C 提示词、生成参数或样例与归档不一致")
    keys = {f"{c['id']}-C" for c in spec["cases"]}
    if set(run["records"]) != keys or any(
        r["variant"] != "C" or r["id"] + "-C" != key for key, r in run["records"].items()
    ):
        raise ValueError("缺少 C 回复或存在非 C 样本")


def prepare(run: dict) -> dict:
    validate(run)
    frozen = baseline("judge.json")
    if frozen["rubric"] != RUBRIC or baseline("oral.json")["rubric"] != ORAL:
        raise ValueError("评审量表已改变")
    pairs = {}
    for c in run["manifest"]["cases"]:
        cid = c["id"]
        old = frozen["pairs"][cid]
        if old["user"] != c["user"] or old["expect"] != c["expect"]:
            raise ValueError(f"样本不匹配：{cid}")
        replies = {**old["replies"], "C": render(run["records"][cid + "-C"], c["method"])}
        pairs[cid] = dict(user=c["user"], expect=c["expect"], replies=replies)
    return pairs


def blind_keys() -> dict:
    # 避开上轮独立抽评的那一次采样；在每类中平衡通道和左右次序。
    rng = random.Random(SEED)
    previous = baseline("key.json")
    keys = {}
    for g in range(10):
        orders = ["AC", "CA"] * 5
        rng.shuffle(orders)
        for i, order in enumerate(orders):
            scene = f"N{g*10+i+1:03}"
            prior = previous[scene][0]
            repeat = rng.choice([str(n) for n in range(1, 4) if str(n) != prior[-1]])
            keys[scene] = [prior[:-1] + repeat, order]
    return keys


def blind_sheet(pairs: dict, keys: dict) -> str:
    lines = []
    for scene, (cid, order) in keys.items():
        pair = pairs[cid]
        user = pair["user"]
        history = user.split("【近期对话】\n")[1].split("\n\n【可送达通道】")[0]
        text = user.split("【老师本轮消息】\n")[1].split("\n\n")[0]
        lines.append(f"{scene} {user.splitlines()[0][-5:]} {history} {text}")
        for name, variant in zip("左右", order):
            lines.append(name + " " + (pair["replies"][variant].replace("\n", "／") or "（空）"))
    return "\n".join(lines) + "\n"


async def judge(out: Path, concurrency: int) -> None:
    run = read(out / "run.json")
    pairs = prepare(run)
    keys = blind_keys()
    base.save(out / "key.json", keys)
    (out / "blind.txt").write_text(blind_sheet(pairs, keys), encoding="utf-8")
    jobs = {f"{cid}-{order}": judge_input(pair, order) for cid, pair in pairs.items() for order in ORDERS}
    snapshot = dict(rubric=RUBRIC, params=baseline("judge.json")["params"], pairs=pairs)
    await run_judge_tasks(out, "judge", jobs, snapshot, concurrency, oral=False)
    tasks = oral_jobs(run, variants="C")
    snapshot = dict(rubric=ORAL, params=baseline("oral.json")["params"], tasks=tasks)
    await run_judge_tasks(out, "oral", tasks, snapshot, concurrency, oral=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--concurrency", type=int, default=14, choices=range(1, 25))
    args = parser.parse_args()
    asyncio.run(judge(args.out, args.concurrency))
