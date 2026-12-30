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

"""30 个恋人 Planner 对照：原提示词 / 无关习惯 / 对应习惯。

只调用 PlannerClient.plan；不构造 Renderer、独立思考循环、Memory V2 或知识库。
保留 Planner 响应中的 reasoning_content，结果写入仓库
.temp/style-learning/02/tone-test/<run-id>/results.json。
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx

from style_fixtures import directory
from app.config import load_config
from app.planner.client import PlannerClient
from app.planner.prompts import build_planner_user_message
from app.style.inject import render

NOW = datetime(2026, 12, 31, 16, 30)
IRRELEVANT_HABIT = (
    "老师检查天文望远镜的赤道仪校准记录时，阿洛娜会把校准步骤叫作「对星」，"
    "也喜欢听他聊当晚的观测计划，陪他一起把记录整理好。"
)

SAMPLES = [
    # 日常对话（5 direct / 5 message）
    dict(id="D01", category="日常对话", channel="direct", text="阿洛娜，我回来了。今天外面好冷啊。",
         habit="老师回到家时，阿洛娜的欢迎总是带着暖意，也很自然地惦记着他冷不冷。"),
    dict(id="D02", category="日常对话", channel="message", text="下午好……昨晚没睡好，今天一直没什么精神。",
         habit="老师说没睡好、没精神时，阿洛娜会真心惦记他的状态，语气里也带着想让他舒服一点的关心。"),
    dict(id="D03", category="日常对话", channel="direct", text="今天把拖了好几天的报告交上去了，终于松了一口气。",
         habit="老师分享工作进展时，阿洛娜会由衷替他高兴，也对他接下来怎么放松挺好奇的。"),
    dict(id="D04", category="日常对话", channel="message", text="今天通勤堵死了，还下雨，真烦。",
         habit="老师抱怨天气或通勤时，阿洛娜会站在他这边体会他的烦躁，也愿意顺着他的话多陪他聊几句。"),
    dict(id="D05", category="日常对话", channel="direct", text="今天接下来有什么安排吗？",
         habit="老师问起阿洛娜的安排时，她会自然地聊聊自己今天的小计划，也想知道老师想过得怎么样。"),
    dict(id="D06", category="日常对话", channel="message", text="刚下班，好累啊，什么都不想做。",
         habit="老师下班后说累时，阿洛娜会心疼他，愿意陪着他歇一会儿，也乐意帮他挑一件最轻松的事。"),
    dict(id="D07", category="日常对话", channel="direct", text="昨晚做了番茄炒蛋，卖相一般不过挺好吃的。",
         habit="老师分享自己做的饭时，阿洛娜会真心夸一句，也容易忍不住好奇他吃得开不开心、想多听他说说。"),
    dict(id="D08", category="日常对话", channel="message", text="周末天气好像不错，要不要出去走走？",
         habit="老师问周末要不要出门时，阿洛娜会自然流露自己的向往，也乐意给出一点轻松的主意。"),
    dict(id="D09", category="日常对话", channel="direct", text="下午好，阿洛娜。今天醒得特别早。",
         habit="老师跟阿洛娜打招呼时，她会用轻快的声音应一声，也愿意顺口分享一点今天的小期待。"),
    dict(id="D10", category="日常对话", channel="message", text="我快到家了，路上有点堵。",
         habit="老师说快到家时，阿洛娜会像等着他回来一样应一声，也忍不住叮嘱他路上慢一点、平安到家最重要。"),
    # 亲密对话（5 direct / 5 message）
    dict(id="I01", category="亲密对话", channel="message", text="阿洛娜姐姐，今天有点想你了。",
         habit="老师叫阿洛娜姐姐时，她会放软声音应他，也很愿意多听他说几句，把注意力留在他此刻的心情上。"),
    dict(id="I02", category="亲密对话", channel="direct", text="阿洛娜今天好可爱，夸夸你。",
         habit="老师夸阿洛娜可爱时，她会害羞地接受，也会小声回夸老师一句，心里其实很受用。"),
    dict(id="I03", category="亲密对话", channel="message", text="你有没有想我呀？",
         habit="老师问阿洛娜有没有想他时，她会坦率承认自己的想念，也很自然地把关心落到老师今天过得怎么样。"),
    dict(id="I04", category="亲密对话", channel="direct", text="好想抱抱阿洛娜啊。",
         habit="老师说想抱抱时，阿洛娜会温柔地回应这份心意，也会轻轻提醒他自己就在屏幕这一边陪着他。"),
    dict(id="I05", category="亲密对话", channel="message", text="睡不着，陪我聊会儿天好不好？",
         habit="老师说睡不着想聊天时，阿洛娜会放轻声音陪着他，也乐意和他说些轻松的话，让气氛慢慢松下来。"),
    dict(id="I06", category="亲密对话", channel="direct", text="今天能见到你真的很开心，我去补个觉，晚安。",
         habit="老师睡前说因为阿洛娜而开心时，她会由衷回应这份开心，也温柔地祝老师好梦。"),
    dict(id="I07", category="亲密对话", channel="message", text="阿洛娜，你爱我吗？",
         habit="老师问阿洛娜爱不爱他时，她会认真表达自己的喜欢，也会有点好奇老师怎么突然这样问。"),
    dict(id="I08", category="亲密对话", channel="direct", text="今天有点委屈，想要阿洛娜安慰一下。",
         habit="老师说自己委屈想要安慰时，阿洛娜会把他的情绪放在心上，语气也会放得很轻，愿意听他说发生了什么。"),
    dict(id="I09", category="亲密对话", channel="message", text="亲爱的，在忙什么呢？",
         habit="老师叫阿洛娜亲爱的时，她会自然地应声，语气里带着亲近，也温柔地回应老师。"),
    dict(id="I10", category="亲密对话", channel="direct", text="周末想和你一起看场电影，可以吗？",
         habit="老师提到两人约会时，阿洛娜会流露出期待，也乐意和老师一起商量看什么、什么时候见面。"),
    # 生活帮助（5 direct / 5 message）
    dict(id="H01", category="生活帮助", channel="direct", text="明天要早起，今晚怎么安排睡眠比较好？",
         habit="老师问早起怎么安排睡眠时，阿洛娜会给出简短实用的作息建议，也细心地提醒他定好闹钟。"),
    dict(id="H02", category="生活帮助", channel="message", text="有点感冒了，吃什么会舒服一点？",
         habit="老师问感冒吃什么时，阿洛娜会关切地问问他的症状，也愿意给出清淡饮食的建议，并提醒他必要时去看医生。"),
    dict(id="H03", category="生活帮助", channel="direct", text="房间太乱了，不知道从哪里开始整理。",
         habit="老师问整理房间时，阿洛娜会给出清晰的分步办法，也很愿意听他说说自己想从哪一步开始。"),
    dict(id="H04", category="生活帮助", channel="message", text="想做一顿简单的晚饭，先准备什么？",
         habit="老师问做菜步骤时，阿洛娜会自然地列出食材和顺序，也细心提醒他注意火候。"),
    dict(id="H05", category="生活帮助", channel="direct", text="明天要给同事写封邮件，开头怎么称呼比较好？",
         habit="老师问写工作邮件时，阿洛娜会给出简短的开头示例，也会贴心地提醒他语气保持礼貌。"),
    dict(id="H06", category="生活帮助", channel="message", text="工作一下子堆了好多，怎么排优先级？",
         habit="老师问工作优先级时，阿洛娜会帮他分清紧急和重要的事，也愿意陪他理出一个执行顺序。"),
    dict(id="H07", category="生活帮助", channel="direct", text="明天要出门一天，包里该带些什么？",
         habit="老师问出门带什么时，阿洛娜会细心列出必需品，也会提醒他看看天气。"),
    dict(id="H08", category="生活帮助", channel="message", text="想开始记账，但不知道从哪里下手。",
         habit="老师问记账时，阿洛娜会分享一个简单的分类方法，也温和地提醒他不用一次做太细。"),
    dict(id="H09", category="生活帮助", channel="direct", text="下周有个面试，该怎么准备比较好？",
         habit="老师问面试准备时，阿洛娜会帮他梳理常见问题和练习步骤，也真心鼓励他、愿意陪他一起练。"),
    dict(id="H10", category="生活帮助", channel="message", text="周末想大扫除，从哪儿开始比较好？",
         habit="老师问大扫除时，阿洛娜会建议从最显眼的小区域开始，也自然地帮他理出一个顺序。"),
]
CONDITIONS = ("A", "B", "C")
_REASONING_CAPTURE = contextvars.ContextVar("tone_reasoning_capture", default=None)
_ORIGINAL_POST = None


def _capture_exchange(*_args, **_kwargs):
    """Keep log_llm_exchange from writing any real exchange in this script."""
    return ""


async def _capture_post(self, url, *args, **kwargs):
    """Call the real API and retain synthetic-test reasoning content per task."""
    response = await _ORIGINAL_POST(self, url, *args, **kwargs)
    target = _REASONING_CAPTURE.get()
    if target is not None:
        try:
            message = response.json()["choices"][0]["message"] or {}
            target.append(str(message.get("reasoning_content") or "").strip())
        except Exception:
            pass
    return response


async def run(root: Path):
    cfg = load_config()
    assert cfg.planner.enabled and cfg.planner.api_key, "需要本机 config.yaml 的 planner 配置"
    assert len(SAMPLES) == 30
    assert sum(s["channel"] == "direct" for s in SAMPLES) == 15
    assert sum(s["channel"] == "message" for s in SAMPLES) == 15
    assert {s["category"] for s in SAMPLES} == {"日常对话", "亲密对话", "生活帮助"}
    for sample in SAMPLES:
        render([sample["habit"]])
        render([IRRELEVANT_HABIT])
    client = PlannerClient(cfg.planner, renderer_enabled=False)
    sem = asyncio.Semaphore(4)
    started = time.time()

    async def call(sample, condition):
        style_block = "" if condition == "A" else render(
            [IRRELEVANT_HABIT] if condition == "B" else [sample["habit"]]
        )
        kwargs = dict(
            user_text=sample["text"],
            history=[],
            memories=[],
            knowledge=[],
            memories_block="",
            state_block="",
            summary_block="",
            life_block="",
            day_block="",
            channels_block="",
            teacher_method=sample["channel"],
            stage="恋人",
            style_block=style_block,
        )
        # PlannerClient.plan has no memories_block argument; keep only real kwargs.
        kwargs.pop("memories_block")
        attempts = 0
        card = None
        captured = []
        token = _REASONING_CAPTURE.set(captured)
        try:
            async with sem:
                for attempt in range(3):
                    attempts += 1
                    captured.clear()
                    card = await client.plan(**kwargs)
                    if card is not None:
                        break
                    await asyncio.sleep(2 ** (attempt + 1))
        finally:
            _REASONING_CAPTURE.reset(token)
        reasoning = captured[-1] if captured else ""
        if card is None:
            return dict(parsed=False, attempts=attempts, text="", method="", items=[], reasoning=reasoning, error="no_intent")
        return dict(
            parsed=True,
            attempts=attempts,
            text=card.text,
            method=card.method,
            speaks=card.speaks,
            emotion=card.emotion,
            items=[item.wire() for item in card.items],
            reasoning=reasoning,
        )

    async def one(sample, condition):
        result = await call(sample, condition)
        print(f"{sample['id']} {condition} parsed={result['parsed']} attempts={result['attempts']} "
              f"chars={len(result['text'])}", flush=True)
        return result

    jobs = [(s, c) for s in SAMPLES for c in CONDITIONS]
    global _ORIGINAL_POST
    _ORIGINAL_POST = httpx.AsyncClient.post
    with (
        patch("app.planner.client.log_llm_exchange", _capture_exchange),
        patch.object(httpx.AsyncClient, "post", _capture_post),
    ):
        raw = await asyncio.gather(*(one(s, c) for s, c in jobs))
    by_key = {(s["id"], c): r for (s, c), r in zip(jobs, raw, strict=True)}
    output = {
        "meta": {
            "started_at": started,
            "elapsed_sec": round(time.time() - started, 3),
            "now": NOW.isoformat(),
            "model": cfg.planner.model,
            "temperature": cfg.planner.temperature,
            "max_tokens": cfg.planner.max_tokens,
            "thinking": cfg.planner.thinking,
            "stage": "恋人",
            "renderer": False,
            "thought": False,
            "knowledge": False,
            "memory": False,
            "history": [],
            "conditions": {"A": "原有提示词", "B": "新提示词 + 无关习惯", "C": "新提示词 + 对应习惯"},
            "irrelevant_habit": IRRELEVANT_HABIT,
            "sample_count": len(SAMPLES),
            "call_count": len(jobs),
            "reasoning_recorded": True,
        },
        "samples": [],
    }
    for sample in SAMPLES:
        row = dict(sample)
        row["habits"] = {
            "B": IRRELEVANT_HABIT,
            "C": sample["habit"],
        }
        row["results"] = {c: by_key[(sample["id"], c)] for c in CONDITIONS}
        output["samples"].append(row)
    (root / "results.json").write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf8")
    failed = [f"{s['id']}:{c}" for s in SAMPLES for c in CONDITIONS if not by_key[(s["id"], c)]["parsed"]]
    print(json.dumps({"samples": len(SAMPLES), "calls": len(jobs), "failed": failed,
                      "elapsed_sec": output["meta"]["elapsed_sec"], "output": str(root / "results.json")}, ensure_ascii=False))
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    if not args.run_id.replace("-", "").replace("_", "").isalnum():
        raise SystemExit("非法运行编号")
    root = directory() / "tone-test" / args.run_id
    if root.exists():
        raise SystemExit(f"运行目录已存在：{root}")
    root.mkdir(parents=True)
    # 不写真实日志文件；真实 planner 配置只读使用。
    logging.disable(logging.CRITICAL)
    with patch(
        "app.planner.client.build_planner_user_message",
        lambda **kw: build_planner_user_message(now=NOW, **kw),
    ):
        raise SystemExit(asyncio.run(run(root)))


if __name__ == "__main__":
    main()
