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

"""旧对话文件的离线校验、备份、导入和独立复核。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .conversation import _KINDS, _PROACTIVE_MARKERS, _ROLES, is_thought_history_marker
from .dialogue_lifecycle import legacy_rows
from .dialogue_store import (
    DialogueEntry,
    DialogueStore,
    check_integrity,
    inspect_db,
    parse_time,
    qq_content,
    read_entries,
    read_only,
)


@contextmanager
def protected_source(path: Path):
    if os.name != "nt":
        import fcntl

        with path.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            yield stream.read()
        return
    # 旧服务通过替换 JSON 保存，Windows 必须同时排除写入和删除共享。
    import ctypes
    import msvcrt
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    api.CreateFileW.restype = wintypes.HANDLE
    handle = api.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise OSError(f"无法独占旧文件，请检查路径、权限及服务是否已停止：{path}")
    with os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY), "rb") as stream:
        yield stream.read()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _text(row, name):
    value = row.get(name, "")
    if not isinstance(value, str):
        raise ValueError(f"{name} 应为字符串")
    return value


def _decode(row, previous):
    if not isinstance(row, dict):
        raise ValueError("记录应为对象")
    seq = row.get("seq")
    if seq is None:
        seq = previous + 1
    if type(seq) is not int or seq <= previous or seq >= 2**63 - 1:
        raise ValueError("seq 非法、重复、乱序或缺失区间无法补齐")
    role, kind = _text(row, "role"), _text(row, "kind")
    if role not in _ROLES or kind not in _KINDS:
        raise ValueError("role 或 kind 非法")
    raw_parts = row.get("qq_parts", [])
    if not isinstance(raw_parts, list):
        raise ValueError("qq_parts 应为数组")
    parts = []
    for i, part in enumerate(raw_parts):
        if not isinstance(part, dict):
            raise ValueError(f"分段 {i} 非法")
        mid = part.get("message_id")
        if mid is not None and type(mid) not in (int, str):
            raise ValueError(f"分段 {i} 消息 ID 非法")
        text = _text(part, "text")
        mid = "" if mid is None else str(mid).strip()
        if not mid and not text.strip():
            raise ValueError(f"分段 {i} 缺少 ID 和内容")
        parts.append(dict(message_id=mid, text=text))
    content = _text(row, "content")
    if not content.strip():
        content = qq_content(parts)
    if not content:
        raise ValueError("缺少正文和合法分段")
    raw_time = _text(row, "time")
    return DialogueEntry(
        role,
        kind,
        content,
        _text(row, "action"),
        raw_time,
        _text(row, "session_id"),
        _text(row, "method"),
        parts,
        seq,
        parse_time(raw_time),
    )


def parse_legacy(raw: bytes):
    rows = legacy_rows(raw)
    entries, errors = [], []
    highest = 0
    stats = dict(
        source_count=len(rows),
        thought_markers=0,
        system_markers=0,
        generated_content=0,
        assigned_seq=0,
        unknown_time=0,
        parts=0,
        normalized_ids=0,
    )
    for index, row in enumerate(rows):
        try:
            entry = _decode(row, highest)
        except ValueError as exc:
            errors.append(f"entries[{index}]: {exc}")
            continue
        highest = entry.seq
        if is_thought_history_marker(entry.content):
            stats["thought_markers"] += 1
            continue
        if entry.content.strip() in _PROACTIVE_MARKERS:
            stats["system_markers"] += 1
            continue
        stats["assigned_seq"] += row.get("seq") is None
        stats["generated_content"] += not row.get("content", "").strip()
        stats["unknown_time"] += entry.occurred_at is None
        stats["parts"] += len(entry.qq_parts)
        stats["normalized_ids"] += sum(
            a.get("message_id") != b["message_id"] for a, b in zip(row.get("qq_parts", []), entry.qq_parts)
        )
        entries.append(entry)
    if errors:
        raise ValueError("\n".join(errors))
    dates = [e.occurred_at for e in entries if e.occurred_at is not None]
    stats.update(
        imported=len(entries),
        high=highest,
        first=entries[0].seq if entries else None,
        last=entries[-1].seq if entries else None,
        earliest=min(dates, default=None),
        latest=max(dates, default=None),
    )
    return entries, stats


def backup_sqlite(source, target, *, live=False):
    # 备份支持运行中的 WAL 库，必须让 SQLite 自己固定一致的已提交快照。
    uri = source.resolve().as_uri() + "?mode=ro"
    reader = closing(sqlite3.connect(uri, uri=True, timeout=2)) if live else read_only(source)
    with reader as db, closing(sqlite3.connect(target)) as copy:
        db.execute("PRAGMA foreign_keys=ON")
        copy.execute("PRAGMA foreign_keys=ON")
        db.backup(copy)
        copy.execute("PRAGMA journal_mode=DELETE")
        check_integrity(copy)


def verify(target, entries, stats, checksum, *, pristine=False):
    with read_only(target) as db:
        meta = inspect_db(db)
        check_integrity(db)
        high = stats["high"]
        if (
            not meta["migrated"]
            or meta["source_hash"] != checksum
            or meta["import_high"] != high
            or meta["imported"] != len(entries)
            or pristine
            and meta["high"] != high
        ):
            raise ValueError("迁移标记、来源或分配上界不匹配")
        actual = {e.seq: e for e in read_entries(db, "seq<=?", (high,), parts=True)}
        expected = {e.seq: e for e in entries}
        for change in db.execute("SELECT * FROM dialogue_changes WHERE seq<=? ORDER BY change_id", (high,)):
            seq = change["seq"]
            if pristine or seq not in expected or change["old_revision"] != expected[seq].revision:
                raise ValueError(f"无法解释的历史变更 seq={seq}")
            if change["new_revision"] is None:
                del expected[seq]
            else:
                e = expected[seq]
                parts = [p for p in e.qq_parts if p["message_id"] != change["recalled_id"]]
                expected[seq] = replace(e, content=qq_content(parts), qq_parts=parts, revision=e.revision + 1)
        if actual != expected:
            raise ValueError("导入字段、时间、分段或行数不符，请核对原文件、时区与变更日志")
        count = db.execute("SELECT count(*) FROM dialogue_entries").fetchone()[0]
        print(
            f"核验通过：导入 {len(entries)}，旧记录现存 {len(actual)}，当前总数 {count}，下一号 {meta['high'] + 1}"
        )


def migrate(source, target, raw, policy, *, dry=False, verify_only=False):
    rows, stats = parse_legacy(raw)
    checksum = digest(raw)
    cutoff = time.time() - policy.retention_days * 86400
    aged = sum(e.occurred_at is not None and e.occurred_at < cutoff for e in rows)
    print(
        "预检",
        json.dumps(stats, ensure_ascii=False),
        "截止 UTC 秒",
        cutoff,
        "预计首次清理",
        0 if policy.keep_forever else aged,
    )
    existing = None
    if target.exists():
        with read_only(target) as db:
            existing = inspect_db(db)
            if existing["migrated"] or verify_only:
                verify(target, rows, stats, checksum)
                return
            if existing["used"] or existing["has_rows"] or existing["epoch"]:
                raise ValueError("目标已使用，禁止合并或覆盖")
            check_integrity(db)
            print("目标为未使用空库，正式导入需要确认替换")
    elif verify_only:
        raise ValueError("核验失败：目标库不存在")
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("目标仍有 SQLite 旁文件，请停服核对完整备份及检查点")
    parent = next(p for p in target.parents if p.exists())
    if shutil.disk_usage(parent).free < len(raw) * 2 + 65536:
        raise ValueError("备份和临时导入空间不足")
    if dry:
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex
    backup = target.parent / "dialogue_backups" / stamp
    backup.mkdir(parents=True)
    print("备份目录：", backup)
    original = backup / "original.json"
    original.write_bytes(raw)
    if digest(original.read_bytes()) != checksum:
        raise ValueError("原文件备份核验失败")
    manifest = dict(
        stats,
        format_version=1,
        sha256=checksum,
        bytes=len(raw),
        source=str(source),
        target=str(target),
        mtime_ns=source.stat().st_mtime_ns,
        created_at=time.time(),
    )
    (backup / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if existing:
        backup_sqlite(target, backup / "unused.db")
        if input("确认替换已备份的未使用空库？输入 REPLACE：").strip() != "REPLACE":
            raise ValueError("已取消替换")
    temporary = target.with_name(f".{target.stem}.{stamp}.db")
    with closing(DialogueStore(temporary, wal=False)) as store, store.transaction(write=True) as db:
        for e in rows:
            store.insert(db, e)
        if stats["high"]:
            db.execute("DELETE FROM sqlite_sequence WHERE name='dialogue_entries'")
            db.execute("INSERT INTO sqlite_sequence VALUES('dialogue_entries',?)", (stats["high"],))
        db.execute(
            "UPDATE dialogue_meta SET migrated=1,used=1,source_hash=?,imported=?,import_high=?",
            (checksum, len(rows), stats["high"]),
        )
    verify(temporary, rows, stats, checksum, pristine=True)
    if digest(source.read_bytes()) != checksum:
        raise ValueError("迁移过程中源文件变化，已停止发布")
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("目标出现新日志，请先停服检查")
    if existing:
        with read_only(target) as db:
            if inspect_db(db) != existing:
                raise ValueError("目标已变化，请重新预检")
        os.replace(temporary, target)
    elif os.name == "nt":
        os.rename(temporary, target)  # Windows 上存在同名目标则失败
    else:
        os.link(temporary, target)
        temporary.unlink()
    verify(target, rows, stats, checksum, pristine=True)
    print("迁移成功。保留原文件，请独立核验并将 conversation.persist_path 指向", target)
