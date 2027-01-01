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

"""第四阶段真实 API 跨周配对：共同措辞、严肃例外与反馈对象。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from eval_style_long_term_compare import generate_case
from eval_style_long_term_publish import (
    AuditedStyleClient, append_exchange, copy_libraries, publication_evidence, run_worker,
)
from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.logging_utils import configure_logging, shutdown_logging
from app.planner.client import PlannerClient
from app.style.store import StyleStore
from merge_style_long_term_compare import validate_replay_row
from style_eval_clock import evaluation_now
from style_learning_paths import ensure_stage_path


ROOT = Path(__file__).resolve().parents[1]
D1 = datetime(2026, 12, 1, 10, 0)
D2 = datetime(2026, 12, 3, 20, 0)
D3 = datetime(2026, 12, 5, 11, 0)
PROFILES = {
    "shared-phrases": {
        "scenes": (
            ("gain-1", D1, "direct", (
                ("user", "今天终于把报表补完了，拿下！"),
                ("assistant", "拿下！老师辛苦啦。"),
                ("user", "嗯，就是这句拿下，听着有精神。"),
            )),
            ("serious-2", D2, "message", (
                ("user", "刚才的事故复盘，我们得认真看看原因。"),
                ("assistant", "好，我认真听，先把经过理清楚。"),
                ("user", "对，严肃的时候先别用『拿下』，正常说就好。"),
            )),
            ("gain-3", D3, "direct", (
                ("user", "今天又把最难的一题解出来了，拿下！"),
                ("assistant", "拿下！老师好厉害。"),
                ("user", "嗯，这样接就很好。"),
            )),
        ),
        "cases": (
            {"id": "gain", "method": "direct", "topic": "庆祝",
             "question": "今天终于把拖了很久的事办完了，拿下！", "prior_reply": "辛苦啦老师。"},
            {"id": "serious", "method": "direct", "topic": "例外",
             "question": "刚出了个事故，我们认真复盘一下原因吧。", "prior_reply": "好，我们慢慢理。"},
        ),
    },
    "feedback-expression": {
        "scenes": (
            ("expression-1", D1, "direct", (
                ("user", "今天修好了台灯。"),
                ("assistant", "台灯修好了呀，老师真厉害！"),
                ("user", "你刚那句『真厉害』听着真开心，像这样替我高兴就好。"),
            )),
            ("expression-2", D2, "direct", (
                ("user", "今天把书架也整理好了。"),
                ("assistant", "老师真厉害，书架都整理好啦！"),
                ("user", "嗯，整理完看着舒服多了。"),
            )),
        ),
        "cases": (
            {"id": "expression", "method": "direct", "topic": "表达",
             "question": "今天终于把旧书全整理好了！", "prior_reply": "辛苦啦老师。"},
        ),
    },
    "feedback-content": {
        "scenes": (
            ("content-1", D1, "direct", (
                ("user", "今天修好了台灯。"),
                ("assistant", "台灯修好了呀，老师真厉害！"),
                ("user", "哈哈，修好了是挺开心，不过我只是拧了个螺丝。"),
            )),
            ("content-2", D2, "message", (
                ("user", "今天把旧书都装箱了。"),
                ("assistant", "箱子装好了呀，老师真厉害！"),
                ("user", "嗯，装完就腾出地方了。"),
            )),
        ),
        "cases": (
            {"id": "content", "method": "direct", "topic": "内容",
             "question": "今天把书架上的书都搬下来了！", "prior_reply": "辛苦啦老师。"},
        ),
    },
}


async def run(root: Path) -> int:
    summary = {"phase": "04", "status": "blocked", "profiles": {}, "style_calls": []}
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
            planner_model=cfg.planner.model, evaluation_now=evaluation_now().isoformat(),
        )
        cfg.logging.dir = str(root / "logs")
        configure_logging(cfg)
        for name, profile in PROFILES.items():
            work = root / name
            work.mkdir(parents=True, exist_ok=True)
            client = AuditedStyleClient(cfg.style, summary["style_calls"])
            scenes = profile["scenes"]
            week = (scenes[-1][1].date() + timedelta(days=7 - scenes[-1][1].weekday()))
            history = ConversationManager(persist_path=work / "dialogue.db")
            store = None
            try:
                store = StyleStore(work / "style.db", history.persist_path, create=True)
                store.initialize_learning_scope(
                    0, history.changes, backfill_enabled=False,
                    now=scenes[0][1].timestamp(),
                )
                store.update_learning_progress(
                    "weekly", last_success_period=(week - timedelta(days=7)).isoformat(),
                )
                timeline = []
                for scene, at, method, lines in scenes:
                    timeline.append({
                        "scene": scene, "at": at.isoformat(), "method": method,
                        "seqs": append_exchange(history, scene, at, method, lines),
                    })
                for scene in scenes:
                    at = scene[1]
                    next_day = at.date() + timedelta(days=1)
                    await run_worker(store, history, client, cfg.style, next_day,
                                     stream="observe", through=next_day)
                await run_worker(store, history, client, cfg.style, week,
                                 stream="weekly", through=week)
                learned = publication_evidence(store, history)
                copy_libraries(work, work / "checkpoints")
                rows = []
                for case in profile["cases"]:
                    case = {**case, "kind": "适用", "now": summary["evaluation_now"],
                            "stage": "挚友"}
                    for path in ("planner", "thought"):
                        target = work / "replays" / case["id"] / path
                        shutil.copytree(work / "checkpoints", target)
                        with closing(ConversationManager(persist_path=target / "dialogue.db")) as replay:
                            replay.clear()
                        result = await generate_case(
                            target, case, "C" if learned["contents"] else "A",
                            "挚友", path, cfg, contents=learned["contents"],
                            style_store_path=target / "style.db",
                        )
                        row = {"case": case["id"], "path": path, "now": case["now"], **result}
                        validate_replay_row(row, case)
                        rows.append(row)
                contents = "\n".join(learned["contents"])
                checks = {
                    "shared_gain": "拿下" in contents,
                    "serious_exception": any(word in contents for word in ("严肃", "复盘", "事故", "例外")),
                }
                technical = all(
                    row["verified_calls"][row["path"]] and row["parsed"]
                    and row["delivery_status"] != "undelivered"
                    and (row["path"] != "planner" or row["delivery_status"] == "delivered")
                    and (row["path"] != "thought" or (
                        (row["output"] or {}).get("thought")
                        and type((row["output"] or {}).get("speak")) is bool
                    ))
                    for row in rows
                )
                summary["profiles"][name] = {
                    "timeline": timeline, "week": week.isoformat(), "learned": learned,
                    "replays": rows, "checks": checks, "technical": technical,
                }
                if not technical:
                    summary.update(status="replay_failed", reason=f"{name} 调用或送达失败")
                    return 1
            finally:
                if store is not None:
                    store.close()
                history.close()
        summary["status"] = "ok"
        return 0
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
