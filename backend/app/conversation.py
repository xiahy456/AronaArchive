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

"""共享对话历史、可见上下文与独立的记忆提取进度。"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .channel import method_label
from .dialogue_store import DialogueEntry, DialogueStore, logical, qq_content, read_entries
from .life.thought.schema import is_thought_history_marker

EXTRACT_WINDOW_MAX_ROWS = 40
EXTRACT_CARRY_MAX_ROWS = 20
_DT_FMT = "%Y-%m-%dT%H:%M:%S"
_ROLES = frozenset({"user", "assistant", "event"})
_KINDS = frozenset({"speech", "touch", "arrive", "leave"})
_PROACTIVE_MARKERS = frozenset({"【上线】", "【搭话】", "【提醒】", "【回访】", "【心情回访】", "【节日】"})
_PAT_HEAD = "【摸头】"
ARRIVE_TEXT = "老师接上"
LEAVE_TEXT = "老师离开"


def _format_transcript(messages: list[dict[str, str]]) -> str:
    lines: list[str] = []
    for msg in messages:
        role = "老师" if msg["role"] == "user" else "阿洛娜"
        label = method_label(msg.get("method"))
        lines.append(f"[{label}] {role}: {msg['content']}")
    return "\n".join(lines)


def _qq_parts_from_raw(raw: object) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    parts: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        message_id = str(item.get("message_id") or "").strip()
        text = str(item.get("text") or "").strip()
        if not message_id and not text:
            continue
        parts.append({"message_id": message_id, "text": text})
    return parts


@dataclass
class DialogueRound:
    """一次交流可对应多次模型调用；每个已提交的片段只属于一个轮次。"""

    epoch: int
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    seqs: list[int] = field(default_factory=list)
    next_part: int = 0


@dataclass
class ConversationManager:
    max_history_turns: int = 6
    planner_history_hours: float = 6.0
    persist_path: Path | None = None
    _turn_counts: dict[str, int] = field(default_factory=dict, init=False)
    _open: dict[str, DialogueRound] = field(default_factory=dict, init=False)
    _released: set[int] = field(default_factory=set, init=False)
    _extract_carry: list[int] = field(default_factory=list, init=False)
    on_history_change: Callable[[], None] | None = field(default=None, init=False, repr=False)
    on_dialogue_commit: Callable[[], None] | None = field(default=None, init=False, repr=False)

    def __post_init__(self):
        self._store = DialogueStore(self.persist_path)
        self.db_id = self._store.db_id
        self.epoch = self._store.meta()["epoch"]
        self._extract_cursor = self._store.high_water()
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dialogue")
        self.planner_history_hours = max(0.0, float(self.planner_history_hours))
        self.changes = self._store.db.execute(
            "SELECT coalesce(max(change_id),0) FROM dialogue_changes"
        ).fetchone()[0]

    def close(self):
        self._writer.shutdown(wait=True)
        self._store.close()

    async def write(self, fn, *args, **kwargs):
        # 入队前不让出事件循环，确保同秒交错时按实收/发送成功顺序提交。
        task = asyncio.get_running_loop().run_in_executor(self._writer, partial(fn, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # AnyIO 在断开时可能重复取消等待，底层已排队的事务必须继续执行。
            await asyncio.shield(task)
            raise

    def new_round(self) -> DialogueRound:
        with self._store.lock:
            turn = DialogueRound(self.epoch)
            self._open[turn.id] = turn
            return turn

    def notify_commit(self):
        callback = self.on_dialogue_commit
        if callback is not None:
            try:
                callback()
            except Exception:
                logging.getLogger(__name__).warning("对话提交通知失败", exc_info=True)

    def finish_round(self, turn: DialogueRound):
        released = False
        with self._store.lock:
            if self._open.pop(turn.id, None):
                released = True
                self._released.update(seq for seq in turn.seqs if seq <= self._extract_cursor)
        if released:
            self.notify_commit()

    def entries(self):
        """仅供维护和离线对照使用。"""
        with self._store.transaction() as db:
            return read_entries(db, parts=True)

    @property
    def high_water(self):
        return self._store.high_water()

    def page(self, cursor, high_water, limit=200):
        return self._store.page(cursor, high_water, limit)

    def by_ids(self, ids):
        return self._store.by_ids(ids)

    def lookup(self, db_id, seq, revision=None):
        return self._store.lookup(db_id, seq, revision)

    def around(self, seq, radius=3):
        return self._store.around(seq, radius)

    def changes_since(self, cursor, limit=500):
        return self._store.changes(cursor, limit)

    def between(self, start, end=None, *, current=False, unknown=False, spoken=True):
        return self._store.range(
            start, end, epoch=self.epoch if current else None, unknown=unknown, spoken=spoken
        )

    def memory_since(self, since):
        return [
            dict(
                entry.history_line(),
                at=entry.occurred_at or 0.0,
                seq=entry.seq,
                refs=entry.refs,
                db_id=self.db_id,
                epoch=entry.epoch,
            )
            for entry in logical(self.between(since, unknown=True))
        ]

    def valid_refs(self, refs):
        return self._store.valid_refs(refs)

    def last_spoken(self, count=1):
        return self._store.recent(count, epoch=self.epoch)

    def get_history(self, session_id="", *, exclude=(), epoch=None):
        rows = self._store.recent(
            max(1, self.max_history_turns) * 2, epoch=self.epoch if epoch is None else epoch, exclude=exclude
        )
        return [e.history_line() for e in rows]

    def get_planner_history(self, session_id="", *, now=None, exclude=()):
        start = (now or datetime.now()).timestamp() - self.planner_history_hours * 3600
        with self._store.transaction() as db:
            epoch = db.execute("SELECT epoch FROM dialogue_meta").fetchone()[0]
            rows = logical(e for e in self._store.range(start, epoch=epoch) if e.turn_id not in exclude)
            target = max(1, self.max_history_turns) * 2
            if len(rows) < target:
                # 时间回拨时窗口命中不一定是尾部的连续几行。
                keys = {e.group_seq or e.seq for e in rows}
                for e in reversed(self._store.recent(target, epoch=epoch, exclude=exclude)):
                    if (e.group_seq or e.seq) in keys:
                        continue
                    rows.append(e)
                    if len(rows) == target:
                        break
                rows.sort(key=lambda e: e.seq)
        return [e.history_line() for e in rows]

    def histories(self, session_id, turn=None):
        exclude = (turn.id,) if turn else ()
        with self._store.transaction() as db:
            epoch = db.execute("SELECT epoch FROM dialogue_meta").fetchone()[0]
            return (
                self.get_history(session_id, exclude=exclude, epoch=epoch),
                self.get_planner_history(session_id, exclude=exclude),
            )

    def thought_window(self, now, hours):
        anchor = now.replace(microsecond=0).timestamp()
        with self._store.transaction() as db:
            epoch = db.execute("SELECT epoch FROM dialogue_meta").fetchone()[0]
            rows = self._store.range(anchor - 7200 * hours, anchor + 1, epoch=epoch)
            return (
                logical(e for e in rows if e.occurred_at >= anchor - 3600 * hours),
                logical(rows),
                self._store.recent(2, epoch=epoch),
            )

    def append(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        at: datetime | None = None,
        kind: str = "",
        action: str = "",
        method: str = "direct",
        qq_parts: list[dict[str, str]] | None = None,
        turn: DialogueRound | None = None,
    ) -> int | None:
        parts = _qq_parts_from_raw(qq_parts or [])
        text = (content or "").strip()
        if not text and parts:
            text = qq_content(parts)
        if not text or is_thought_history_marker(text) or text in _PROACTIVE_MARKERS:
            return
        stored_role = role if role in _ROLES else "user"
        stored_kind = kind if kind in _KINDS else ""
        stored_action = (action or "").strip()
        if text == _PAT_HEAD or stored_action == "pat_head":
            stored_kind = "touch"
            stored_action = "pat_head"
            stored_role = "user"
        elif stored_kind in {"arrive", "leave"}:
            stored_role = "event"
        elif not stored_kind:
            stored_kind = "speech"
        stored_method = method if method in {"direct", "message"} else "direct"
        stamp = at or datetime.now()
        if stored_method == "message" and turn and not parts:
            parts = [dict(message_id="", text=text)]
        with self._store.lock:
            entry = DialogueEntry(
                role=stored_role,
                kind=stored_kind,
                content=text,
                action=stored_action,
                time=stamp.isoformat(timespec="seconds") if stamp.tzinfo else stamp.strftime(_DT_FMT),
                occurred_at=stamp.timestamp(),
                epoch=turn.epoch if turn else self.epoch,
                turn_id=turn.id if turn else None,
                part_no=turn.next_part if turn else None,
                direction=("in" if stored_role == "user" else "out") if stored_method == "message" else None,
                session_id=session_id or "",
                method=stored_method,
                qq_parts=parts if stored_method == "message" else [],
            )
            try:
                seq = self._store.append(entry)
            except sqlite3.OperationalError:
                if not turn:
                    raise
                # 事务返回失败时即使用相同轮次、段号重试，不能重新发送。
                logging.getLogger(__name__).warning("对话提交异常，复核并重试段号 %d", entry.part_no)
                seq = self._store.append(entry)
            if turn:
                turn.seqs.append(seq)
                turn.next_part += 1
            if stored_role == "user" and entry.epoch == self.epoch:
                self._turn_counts[session_id] = self._turn_counts.get(session_id, 0) + 1
        if turn is None:
            self.notify_commit()
        return seq

    async def record(self, turn, session_id, role, text, **kwargs):
        return await self.write(self.append, session_id, role, text, at=datetime.now(), turn=turn, **kwargs)

    def recall(self, message_id):
        with self._store.lock:
            seq = self._store.recall(message_id.strip())
            if seq:
                self.changes += 1
        if seq and self.on_history_change:
            self.on_history_change()
        return seq

    def remove_qq_message(self, message_id: str) -> bool:
        return self.recall(message_id) is not None

    async def attach_message_id(self, seq, mid):
        await self.write(self._store.attach_message_id, seq, mid)

    def extract_snapshot(self, through=None):
        with self._store.lock:
            rows = self._store.recent(
                EXTRACT_WINDOW_MAX_ROWS, after=self._extract_cursor, through=through, exclude=self._open
            )
            held = self._released.union(self._extract_carry)
            earlier = self._store.by_ids((s for s in held if through is None or s <= through), parts=False)
            rows = sorted(logical(earlier) + rows, key=lambda e: e.seq)[-EXTRACT_WINDOW_MAX_ROWS:]
            high = max([self._extract_cursor] + [r.seq for r in rows])
            return [dict(e.history_line(), seq=e.seq, refs=e.refs, epoch=e.epoch) for e in rows], high

    def pending_extract_entries(self):
        return self.extract_snapshot()[0]

    def pending_extract_high_water(self):
        return self.extract_snapshot()[1]

    def advance_extract_cursor(self, *, keep_pending=False, through_seq=None):
        with self._store.lock:
            mark = self.high_water if through_seq is None else int(through_seq)
            kept = self.extract_snapshot(mark)[0][-EXTRACT_CARRY_MAX_ROWS:] if keep_pending else []
            self._extract_carry = [seq for row in kept for seq, _ in row["refs"]]
            self._released = {seq for seq in self._released if seq > mark}
            self._extract_cursor = max(self._extract_cursor, mark)

    def clear(self, session_id=""):
        with self._store.lock:
            self.epoch = self._store.reset()
            self._turn_counts.clear()

    def turn_count(self, session_id: str) -> int:
        return self._turn_counts.get(session_id, 0)

    def extract_window_turn_count(self) -> int:
        rows = self.pending_extract_entries()
        return sum(1 for msg in rows if msg.get("role") == "user")

    def extract_window_transcript(self) -> str:
        return _format_transcript(self.pending_extract_entries())

    def extract_window_user_texts(self) -> list[str]:
        return [
            str(msg.get("content") or "").strip()
            for msg in self.pending_extract_entries()
            if msg.get("role") == "user" and str(msg.get("content") or "").strip()
        ]

    def drop(self, session_id: str) -> None:
        self._turn_counts.pop(session_id, None)

    def recent_transcript(self, session_id: str, turns: int = 3) -> str:
        history = self.get_history(session_id)
        slice_msgs = history[-(turns * 2) :]
        return _format_transcript(slice_msgs)
