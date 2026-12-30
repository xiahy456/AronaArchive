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

"""原始时序、窗口、撤回、进度与 WAL 快照。"""

from __future__ import annotations

import asyncio
import os
import sys
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.conversation import ConversationManager
from app.dialogue_store import parse_time
from app.stance.stance_loop import format_day_transcript
from scripts.migrate_memory_v2 import backup_memory, restore_memory


class Tests(unittest.TestCase):
    def setUp(self):
        self.history = ConversationManager(max_history_turns=1)
        self.addCleanup(self.history.close)

    def test_order_and_grouping(self):
        cm = self.history
        at = datetime(2026, 12, 30, 11, 30)
        turn = cm.new_round()
        for i, (role, text) in enumerate(
            [
                ("user", "终于做完了"),
                ("assistant", "好耶！"),
                ("user", "我喜欢这个反应"),
                ("assistant", "那当然啦"),
            ]
        ):
            cm.append("qq", role, text, method="message", turn=turn, at=at)
            if i == 2:
                self.assertEqual(
                    [e.content for e in cm.page(0, cm.high_water)], ["终于做完了", "好耶！", "我喜欢这个反应"]
                )
        cm.append("qq", "assistant", "下一段", method="message", turn=turn, at=at)
        rows = cm.page(0, cm.high_water)
        self.assertEqual([r.direction for r in rows], ["in", "out", "in", "out", "out"])
        self.assertEqual([r.part_no for r in rows], list(range(5)))
        self.assertEqual(len({e.turn_id for e in rows}), 1)
        self.assertEqual([r["content"] for r in cm.get_history()], ["我喜欢这个反应", "那当然啦\n下一段"])
        self.assertFalse(cm.histories("qq", turn)[0])
        cm.append("s", "user", "桌面插话", at=at - timedelta(hours=9))
        cm.append("qq", "assistant", "最后一段", method="message", turn=turn, at=at)
        self.assertEqual([e.seq for e in cm.around(4, 1)], [3, 4, 5])
        self.assertEqual([e.seq for e in cm.by_ids([5, 4, 5])], [4, 5])
        self.assertEqual(len(cm.get_planner_history(now=at)), 5)
        cm.finish_round(turn)
        self.assertEqual([e["seq"] for e in cm.pending_extract_entries()], [1, 2, 3, 5, 6, 7])

    def test_extract_race(self):
        cm = self.history
        qq = cm.new_round()
        cm.append("qq", "user", "等待", method="message", turn=qq)
        cm.append("s", "user", "提问")
        cm.append("s", "assistant", "回答")
        rows, high = cm.extract_snapshot()
        self.assertEqual([r["seq"] for r in rows], [2, 3])
        cm.append("qq", "assistant", "好", method="message", turn=qq)
        cm.advance_extract_cursor(through_seq=high)
        cm.finish_round(qq)
        self.assertEqual([r["seq"] for r in cm.pending_extract_entries()], [1, 4])
        cm.advance_extract_cursor(keep_pending=True)
        cm.clear("s")
        self.assertEqual([r["seq"] for r in cm.pending_extract_entries()], [1, 4])
        cm.advance_extract_cursor()
        self.assertFalse(cm.pending_extract_entries())

    def test_recall(self):
        cm = self.history
        for i in range(2):
            cm.append(
                "qq",
                "user",
                "",
                method="message",
                qq_parts=[dict(message_id="a", text="撤回"), dict(message_id="b", text="")],
            )
        cm.advance_extract_cursor(keep_pending=True)
        self.assertTrue(cm.remove_qq_message("a"))
        self.assertFalse(cm.remove_qq_message("a"))
        self.assertEqual(cm.lookup(cm.db_id, 2, 1)[0], "changed")
        self.assertEqual(cm.lookup(cm.db_id, 2, 2)[1].content, "（图片）")
        self.assertEqual(cm.pending_extract_entries()[-1]["content"], "（图片）")
        self.assertTrue(cm.remove_qq_message("b"))
        self.assertEqual(cm.lookup(cm.db_id, 2)[0], "deleted")
        self.assertEqual(cm.lookup(cm.db_id, 3)[0], "missing")
        self.assertEqual(cm.lookup("another", 1)[0], "wrong_database")
        self.assertEqual([c["new_revision"] for c in cm.changes_since(0)], [2, None])
        self.assertEqual(cm.append("s", "user", "新消息"), 3)
        self.assertEqual([e.seq for e in cm.page(0, 2)], [1])

    def test_context_and_day(self):
        cm = self.history
        midnight = datetime(2026, 12, 30)
        cm.append("s", "user", "昨天", at=midnight - timedelta(seconds=1))
        cm.append("s", "event", "连接", kind="arrive", at=midnight)
        cm.append("s", "user", "【摸头】", at=midnight)
        cm.append("qq", "assistant", "好呀", method="message", at=midnight)
        cm.drop("s")
        self.assertEqual(len(cm.get_history("another")), 2)
        old = cm.entries()
        cm.clear()
        self.assertEqual(cm.entries(), old)
        self.assertFalse(cm.changes_since(0))
        self.assertFalse(cm.get_history("qq"))
        self.assertFalse(cm.get_planner_history(now=midnight))
        self.assertEqual(cm.thought_window(midnight, 24), ([], [], []))
        text, ok = format_day_transcript(cm, midnight.date())
        self.assertTrue(ok and "互动：摸头" in text and "QQ消息" in text)
        self.assertNotIn("昨天", text)
        self.assertNotIn("连接", text)
        self.assertEqual(parse_time("2026-12-30T00:00:00+08:00"), parse_time("2026-12-29T16:00:00Z"))

    def test_live_wal_backup_restore(self):
        with tempfile.TemporaryDirectory(
            dir=os.environ.get("ARONA_CHECK_DIR", ROOT.parent / ".temp")
        ) as name:
            root = Path(name)
            path = root / "memory/dialogue.db"
            cm = ConversationManager(persist_path=path)
            cm.append("s", "user", "备份时间点")
            backup = backup_memory(path.parent, root)
            cm.append("s", "user", "备份后")
            cm.close()
            restore_memory(backup, path.parent)
            current = ConversationManager(persist_path=path)
            copy = ConversationManager(persist_path=backup / "dialogue.db")
            self.assertEqual(len(current.entries()), 2)
            self.assertEqual(len(copy.entries()), 1)
            current.close()
            copy.close()

    def test_concurrent(self):
        async def exercise():
            cm = self.history
            await asyncio.gather(*(cm.record(None, "s", "user", str(i)) for i in range(50)))
            self.assertEqual([e.content for e in cm.entries()], [str(i) for i in range(50)])
            self.assertEqual(len(cm.pending_extract_entries()), 40)
            high = cm.high_water
            cm.append("s", "user", "新增")
            cm.advance_extract_cursor(keep_pending=True, through_seq=high)
            self.assertEqual(len(cm.pending_extract_entries()), 21)

        asyncio.run(exercise())

    def test_uncertain_commit(self):
        cm = self.history
        turn = cm.new_round()
        original = cm._store.append
        calls = []

        def lost_response(entry):
            seq = original(entry)
            calls.append(seq)
            if len(calls) == 1:
                raise sqlite3.OperationalError("提交完成后连接异常")
            return seq

        with patch.object(cm._store, "append", lost_response):
            cm.append("qq", "assistant", "只发送一次", method="message", turn=turn)
        self.assertEqual(calls, [1, 1])
        self.assertEqual(turn.seqs, [1])
        self.assertEqual(len(cm.entries()), 1)

    def test_recall_same_id_across_restarts(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("ARONA_CHECK_DIR", ROOT.parent / ".temp")) as tmp:
            path = Path(tmp) / "recall.db"
            cm = ConversationManager(persist_path=path)
            for role in ("user", "user", "assistant"):
                cm.append(
                    "qq", role, "同号", method="message", qq_parts=[dict(message_id="same", text="同号")]
                )
            self.assertEqual(cm.recall("same"), 2)
            cm.close()
            cm = ConversationManager(persist_path=path)
            try:
                self.assertIsNone(cm.recall("same"))
                self.assertEqual([e.seq for e in cm.entries()], [1, 3])
                cm.append(
                    "qq",
                    "user",
                    "重新使用此号",
                    method="message",
                    qq_parts=[dict(message_id="same", text="新")],
                )
                self.assertEqual(cm.recall("same"), 4)
                self.assertEqual([e["seq"] for e in cm.changes_since(0)], [2, 4])
            finally:
                cm.close()

    def test_snapshot_during_reset(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("ARONA_CHECK_DIR", ROOT.parent / ".temp")) as tmp:
            cm = ConversationManager(persist_path=Path(tmp) / "snapshot.db")
            try:
                cm.append("s", "user", "之前")
                with cm._store.transaction() as db:
                    self.assertEqual(db.execute("SELECT epoch FROM dialogue_meta").fetchone()[0], 0)
                    cm.clear()
                    cm.append("s", "user", "之后")
                    before = cm.histories("s")
                    self.assertEqual([x[0]["content"] for x in before], ["之前", "之前"])
                self.assertEqual([x[0]["content"] for x in cm.histories("s")], ["之后", "之后"])
            finally:
                cm.close()

    def test_dst_day(self):
        from dateutil import tz

        zone = tz.gettz("America/New_York")
        self.assertIsNotNone(zone)

        class Local(datetime):
            @classmethod
            def combine(cls, day, t):
                return datetime.combine(day, t, tzinfo=zone)

            @classmethod
            def fromtimestamp(cls, stamp):
                return datetime.fromtimestamp(stamp, zone).replace(tzinfo=None)

        cm = self.history
        for m, d, length in ((3, 8, 23), (11, 1, 25)):
            start = datetime(2026, m, d, tzinfo=zone)
            end = start + timedelta(days=1)
            self.assertEqual(end.timestamp() - start.timestamp(), length * 3600)
            cm.append("s", "user", "日初", at=start)
            cm.append("s", "assistant", "日末", at=end - timedelta(seconds=1))
            cm.append("s", "user", "次日", at=end)
            with patch("app.stance.stance_loop.datetime", Local):
                text, ok = format_day_transcript(cm, start.date())
                self.assertTrue(ok and "日初" in text and "日末" in text and "次日" not in text)


if __name__ == "__main__":
    unittest.main()
