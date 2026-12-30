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

"""严格配置、清理边界、批次中断与恢复。"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import ConversationConfig, load_config
from app.conversation import ConversationManager
from app.dialogue_lifecycle import cleanup, retention_loop
from app.dialogue_store import DialogueEntry


class Tests(unittest.TestCase):
    def test_config(self):
        policy = ConversationConfig()
        self.assertTrue(policy.keep_forever)
        self.assertEqual(policy.retention_days, 500)
        for bad in (0, -1, True, 1.0, 1.5, "2", 10**30, None):
            with self.assertRaises(ValueError):
                ConversationConfig(retention_days=bad)
        for bad in (0, 1, "false", None, "true"):
            with self.assertRaises(ValueError):
                ConversationConfig(keep_forever=bad)
        with tempfile.TemporaryDirectory(dir=os.environ.get("ARONA_CHECK_DIR", ROOT.parent / ".temp")) as tmp:
            old = Path(tmp) / "custom file.json"
            config = Path(tmp) / "config.yaml"
            config.write_text(
                f"conversation:\n  persist_path: '{old}'\n  keep_forever: false\n  max_entries: 1\n",
                encoding="utf-8",
            )
            with self.assertLogs("app.config", level="WARNING"):
                cfg = load_config(config)
            self.assertEqual(cfg.dialogue_paths(), (old, old.with_suffix(".db")))
            self.assertEqual(cfg.conversation.retention_days, 500)
            self.assertFalse(cfg.conversation.keep_forever)
            with self.assertRaises(ValueError):
                cfg.dialogue_paths(target=cfg.memory_v2.storage.db_path)

    def test_boundaries(self):
        now = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
        for days in (1, 2, 500, 71):
            cm = ConversationManager()
            self.addCleanup(cm.close)
            edge = now - timedelta(days=days)
            for delta in (-1, 0, 1, 99999999):
                cm.append(
                    "qq",
                    "user",
                    "旧消息",
                    at=edge + timedelta(seconds=delta),
                    method="message",
                    qq_parts=[dict(message_id=str(delta), text="消息")],
                )
            cm._store.append(DialogueEntry("user", "speech", "未知时间"))
            for kind in ("arrive", "leave", "touch"):
                cm.append("s", "user", kind, kind=kind, at=edge - timedelta(hours=1))
            cfg = ConversationConfig(retention_days=days)
            self.assertEqual(cleanup(cm, cfg, now.timestamp()), 0)
            cfg.keep_forever = False
            self.assertEqual(cleanup(cm, cfg, now.timestamp()), 4)
            self.assertEqual([e.seq for e in cm.entries()], [2, 3, 4, 5])
            self.assertEqual(cm._store.db.execute("SELECT count(*) FROM dialogue_qq_parts").fetchone()[0], 3)
            self.assertFalse(cm.remove_qq_message("-1"))
            self.assertEqual(cm.append("s", "user", "现在", at=now), 9)
            cfg.keep_forever = True
            self.assertEqual(cleanup(cm, cfg, now.timestamp() + 86400), 0)

    def test_resume(self):
        cm = ConversationManager()
        self.addCleanup(cm.close)
        cfg = ConversationConfig(keep_forever=False, retention_days=2)
        now = datetime.now()
        for _ in range(501):
            cm.append("s", "user", "旧", at=now - timedelta(days=3))
        cm.append("s", "user", "边界", at=now - timedelta(days=2))
        delete = cm._store.delete_batch

        def stop(*args):
            if cm.changes:
                raise OSError("模拟中断")
            return delete(*args)

        with patch.object(cm._store, "delete_batch", stop), self.assertRaises(OSError):
            cleanup(cm, cfg, now.timestamp())
        self.assertEqual(cleanup(cm, cfg, now.timestamp() + 10), 1)
        self.assertEqual(len(cm.entries()), 1)
        cfg.retention_days = 1
        self.assertEqual(cleanup(cm, cfg, now.timestamp() + 20), 1)
        cfg.retention_days = 500
        self.assertEqual(cleanup(cm, cfg, now.timestamp() + 30), 0)
        self.assertEqual(len(cm.changes_since(0, 1000)), 502)

    def test_resume_after_sleep_and_recall(self):
        cm = ConversationManager()
        self.addCleanup(cm.close)
        policy = ConversationConfig(keep_forever=False, retention_days=1)
        now = datetime.now()
        cleanup(cm, policy, now.timestamp() - 86401)
        cm.append("s", "user", "过期", at=now - timedelta(days=2))

        async def wake():
            with patch("app.dialogue_lifecycle.asyncio.sleep", side_effect=[None, asyncio.CancelledError()]):
                with self.assertRaises(asyncio.CancelledError):
                    await retention_loop(cm, policy)

        asyncio.run(wake())
        self.assertEqual(cm.entries(), [])
        for i in range(50):
            cm.append(
                "q",
                "user",
                "到期同时撤回",
                at=now - timedelta(days=2),
                method="message",
                qq_parts=[dict(message_id=str(i), text="到期同时撤回")],
            )
        with ThreadPoolExecutor(2) as pool:
            task = pool.submit(cleanup, cm, policy)
            recalls = pool.submit(lambda: sum(cm.remove_qq_message(str(i)) for i in range(50)))
            self.assertEqual(task.result() + recalls.result(), 50)
        self.assertEqual(len({r["seq"] for r in cm.changes_since(0)}), 51)
        self.assertFalse(cm.entries())


if __name__ == "__main__":
    unittest.main()
