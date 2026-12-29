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

"""仅生成 C：基于已归档的 A 替换第 23 条，沿用相同的输入与参数。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from eval_planner_dialogue import ROOT, base, read

BASELINE = ROOT / "evidence.zip"
REPORT = ROOT.parent / "planner_rule23"
RULE = "23. 输出前先**在 reasoning 中书写最终的输出 JSON 文本**，然后自检 draft 是否符合上述的所有要求。重点检查 draft 是否做到：不重复近期已经说过的话、不编造事实、语言自然、不奉承、对表情包回复自然。最后在 response 中原样复制 reasoning 中的 JSON 文本。"


def baseline(name: str = "run.json") -> dict:
    with ZipFile(BASELINE) as z:
        return json.loads(z.read(name))


def build_spec(old: dict, concurrency: int) -> dict:
    source = old["manifest"]
    a, b = (source["system"][k] for k in "AB")
    lines = [line for line in a.splitlines() if line.startswith("23. ")]
    if len(lines) != 1 or b.splitlines()[-1].replace("responce", "response") != RULE:
        raise ValueError("归档第 23 条与实验设计不符")
    c = a.replace("\n" + lines[0] + "\n", "\n" + RULE + "\n")
    if a == c or "## Thinking Mode Instructions" not in c:
        raise ValueError("C 未正确保留 A 的英文尾段或未替换第 23 条")
    cases = [{**case, "order": "C"} for case in source["cases"]]
    keys = {f"{case['id']}-{v}" for case in cases for v in "AB"}
    if len(cases) != 660 or len(keys) != 1320 or set(old["records"]) != keys:
        raise ValueError("缺少历史样本，禁止重新生成 A/B")
    return {**source, "system": {"C": c}, "cases": cases, "concurrency": concurrency,
            "baseline_sha256": hashlib.sha256(BASELINE.read_bytes()).hexdigest()}


async def sample(out: Path, concurrency: int) -> None:
    spec = build_spec(baseline(), concurrency)
    await collect_variants(out, spec)


async def collect_variants(out: Path, spec: dict) -> None:
    """按清单采集并归档，断点仅在输入、版本和参数完全相同时复用。"""
    variants = sorted(spec["system"])
    if not variants or any(sorted(c["order"]) != variants for c in spec["cases"]):
        raise ValueError("采样顺序与待生成的版本不一致")
    cfg = base.load_config()
    planner = base.PlannerClient(cfg.planner, renderer_enabled=cfg.model.enabled)
    if not planner.enabled or cfg.model.enabled or base.generation(planner) != spec["generation"]:
        raise SystemExit("Planner 参数与归档不符")
    out.mkdir(parents=True, exist_ok=True)
    snapshot = out / "manifest.json"
    if snapshot.exists():
        if read(snapshot) != spec:
            raise SystemExit("输入或参数发生变化，请更换目录")
    elif any(out.iterdir()):
        raise SystemExit("目录已被占用")
    else:
        base.save(snapshot, spec)
    paths = {f"{c['id']}-{v}": out / f"{c['id']}-{v}.json" for c in spec["cases"] for v in variants}
    for _ in range(3):
        await base.collect(out, spec, planner, progress_every=100)
        missing = sum(not path.is_file() for path in paths.values())
        if missing == 0:
            records = {key: read(path) for key, path in paths.items()}
            base.save(out / "run.json", {"manifest": spec, "records": records})
            print(out / "run.json", len(records))
            return
        if missing >= len(paths) // 2:
            break
    raise SystemExit(f"缺少 {missing} 条回复，检查 errors.jsonl 后可续跑")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--concurrency", type=int, default=14, choices=range(1, 25))
    args = parser.parse_args()
    asyncio.run(sample(args.out, args.concurrency))
