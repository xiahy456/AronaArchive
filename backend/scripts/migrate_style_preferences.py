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

"""手动迁移 Memory V2 旧语言偏好。默认只读预览；导入与清理分别确认。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import load_config
from app.dialogue_lifecycle import exclusive, require_stopped
from app.logging_utils import configure_logging, shutdown_logging
from app.style.client import StyleClient
from app.style.migration import (
    MigrationConflict,
    MigrationError,
    RemoteError,
    apply_import,
    build_preview,
    cleanup_batch,
    load_preview_for_import,
    restore_backup,
    resume_batch,
    save_preview_record,
    verify_batch,
)


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("preview", "import"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--key", action="append", default=[], help="只查看指定状态键，可多次指定")
        cmd.add_argument("--from-seq", type=int, default=0, help="允许核对的对话起始序号")
        cmd.add_argument("--allow-remote", action="store_true", help="允许把所选状态与授权对话发给 Style 服务")
        if name == "import":
            cmd.add_argument("--preview", required=True, help="完整预览生成的预览号")
    verify = sub.add_parser("verify")
    verify.add_argument("--batch", required=True)
    cleanup = sub.add_parser("cleanup")
    cleanup.add_argument("--batch", required=True)
    resume = sub.add_parser("resume")
    resume.add_argument("--batch", required=True)
    restore = sub.add_parser("restore")
    restore.add_argument("--backup", required=True, type=Path)
    return parser.parse_args(argv)


def _locks(cfg, *, need_stopped: bool):
    stack = ExitStack()
    try:
        if need_stopped:
            require_stopped(cfg)
        stack.enter_context(exclusive(cfg.dialogue_abs_path))
        stack.enter_context(exclusive(cfg.style_abs_path))
        stack.enter_context(exclusive(cfg.memory_db_abs_path))
    except BaseException:
        stack.close()
        raise
    return stack


def _print_preview(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _progress(message):
    print(message, file=sys.stderr, flush=True)


def main(argv=None):
    args = arguments(argv)
    try:
        cfg = load_config()
    except Exception:
        return 2
    op = args.command
    remote = getattr(args, "allow_remote", False)
    logging_on = False
    if remote:
        try:
            configure_logging()
            # 每页/每步的调用由 Style 统计日志记录，控制台只展示完整预览结果。
            logging.getLogger("httpx").setLevel(logging.WARNING)
            logging_on = True
        except Exception:
            print("日志初始化失败，禁止发送 Style 请求")
            return 2
    try:
        if op == "preview":
            stack = _locks(cfg, need_stopped=remote)
            with stack:
                client = StyleClient(cfg.style) if remote else None
                preview = asyncio.run(
                    build_preview(
                        style_path=cfg.style_abs_path,
                        dialogue_path=cfg.dialogue_abs_path,
                        memory_path=cfg.memory_db_abs_path,
                        keys=args.key,
                        from_seq=args.from_seq,
                        allow_remote=remote,
                        client=client,
                        progress=_progress if remote else None,
                    )
                )
                if remote:
                    saved = save_preview_record(cfg.style_abs_path, preview)
                    _progress(f"预览记录已保存：{saved}")
                _print_preview(preview)
            return 0
        if op == "import":
            need = ["--key", "--from-seq", "--allow-remote"]
            for flag in need:
                if flag == "--key" and not args.key:
                    print("导入需要先用相同选项完成授权预览", file=sys.stderr)
                    return 2
                if flag == "--allow-remote" and not args.allow_remote:
                    print("导入需要 --allow-remote 确认已执行授权预览", file=sys.stderr)
                    return 2
            with _locks(cfg, need_stopped=True):
                preview = asyncio.run(
                    load_preview_for_import(
                        style_path=cfg.style_abs_path,
                        dialogue_path=cfg.dialogue_abs_path,
                        memory_path=cfg.memory_db_abs_path,
                        keys=args.key,
                        from_seq=max(0, int(args.from_seq)),
                        preview_id=args.preview,
                    )
                )
                _print_preview(preview)
                if input(f"输入 IMPORT {preview['preview_id']} 确认备份并导入：").strip() != f"IMPORT {preview['preview_id']}":
                    print("已取消，未写入任何资料")
                    return 1
                result = apply_import(cfg, preview)
                _print_preview(result)
            return 0
        if op == "verify":
            with _locks(cfg, need_stopped=False):
                report = verify_batch(cfg, args.batch)
                _print_preview(report)
            return 0 if report["ok"] else 3
        if op == "cleanup":
            with _locks(cfg, need_stopped=True):
                report = verify_batch(cfg, args.batch)
                if not report["ok"]:
                    _print_preview(report)
                    print("批次未通过核验，未清理任何旧状态", file=sys.stderr)
                    return 3
                print("以下片段已由生效习惯接管；清理只移除这些重复片段，其他生活事实保留：")
                _print_preview(report)
                if input(f"输入 CLEAN {args.batch} 确认清理旧状态：").strip() != f"CLEAN {args.batch}":
                    print("已取消，旧状态保持不变")
                    return 1
                result = cleanup_batch(cfg, args.batch)
                _print_preview(result)
            return 0
        if op == "resume":
            with _locks(cfg, need_stopped=True):
                result = resume_batch(cfg, args.batch)
                _print_preview(result)
            return 0
        if op == "restore":
            with _locks(cfg, need_stopped=True):
                manifest_path = args.backup / "batch.json"
                if not manifest_path.is_file():
                    print("备份目录缺少批次信息", file=sys.stderr)
                    return 2
                batch = json.loads(manifest_path.read_text(encoding="utf8"))
                batch_id = batch["batch_id"]
                print(f"将从备份恢复批次 {batch_id} 涉及的旧状态；已清理和导入记录会保留审计信息。")
                _print_preview(verify_batch(cfg, batch_id))
                if input(f"输入 RESTORE {batch_id} 确认恢复：").strip() != f"RESTORE {batch_id}":
                    print("已取消，当前资料不变")
                    return 1
                result = restore_backup(cfg, args.backup)
                _print_preview(result)
            return 0
        return 2
    except MigrationConflict as exc:
        print(f"操作冲突：{exc}", file=sys.stderr)
        return 3
    except RemoteError as exc:
        print(f"Style 远端核验未完成：{exc}", file=sys.stderr)
        return 4
    except (MigrationError, ValueError, OSError, EOFError) as exc:
        print(f"操作停止：{exc}", file=sys.stderr)
        return 5 if op in {"import", "cleanup", "restore", "resume"} else 2
    finally:
        if logging_on:
            shutdown_logging()


if __name__ == "__main__":
    raise SystemExit(main())
