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

"""真实 Style API 验收：从合成对话提取、核验并自动发布或保持原版。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.logging_utils import configure_logging, shutdown_logging
from app.style.loop import StyleLearner
from style_fixtures import directory, seed
from style_learning_paths import ensure_stage_path


async def case(root: Path, text: str, expect_publish: bool, style):
    root.mkdir(parents=True, exist_ok=True)
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        store = seed(history, ())
        try:
            store.initialize_live_start(history.high_water)
            seq = history.append("qq", "user", text, method="direct")
            learner = StyleLearner(store, history, style)
            await learner.run_until_idle(max_jobs=1)
            with closing(store.db.execute(
                "SELECT state,outcome,error,result_version FROM feedback_jobs ORDER BY id DESC LIMIT 1"
            )) as cur:
                row = cur.fetchone()
            job = dict(row) if row else {}
            return {
                "text": text,
                "seq": seq,
                "snapshot": list(store.snapshot().contents),
                "published": bool(store.snapshot().contents),
                "expected_publish": expect_publish,
                "job": job,
                "ok": bool(store.snapshot().contents) == expect_publish,
            }
        finally:
            store.close()
    finally:
        history.close()


async def run(root: Path) -> int:
    summary = {"phase": "03", "status": "blocked", "results": []}
    if BACKEND_DIR != ROOT or not (ROOT / "config.yaml").is_file():
        summary["reason"] = "未找到源码后端的 backend/config.yaml"
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        print(json.dumps(summary, ensure_ascii=False))
        return 2
    cfg = load_config(ROOT / "config.yaml")
    style = cfg.style
    summary["model"] = style.model
    if not style.enabled:
        summary["reason"] = "style.enabled=false"
        return 2
    if style.missing:
        summary["reason"] = "缺少 Style 配置字段"
        summary["missing"] = list(style.missing)
        return 2
    cfg.logging.dir = str(root / "logs")
    configure_logging(cfg)
    try:
        positive = await case(root / "positive", "以后在 QQ 上请叫我老师吧", True, style)
        negative = await case(root / "negative", "今天就不用给建议了", False, style)
        summary["results"] = [positive, negative]
        summary["status"] = "ok" if positive["ok"] and negative["ok"] else "failed"
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        print(json.dumps({"status": summary["status"], "results": [
            {"ok": r["ok"], "published": r["published"], "job": r["job"]} for r in summary["results"]
        ]}, ensure_ascii=False))
        return 0 if summary["status"] == "ok" else 1
    finally:
        shutdown_logging()


def main() -> int:
    value = os.environ.get("ARONA_CHECK_DIR")
    if not value:
        raise SystemExit("请使用 run_style_checks.py 的隔离目录")
    return asyncio.run(run(ensure_stage_path(value, os.environ.get("ARONA_STYLE_STAGE") or "03")))


if __name__ == "__main__":
    raise SystemExit(main())
