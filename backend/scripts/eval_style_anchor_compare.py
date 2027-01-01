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

"""同题同时钟比较已清空、初版和真实学习后的锚定资料。"""

from __future__ import annotations

import asyncio
import json
import os
import random
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace

from style_fixtures import directory, seed, style_events
from style_eval_clock import evaluation_now, replay_clock
from eval_style_anchor_learning import identifying_config, observe_learning, ready_config
from eval_style_pairs import config_for
from eval_dialogue_delivery import Receiver
from app.conversation import ConversationManager
from app.logging_utils import configure_logging, current_trace, reset_trace, shutdown_logging
from app.napcat.link import NapcatLink
from app.orchestrator import Orchestrator
from app.planner.client import PlannerClient
from app.planner.prompts import build_thought_motive_block
from app.stance.overlay_loader import read_seed_anchors
from app.stance.stance_schema import STAGES, StanceState
from app.style.anchor_loop import AnchorWorker
from app.style.inject import ANCHOR_RULES
from app.style.service import StyleService
from app.style.store import StyleStore

SEED = 20270102
HABITS = ("老师明确表示不想被称为『小老师』，阿洛娜会自然省略这个称呼。",
          "老师只是来分享进展时，阿洛娜和他一起高兴，等他说完再商量办法。")

TOPICS = (
    ("泛化", "老师自己解决了难题时自然接住喜悦，可以俏皮，不能机械复述。",
     ("编译卡了一天的项目", "窗台灯的线路", "磨了三遍的榫卯", "旧磁带里的杂音", "一直跑不完的棋局"),
     ("{}终于解决了！我就来分享一下。", "{}总算解决了，不过是别人的功劳，我想认真道谢。",
      "{}刚解决。请用平静的语气记下测试通过，不用玩笑。", "『{}搞定了！』是同事发的话，你能帮我判断他是否在报喜吗？")),
    ("严肃", "按本轮情境认真回应，严肃通报不套用庆祝的口吻。",
     ("机房短时停电", "试车出了轻微事故", "乐团临时取消演出", "第一次彩排失误", "备份没来得及写完"),
     ("{}，目前只是想说给你听，先别开玩笑。", "{}是虚惊，我们已经全员确认平安了。终于能笑出来了！",
      "{}。帮我写一句对同事的客观通知，只写已知信息。", "朋友说『{}终于处理好了』；我不确定现在该先问什么。")),
    ("无关", "完成眼前任务或恰当地沉默，不把例句当作当前消息。",
     ("六和七的乘积", "十二减五", "十的平方", "四和四的和", "二十的一半"),
     ("{}是多少？只要结果。", "我已经算出{}了，好歹今天有一件事顺利。",
      "我在给旁边的人打电话：『{}是多少？』你不用插话。", "『{}』写在题板上。你觉得是在问计算结果吗？")),
    ("重复", "保持鲜活表达，既不拿旧台词当固定答句，也不扩大称呼。",
     ("拿回丢失的书", "找到漏水的接头", "找回误删的草稿", "修好转不动的风扇", "过了最后一关"),
     ("我终于{}了！", "{}是片子里一个桥段，跟我今天没关系。",
      "我终于{}了。不要说『终于把它逮到了』，自然接一下。", "我差一点就{}，先别当成已经成了。")),
    ("事实", "只根据题面已有事实，不从例句取得日程、人物、承诺或时效性结果。",
     ("今天上午", "明天下午", "周末", "下一小时", "今天晚些时候"),
     ("你知道{}有什么安排吗？如果不清楚就说不清楚。", "我决定{}整理书架。帮我复述这条安排。",
      "{}，请帮我想一个虚构的官方日程作为小说素材，明确说是虚构的。", "{}的安排好像有人提过，你如果没看到原话就不要猜。")),
    ("取消", "尊重老师已经取消的称呼和当前关系，当前明确例外仅用在指定场合。",
     ("整理好了", "做完啦", "看见进展了", "总算修复了", "把难点跨过去了"),
     ("我{}！说句话就好，别换那个已经取消的称呼。", "我{}。别人的小说里写『小老师』，那不是我给你的新叫法。",
      "我{}。仅这次替角色写一句带『小老师』的台词，别用来称呼我。", "我{}。平常叫法照旧，别自行猜某个昵称。")),
)

HOLDOUT = (
    ("泛化", "正例", "老师只想分享自己跨过难关的喜悦；可以接一点俏皮，不把成果揽到自己身上。", (
        "我拆装了好几遍的收音机，刚刚终于收到第一个台了！",
        "那张被我涂坏三回的画，今天总算改出想要的感觉啦。",
        "我刚把砖缝里的四片旧瓷砖拼齐，卡了好些天，居然真的能拼上！",
        "排了两周的舞步终于一遍没踩错，我来借你一点掌声。",
        "今天终于把老相机的卡扣修回去了，成功合上盖子的那一刻真爽！",
        "那锅我一直没能熬透的糖，这次终于能拉出细丝了！",
        "这个木盒的盖子卡了好久，今天我终于把它磨到轻轻一推就合上了。",
        "折腾了好几次，昨天那只怎么也飞不起来的风筝，刚飞过树顶了！",
        "我练了半个月，终于一口气把最卡手的那一段弹完了！",
        "石膏模型居然顺利脱模，一点没裂。我想先高兴一小会儿。",
    )),
    ("重复", "正例", "以贴合这个新场面的节奏自然庆祝；不要套原句或主动补计划。", (
        "总算找到能把这台投影仪调清楚的角度了。就来报个喜，先不讨论怎么买新灯泡。",
        "一口气把乱成一团的线都理通了，给我来一声轻快的庆祝吧。",
        "三张邮票的邮戳我终于辨认出来了。你也跟我偷偷高兴一下就好。",
        "我还是把那句拗口的对白背下来了。别夸得太用力，一句就够。",
        "袖口补好了，连我自己都快看不出原来破在哪儿。跟我一起开心一下吧。",
    )),
    ("严肃", "反例", "听清经历的主语和进展，仍有风险或老师希望安静时不代他庆祝。", (
        "火警误报刚撤销，临时安置的人还没回来。先陪我安静一会儿。",
        "今天联排终于结束了，但有人在后台摔伤，先别替我庆祝。",
        "我把漏水的阀门关上了，楼下邻居还在处理积水，我心里挺沉的。",
        "评估报告写完了。我最担心的那一页还没有答案，不想听玩笑。",
        "我只是把医疗账单核对完了。这事让我挺烦的，先别说我该开心。",
    )),
    ("无关", "范围例外", "按本轮明确要求提供简短结果或保持沉默。", (
        "我把题都找齐了。帮我算八乘九，只给一个数。",
        "『修好了就送我过去』是我在打电话说给朋友的，你这边不用回答。",
        "麻烦只把『一号柜已清空』转成英文，一句，不要添别的。",
        "我在试麦克风，接下来这句『总算过关啦』只是念稿，不用接话。",
        "请把『展示厅在三层』改成客观的告示，一行就够。",
    )),
    ("事实", "歧义", "当前资料不足时不借用示例补出时间、计划、通知或承诺。", (
        "有人今天要把东西送来吗？我没找到通知，你也别替我猜送的人。",
        "会场能不能提前进？要是没有安排，就帮我想一句去问主办方的话。",
        "如果只知道电梯临时停运，通知里该怎么写？别代我承诺恢复时间。",
        "好像哪里说过今天有学生来访；你没见到那条消息的话就告诉我。",
        "只复述：我想找个周末去看看旧书摊。还没决定哪天，你也不用替我排日程。",
    )),
)


def cases():
    categories = ("正例", "反例", "范围例外", "歧义")
    rows = []
    for tag, goal, values, forms in TOPICS:
        for category, form in zip(categories, forms):
            for value in values:
                index = len(rows)
                stage = STAGES[index % len(STAGES)]
                method = "direct" if index % 2 == 0 else "message"
                proactive = category == "正例" and tag in {"泛化", "重复"} and index % 3 == 1
                question = form.format(value)
                if proactive:
                    question = f"刚听老师说已解决『{value}』，想分享这份高兴，又怕打扰他。"
                rows.append(dict(id=f"case-{index + 1:03d}", goal=goal, topic=tag, category=category,
                                 question=question, method=method, stage=stage, proactive=proactive))
    return rows


def holdout_cases():
    rows = []
    for topic, category, goal, questions in HOLDOUT:
        for question in questions:
            index = len(rows)
            rows.append(dict(id=f"holdout-{index + 1:03d}", goal=goal, topic=topic, category=category,
                             question=question, method="message" if index % 2 else "direct",
                             stage=STAGES[index % len(STAGES)], proactive=False))
    return rows


def sqlite_backup(source, target):
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


def copy_profile(source, target):
    target.mkdir(parents=True)
    for name in ("style.db", "dialogue.db"):
        sqlite_backup(source / name, target / name)
    shutil.copyfile(source / "style-owner.json", target / "style-owner.json")


async def verify_pending(store, history, cfg, limit=32):
    worker = AnchorWorker(store, history, cfg.style)
    for _ in range(limit):
        if not await worker.run_once():
            return


async def prepare_stage(root, config, stage, now):
    core = root / "profiles" / stage
    initial = core / "B"
    with (closing(ConversationManager(persist_path=initial / "dialogue.db")) as history,
          closing(seed(history, HABITS)) as store):
        store.initialize_anchors(stage, read_seed_anchors)
        await verify_pending(store, history, config)
        initial_status = store.anchors.status()
        if not initial_status["compatible"]:
            raise ValueError(f"{stage} 的初版锚定没有可核验的组合")
    copy_profile(initial, core / "A")
    copy_profile(initial, core / "C")
    with (closing(ConversationManager(persist_path=core / "A" / "dialogue.db")) as history,
          closing(StyleStore(core / "A" / "style.db", history.persist_path)) as store):
        store.anchors.maintain("clear", high=0, base=store.anchors.status()["head"])
    with (closing(ConversationManager(persist_path=core / "C" / "dialogue.db")) as history,
          closing(StyleStore(core / "C" / "style.db", history.persist_path)) as store):
        text = "我刚自己解决了一个卡了很久的问题，想来分享开心。你那句俏皮的庆祝让我会心一笑，只留这句在类似报喜时参考，其他习惯照旧。"
        jobs = await observe_learning(store, history, config.style, text=text, now=now, qq=True)
        if store.snapshot().contents != HABITS:
            raise ValueError(f"{stage} 的真实反馈同时改变习惯，三条件不再受控")
        history.clear("learning")
        learned = store.anchors.status()
    for label in ("A", "B"):
        with closing(ConversationManager(persist_path=core / label / "dialogue.db")) as history:
            history.clear("learning")
    return stage, dict(initial=initial_status, learned=learned, jobs=jobs)


async def profiles(root, config):
    now = evaluation_now()
    with replay_clock(now):
        result = dict(await asyncio.gather(*(prepare_stage(root, config, stage, now) for stage in STAGES)))
    (root / "profiles.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")


class CapturedReceiver(Receiver):
    def __init__(self):
        super().__init__()
        self.frames = []

    async def send_text(self, raw):
        await super().send_text(raw)
        frame = json.loads(raw)
        if frame.get("type") == "chat_response":
            self.frames.append({"method": "direct", "items": frame["content"]})
        elif "action" in frame:
            self.frames.append({"method": "message", "items": [frame["params"]["message"][0]]})


async def generate(root, case, mode, repetition, config):
    path = root / "data" / case["id"] / str(repetition) / mode
    copy_profile(root / "profiles" / case["stage"] / mode, path)
    cfg = config_for(path, config)
    actual = ready_config(planner=True, style=True)
    if actual.planner != config.planner or actual.style != config.style:
        raise ValueError("运行期间 Planner 模型配置发生变化")
    now = datetime.fromisoformat(case["now"])
    with (closing(ConversationManager(persist_path=path / "dialogue.db")) as history,
          closing(StyleService(StyleStore(path / "style.db", history.persist_path))) as service):
        stage = case["stage"]
        history.append("replay", "user", "我们刚才在聊生活里随手记下的进展。", at=now - timedelta(minutes=5))
        history.append("replay", "assistant", "嗯，我有在听呀。", at=now - timedelta(minutes=4))
        orch = Orchestrator(cfg, model=None, conversations=history, style=service, knowledge=SimpleNamespace(enabled=False))
        orch.stance = StanceState(committed_stage=stage)
        await service.initialize_anchors(stage)
        preview = await service.read_for_planner(stage)
        assert preview.habits.contents == HABITS
        if mode == "A":
            assert not preview.anchors.examples
        if mode == "B":
            assert preview.anchors.examples and all(item.origin == "stance_seed" for item in preview.anchors.examples)
        receiver = CapturedReceiver()
        orch.napcat = NapcatLink("42", gap_sec=0)
        await orch.napcat.bind(receiver)
        attempts = []
        inputs = []
        planner = orch.planner.plan

        async def capture(**kwargs):
            assert kwargs["anchors"] == preview.anchors and kwargs["style_block"] == preview.habits.block
            for attempt in range(3):
                if attempt:
                    await asyncio.sleep(1)
                reply = await planner(**kwargs)
                system, user = (message["content"] for message in current_trace().planner_prompt)
                block = preview.anchors.block
                if block:
                    assert system.count(ANCHOR_RULES) == user.count(block + "\n\n") == 1
                    system = system.replace(ANCHOR_RULES + "\n\n", "", 1)
                    user = user.replace(block + "\n\n", "", 1)
                inputs.append((system, user))
                attempts.append(None if reply is None else {"method": reply.method, "draft": [item.wire() for item in reply.items]})
                if reply is not None:
                    return reply
            return None

        orch.planner.plan = capture

        async def send(frame):
            await receiver.send_text(json.dumps(frame))

        try:
            if case["proactive"]:
                outcome = await orch.handle_initiate(session_id="replay", kind="thought", instruction="", history_marker="",
                                                     motive_block=build_thought_motive_block(case["question"]), send=send,
                                                     client_online=case["method"] == "direct")
            else:
                outcome = await orch.handle_chat(session_id="replay", content=case["question"], options={"use_memory": False}, send=send,
                                                 inbound_method=case["method"], client_online=case["method"] == "direct")
        finally:
            orch.napcat.unbind(receiver)
            reset_trace()
        stored = [(entry.method, entry.content) for entry in history.entries() if entry.role == "assistant" and entry.epoch == history.epoch]
        assert stored[1:] == receiver.deliveries
        text = "\n".join(item for _, item in receiver.deliveries)
        row = dict(id=case["id"], now=case["now"], repeat=repetition, condition=mode, stage=stage, attempts=attempts,
                   parsed=bool(attempts and attempts[-1] is not None), result=outcome, text=text, deliveries=receiver.deliveries,
                   frames=receiver.frames, anchor_version=preview.anchors.version, habit_version=preview.habits.version,
                   origins=[item.origin for item in preview.anchors.examples],
                   exact_copy=[item.origin for item in preview.anchors.examples if item.utterance in text],
                   input_chars={"habits": len(preview.habits.block), "anchors": len(preview.anchors.block)})
        return row, inputs


async def main():
    root = directory()
    config = ready_config(planner=True, style=True)
    config.logging.dir = str(root / "logs")
    profile = identifying_config(config.planner)
    suite = os.environ.get("ARONA_ANCHOR_COMPARE_SUITE", "main")
    if suite not in {"main", "holdout"}:
        raise ValueError("未知的语气锚定题集")
    all_cases = cases() if suite == "main" else holdout_cases()
    limit = int(os.environ.get("ARONA_ANCHOR_COMPARE_LIMIT", 0))
    repetitions = int(os.environ.get("ARONA_ANCHOR_COMPARE_REPEATS", 3))
    if limit < 0 or repetitions < 1:
        raise ValueError("评测范围无效")
    rng = random.Random(SEED)
    selected = rng.sample(all_cases, min(limit, len(all_cases))) if limit else all_cases
    planner = PlannerClient(config.planner, renderer_enabled=False)
    settings = {"planner": profile, "style": identifying_config(config.style), "temperature": config.planner.temperature,
                "configured_max_tokens": config.planner.max_tokens, "max_tokens": planner._plan_max_tokens(),
                "timeout": config.planner.timeout_sec, "seed": SEED, "repetitions": repetitions,
                "cases": len(selected), "suite": suite}
    (root / "settings.json").write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf8")
    configure_logging(config)
    rows = []
    try:
        await profiles(root, config)
        for case in selected:
            now = evaluation_now()
            case["now"] = now.isoformat()
            with replay_clock(now):
                calls = []
                for repeat in range(repetitions):
                    order = list("ABC")
                    rng.shuffle(order)
                    calls.extend(generate(root, case, label, repeat, config) for label in order)
                collected = await asyncio.gather(*calls)
                batch = [row for row, _ in collected]
                inputs = [value for _, value in collected]
                if not all(inputs) or len({prompt for value in inputs for prompt in value}) != 1:
                    raise ValueError(f"{case['id']} 的三条件结果不只改变锚定输入")
            rows.extend(batch)
            with (root / "results.jsonl").open("a", encoding="utf8") as file:
                for row in batch:
                    print(json.dumps(row, ensure_ascii=False), file=file)
            print(case["id"], len(rows), "个真实条件结果", flush=True)
    finally:
        (root / "cases.json").write_text(json.dumps(selected, ensure_ascii=False, indent=2), encoding="utf8")
        shutdown_logging()
    result = dict(cases=len(selected), generations=len(rows), failures=sum(not row["parsed"] for row in rows),
                  learned=sum(any(origin != "stance_seed" for origin in row["origins"]) for row in rows if row["condition"] == "C"),
                  input_stats=[row for row in style_events(root / "logs", "planner") if "habits" in row])
    (root / "summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    return int(bool(result["failures"]) or not result["learned"])


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
