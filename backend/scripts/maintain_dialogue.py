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

"""停服预览保留策略、明确确认永久删除或导出旧版可读副本。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if os.name == "nt" and (ROOT / "python/Library/bin").is_dir():
    _dll = os.add_dll_directory(str(ROOT / "python/Library/bin"))

import sqlite3
from app.config import load_config
from app.dialogue_lifecycle import exclusive, preview, require_stopped
from app.dialogue_store import DialogueStore, inspect_db, read_entries, read_only


def export(db, meta, output):
    if output.suffix.lower() != ".json":
        raise ValueError("请指定新的 .json 文件")
    data = [e.to_dict() for e in read_entries(db, "epoch=?", (meta["epoch"],), parts=True)]
    with output.open("x", encoding="utf-8") as handle:
        json.dump({"entries": data}, handle, ensure_ascii=False)
    if json.loads(output.read_text(encoding="utf-8"))["entries"] != data:
        raise ValueError("导出核验失败")
    print(f"已核验当前上下文 {len(data)} 条：{output}。旧版默认只加载末尾 2048 条，请保留完整 SQLite 库。")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("preview-retention")
    sub.add_parser("export-json").add_argument("--output", required=True)
    delete = sub.add_parser("delete")
    delete.add_argument("--apply", action="store_true")
    group = delete.add_mutually_exclusive_group(required=True)
    group.add_argument("--all", action="store_true")
    group.add_argument("--before", type=datetime.fromisoformat)
    args = parser.parse_args(argv)
    try:
        config = load_config()
    except Exception:
        parser.error("请检查后端配置文件和 conversation 段")
    policy = config.conversation
    path = config.dialogue_abs_path
    with exclusive(path):
        with read_only(path) as db:
            meta = inspect_db(db)
            change = db.execute("SELECT max(change_id) FROM dialogue_changes").fetchone()[0]
            print(f"对话库：{path}，库标识：{meta['db_id']}，最高已提交号：{meta['high']}")
            if args.command == "export-json":
                require_stopped(config)
                export(db, meta, config.resolve_path(args.output))
                return 0
            if args.command == "preview-retention":
                cutoff = time.time() - policy.retention_days * 86400
                count, unknown = preview(db, cutoff)
                print(
                    f"永久保存={policy.keep_forever}，保留天数={policy.retention_days}，截止 UTC 秒={cutoff}，"
                    f"预计删除={0 if policy.keep_forever else count}，时间未知保留={unknown}"
                )
                return 0
            if args.before and args.before.tzinfo is None:
                parser.error("--before 需要带时区偏移的 ISO 时间")
            cutoff = args.before.timestamp() if args.before else None
            count, unknown = preview(db, cutoff)
            if args.all:
                count = db.execute("SELECT count(*) FROM dialogue_entries").fetchone()[0]
            print(
                f"永久删除范围：{'全部（包括未知时间）' if args.all else str(args.before) + ' 之前'}，"
                f"共 {count} 条，库内时间未知 {unknown} 条。备份和独立记忆另行处置。"
            )
        if not args.apply or not count:
            return 0
        require_stopped(config)
        if input(f"不可逆。输入 DELETE {count} 确认：").strip() != f"DELETE {count}":
            print("已取消")
            return 1
        require_stopped(config)
        with read_only(path) as db:
            current_count = (
                db.execute("SELECT count(*) FROM dialogue_entries").fetchone()[0]
                if args.all
                else preview(db, cutoff)[0]
            )
            if (
                inspect_db(db) != meta
                or current_count != count
                or db.execute("SELECT max(change_id) FROM dialogue_changes").fetchone()[0] != change
            ):
                raise ValueError("库已变化，请重新预览")
        with closing(DialogueStore(path)) as store:
            deleted = 0
            while batch := store.delete_batch(cutoff, meta["high"], "manual"):
                deleted += len(batch)
            print(f"已永久删除 {deleted} 条")
            if deleted != count:
                raise ValueError("删除数量与预览不符，请复核")
        if config.style_abs_path.exists():
            from app.style.store import StyleStore
            try:
                with closing(StyleStore(config.style_abs_path, path, account=config.napcat.user_qq_id)) as style:
                    style.reconcile()
            except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
                raise ValueError("原文已删除，Style 尚待核对，请检查资料绑定并在重启前复核") from exc
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, sqlite3.Error, EOFError, TypeError) as exc:
        sys.exit(f"操作已停止，请核对库和备份：{exc}")
