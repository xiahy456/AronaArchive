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

"""第四阶段真实 Style API 探针：固定合成时间线和长期五步调用链。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.logging_utils import configure_logging, shutdown_logging
from app.style.long_term import (
    check_sources_period,
    induce_period,
    observe_period,
    revise_period,
)
from app.style.store import StyleStore
from style_learning_paths import ensure_stage_path


async def run(root: Path) -> int:
    summary = {"phase": "04", "status": "blocked", "calls": [], "model": None}
    if BACKEND_DIR != ROOT or not (ROOT / "config.yaml").is_file():
        summary["reason"] = "未找到源码后端的 backend/config.yaml"
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        return 2
    cfg = load_config(ROOT / "config.yaml")
    summary["model"] = cfg.style.model
    summary["thinking"] = cfg.style.thinking
    summary["api_ready"] = cfg.style.api_ready
    if not cfg.style.enabled or cfg.style.missing:
        summary["reason"] = "Style 配置未就绪"
        summary["missing"] = list(cfg.style.missing)
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        return 2
    cfg.logging.dir = str(root / "logs")
    configure_logging(cfg)
    history = ConversationManager(persist_path=root / "dialogue.db")
    store = None
    try:
        at = datetime(2026, 12, 1, 12, 0)
        history.append("s", "assistant", "好呀，老师。", at=at)
        history.append("s", "user", "以后叫我老师吧", at=at + timedelta(seconds=2))
        history.append("s", "assistant", "老师，我听着呢。", at=at + timedelta(days=2))
        history.append("s", "user", "以后还是叫我老师吧", at=at + timedelta(days=2, seconds=2))
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        # 合成记录代表授权范围内提交的新对话。
        store.initialize_learning_scope(0, history.changes, backfill_enabled=False)
        # 该脚本的真实远端核验使用生产 StyleClient；每一步的结果、版本和
        # 调用数写入摘要，原始 prompt 仍只进受保护的 llm-style.log。
        from app.style.client import StyleClient

        client = StyleClient(cfg.style)
        common = dict(
            start=at.timestamp(), end=(at + timedelta(days=4)).timestamp(),
            high=history.high_water, change_id=history.changes,
        )
        observed = await observe_period(
            store, history, client, kind="daily", period_key="2026-12-01", **common
        )
        summary["calls"].append({"task": "style_observe", "observations": observed["observations"]})
        induced = await induce_period(
            store, history, client, period_key="2026-12-01", mode="weekly", **common
        )
        summary["calls"].append({"task": "style_induce", "findings": induced.get("findings", 0)})
        checked = await check_sources_period(
            store, history, client, period_key="2026-12-01", mode="weekly", finding_run_id=induced["run"], **common
        )
        summary["calls"].append({"task": "style_check_sources", "matches": len(checked.get("matches", []))})
        revised = await revise_period(
            store, history, client, mode="weekly", period_key="2026-12-01",
            finding_run_id=induced["run"], **common
        )
        summary["calls"].append({"task": "style_revise", "changed": revised.get("changed", 0)})
        summary["status"] = "ok"
        summary["version"] = store.status()["head"]
        summary["contents"] = list(store.snapshot().contents)
        (root / "timeline.jsonl").write_text(
            "\n".join(json.dumps(item, ensure_ascii=False) for item in summary["calls"]) + "\n",
            encoding="utf8",
        )
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        return 0
    except Exception as exc:
        summary.update({"status": "failed", "reason": type(exc).__name__})
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        raise
    finally:
        if store is not None:
            store.close()
        history.close()
        shutdown_logging()


def main():
    value = os.environ.get("ARONA_CHECK_DIR")
    if not value:
        raise SystemExit("请使用 run_style_checks.py 的隔离目录")
    raise SystemExit(asyncio.run(run(ensure_stage_path(value, os.environ.get("ARONA_STYLE_STAGE") or "04"))))


if __name__ == "__main__":
    main()

