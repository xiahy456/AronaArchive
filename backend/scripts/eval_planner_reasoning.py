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

"""配对评测 Planner 的两份尾部提示词，保留服务端原始推理和回答。"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.channel import format_channels
from app.config import load_config
from app.emoji_catalog import emoji_catalog
from app.emotions import EMOTION_WHITELIST
from app.planner.client import PlannerClient
from app.planner.prompts import build_planner_user_message, select_planner_system
from app.stance.stance_schema import STAGE_LOVER

CASES = BACKEND / "eval" / "planner_reasoning" / "cases.json"
OUTPUT_B = """# 最终输出
reasoning 与 responce 都需要是简体中文。
最终 responce 输出一个 JSON 文本，格式如下：
JSON：{"draft": [{"text": "..."}, ...], "method": "direct" | "message"}

"""
RULE_B_BODY = """输出前先**在 reasoning 中书写最终的输出 JSON 文本**，然后自检 draft 是否符合上述的所有要求。重点检查 draft 是否做到：不重复近期已经说过的话、不编造事实、语言自然、不奉承、对表情包回复自然。最后在 responce 中原样复制 reasoning 中的 JSON 文本。
"""


def system_prompts(renderer_enabled: bool) -> dict[str, str]:
    a = select_planner_system(renderer_enabled=renderer_enabled, stage=STAGE_LOVER)
    heading = "# 硬性约束\n"
    final_heading = "\n# 最终输出"
    if (
        a.count(heading) != 1
        or a.count(final_heading) != 1
        or "## Thinking Mode Instructions" not in a
    ):
        raise ValueError("项目中的 A 版提示词结构已变，请先核对两版差异")
    prefix, rules = a.split(heading, 1)
    constraints, _ = rules.split(final_heading, 1)
    matches = list(re.finditer(r"(?m)^(\d+)\. ", constraints))
    if not matches:
        raise ValueError("项目中的 A 版提示词缺少编号约束，请先核对两版差异")
    last = matches[-1]
    common = constraints[: last.start()].rstrip()
    rule = f"{last.group(1)}. {RULE_B_BODY}"
    return {"A": a, "B": prefix + OUTPUT_B + heading + common + "\n" + rule}


def user_prompt(case: dict) -> str:
    method = case["method"]
    return build_planner_user_message(
        user_text=case["input"], now=datetime.fromisoformat(case["now"]),
        history=[{"method": method, **m} for m in case.get("history", [])],
        memories=[], knowledge=[], teacher_method=method,
        channels_block=format_channels(client_online=method == "direct", qq_connected=True),
    )


def generation(planner: PlannerClient) -> dict:
    return {
        "model": planner.config.model, "temperature": planner.config.temperature,
        "max_tokens": planner._plan_max_tokens(), "thinking": planner._thinking_body(),
        "response_format": {"type": "json_object"},
    }


def manifest(planner: PlannerClient, concurrency: int) -> dict:
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    if [c["id"] for c in cases] != [f"{n:02d}" for n in range(1, 21)]:
        raise ValueError("需要编号 01 至 20 的独立样例")
    for i, c in enumerate(cases):
        if c["method"] not in ("direct", "message") or not c["input"].strip():
            raise ValueError(f"样例 {c['id']} 的通道或输入无效")
        c["user"] = user_prompt(c)
        c["order"] = "AB" if i % 2 == 0 else "BA"
    return {
        "stage": STAGE_LOVER, "renderer_enabled": planner.renderer_enabled,
        "memory": False, "knowledge": False, "concurrency": concurrency,
        "timeout_sec": max(120, planner.config.timeout_sec),
        "generation": generation(planner),
        "emotions": {
            "direct": sorted(EMOTION_WHITELIST),
            "message": {s.emoji_id: s.description for s in emoji_catalog()},
        },
        "system": system_prompts(planner.renderer_enabled), "cases": cases,
    }


def save(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def archive(out: Path, spec: dict) -> None:
    """保留分条断点文件，另生成一份可以独立复核的报告附件。"""
    records = {}
    for case in spec["cases"]:
        for variant in "AB":
            key = f"{case['id']}-{variant}"
            records[key] = json.loads((out / f"{key}.json").read_text(encoding="utf-8"))
    save(out / "run.json", {"manifest": spec, "records": records})


async def collect(out: Path, spec: dict, planner: PlannerClient, *, progress_every: int = 1) -> None:
    """不经过 Planner 的容错解析、通道修正或兜底，保留空字符串和 null。"""
    url = planner.config.base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {planner.config.api_key}"}
    slots = asyncio.Semaphore(spec["concurrency"])
    completed = 0

    async def pair(case: dict) -> None:
        nonlocal completed
        async with slots:
            for variant in case["order"]:
                target = out / f"{case['id']}-{variant}.json"
                if target.exists():
                    continue
                payload = {**spec["generation"], "messages": [
                    {"role": "system", "content": spec["system"][variant]},
                    {"role": "user", "content": case["user"]},
                ]}
                started = datetime.now().astimezone().isoformat(timespec="milliseconds")
                t0 = time.perf_counter()
                try:
                    response = await client.post(url, json=payload)
                    elapsed = round(time.perf_counter() - t0, 3)
                    response.raise_for_status()
                    data = response.json()
                    choice = data["choices"][0]
                    message = choice["message"]
                    if not isinstance(message, dict):
                        raise ValueError("message 不是对象")
                except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
                    # 不把请求头、URL、服务商错误正文或配置写入产物。
                    error = type(exc).__name__
                    if isinstance(exc, httpx.HTTPStatusError):
                        error += f" {exc.response.status_code}"
                    with (out / "errors.jsonl").open("a", encoding="utf-8") as f:
                        f.write(json.dumps([started, target.stem, error]) + "\n")
                    print(target.stem, error, flush=True)
                    continue
                save(target, {
                    "id": case["id"], "variant": variant, "started_at": started,
                    "latency_sec": elapsed, "model": data.get("model"),
                    "finish_reason": choice.get("finish_reason"), "usage": data.get("usage"),
                    "reasoning_content": message.get("reasoning_content"),
                    "content": message.get("content"),
                })
                completed += 1
                if completed % progress_every == 0:
                    print(completed, target.stem, choice.get("finish_reason"), elapsed, flush=True)

    async with httpx.AsyncClient(timeout=spec["timeout_sec"], headers=headers) as client:
        await asyncio.gather(*(pair(case) for case in spec["cases"]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, help="新目录，或以相同参数续跑未完成的样本")
    parser.add_argument("--replay", type=Path, help="用 run.json 中已冻结的两版提示词和样例重新调用 API")
    parser.add_argument("--concurrency", type=int, default=4, help="并行场景数，场景内依次调用")
    args = parser.parse_args()
    if args.concurrency < 1:
        parser.error("并发数至少为 1")
    config = load_config(BACKEND / "config.yaml")
    planner = PlannerClient(config.planner, renderer_enabled=config.model.enabled)
    if not planner.enabled or not config.planner.thinking:
        parser.error("需要已配置 API 且启用 thinking 的 Planner")
    if args.replay:
        spec = json.loads(args.replay.read_text(encoding="utf-8"))["manifest"]
        spec["concurrency"] = args.concurrency
        # 服务、鉴权和生成参数均由本机配置决定，归档只用于还原实验输入。
        if spec["generation"] != generation(planner) or spec["renderer_enabled"] != planner.renderer_enabled:
            parser.error("当前 Planner 参数与归档不一致，请核对配置")
    else:
        spec = manifest(planner, args.concurrency)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = args.out_dir or BACKEND / "eval" / "results" / f"planner_reasoning_{stamp}"
    out.mkdir(parents=True, exist_ok=True)
    snapshot = out / "manifest.json"
    if snapshot.is_file():
        if json.loads(snapshot.read_text(encoding="utf-8")) != spec:
            parser.error("已有请求与本次参数、提示词或样例不一致，请更换目录")
    elif any(out.iterdir()):
        parser.error("非空目录缺少 manifest.json，请更换目录")
    else:
        save(snapshot, spec)
    print(out, flush=True)
    asyncio.run(collect(out, spec, planner))
    missing = [f"{c['id']}-{v}" for c in spec["cases"] for v in "AB"
               if not (out / f"{c['id']}-{v}.json").exists()]
    if missing:
        raise SystemExit(f"缺少 {missing}，可用 --out-dir 指向原目录续跑")
    archive(out, spec)
    print(out / "run.json")


if __name__ == "__main__":
    main()
