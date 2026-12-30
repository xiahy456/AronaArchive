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
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import AppConfig
from app.dialogue_lifecycle import exclusive, open_history


class DialogueStartupTests(unittest.TestCase):
    def setUp(self):
        base = Path(os.environ.get("ARONA_CHECK_DIR", ROOT.parent / ".temp"))
        base.mkdir(exist_ok=True, parents=True)
        tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "自定义 历史.json"
        self.dst = self.src.with_suffix(".db")
        self.cfg = AppConfig()
        self.cfg.conversation.persist_path = str(self.src)

    def test_missing_empty_used(self):
        for expected in ("未找到历史记录库", "历史记录库为空"):
            with self.assertLogs("app.dialogue_lifecycle", level="WARNING") as logs:
                with open_history(self.cfg) as cm:
                    self.assertFalse(cm.entries())
                    self.assertFalse(cm.get_planner_history())
            self.assertEqual(len(logs.records), 1)
            self.assertIn(expected, logs.output[0])
            self.assertIn(str(self.dst), logs.output[0])
            self.src.write_text('{"entries":[]}', encoding="utf-8")
        with open_history(self.cfg) as cm:
            cm.append("s", "user", "旧消息")
            cm.clear()
            with self.assertRaises(OSError):
                with exclusive(self.dst):
                    self.fail("服务占用的库不应允许维护")
        self.src.write_bytes(b"invalid")
        with self.assertNoLogs("app.dialogue_lifecycle", level="WARNING"), open_history(self.cfg) as cm:
            self.assertFalse(cm.get_history())
            self.assertEqual(cm.entries()[0].content, "旧消息")
            cm._store.delete_batch(None, cm.high_water, "manual")
        with self.assertLogs("app.dialogue_lifecycle", level="WARNING"), open_history(self.cfg) as cm:
            self.assertEqual(cm.high_water, 1)
            self.assertEqual(cm.entries(), [])

    def test_no_writes_on_refusal(self):
        for raw in (b"", b" ", b'{"entries":"private"}', b'{"entries":["private"]}', b"not-json"):
            self.src.write_bytes(raw)
            with self.assertRaises(ValueError) as error:
                with open_history(self.cfg):
                    self.fail("invalid legacy")
            self.assertNotIn("private", str(error.exception))
            self.assertFalse(self.dst.exists())
            self.assertEqual(self.src.read_bytes(), raw)
        self.src.unlink()
        for raw in (b"", b"other"):
            self.dst.write_bytes(raw)
            with self.assertRaises(ValueError), open_history(self.cfg):
                pass
            self.assertEqual(self.dst.read_bytes(), raw)
        self.dst.unlink()
        db = sqlite3.connect(self.dst)
        db.execute("CREATE TABLE memories(id INTEGER)")
        db.close()
        before = self.dst.read_bytes()
        with self.assertRaises(ValueError), open_history(self.cfg):
            pass
        self.assertEqual(self.dst.read_bytes(), before)

    def test_real_startup(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cfg = dict(
            conversation=dict(persist_path=str(self.src)),
            server=dict(port=port),
            life=dict(enabled=False),
            stance=dict(enabled=False),
            model=dict(enabled=False),
            planner=dict(enabled=False),
            memory_v2=dict(extractor=dict(enabled=False)),
        )
        (self.root / "config.yaml").write_text(json.dumps(cfg), encoding="utf-8")
        raw = b'{"entries":[{"role":"user","kind":"speech","content":"private"}]}'
        self.src.write_bytes(raw)
        env = dict(os.environ, ARONA_BACKEND_DIR=str(self.root), PYTHONUTF8="1")
        for args in (("-m", "app.main"), ("-m", "uvicorn", "app.main:app", "--port", str(port))):
            result = subprocess.run(
                [sys.executable, "-B", *args],
                cwd=ROOT,
                env=env,
                timeout=25,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--dry-run", result.stdout)
            self.assertEqual(result.stdout.count("【对话历史】"), 1)
            self.assertNotIn("private", result.stdout)
            self.assertFalse(self.dst.exists())
            self.assertFalse((self.root / "data/memory/memory.db").exists())
            self.assertEqual(self.src.read_bytes(), raw)
        logs = (self.root / "logs/arona-backend.log").read_text(encoding="utf-8")
        self.assertEqual(logs.count("【对话历史】"), 2)
        self.src.unlink()
        smoke = """from app.main import app
from fastapi.testclient import TestClient
with TestClient(app) as c:
    assert c.get('/health').json()['status']=='ok'
    with c.websocket_connect('/ws') as ws:
        assert ws.receive_json()['type']=='connected'
        ws.send_json({'type':'clear_session'})
        while True:
            frame=ws.receive_json()
            if frame.get('type')=='result':
                assert 'session cleared' in str(frame)
                break
"""
        for i in range(2):
            result = subprocess.run(
                [sys.executable, "-B", "-c", smoke],
                cwd=ROOT,
                env=env,
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr.count("【对话历史】"), 1 - i)
        with open_history(self.cfg) as cm:
            self.assertEqual(cm.epoch, 2)
            self.assertEqual([r.kind for r in cm.entries()], ["arrive", "leave"] * 2)


if __name__ == "__main__":
    unittest.main()
