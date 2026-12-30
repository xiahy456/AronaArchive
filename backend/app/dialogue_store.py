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

"""对话库的文件身份、事务、原始时序及逻辑发言查询。"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager, closing
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

APP_ID = 0x4152444C  # ARDL
VERSION = 1
SPOKEN = "role IN ('user','assistant')"
SCHEMA = f"""
PRAGMA application_id={APP_ID};
PRAGMA user_version={VERSION};
CREATE TABLE dialogue_meta (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    db_id TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0,
    migrated INTEGER NOT NULL DEFAULT 0, source_hash TEXT, imported INTEGER, import_high INTEGER,
    epoch INTEGER NOT NULL DEFAULT 0, after_seq INTEGER NOT NULL DEFAULT 0,
    cleanup_cutoff REAL, cleanup_high INTEGER, cleanup_days INTEGER, cleaned_at REAL
);
CREATE TABLE dialogue_entries (
    seq INTEGER PRIMARY KEY AUTOINCREMENT CHECK(seq>0),
    role TEXT NOT NULL CHECK(role IN ('user','assistant','event')),
    kind TEXT NOT NULL CHECK(kind IN ('speech','touch','arrive','leave')),
    content TEXT NOT NULL, action TEXT NOT NULL, time TEXT NOT NULL, session_id TEXT NOT NULL,
    method TEXT NOT NULL, occurred_at REAL, revision INTEGER NOT NULL DEFAULT 1,
    epoch INTEGER NOT NULL, turn_id TEXT, direction TEXT, part_no INTEGER, group_seq INTEGER,
    UNIQUE(turn_id, part_no)
);
CREATE TABLE dialogue_qq_parts (
    entry_seq INTEGER NOT NULL REFERENCES dialogue_entries(seq) ON DELETE CASCADE,
    part_index INTEGER NOT NULL, message_id TEXT NOT NULL, text TEXT NOT NULL,
    PRIMARY KEY(entry_seq, part_index)
);
CREATE TABLE dialogue_boundaries (
    epoch INTEGER PRIMARY KEY, after_seq INTEGER NOT NULL, reset_at REAL NOT NULL
);
CREATE TABLE dialogue_changes (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT, reason TEXT NOT NULL,
    seq INTEGER NOT NULL, old_revision INTEGER NOT NULL, new_revision INTEGER,
    changed_at REAL NOT NULL, recalled_id TEXT
);
CREATE INDEX dialogue_time ON dialogue_entries(occurred_at, seq);
CREATE INDEX dialogue_speech ON dialogue_entries(seq DESC) WHERE {SPOKEN};
CREATE INDEX dialogue_context ON dialogue_entries(epoch, seq DESC) WHERE {SPOKEN};
CREATE INDEX dialogue_context_time ON dialogue_entries(epoch, occurred_at, seq) WHERE {SPOKEN};
CREATE INDEX dialogue_mid ON dialogue_qq_parts(message_id,entry_seq DESC);
CREATE INDEX dialogue_changed ON dialogue_changes(seq, change_id);
CREATE INDEX dialogue_recalled ON dialogue_changes(recalled_id, seq DESC) WHERE recalled_id IS NOT NULL;
"""


def parse_time(raw: str) -> float | None:
    """没有偏移的旧时间由操作系统按当日的本地时区解释。"""
    try:
        stamp = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if stamp.tzinfo is None and stamp.replace(fold=0).timestamp() != stamp.replace(fold=1).timestamp():
            return None  # 重复/不存在的本地时间，不能据此删除
        return stamp.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


@dataclass
class DialogueEntry:
    role: str
    kind: str
    content: str
    action: str = ""
    time: str = ""
    session_id: str = ""
    method: str = ""
    qq_parts: list[dict[str, str]] = field(default_factory=list)
    seq: int = 0
    occurred_at: float | None = None
    revision: int = 1
    epoch: int = 0
    turn_id: str | None = None
    direction: str | None = None
    part_no: int | None = None
    group_seq: int | None = None
    refs: tuple[tuple[int, int], ...] = ()

    def history_line(self) -> dict[str, str]:
        return dict(role=self.role, content=self.content, time=self.time, method=self.method)

    def to_dict(self) -> dict[str, Any]:
        result = dict(
            role=self.role,
            kind=self.kind,
            content=self.content,
            action=self.action,
            time=self.time,
            session_id=self.session_id,
            seq=self.seq,
        )
        if self.method:
            result["method"] = self.method
        if self.qq_parts:
            result["qq_parts"] = list(self.qq_parts)
        return result


def qq_content(parts: list[dict[str, str]]) -> str:
    return "\n".join(p["text"].strip() for p in parts if p["text"].strip()) or ("（图片）" if parts else "")


def logical(rows: Iterable[DialogueEntry]) -> list[DialogueEntry]:
    result = []
    pending = []

    def flush():
        last = pending[-1]
        result.append(
            replace(
                last,
                content="\n".join(e.content for e in pending),
                refs=tuple((e.seq, e.revision) for e in pending),
            )
        )
        pending.clear()

    for row in rows:
        if pending and (not row.group_seq or pending[-1].group_seq != row.group_seq):
            flush()
        pending.append(row)
    if pending:
        flush()
    return result


def high_water(db: sqlite3.Connection) -> int:
    row = db.execute("SELECT seq FROM sqlite_sequence WHERE name='dialogue_entries'").fetchone()
    return row[0] if row else 0


def dialogue_boundary(db: sqlite3.Connection) -> tuple[str, int, int]:
    """一个 SQLite 读快照里的真实边界。changes 内存计数不能用于持久化消费。"""
    return tuple(db.execute("""SELECT db_id,
        coalesce((SELECT seq FROM sqlite_sequence WHERE name='dialogue_entries'),0),
        coalesce((SELECT max(change_id) FROM dialogue_changes),0)
        FROM dialogue_meta WHERE singleton=1""").fetchone())


def change_page(db, cursor, limit=500):
    if limit < 1:
        raise ValueError("分页条数必须为正")
    return [dict(r) for r in db.execute(
        "SELECT * FROM dialogue_changes WHERE change_id>? ORDER BY change_id LIMIT ?", (cursor, limit)
    )]


def inspect_db(db: sqlite3.Connection) -> dict:
    if (
        db.execute("PRAGMA application_id").fetchone()[0] != APP_ID
        or db.execute("PRAGMA user_version").fetchone()[0] != VERSION
    ):
        raise ValueError("对话库标识或版本不匹配")
    # 即便是空表，也要在执行任何写操作前核实全部列、索引及外键。
    with closing(sqlite3.connect(":memory:")) as expected:
        expected.executescript(SCHEMA)
        sql = "SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        if dict(db.execute(sql)) != dict(expected.execute(sql)):
            raise ValueError("对话库结构不完整或包含其他业务表")
    row = db.execute("SELECT * FROM dialogue_meta WHERE singleton=1").fetchone()
    if row is None:
        raise ValueError("缺少对话库元数据")
    meta = dict(row)
    if str(uuid.UUID(str(meta["db_id"]))) != meta["db_id"]:
        raise ValueError("对话库 UUID 无效")
    high = high_water(db)
    has_rows = bool(db.execute("SELECT 1 FROM dialogue_entries LIMIT 1").fetchone())
    last = db.execute("SELECT max(seq) FROM dialogue_entries").fetchone()[0] or 0
    boundary = db.execute(
        "SELECT epoch,after_seq FROM dialogue_boundaries ORDER BY epoch DESC LIMIT 1"
    ).fetchone()
    changed = db.execute("SELECT max(seq) FROM dialogue_changes").fetchone()[0] or 0
    if (
        meta["used"] not in (0, 1)
        or meta["migrated"] not in (0, 1)
        or (high or has_rows)
        and not meta["used"]
        or high < last
        or high < changed
        or (meta["used"] and not high and not meta["migrated"])
        or meta["epoch"] < 0
        or not 0 <= meta["after_seq"] <= high
        or tuple(boundary or (0, 0)) != (meta["epoch"], meta["after_seq"])
    ):
        raise ValueError("对话库使用记录或上下文起点异常")
    if meta["migrated"]:
        if (
            not meta["used"]
            or len(meta["source_hash"] or "") != 64
            or set(meta["source_hash"]) - set("0123456789abcdef")
            or meta["imported"] is None
            or not 0 <= meta["imported"] <= meta["import_high"] <= high
        ):
            raise ValueError("迁移完成标记不完整")
    elif any(meta[k] is not None for k in ("source_hash", "imported", "import_high")):
        raise ValueError("迁移尚未完成")
    return dict(meta, high=high, has_rows=has_rows)


@contextmanager
def read_only(path: Path):
    # immutable 只能用于停写且没有 WAL 的文件；否则可能看不到已提交的尾部。
    if not path.is_file():
        raise ValueError(f"找不到对话库：{path}")
    wal = Path(str(path) + "-wal")
    if Path(str(path) + "-journal").exists():
        raise ValueError("检测到未处理的回滚日志，请先保留完整副本并恢复")
    with ExitStack() as stack:
        if wal.exists() and wal.stat().st_size:
            # SQLite 即使 mode=ro 也可能创建/修改 -shm。停服核验仅在私有副本恢复 WAL。
            def signature():
                return [(s.st_ino, s.st_size, s.st_mtime_ns) for s in (path.stat(), wal.stat())]

            before = signature()
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="arona-dialogue-")))
            copy = tmp / "snapshot.db"
            shutil.copyfile(path, copy)
            shutil.copyfile(wal, tmp / "snapshot.db-wal")
            if before != signature():
                raise ValueError("对话库或 WAL 正在变化，请先停止写入")
            db = stack.enter_context(closing(sqlite3.connect(copy, timeout=2)))
        else:
            uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
            db = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=2)))
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA query_only=ON")
        yield db


def check_integrity(db: sqlite3.Connection):
    if (
        db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        or db.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise ValueError("对话库完整性或外键检查失败")


def _chunks(ids):
    items = sorted(set(ids))
    for i in range(0, len(items), 500):
        batch = items[i : i + 500]
        yield ",".join("?" for _ in batch), batch


def read_entries(db, where="1", params=(), *, parts=False, index=""):
    # 对时间窗口先做范围检索，避免为满足 ORDER BY seq 而遍历所有发言。
    index = f"INDEXED BY {index}" if index else ""
    entries = [
        DialogueEntry(**r)
        for r in db.execute(f"SELECT * FROM dialogue_entries {index} WHERE {where} ORDER BY seq", params)
    ]
    if parts:
        lookup = {e.seq: e for e in entries}
        for marks, ids in _chunks(lookup):
            for seq, mid, text in db.execute(
                f"SELECT entry_seq,message_id,text FROM dialogue_qq_parts WHERE entry_seq IN ({marks}) "
                "ORDER BY entry_seq,part_index",
                ids,
            ):
                lookup[seq].qq_parts.append(dict(message_id=mid, text=text))
    return entries


class DialogueStore:
    def __init__(self, path: Path | None, *, wal=True):
        self.path = path
        self.lock = threading.RLock()
        create = path is None
        if path is not None:
            if path.suffix.lower() != ".db":
                raise ValueError("对话库必须使用独立的 .db 文件")
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                path.touch(exist_ok=False)
                create = True
            except FileExistsError:
                with read_only(path) as db:
                    inspect_db(db)
        self.db = db = sqlite3.connect(path or ":memory:", timeout=2, check_same_thread=False)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if create:
                db.executescript("BEGIN IMMEDIATE;" + SCHEMA)
                db.execute("INSERT INTO dialogue_meta(singleton,db_id) VALUES (1,?)", (str(uuid.uuid4()),))
                db.commit()
            meta = inspect_db(db)
            self.db_id = meta["db_id"]
            if wal and path is not None:
                db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            self.reader = db
            self._read_lock = self.lock
            if wal and path is not None:
                self._read_lock = threading.RLock()
                self.reader = sqlite3.connect(
                    path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2, check_same_thread=False
                )
                self.reader.row_factory = sqlite3.Row
                self.reader.execute("PRAGMA foreign_keys=ON")
                self.reader.execute("PRAGMA query_only=ON")
        except BaseException:
            if getattr(self, "reader", db) is not db:
                self.reader.close()
            db.close()
            raise

    def close(self):
        with self.lock, self._read_lock:
            if self.reader is not self.db:
                self.reader.close()
            self.db.close()

    @contextmanager
    def transaction(self, *, write=False):
        db, lock = (self.db, self.lock) if write else (self.reader, self._read_lock)
        with lock:
            if not write and db.in_transaction:
                yield db
                return
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    def meta(self):
        with self.lock:
            return dict(self.db.execute("SELECT * FROM dialogue_meta").fetchone())

    def high_water(self):
        with self.lock:
            return high_water(self.db)

    @staticmethod
    def insert(db, entry: DialogueEntry) -> int:
        cursor = db.execute(
            """INSERT INTO dialogue_entries
            (seq,role,kind,content,action,time,session_id,method,occurred_at,epoch,turn_id,direction,part_no,group_seq)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                entry.seq or None,
                entry.role,
                entry.kind,
                entry.content,
                entry.action,
                entry.time,
                entry.session_id,
                entry.method,
                entry.occurred_at,
                entry.epoch,
                entry.turn_id,
                entry.direction,
                entry.part_no,
                entry.group_seq,
            ),
        )
        seq = cursor.lastrowid
        db.executemany(
            "INSERT INTO dialogue_qq_parts VALUES (?,?,?,?)",
            ((seq, i, p["message_id"], p["text"]) for i, p in enumerate(entry.qq_parts)),
        )
        return seq

    def append(self, entry: DialogueEntry) -> int:
        with self.transaction(write=True) as db:
            if entry.turn_id:
                saved = db.execute(
                    "SELECT seq,role,content,method FROM dialogue_entries WHERE turn_id=? AND part_no=?",
                    (entry.turn_id, entry.part_no),
                ).fetchone()
                if saved:
                    if tuple(saved)[1:] != (entry.role, entry.content, entry.method):
                        raise ValueError("轮次段号冲突，停止写入")
                    return saved["seq"]
            if entry.turn_id and entry.method == "message":
                last = db.execute(
                    "SELECT seq,group_seq,turn_id,role,method,epoch FROM dialogue_entries WHERE seq=?",
                    (high_water(db),),
                ).fetchone()
                if last and tuple(last)[2:] == (entry.turn_id, entry.role, entry.method, entry.epoch):
                    entry.group_seq = last["group_seq"] or last["seq"]
            seq = self.insert(db, entry)
            if entry.turn_id and entry.method == "message" and entry.group_seq is None:
                db.execute("UPDATE dialogue_entries SET group_seq=seq WHERE seq=?", (seq,))
            db.execute("UPDATE dialogue_meta SET used=1 WHERE used=0")
            return seq

    def reset(self):
        with self.transaction(write=True) as db:
            db.execute("UPDATE dialogue_meta SET epoch=epoch+1,after_seq=?", (high_water(db),))
            db.execute(
                "INSERT INTO dialogue_boundaries SELECT epoch,after_seq,? FROM dialogue_meta", (time.time(),)
            )
            return db.execute("SELECT epoch FROM dialogue_meta").fetchone()[0]

    def page(self, cursor: int, high: int, limit: int):
        if limit <= 0:
            raise ValueError("分页条数必须为正")
        with self.transaction() as db:
            return read_entries(
                db,
                "seq IN (SELECT seq FROM dialogue_entries WHERE seq>? AND seq<=? ORDER BY seq LIMIT ?)",
                (cursor, high, limit),
                parts=True,
            )

    def around(self, seq: int, radius: int):
        if radius < 0:
            raise ValueError("半径不能为负")
        with self.transaction() as db:
            return read_entries(
                db,
                "seq=? OR seq IN (SELECT seq FROM dialogue_entries WHERE seq<? ORDER BY seq DESC LIMIT ?) "
                "OR seq IN (SELECT seq FROM dialogue_entries WHERE seq>? ORDER BY seq LIMIT ?)",
                (seq, seq, radius, seq, radius),
                parts=True,
            )

    def by_ids(self, ids, *, parts=True):
        with self.transaction() as db:
            return [
                row
                for marks, batch in _chunks(ids)
                for row in read_entries(db, f"seq IN ({marks})", batch, parts=parts)
            ]

    def lookup(self, db_id, seq, revision=None):
        if db_id != self.db_id:
            return "wrong_database", None
        with self.transaction() as db:
            rows = read_entries(db, "seq=?", (seq,), parts=True)
            if rows:
                if revision is not None and rows[0].revision != revision:
                    return "changed", None
                return "found", rows[0]
            deleted = db.execute("SELECT 1 FROM dialogue_changes WHERE seq=? LIMIT 1", (seq,)).fetchone()
            return ("deleted" if deleted else "missing"), None

    def range(self, start, end=None, *, epoch=None, unknown=False, spoken=True):
        base = SPOKEN if spoken else "1"
        index = "dialogue_time"
        args = []
        if epoch is not None:
            base += " AND epoch=?"
            args.append(epoch)
            if spoken:
                index = "dialogue_context_time"
        condition = "occurred_at>=?"
        bounds = [start]
        if end is not None:
            condition += " AND occurred_at<?"
            bounds.append(end)
        with self.transaction() as db:
            rows = read_entries(db, f"{base} AND {condition}", args + bounds, index=index, parts=not spoken)
            if unknown:
                rows.extend(
                    read_entries(db, f"{base} AND occurred_at IS NULL", args, index=index, parts=not spoken)
                )
                if start > 0:
                    rows.extend(
                        read_entries(db, f"{base} AND occurred_at=0", args, index=index, parts=not spoken)
                    )
                rows.sort(key=lambda r: r.seq)
        return rows

    def recent(self, count, *, epoch=None, after=0, through=None, exclude=()):
        """按 seq 反向取完整发言组，长分段不会挤掉之前的发言。"""
        where = SPOKEN + " AND seq>?"
        args = [after]
        if epoch is not None:
            where += " AND epoch=?"
            args.append(epoch)
        if through is not None:
            where += " AND seq<=?"
            args.append(through)
        found = []
        groups = 0
        excluded = set(exclude)
        with self.transaction() as db:
            for row in db.execute(f"SELECT * FROM dialogue_entries WHERE {where} ORDER BY seq DESC", args):
                if row["turn_id"] in excluded:
                    continue
                if not found or not row["group_seq"] or found[-1].group_seq != row["group_seq"]:
                    groups += 1
                    if groups > count:
                        break
                found.append(DialogueEntry(**row))
        return logical(reversed(found))

    def changes(self, cursor=0, limit=500):
        with self.lock:
            return change_page(self.db, cursor, limit)

    def valid_refs(self, refs):
        expected = dict(refs)
        with self.lock:
            actual = {
                seq: rev
                for marks, ids in _chunks(expected)
                for seq, rev in self.db.execute(
                    f"SELECT seq,revision FROM dialogue_entries WHERE seq IN ({marks})", ids
                )
            }
        return actual == expected

    def recall(self, mid: str):
        if not mid:
            return None
        with self.transaction(write=True) as db:
            row = db.execute(
                """SELECT e.seq,e.revision FROM dialogue_qq_parts p
                JOIN dialogue_entries e ON e.seq=p.entry_seq WHERE p.message_id=? AND e.role='user'
                ORDER BY p.entry_seq DESC LIMIT 1""",
                (mid,),
            ).fetchone()
            if row is None:
                return None
            seq, revision = row
            if db.execute(
                "SELECT 1 FROM dialogue_changes WHERE recalled_id=? AND seq>=? LIMIT 1", (mid, seq)
            ).fetchone():
                return None
            db.execute("DELETE FROM dialogue_qq_parts WHERE entry_seq=? AND message_id=?", (seq, mid))
            kept = [
                dict(p)
                for p in db.execute(
                    "SELECT text FROM dialogue_qq_parts WHERE entry_seq=? ORDER BY part_index", (seq,)
                )
            ]
            if kept:
                db.execute(
                    "UPDATE dialogue_entries SET content=?,revision=revision+1 WHERE seq=?",
                    (qq_content(kept), seq),
                )
            else:
                db.execute("DELETE FROM dialogue_entries WHERE seq=?", (seq,))
            db.execute(
                "INSERT INTO dialogue_changes(reason,seq,old_revision,new_revision,changed_at,recalled_id) "
                "VALUES ('recall',?,?,?,?,?)",
                (seq, revision, revision + 1 if kept else None, time.time(), mid),
            )
            return seq

    def attach_message_id(self, seq, mid):
        with self.transaction(write=True) as db:
            db.execute(
                "UPDATE dialogue_qq_parts SET message_id=? WHERE entry_seq=? AND message_id=''", (mid, seq)
            )

    def delete_batch(self, cutoff, high, reason, limit=500):
        if reason not in ("retention", "manual") or limit < 1 or (reason == "retention" and cutoff is None):
            raise ValueError("无效的删除范围")
        with self.transaction(write=True) as db:
            where, args = "seq<=?", [high]
            if cutoff is not None:
                where += " AND occurred_at<?"
                args.append(cutoff)
            index = "INDEXED BY dialogue_time" if cutoff is not None else ""
            rows = db.execute(
                f"SELECT seq,revision FROM dialogue_entries {index} WHERE {where} LIMIT ?", (*args, limit)
            ).fetchall()
            now = time.time()
            db.executemany(
                "INSERT INTO dialogue_changes(reason,seq,old_revision,changed_at) VALUES(?,?,?,?)",
                ((reason, seq, rev, now) for seq, rev in rows),
            )
            db.executemany("DELETE FROM dialogue_entries WHERE seq=?", ((seq,) for seq, _ in rows))
            return [seq for seq, _ in rows]
