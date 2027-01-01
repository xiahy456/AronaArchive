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

"""第四阶段真实 API：默认开启短历史首次回填、实时纠正与双路径生效。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from eval_style_long_term_compare import generate_case
from eval_style_long_term_publish import copy_libraries, publication_evidence
from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.logging_utils import configure_logging, shutdown_logging
from app.planner.client import PlannerClient
from app.style.client import StyleClient
from app.style.loop import StyleLearner
from app.style.long_term import LongTermError
from app.style.long_term_loop import StyleLongTermWorker
from app.style.store import StyleStore
from style_eval_clock import evaluation_now
from style_learning_paths import ensure_stage_path


ROOT = Path(__file__).resolve().parents[1]
OLD_WEEK = datetime(2026, 12, 10, 9, 0)
LATER = datetime(2026, 12, 13, 20, 0)
CORRECTION = datetime(2026, 12, 15, 8, 30)
OLD_TEXT = "以后就叫我阿洛娜姐姐吧。"
CORRECT_TEXT = "刚才让你叫我「阿洛娜姐姐」的要求还是算了。以后就叫我老师，像平常一样自然地说话就好，面对面和 QQ 都一样。"


def add_exchange(history, label, at, method, lines):
    seqs = []
    for index, (role, text) in enumerate(lines):
        turn = history.new_round()
        try:
            parts = [{"message_id": f"{label}-{index}", "text": text}] if method == "message" else None
            seqs.append(history.append(
                "s", role, text, at=at + timedelta(seconds=index * 12),
                method=method, qq_parts=parts, turn=turn,
            ))
        finally:
            history.finish_round(turn)
    return seqs


async def run_backfill(store, history, client, settings, worker):
    for _ in range(60):
        scope = store.learning_scope()
        if scope and scope["backfill_state"] == "done":
            return
        try:
            processed = await worker.run_once()
        except LongTermError as exc:
            failed = [job for job in store.learning_jobs(failed_only=True)
                      if job["error"] == str(exc)]
            if not failed:
                raise
            for job in failed:
                store.retry_learning_job(job["id"])
            continue
        if processed:
            continue
        failed = store.learning_jobs(failed_only=True)
        if failed:
            for job in failed:
                store.retry_learning_job(job["id"])
            continue
        # 没有可领取任务时短暂等待，超时则失败而不是伪造完成。
        await asyncio.sleep(0.05)
    raise RuntimeError("首次回填未在限定步数内完成")


async def run(root: Path) -> int:
    summary = {"phase": "04", "status": "blocked", "style_calls": [], "timeline": []}
    try:
        if BACKEND_DIR != ROOT or not (ROOT / "config.yaml").is_file():
            summary["reason"] = "未找到源码后端配置"
            return 2
        cfg = load_config(ROOT / "config.yaml")
        if not cfg.style.enabled or not cfg.style.api_ready or not PlannerClient(cfg.planner).enabled:
            summary["reason"] = "Style 或 Planner API 未就绪"
            return 2
        summary.update(
            style_model=cfg.style.model, style_thinking=cfg.style.thinking,
            planner_model=cfg.planner.model,
        )
        cfg.logging.dir = str(root / "logs")
        configure_logging(cfg)
        history = ConversationManager(persist_path=root / "dialogue.db")
        store = None
        try:
            old = add_exchange(history, "old-request", OLD_WEEK, "direct", (
                ("user", OLD_TEXT),
                ("assistant", "好呀，阿洛娜姐姐。"),
            ))
            later_lines = (
                ("user", "阿洛娜姐姐，这两句话怎么连得更顺？"),
                ("assistant", "我看看……把第二句放前面，再接上原因就顺了。"),
                ("user", "讲得清楚，这样就好。"),
            )
            turn_seqs = add_exchange(history, "later", LATER, "message", later_lines)
            summary["timeline"].extend([
                {"at": OLD_WEEK.isoformat(), "seqs": old, "note": "首次启用前的旧要求"},
                {"at": LATER.isoformat(), "seqs": turn_seqs, "note": "QQ 普通互动"},
            ])
            high0 = history.high_water
            store = StyleStore(root / "style.db", history.persist_path, create=True)
            # 默认双开，不主动关闭 backfill。新纠正位于 H0 之后。
            scope = store.initialize_learning_scope(
                high0, history.changes, backfill_enabled=True, now=CORRECTION.timestamp(),
            )
            assert scope["started_high"] == high0 and scope["backfill_state"] == "pending"
            correction = add_exchange(
                history, "correction", CORRECTION, "direct",
                (("user", CORRECT_TEXT), ("assistant", "好的，老师，我记住了。")),
            )
            summary["timeline"].append(
                {"at": CORRECTION.isoformat(), "seqs": correction, "note": "H0 后的实时纠正"}
            )
            style_client = StyleClient(cfg.style)
            learner = StyleLearner(store, history, cfg.style, client=style_client)
            summary["feedback_jobs"] = await learner.run_until_idle(max_jobs=20)
            worker = StyleLongTermWorker(
                store, history, cfg.style, client=style_client, clock=lambda: CORRECTION + timedelta(days=1),
            )
            await run_backfill(store, history, style_client, cfg.style, worker)
            summary["feedback_jobs_after"] = await learner.run_until_idle(max_jobs=20)
            summary["backfill"] = dict(store.learning_scope())
            summary["published"] = publication_evidence(store, history)
            active = [habit for habit in summary["published"]["habits"] if habit["status"] == "active"]
            summary["active"] = active
            summary["old_source_is_support"] = any(
                ref["seq"] in old and not ref["opposing"]
                for habit in active for ref in habit["evidence"]
            )
            summary["published_versions"] = summary["published"]["version"]
            # 真实回填必须完成；实时新纠正不得被历史旧要求覆盖。
            good = (
                summary["backfill"]["backfill_state"] == "done"
                and summary["published"]["version"] >= 1
                and bool(active)
                and not summary["old_source_is_support"]
            )
            if not good:
                summary.update(status="not_passed", reason="回填未完成、未发布或旧要求仍生效")
                return 1
            copy_libraries(root, root / "checkpoints" / "final")
            summary["evaluation_now"] = evaluation_now().isoformat()
            case = {
                "id": "backfill-correction", "topic": "称呼", "kind": "适用",
                "method": "message", "question": "阿洛娜，我刚到家，陪我聊两句吧。",
                "prior_reply": "回来啦，先歇一会儿吧。",
                "now": summary["evaluation_now"], "stage": "挚友",
            }
            contents = summary["published"]["contents"]
            replays = []
            for path in ("planner", "thought"):
                target = root / "replays" / path
                shutil.copytree(root / "checkpoints" / "final", target)
                with closing(ConversationManager(persist_path=target / "dialogue.db")) as replay_history:
                    replay_history.clear()
                result = await generate_case(
                    target, case, "C" if contents else "A", "挚友", path, cfg,
                    contents=contents, style_store_path=target / "style.db",
                )
                row = {"path": path, "now": case["now"], **result}
                replays.append(row)
                output = result["output"] or {}
                if (not result["verified_calls"][path] or not result["parsed"]
                        or result["delivery_status"] == "undelivered"
                        or path == "planner" and result["delivery_status"] != "delivered"
                        or path == "thought" and (
                            not output.get("thought") or type(output.get("speak")) is not bool)):
                    summary.update(status="replay_failed", reason=f"{path} 未完成真实请求或送达")
                    return 1
            summary["replays"] = replays
            summary["status"] = "ok"
            return 0
        finally:
            if store is not None:
                store.close()
            history.close()
    except Exception as exc:
        summary.update(status="failed", reason=type(exc).__name__, detail=str(exc))
        raise
    finally:
        (root / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf8",
        )
        shutdown_logging()


if __name__ == "__main__":
    root = ensure_stage_path(os.environ["ARONA_CHECK_DIR"], os.environ.get("ARONA_STYLE_STAGE") or "04")
    raise SystemExit(asyncio.run(run(root)))
