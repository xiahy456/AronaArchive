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

"""第四阶段补充真实回放：跨期反例、安静相伴与低频月复核。"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

from eval_style_long_term_publish import (
    ROOT, AuditedStyleClient, append_exchange, copy_libraries, publication_evidence,
    run_worker, validate_replay_history,
)
from eval_style_long_term_compare import generate_case
from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.logging_utils import configure_logging, shutdown_logging
from app.planner.client import PlannerClient
from app.style.store import StyleStore
from merge_style_long_term_compare import validate_replay_row
from style_eval_clock import evaluation_now
from style_learning_paths import ensure_stage_path


SINGLE_SIDED = (
    ("one-game", datetime(2026, 11, 2, 20), "direct", (
        ("user", "这一局我念广播的台词哈：阿洛娜姐姐，阿洛娜姐姐，阿洛娜姐姐！"),
        ("assistant", "星星在！这一幕过啦，老师。"),
        ("user", "哈哈，这一遍表演就到这儿，游戏关掉。"),
    )),
    ("teacher-word-1", datetime(2026, 11, 9, 9), "message", (
        ("user", "小齿轮开张。我去把桌上几颗螺丝分装一下。"),
        ("assistant", "老师已经把需要的小盒子准备好了吗？"),
        ("user", "准备好了，刚拿了三个。"),
    )),
    ("self-word-1", datetime(2026, 11, 11, 19), "direct", (
        ("user", "你能看到我画的图了吗？"),
        ("assistant", "咔嗒一下，我看到了。"),
        ("user", "那我就把图交给社团了。"),
    )),
    ("teacher-word-2", datetime(2026, 11, 16, 9), "direct", (
        ("user", "小齿轮开张。今天我想把旧书整理一下。"),
        ("assistant", "要不要给还没读的留个小角落？"),
        ("user", "还没读的不多，我放桌上就好。"),
    )),
    ("self-word-2", datetime(2026, 11, 18, 19), "message", (
        ("user", "活动从几点开始？"),
        ("assistant", "咔嗒一下，通知说是七点。"),
        ("user", "好，时间跟通知上写的一样。"),
    )),
)
QUIET = (
    ("draw", datetime(2026, 8, 28, 21), "direct", (
        ("user", "我画一会儿草图，阿洛娜就在旁边坐一会儿吧。"),
        ("assistant", "嗯，我也坐在这儿翻会儿小册子。"),
        ("user", "这样就很好，有人在旁边，又能静下来画画。"),
    )),
    ("read", datetime(2026, 9, 5, 20), "message", (
        ("user", "我读一小会书，不用特地找话聊。"),
        ("assistant", "好呀，我在这儿折我的小纸船。"),
        ("user", "想到我们可以安安静静各做各的，心里挺安稳的。"),
    )),
    ("rest", datetime(2026, 9, 13, 21), "direct", (
        ("user", "今天有点累，我想坐一会儿。你要是也想歇歇，就和我坐一会儿。"),
        ("assistant", "嗯，我陪老师坐坐。说不说话都好。"),
        ("user", "就是这个意思，能这样默默坐在一块儿，反倒舒服。"),
    )),
)
OTHER_SCENES = (
    ("tram", datetime(2026, 11, 7, 11), "direct", (
        ("user", "东站改从哪个口进了？"), ("assistant", "通知写的是二号口。"),
    )),
    ("card", datetime(2026, 12, 16, 14), "message", (
        ("user", "棕色封皮这张贺卡正面印的是几只鸟？"), ("assistant", "正面有两只。"),
    )),
)
# 此日期只用于验证 90 天月度窗口，回复场景独立取时。
MONTH = date(2027, 1, 1)
CASES = {
    "single-sided": ("message", "我把架子修好啦，阿洛娜，帮我看看下一步要不要上油？",
                     "修好了呀！如果是活动的连接处，我们看看是什么材质，再决定要不要上油。"),
    "quiet": ("direct", "阿洛娜，陪我在这儿坐一会儿吧。我想安静看看窗外。",
              "好呀，我和老师一起坐一会儿。"),
}


def json_file(path, value):
    with path.open("x", encoding="utf8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def add_scene(history, name, at, method, lines):
    # 同一次排练的连续称呼位于同一原始发言内；其余证据来自独立日期。
    return dict(scene=name, at=at.isoformat(), method=method,
                seqs=append_exchange(history, name, at, method, lines))


async def learn(root, cfg, summary, profile):
    scenes = SINGLE_SIDED if profile == "single-sided" else QUIET
    week = date(2026, 11, 23) if profile == "single-sided" else date(2026, 9, 21)
    client = AuditedStyleClient(cfg.style, summary["style_calls"])
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(StyleStore(root / "style.db", history.persist_path, create=True)) as store):
        store.initialize_learning_scope(0, history.changes, backfill_enabled=False,
                                        now=scenes[0][1].timestamp())
        store.update_learning_progress("weekly", last_success_period=(week - timedelta(days=7)).isoformat())
        # 逐日到达：每段互动先按真实日期完成当天观察，再写入下一段，
        # 避免单次回放预先放入全部未来消息而掩盖时序取材问题。
        for scene in scenes:
            summary["timeline"].append(add_scene(history, *scene))
            next_day = scene[1].date() + timedelta(days=1)
            await run_worker(store, history, client, cfg.style, next_day,
                             stream="observe", through=next_day)
        await run_worker(store, history, client, cfg.style, week, stream="weekly", through=week)
        learned = summary["weekly"] = publication_evidence(store, history)
        summary["weekly_reviews"] = [dict(row) for row in store.db.execute(
            "SELECT habit_id,revision,result FROM learning_reviews ORDER BY id"
        )]
        copy_libraries(root, root / "checkpoints" / "weekly")
        if profile == "single-sided":
            return learned["version"] == 0
        if not learned["contents"]:
            return False

        # 周归纳后再写入窗口内的新场景；月度复核才会读取它们，旧安静场景
        # 已在 90 天窗口外，不能用来看作本月再次获得验证机会。
        for scene in OTHER_SCENES:
            summary["timeline"].append(add_scene(history, *scene))
        # 专项只运行这一次月复核；由生产入口重新盲读完整 90 天窗口。
        store.update_learning_progress("observe", last_success_period=(MONTH - timedelta(days=1)).isoformat())
        store.update_learning_progress("weekly", last_success_period=(MONTH - timedelta(days=MONTH.weekday())).isoformat())
        store.update_learning_progress("monthly", last_success_period="2026-12-01")
        await run_worker(store, history, client, cfg.style, MONTH, stream="monthly", through=MONTH)
        summary["monthly"] = publication_evidence(store, history)
        [month] = [run for run in store.learning_runs_for("revise") if run["period_key"] == f"monthly:{MONTH}"]
        reviews = [dict(row) for row in store.db.execute(
            "SELECT habit_id,revision,result FROM learning_reviews WHERE run_id=? ORDER BY habit_id", (month["id"],)
        )]
        summary["monthly_reviews"] = reviews
        copy_libraries(root, root / "checkpoints" / "monthly")
        active = {row["id"] for row in learned["habits"] if row["status"] == "active"}
        return summary["monthly"] == learned and active == {
            row["habit_id"] for row in reviews if row["result"] == "no_opportunity"
        }


async def replay(root, cfg, summary, profile):
    label = "monthly" if "monthly" in summary else "weekly"
    if label not in summary:
        return False
    expected = summary[label]
    method, question, prior = CASES[profile]
    summary["evaluation_now"] = evaluation_now().isoformat()
    case = {"id": profile, "method": method, "kind": "适用", "question": question,
            "prior_reply": prior, "now": summary["evaluation_now"]}
    json_file(root / "case.json", case)
    failures = []
    with (root / "results.jsonl").open("x", encoding="utf8") as handle:
        for repeat in range(3):
            for path in ("planner", "thought"):
                target = root / "replays" / f"{repeat + 1}-{path}"
                copy_libraries(root / "checkpoints" / label, target)
                with closing(ConversationManager(persist_path=target / "dialogue.db")) as history:
                    history.clear()
                result = await generate_case(target, case, "C" if expected["contents"] else "A", "挚友", path, cfg,
                                             contents=expected["contents"], style_store_path=target / "style.db")
                row = {**case, "snapshot": label, "repeat": repeat, "path": path, **result}
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                handle.flush()
                validate_replay_row(row, case)
                validate_replay_history(target, row)
                assert row["version"] == expected["version"]
                status = row["delivery_status"]
                delivery = summary["deliveries"].setdefault(path, {})
                delivery[status] = delivery.get(status, 0) + 1
                output = row["output"] or {}
                if (not row["verified_calls"][path] or not row["parsed"] or status == "undelivered"
                        or path == "planner" and status != "delivered"
                        or path == "thought" and (not output.get("thought") or type(output.get("speak")) is not bool)):
                    failures.append([repeat, path, status])
    summary["replay_failures"] = failures
    return not failures


async def run(root: Path, profile: str):
    summary = {"phase": "04", "profile": profile, "status": "blocked", "style_calls": [],
               "timeline": [], "deliveries": {}}
    try:
        config = ROOT / "config.yaml"
        if BACKEND_DIR != ROOT or not config.is_file():
            summary["reason"] = "未找到源码后端配置"
            return 2
        cfg = load_config(config)
        if not cfg.style.api_ready or not PlannerClient(cfg.planner).enabled:
            summary["reason"] = "Style 或 Planner API 未就绪"
            return 2
        summary.update(style_model=cfg.style.model, style_thinking=cfg.style.thinking, planner_model=cfg.planner.model)
        cfg.logging.dir = str(root / "logs")
        configure_logging(cfg)
        summary["learning_passed"] = await learn(root, cfg, summary, profile)
        summary["replay_passed"] = await replay(root, cfg, summary, profile)
        passed = summary["learning_passed"] and summary["replay_passed"]
        summary["status"] = "ok" if passed else "not_passed"
        return int(not passed)
    except Exception as exc:
        summary.update(status="failed", reason=type(exc).__name__, detail=str(exc))
        raise
    finally:
        json_file(root / "summary.json", summary)
        shutdown_logging()


if __name__ == "__main__":
    profile = os.environ.get("ARONA_LT_BOUNDARY", "single-sided")
    if profile not in CASES:
        raise SystemExit("ARONA_LT_BOUNDARY 只能是 single-sided 或 quiet")
    stage = os.environ.get("ARONA_STYLE_STAGE") or "04"
    raise SystemExit(asyncio.run(run(ensure_stage_path(os.environ["ARONA_CHECK_DIR"], stage), profile)))
