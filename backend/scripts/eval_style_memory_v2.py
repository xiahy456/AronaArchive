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

"""真实 Memory V2 API：验证 Style 职责下生活事实保留、表达要求与托付分离。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import BACKEND_DIR, load_config
from app.logging_utils import configure_logging, shutdown_logging
from app.memory_v2 import MemoryV2
from app.memory_v2.util import api_key_ready
from style_eval_clock import evaluation_now
from style_learning_paths import ensure_stage_path


async def run(root: Path) -> int:
    summary = {"phase": "03", "status": "blocked", "ok": False}
    if BACKEND_DIR != ROOT or not (ROOT / "config.yaml").is_file():
        summary["reason"] = "未找到源码后端的 backend/config.yaml"
        return 2
    cfg = load_config(ROOT / "config.yaml")
    extractor = cfg.memory_v2.extractor
    summary["model"] = extractor.state_model or extractor.model
    if not extractor.enabled or not api_key_ready(extractor.api_key):
        summary["reason"] = "memory_v2.extractor 未启用或未配置凭据"
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf8")
        return 2
    root.mkdir(parents=True, exist_ok=True)
    cfg.logging.dir = str(root / "logs")
    configure_logging(cfg)
    memory = None
    try:
        memcfg = cfg.memory_v2.model_copy(deep=True)
        memcfg.storage.db_path = str(root / "memory.db")
        memcfg.storage.events_fts = str(root / "fts")
        memcfg.storage.chroma_path = str(root / "chroma")
        memcfg.events.vector_enabled = False
        memcfg.events.rerank_enabled = False
        memcfg.states.enabled = True
        memcfg.events.enabled = True
        memcfg.commitment.enabled = True
        memcfg.extractor.calls_per_day = 20
        now = evaluation_now()
        earlier = now - timedelta(minutes=1)
        summary["evaluation_now"] = now.isoformat()
        rows = [
            {
                "role": "user",
                "content": "我不喜欢咖啡，别每次听我说困就建议我喝咖啡。",
                "time": earlier.isoformat(),
                "method": "direct",
                "seq": 1,
                "epoch": 1,
                "refs": ((1, 1),),
                "at": earlier.timestamp(),
            },
            {
                "role": "user",
                "content": "以后在 QQ 上叫我老师吧。明早八点提醒我带伞。",
                "time": now.isoformat(),
                "method": "direct",
                "seq": 2,
                "epoch": 1,
                "refs": ((2, 1),),
                "at": now.timestamp(),
            },
        ]
        memory = MemoryV2(
            memcfg,
            backend_dir=root,
            trace_path=root / "trace.jsonl",
            token_budget_state=cfg.token_budget.state,
            dialogue=lambda since: [row for row in rows if row["at"] >= since],
            style_managed=True,
        )
        memory.bind_dialogue(
            lambda since: [row for row in rows if row["at"] >= since],
            version=lambda: 0,
            valid_refs=lambda refs: True,
        )
        memory.extractor._clock = lambda: now
        memory.state_updater._clock = now.timestamp
        await memory.extractor.process(rows)
        await memory.state_updater.run_once("eval")
        state_block = memory.state_block()
        commitments = list(memory.commitments.active_whats())
        summary["state_block"] = state_block
        summary["commitments"] = commitments
        state_ok = "咖啡" in state_block and "叫我老师" not in state_block and "称呼" not in state_block
        commitment_ok = (
            not any("叫我老师" in c or "称呼" in c for c in commitments)
            and any("伞" in c for c in commitments)
        )
        summary["checks"] = {"state_ok": state_ok, "commitment_ok": commitment_ok}
        summary["ok"] = state_ok and commitment_ok
        summary["status"] = "ok" if summary["ok"] else "failed"
        return 0 if summary["ok"] else 1
    except Exception as exc:
        summary["status"] = "failed"
        summary["reason"] = type(exc).__name__
        return 1
    finally:
        if memory is not None:
            memory.db.close()
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        print(json.dumps({k: summary.get(k) for k in ("status", "checks", "reason")}, ensure_ascii=False))
        shutdown_logging()


def main() -> int:
    value = os.environ.get("ARONA_CHECK_DIR")
    if not value:
        raise SystemExit("请使用 run_style_checks.py 的隔离目录")
    return asyncio.run(run(ensure_stage_path(value, os.environ.get("ARONA_STYLE_STAGE") or "03")))


if __name__ == "__main__":
    raise SystemExit(main())
