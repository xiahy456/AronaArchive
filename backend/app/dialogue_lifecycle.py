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

"""服务和离线工具共用的停写、预检与保留策略。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import socket
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .conversation import ConversationManager
from .dialogue_store import inspect_db, read_only

logger = logging.getLogger(__name__)


@contextmanager
def exclusive(path: Path):
    """不在源或目标目录写锁文件；进程退出后由操作系统释放。"""
    name = "arona-dialogue-" + hashlib.sha256(os.fsencode(os.path.normcase(path.resolve()))).hexdigest()
    error = f"对话历史正在使用，请先停止所有后端和维护进程：{path}"
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        api.CreateMutexW.restype = wintypes.HANDLE
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = api.CreateMutexW(None, False, "Global\\" + name)
        if not handle:
            raise OSError(error)
        try:
            if ctypes.get_last_error() == 183:
                raise OSError(error)
            yield
        finally:
            api.CloseHandle(handle)
    else:
        import fcntl
        import tempfile

        with (Path(tempfile.gettempdir()) / name).open("a+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OSError(error) from exc
            yield


def require_stopped(config):
    # 旧服务没有进程锁。仅在本机试绑定，避免把防火墙超时误判为已停服。
    host = config.server.host or "127.0.0.1"
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            if os.name == "nt":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind((host, config.server.port))
    except OSError as exc:
        raise ValueError("本机后端端口被占用或无法确认停服，请检查配置并停止全部服务") from exc


def legacy_rows(raw: bytes):
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("旧对话文件空白、损坏或无法解码，请核对路径、原文件及备份") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("entries"), list):
        raise ValueError("旧对话文件缺少有效的 entries 数组，请核对备份")
    return doc["entries"]


def startup_check(source, target):
    try:
        target.stat()
    except FileNotFoundError:
        if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise ValueError("缺少主库且存在残留日志，请先恢复完整备份")
        status = "missing"
    else:
        with read_only(target) as db:
            meta = inspect_db(db)
        status = "ready" if meta["has_rows"] else "empty"
        if meta["used"] or meta["migrated"]:
            return status
    try:
        raw = source.read_bytes()
    except FileNotFoundError:
        return status
    if legacy_rows(raw):
        raise ValueError(
            f"发现尚未迁移的旧记录：{source}。目标库缺失或从未使用：{target}。本次启动已停止。\n"
            "请停服后在 backend/ 下依次运行 python scripts/migrate_dialogue.py --dry-run、"
            "python scripts/migrate_dialogue.py、python scripts/migrate_dialogue.py --verify-only。"
            "便携包请使用包内 Python。确认放弃旧历史时请自行移走旧文件。"
        )
    return status


def preview(db, cutoff):
    unknown = db.execute("SELECT count(*) FROM dialogue_entries WHERE occurred_at IS NULL").fetchone()[0]
    match = db.execute("SELECT count(*) FROM dialogue_entries WHERE occurred_at<?", (cutoff,)).fetchone()[0]
    return match, unknown


def cleanup(history, policy, now=None):
    if policy.keep_forever:
        return 0
    store = history._store
    started = time.time() if now is None else now
    days = policy.retention_days
    meta = store.meta()
    if meta["cleanup_days"] == days and meta["cleanup_cutoff"] is not None:
        cutoff, high = meta["cleanup_cutoff"], meta["cleanup_high"]
    else:
        cutoff, high = started - days * 86400, store.high_water()
        with store.transaction(write=True) as db:
            db.execute(
                "UPDATE dialogue_meta SET cleanup_cutoff=?,cleanup_high=?,cleanup_days=?",
                (cutoff, high, days),
            )
    count = 0
    while True:
        with store.lock:
            deleted = store.delete_batch(cutoff, high, "retention")
            if not deleted:
                break
            history.changes += 1
        count += len(deleted)
    if count and history.on_history_change:
        history.on_history_change()
    with store.transaction(write=True) as db:
        db.execute("UPDATE dialogue_meta SET cleanup_cutoff=NULL,cleanup_high=NULL,cleaned_at=?", (started,))
        unknown = db.execute("SELECT count(*) FROM dialogue_entries WHERE occurred_at IS NULL").fetchone()[0]
    logger.info("【对话历史】到期清理 %d 条，保留时间未知 %d 条，截止 UTC 秒 %.3f", count, unknown, cutoff)
    return count


async def retention_loop(history, policy):
    if policy.keep_forever:
        return
    while True:
        # 定期与墙钟对齐，恢复运行后补跑错过的任务。
        await asyncio.sleep(60)
        try:
            last = history._store.meta()["cleaned_at"]
            if last is None or time.time() >= last + 86400:
                task = asyncio.create_task(asyncio.to_thread(cleanup, history, policy))
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    await task
                    raise
        except (OSError, sqlite3.Error):
            logger.exception("【对话历史】清理失败，将从已提交批次继续")


@contextmanager
def open_history(config):
    source, target = config.dialogue_paths()
    policy = config.conversation
    with exclusive(target):
        try:
            status = startup_check(source, target)
            history = ConversationManager(policy.max_history_turns, policy.planner_history_hours, target)
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            raise ValueError(f"目标库：{target}；旧文件：{source}。{exc}。请检查配置或恢复备份。") from exc
        try:
            if not policy.keep_forever:
                # 先完成被中断的固定范围，再按本次启动时间覆盖停机期间新到期的记录。
                pending = history._store.meta()["cleanup_cutoff"] is not None
                cleanup(history, policy)
                if pending:
                    cleanup(history, policy)
            with history._store.lock:
                if not history._store.db.execute("SELECT 1 FROM dialogue_entries LIMIT 1").fetchone():
                    reason = "未找到历史记录库" if status == "missing" else "历史记录库为空"
                    logger.warning(
                        "!!! 【对话历史】%s：%s。首次使用可忽略；否则核对 conversation.persist_path 和备份。",
                        reason,
                        target,
                    )
            yield history
        finally:
            history.close()
