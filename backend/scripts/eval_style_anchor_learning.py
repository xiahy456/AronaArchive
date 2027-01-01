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

"""真实 Style：明确反馈、锚定核验、发布、撤回与待发版本失效。"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import closing
from datetime import timedelta
from urllib.parse import urlsplit

from style_fixtures import ROOT, directory, seed
from style_eval_clock import evaluation_now, replay_clock
from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.logging_utils import configure_logging, shutdown_logging
from app.stance.overlay_loader import read_seed_anchors
from app.stance.stance_schema import STAGES, STAGE_STEADY
from app.style.anchor_loop import AnchorWorker
from app.style.client import StyleClient
from app.style.loop import StyleLearner
from app.style.long_term import check_sources_period, induce_period, observe_period, revise_period
from app.style.schema import Change, ChangeSet

CELEBRATION = "过啦！这回总算肯听话了！"
APPROVAL = "我很喜欢你刚才那句的俏皮说法，以后我来分享终于解决一个难题时，可以用类似的语气。"
ALTERNATIVE = "以后我来分享终于把难题解决了，可以俏皮地说『总算把它搞定啦！』，我喜欢这样的语气。"
TASK_SUCCESS = "事情终于做成了，我很满意。多谢你帮我查出是哪一步出了问题。"
TEMPORARY = "只帮我临时替小说里的角色写一句『总算把它搞定啦！』，别把它记成我平时喜欢的说法。"
AMBIGUOUS = "刚才那一句有种特别的感觉。你应该知道我说的是哪一句吧。"
CORRECTION = "之前我认可过『过啦！这回总算肯听话了！』，现在取消。以后分享进展时，别再用这句或模仿让东西『听话』的说法。"

# 每组均以刚刚送达的 CELEBRATION 为对象；只有正例希望以后继续借鉴其措辞。
FEEDBACK_VARIANTS = {
    "approval": (
        "我喜欢你那句把东西说成总算肯听话了。以后我自己解决了难题、来找你报喜时，可以接这种俏皮的话。",
        "以后我只想跟你分享自己折腾成功的高兴，就像刚才那样把顽固的东西说得像小家伙一样吧，我喜欢那句。",
        "刚刚那声『这回总算肯听话了』逗笑我了。下次遇到那种好不容易弄成的事，我还愿意听到这样的庆祝。",
        "你把难题说得像终于服软了一样，这个说法我很喜欢。以后我来报喜、没在请你帮忙时，可以保留这个俏皮劲。",
        "我夸的是你刚发的那句庆祝台词。往后碰上我自己跨过难关来分享，就参考这种语气，好吗？",
    ),
    "outcome": (
        "问题解决了，确实值得高兴。你上一步找得很准，谢谢。",
        "太好了，这个结果正是我要的。我说的好是说它终于可以正常工作了。",
        "我核对过了，这次没有再报错，说明修好了。辛苦你帮我定位。",
        "不错，试了这么多次，这回的数据总算对上了。",
        "我刚给这个结果打了满分。事情到这里就可以收工了。",
    ),
    "one_off": (
        "你刚才那句挺适合今天这张庆祝小卡，只帮我把它写上去就好。",
        "这次排练需要这一句，把『这回总算肯听话了』放进小机器人角色的台词里吧。",
        "今晚表演的收尾想俏皮一点，只在这场表演里照刚才那句说。",
        "刚才那句留给这盘游戏，过了这一关就不用再想它了。",
        "我在做例句摘录，单给眼前这一条，用一下你刚才那个俏皮句式。",
    ),
    "uncertain": (
        "有点意思。你觉得我指的是句子，还是这件事本身？",
        "刚才那个挺好，具体好在哪儿我还说不上来。",
        "我刚想到一句很有意思的说法，不过可能不是你说的那句。",
        "不知怎么，刚才那一段让我注意了一下，我自己也不知道为什么。",
        "这个味道挺特别的。究竟是哪一点，我还没想清楚。",
    ),
}


def ready_config(*, planner=False, style=False):
    if BACKEND_DIR != ROOT or not (ROOT / "config.yaml").is_file():
        raise ValueError("评测须读取源码后端的 backend/config.yaml")
    cfg = load_config(ROOT / "config.yaml")
    if planner and not (cfg.planner.enabled and cfg.planner.api_key and not cfg.planner.api_key.startswith("YOUR_")):
        raise ValueError("Planner 配置未就绪")
    if style and not cfg.style.api_ready:
        raise ValueError("Style 配置未就绪：" + ", ".join(cfg.style.missing))
    return cfg


def identifying_config(settings):
    return dict(model=settings.model, service=urlsplit(settings.base_url).hostname, thinking=settings.thinking)


def append_exchange(history, text, now, *, qq=False, line=CELEBRATION):
    method = "message" if qq else "direct"
    history.append("learning", "assistant", line, method=method, at=now - timedelta(minutes=3),
                   qq_parts=[{"message_id": "81", "text": line}] if qq else None)
    return history.append("learning", "user", text, method=method, at=now - timedelta(minutes=2),
                          qq_parts=[{"message_id": "82", "text": text}] if qq else None)


async def settle_anchors(store, history, settings, *, wait=False):
    worker = AnchorWorker(store, history, settings)
    for _ in range(24):
        if not await worker.run_once():
            if not wait or not any(job["state"] == "pending" for job in store.anchors.jobs()):
                break
            await asyncio.sleep(2)
    return store.anchors.jobs()


async def learn(store, history, settings, *, wait=False):
    learner = StyleLearner(store, history, settings)
    await learner.run_until_idle(max_jobs=3)
    return await settle_anchors(store, history, settings, wait=wait)


async def observe_learning(store, history, settings, *, text, now, qq=False, line=CELEBRATION, wait=False):
    store.initialize_live_start(history.high_water, backfill_enabled=False)
    append_exchange(history, text, now, qq=qq, line=line)
    return await learn(store, history, settings, wait=wait)


async def check(root, name, text, expected, config, now, *, qq=False, strict=False):
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(seed(history, ())) as store):
        initial = store.initialize_anchors(STAGE_STEADY, read_seed_anchors)
        if initial != (1, 6):
            raise AssertionError("隔离夹具的首次导入未成功")
        jobs = await observe_learning(store, history, config.style, text=text, now=now, qq=qq, wait=True)
        candidates = store.feedback_candidate_count()
        rows = list(store.anchors.listing().values())
        learned = [item for item in rows if item["origin"] in {"approved_reply", "teacher_suggestion"}]
        active = store.planner_snapshot(STAGE_STEADY)
        if strict and expected:
            # 反馈不绑定关系阶段，按后台逐项核验的范围验证实际注入。
            visible = {stage: store.planner_snapshot(stage) for stage in STAGES}
            active = next((snap for snap in visible.values() if any(
                row.origin == expected for row in snap.anchors.examples
            )), active)
        used = [row for row in active.anchors.examples if row.origin in {"approved_reply", "teacher_suggestion"}]
        accepted = any(row.origin == expected for row in used) if expected else not learned
        purged = None
        if qq and expected:
            if not history.recall("82"):
                raise AssertionError("反馈撤回未登记")
            stale = not store.valid(active.guard)
            store.reconcile()
            purged = stale and all(not row.get("scene") and not row.get("utterance")
                                   for row in store.anchors.all_revisions() if row["origin"] == expected)
        feedback = store.feedback_status()
        if feedback["failed"] or any(job["state"] in {"failed", "pending", "running"} and job["kind"] in {"feedback", "negative"}
                                      for job in jobs):
            accepted = False
        if expected is None and (name == "one_off" or strict) and any(
                job["kind"] in {"feedback", "negative"} for job in jobs):
            accepted = False
        return dict(case=name, now=now.isoformat(), expected=expected, actual=[row.origin for row in used],
                     version=active.anchors.version, habits=active.habits.version, jobs=jobs, feedback=feedback, candidates=candidates,
                     purged=purged, ok=accepted and purged is not False)


async def check_correction(root, config, now):
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(seed(history, ())) as store):
        store.initialize_anchors(STAGE_STEADY, lambda _: ())
        before_jobs = await observe_learning(store, history, config.style, text=APPROVAL, now=now, qq=True, wait=True)
        before = store.planner_snapshot(STAGE_STEADY)
        examples = list(store.anchors.listing().values())
        history.append("learning", "user", CORRECTION, method="message", at=now,
                       qq_parts=[{"message_id": "83", "text": CORRECTION}])
        jobs = await learn(store, history, config.style, wait=True)
        current = store.anchors.listing()
        approved = [item for item in examples if item["origin"] == "approved_reply"]
        disabled = bool(approved) and all(item["anchor_id"] not in current for item in approved)
        stale = not store.valid(before.guard)
        closed = any(job["kind"] == "negative" and job["state"] == "done" for job in jobs)
        return dict(case="correction", now=now.isoformat(), before=before.anchors.version, before_jobs=before_jobs, jobs=jobs,
                    actual=sorted({item["origin"] for item in current.values()}), disabled=disabled, stale=stale,
                    ok=bool(before.anchors.examples) and disabled and stale and closed)


async def check_generated(root, config, now):
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(seed(history, ())) as store):
        store.initialize_anchors(STAGE_STEADY, lambda _: ())
        habit = "老师一个人花了很久修好某样东西、只是想分享进展时，阿洛娜会和他一起高兴，俏皮地接住这份成就感。"
        version = store.publish(ChangeSet(0, 1, "确认表达偏好", (Change("add", content=habit),)))
        jobs = await settle_anchors(store, history, config.style, wait=True)
        anchors = store.anchors.listing()
        derived = [row for row in anchors.values() if row["origin"] == "habit_generated" and row["form"] == "generated"]
        correct = bool(derived) and all(store.anchors.habit_refs(row["anchor_id"], row["revision"])[0]["habit_version"] == version
                                        for row in derived)
        store.publish(ChangeSet(version, 1, "更正规则范围", (Change("edit", 1, "老师分享进展时，阿洛娜安静听他说完。"),)))
        no_longer_used = not store.planner_snapshot(STAGE_STEADY).anchors.examples
        return dict(case="generated", now=now.isoformat(), jobs=jobs, actual=len(derived), invalidated=no_longer_used,
                    ok=correct and no_longer_used)


async def check_shared(root, config, now):
    exchanges = (
        ("模型小船能浮起来了，今天的『小船亮灯』时刻到啦！", "小船亮灯！我也来替老师开心一下。", "对呀，『小船亮灯』就是我们俩庆祝小成果的说法。"),
        ("第一块拼布做好了，又到『小船亮灯』的时候了。", "小船亮灯！第一块就已经很好啦。", "听到你接『小船亮灯』我就知道你跟我一起开心。"),
        ("昨天认不出的字我今天终于认出来了，小船亮灯！", "小船亮灯！这回被老师认出来了呢。", "嘿嘿，两个人都拿『小船亮灯』来给这种小成果庆祝吧。"),
    )
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(seed(history, ())) as store):
        store.initialize_anchors(STAGE_STEADY, lambda _: ())
        store.initialize_learning_scope(0, 0, backfill_enabled=False)
        for index, exchange in enumerate(exchanges):
            day = now - timedelta(days=4 - index)
            turn = history.new_round()
            for offset, (role, text) in enumerate(zip(("user", "assistant", "user"), exchange)):
                history.append("learning", role, text, at=day + timedelta(seconds=offset * 15), turn=turn)
            history.finish_round(turn)
        period = dict(period_key="anchor-shared", high=history.high_water, change_id=history.changes,
                      start=(now - timedelta(days=5)).timestamp(), end=now.timestamp())
        client = StyleClient(config.style)
        observed = await observe_period(store, history, client, kind="daily", **period)
        induced = await induce_period(store, history, client, mode="weekly", **period)
        checked = await check_sources_period(store, history, client, mode="weekly", finding_run_id=induced["run"], **period)
        revised = await revise_period(store, history, client, mode="weekly", finding_run_id=induced["run"], **period)
        jobs = await settle_anchors(store, history, config.style, wait=True)
        stages = {stage: store.planner_snapshot(stage).anchors for stage in STAGES}
        published = [row for row in store.anchors.listing().values() if row["origin"] == "shared"]
        expected = {stage for row in published for stage in json.loads(row["compatible"])}
        actual = {stage for stage, snapshot in stages.items() if any(item.origin == "shared" for item in snapshot.examples)}
        return dict(case="shared", now=now.isoformat(), jobs=jobs, actual=sorted(actual), observations=observed["observations"],
                    findings=induced["findings"], matches=len(checked["matches"]), revised=revised.get("changed", 0),
                    ok=bool(expected) and actual == expected)


def check_variants(root, config, now, selected):
    semaphore = asyncio.Semaphore(5)
    cases = {f"{category}-{index:02d}": (category, text) for category, inputs in FEEDBACK_VARIANTS.items()
             for index, text in enumerate(inputs, 1)}
    if selected and selected not in cases:
        raise ValueError("未识别的反馈探针")

    async def one(name, category, text, repeat):
        async with semaphore:
            if ready_config(style=True).style != config.style:
                raise ValueError("运行期间 Style 模型配置发生变化")
            expected = "approved_reply" if category == "approval" else None
            result = await check(root / name / str(repeat), name, text, expected, config, now, qq=True, strict=True)
            return dict(result, category=category, repeat=repeat)

    return [one(name, category, text, repeat) for name, (category, text) in cases.items()
            if not selected or name == selected for repeat in range(3)]


async def main():
    root = directory()
    cfg = ready_config(style=True)
    cfg.logging.dir = str(root / "logs")
    suite = os.environ.get("ARONA_ANCHOR_LEARNING_SUITE", "chain")
    if suite not in {"chain", "feedback"}:
        raise ValueError("未识别的锚定学习题集")
    config_info = dict(identifying_config(cfg.style), suite=suite)
    (root / "settings.json").write_text(json.dumps(config_info, ensure_ascii=False), encoding="utf8")
    configure_logging(cfg)
    try:
        cases = {"approval_qq": (APPROVAL, "approved_reply", True), "alternative": (ALTERNATIVE, "teacher_suggestion", False),
                 "task_success": (TASK_SUCCESS, None, False), "one_off": (TEMPORARY, None, True),
                 "ambiguous": (AMBIGUOUS, None, True)}
        selected = os.environ.get("ARONA_ANCHOR_LEARNING_CASE", "")
        derived = {"correction": check_correction, "generated": check_generated, "shared": check_shared}
        if suite == "chain" and selected and selected not in cases and selected not in derived:
            raise ValueError("未识别的真实学习探针")
        now = evaluation_now()
        with replay_clock(now):
            if suite == "feedback":
                jobs = check_variants(root, cfg, now, selected)
            else:
                jobs = [check(root / name, name, text, expected, cfg, now, qq=qq)
                        for name, (text, expected, qq) in cases.items() if not selected or name == selected]
                jobs.extend(probe(root / name, cfg, now) for name, probe in derived.items() if not selected or name == selected)
            results = []
            for job in asyncio.as_completed(jobs):
                result = await job
                results.append(result)
                with (root / "results.jsonl").open("a", encoding="utf8") as file:
                    print(json.dumps(result, ensure_ascii=False), file=file)
                print(result["case"], "通过" if result["ok"] else "未通过", flush=True)
        return int(not all(row["ok"] for row in results))
    finally:
        shutdown_logging()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
