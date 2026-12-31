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

"""真实 Style API：手动迁移旧语言偏好的完整预览、接管、清理与恢复。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.logging_utils import configure_logging, shutdown_logging
from app.style.client import StyleClient
from app.style.migration import apply_import, build_preview, cleanup_batch, restore_backup, verify_batch
from style_fixtures import directory, seed
from style_learning_paths import ensure_stage_path


async def run(root: Path) -> int:
    summary = {"phase": "03", "status": "blocked", "ok": False}
    if BACKEND_DIR != ROOT or not (ROOT / "config.yaml").is_file():
        summary["reason"] = "未找到源码后端的 backend/config.yaml"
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
    root.mkdir(parents=True, exist_ok=True)
    cfg.logging.dir = str(root / "logs")
    configure_logging(cfg)
    try:
        memory = root / "memory.db"
        with closing(sqlite3.connect(memory)) as db:
            db.execute(
                "CREATE TABLE states(key TEXT PRIMARY KEY,value TEXT NOT NULL,created_at REAL NOT NULL,"
                "updated_at REAL NOT NULL,active INTEGER NOT NULL)"
            )
            db.execute(
                "INSERT INTO states VALUES(?,?,?,?,?)",
                ("preference", "老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡", 100.0, 200.0, 1),
            )
            db.commit()
        history = ConversationManager(persist_path=root / "dialogue.db")
        try:
            history.append("s", "user", "以后叫我 Sensei", method="direct")
            history.append("s", "assistant", "好的，Sensei！", method="direct")
            store = seed(history, ())
            store.close()
            paths = SimpleNamespace(
                style_abs_path=root / "style.db", dialogue_abs_path=root / "dialogue.db",
                memory_db_abs_path=memory, napcat=SimpleNamespace(user_qq_id=""),
                style=style,
            )
            preview = await build_preview(
                style_path=paths.style_abs_path, dialogue_path=paths.dialogue_abs_path,
                memory_path=memory, keys=["preference"], from_seq=0, allow_remote=True,
                client=StyleClient(style),
            )
            summary["preview"] = {"id": preview.get("preview_id"), "summary": preview.get("summary")}
            if preview.get("summary", {}).get("import", 0) < 1:
                summary["status"] = "failed"
                summary["reason"] = "模型未给出可导入的核验条目"
                return 1
            imported = apply_import(paths, preview)
            verified = verify_batch(paths, imported["batch_id"])
            if not verified["ok"]:
                summary["status"] = "failed"
                summary["reason"] = "导入后核验失败"
                return 1
            cleaned = cleanup_batch(paths, imported["batch_id"])
            with closing(sqlite3.connect(memory)) as db:
                value, active = db.execute(
                    "SELECT value,active FROM states WHERE key='preference'"
                ).fetchone()
            summary["cleanup"] = {"cleaned": cleaned.get("cleaned"), "value": value, "active": active}
            restored = restore_backup(paths, Path(imported["backup_dir"]))
            with closing(sqlite3.connect(memory)) as db:
                after = db.execute(
                    "SELECT value,created_at,updated_at,active FROM states WHERE key='preference'"
                ).fetchone()
            summary["restored"] = restored.get("restored")
            summary["restored_state"] = list(after)
            summary["ok"] = (
                value == "老师喜欢蓝色，不喜欢喝咖啡" and active == 1 and summary["restored"] == 1
                and tuple(after) == ("老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡", 100.0, 200.0, 1)
            )
            summary["status"] = "ok" if summary["ok"] else "failed"
            return 0 if summary["ok"] else 1
        finally:
            history.close()
    finally:
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        print(json.dumps({"status": summary["status"], "preview": summary.get("preview"),
                          "ok": summary["ok"]}, ensure_ascii=False))
        shutdown_logging()


def main() -> int:
    value = os.environ.get("ARONA_CHECK_DIR")
    if not value:
        raise SystemExit("请使用 run_style_checks.py 的隔离目录")
    return asyncio.run(run(ensure_stage_path(value, os.environ.get("ARONA_STYLE_STAGE") or "03")))


if __name__ == "__main__":
    raise SystemExit(main())
