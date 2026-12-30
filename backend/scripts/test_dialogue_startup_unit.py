#!/usr/bin/env python3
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

"""检查后端加载对话历史时的告警，不访问真实数据目录。"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.conversation import ConversationManager  # noqa: E402


class DialogueStartupTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_root = ROOT.parent / ".temp"
        temp_root.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=temp_root)
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "自定义 历史.json"

    def test_missing_or_empty_warns_once(self) -> None:
        for raw in (None, "", " \n", '{"entries": []}'):
            with self.subTest(raw=raw):
                if raw is not None:
                    self.path.write_text(raw, encoding="utf-8")
                with self.assertLogs("app.conversation", level="WARNING") as logs:
                    history = ConversationManager(persist_path=self.path)
                    self.assertEqual(history.get_planner_history(), [])
                    self.assertEqual(history.get_history(), [])
                self.assertEqual(len(logs.records), 1)
                record = logs.records[0]
                self.assertEqual(record.levelno, logging.WARNING)
                reason = "未找到历史记录库" if raw is None else "历史记录库为空"
                self.assertIn("【对话历史】" + reason, record.getMessage())
                self.assertIn(str(self.path), record.getMessage())
                self.assertIn("conversation.persist_path", record.getMessage())
                if raw is None:
                    self.assertFalse(self.path.exists())
                else:
                    self.assertEqual(self.path.read_text(encoding="utf-8"), raw)

    def test_old_history_and_in_memory_store_are_quiet(self) -> None:
        row = {"role": "user", "kind": "speech", "content": "旧消息", "time": "2000-01-01T00:00:00"}
        self.path.write_text(json.dumps({"entries": [row]}), encoding="utf-8")
        with self.assertNoLogs("app.conversation", level="WARNING"):
            self.assertEqual(ConversationManager().entries(), [])
            history = ConversationManager(persist_path=self.path)
            self.assertEqual(history.entries()[0].content, "旧消息")

    def test_invalid_history_is_distinct_from_empty(self) -> None:
        for raw in ('{"entries": "private text"}', '{"entries": ["private text"'):
            with self.subTest(raw=raw):
                self.path.write_text(raw, encoding="utf-8")
                with self.assertLogs("app.conversation", level="WARNING") as logs:
                    ConversationManager(persist_path=self.path)
                self.assertEqual([r.levelno for r in logs.records], [logging.ERROR])
                self.assertNotIn("历史记录库为空", logs.output[0])
                self.assertNotIn("private text", logs.output[0])
                self.assertEqual(self.path.read_text(encoding="utf-8"), raw)


if __name__ == "__main__":
    unittest.main()
