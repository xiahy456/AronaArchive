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

"""迁移和回退的命令行验收。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import subprocess
import socket
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import AppConfig
from app.conversation import ConversationManager
from app.dialogue_lifecycle import open_history
from app.dialogue_migration import parse_legacy, migrate


def encode(entries):
    return json.dumps(dict(entries=entries), ensure_ascii=False).encode()


class Tests(unittest.TestCase):
    def setUp(self):
        base = Path(os.environ.get("ARONA_CHECK_DIR", ROOT.parent / ".temp"))
        base.mkdir(exist_ok=True, parents=True)
        tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "旧 文件.json"
        self.target = self.source.with_suffix(".db")
        self.row = dict(role="user", kind="speech", content="合成中文😀", time="2026-01-01T10:00:00+08:00")
        (self.root / "config.yaml").write_text(
            json.dumps(dict(conversation=dict(persist_path=self.source.name), server=dict(port=42359))),
            encoding="utf-8",
        )

    def cli(self, *args, maintenance=False, ok=True, answer=""):
        name = "maintain_dialogue" if maintenance else "migrate_dialogue"
        result = subprocess.run(
            [sys.executable, "-B", f"scripts/{name}.py", *args],
            cwd=ROOT,
            env=dict(os.environ, ARONA_BACKEND_DIR=str(self.root), PYTHONUTF8="1"),
            capture_output=True,
            encoding="utf-8",
            timeout=25,
            input=answer,
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        self.assertNotIn(self.row["content"], result.stderr + result.stdout)
        return result.stdout

    def test_cli(self):
        raw = encode(
            [self.row] * 2050
            + [
                dict(
                    self.row,
                    content="",
                    method="message",
                    time="bad",
                    qq_parts=[dict(message_id="1", text=""), dict(text="图片说明")],
                ),
                dict(self.row, content="【搭话】"),
            ]
        )
        self.source.write_bytes(raw)
        self.cli("--dry-run")
        self.assertFalse(self.target.exists())
        self.assertFalse((self.root / "dialogue_backups").exists())
        self.cli("--verify-only", ok=False)
        self.cli()
        before = self.target.read_bytes()
        self.cli("--verify-only")
        self.cli()
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual([p.read_bytes() for p in self.root.rglob("original.json")], [raw])
        cfg = AppConfig()
        cfg.conversation.persist_path = str(self.target)
        with open_history(cfg) as cm:
            self.assertEqual(len(cm.entries()), 2051)
            self.assertTrue(cm.remove_qq_message("1"))
            cm.clear()
            self.assertEqual(cm.append("s", "user", "增量"), 2053)
            self.cli("delete", "--all", "--apply", maintenance=True, ok=False, answer="DELETE 2052\n")
        self.cli("--verify-only")
        self.cli("export-json", "--output", "rollback.json", maintenance=True)
        rollback = (self.root / "rollback.json").read_bytes()
        self.assertEqual([e.content for e in parse_legacy(rollback)[0]], ["增量"])
        self.cli("delete", "--all", maintenance=True)
        self.cli("delete", "--all", "--apply", maintenance=True, answer="NO\n", ok=False)
        self.cli("delete", "--all", "--apply", maintenance=True, answer="DELETE 2052\n")
        self.cli()
        with open_history(cfg) as cm:
            self.assertFalse(cm.entries())
            self.assertEqual(cm.append("s", "user", "重启"), 2054)
        self.assertEqual(self.source.read_bytes(), raw)

    def test_id_validation_and_conflicts(self):
        row = self.row
        entries, _ = parse_legacy(encode([dict(row, seq=2), row, dict(row, seq=5)]))
        self.assertEqual([e.seq for e in entries], [2, 3, 5])
        for rows in (
            [dict(row, seq=1), row, dict(row, seq=2)],
            [dict(row, seq=True)],
            [dict(row, seq=3), dict(row, seq=1)],
            [dict(row, seq=2)] * 2,
            [dict(row, qq_parts=[0])],
        ):
            with self.assertRaises(ValueError):
                parse_legacy(encode(rows))
        self.source.write_bytes(encode([row]))
        cm = ConversationManager(persist_path=self.target)
        cm.close()
        args = ["--source", str(self.source), "--target", str(self.target)]
        self.cli(*args, answer="NO\n", ok=False)
        self.cli(*args, answer="REPLACE\n")
        self.source.write_bytes(encode([]))
        self.cli(*args, ok=False)
        self.cli("--target", str(self.source), ok=False)

    def test_interrupted_import(self):
        raw = encode([self.row])
        self.source.write_bytes(raw)
        with patch("app.dialogue_migration.DialogueStore.insert", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                migrate(self.source, self.target, raw, AppConfig().conversation)
        self.assertEqual(self.source.read_bytes(), raw)
        self.assertFalse(self.target.exists())
        self.cli()
        self.cli("--verify-only")

    def test_stopped_and_race(self):
        raw = encode([self.row] * 1500)
        self.source.write_bytes(raw)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            config = self.root / "config.yaml"
            cfg = json.loads(config.read_bytes())
            cfg["server"]["port"] = listener.getsockname()[1]
            config.write_text(json.dumps(cfg), encoding="utf8")
            self.cli("--dry-run", ok=False)
            self.assertFalse(self.target.exists())
        procs = [
            subprocess.Popen(
                [sys.executable, "-B", "scripts/migrate_dialogue.py"],
                cwd=ROOT,
                env=dict(os.environ, ARONA_BACKEND_DIR=str(self.root), PYTHONUTF8="1"),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf8",
            )
            for _ in range(2)
        ]
        out = [proc.communicate(timeout=30)[0] for proc in procs]
        self.assertEqual(sum("迁移成功" in text for text in out), 1, out)
        self.assertEqual(len(list(self.root.rglob("original.json"))), 1)
        self.assertEqual(self.source.read_bytes(), raw)
        self.cli("--verify-only")

    def test_crash_with_uncheckpointed_wal(self):
        self.source.write_bytes(
            encode([dict(self.row, method="message", qq_parts=[dict(message_id="x", text="之前")])])
        )
        self.cli()
        crash = """import os,sys
from pathlib import Path
from app.conversation import ConversationManager
cm=ConversationManager(persist_path=Path(sys.argv[1]))
assert cm.remove_qq_message('x')
assert cm.append('s','user','after')==2
os._exit(17)"""
        rc = subprocess.run(
            [sys.executable, "-B", "-c", crash, str(self.target)], cwd=ROOT, timeout=15
        ).returncode
        self.assertEqual(rc, 17)
        self.assertTrue(Path(str(self.target) + "-wal").stat().st_size)
        Path(str(self.target) + "-shm").unlink(missing_ok=True)

        def fingerprint():
            return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.glob("*.db*")}

        before = fingerprint()
        for flag in ("--dry-run", "--verify-only"):
            self.assertIn("旧记录现存 0，当前总数 1", self.cli(flag))
            self.assertEqual(before, fingerprint())
        cm = ConversationManager(persist_path=self.target)
        try:
            self.assertEqual([e.content for e in cm.entries()], ["after"])
        finally:
            cm.close()
        with sqlite3.connect(self.target) as db:
            db.execute("UPDATE dialogue_entries SET epoch=0")
            db.execute("UPDATE dialogue_meta SET source_hash=?", ("z" * 64,))
        db.close()
        self.cli("--verify-only", ok=False)

    def test_empty_source_and_readonly_target(self):
        self.source.write_bytes(encode([]))
        self.cli("--dry-run")
        self.cli()
        self.target.chmod(0o444)
        try:
            self.assertIn("导入 0", self.cli("--verify-only"))
            self.assertIn("导入 0", self.cli())
        finally:
            self.target.chmod(0o600)
        cm = ConversationManager(persist_path=self.target)
        try:
            self.assertEqual(cm.append("s", "user", "首次写入"), 1)
        finally:
            cm.close()

    def test_publish_crash(self):
        raw = encode([self.row])
        self.source.write_bytes(raw)
        program = """import os, sys
from pathlib import Path
from app.config import AppConfig
import app.dialogue_migration as m
src,dst=map(Path,sys.argv[1:3])
verify=m.verify
def interrupt(path,*args,**kw):
    verify(path,*args,**kw)
    if (path==dst)==(sys.argv[3]=='published'):
        os._exit(24)
m.verify=interrupt
m.migrate(src,dst,src.read_bytes(),AppConfig().conversation)
"""
        for stage in ("unpublished", "published"):
            rc = subprocess.run(
                [sys.executable, "-B", "-c", program, str(self.source), str(self.target), stage],
                cwd=ROOT,
                timeout=15,
            ).returncode
            self.assertEqual(rc, 24)
            self.assertEqual(self.source.read_bytes(), raw)
            self.assertEqual(self.target.exists(), stage == "published")
        self.assertIn("当前总数 1", self.cli())
        self.cli("--verify-only")

    def test_crash_before_sent_frame_commit(self):
        # 模拟底层传输已返回成功、尚未来得及收到 SQLite 提交的极短窗口。
        program = """import asyncio, os, sys
from pathlib import Path
from app.conversation import ConversationManager
from app.napcat.link import NapcatLink,SegmentRecorder
from app.draft import text_item
cm=ConversationManager(persist_path=Path(sys.argv[1]))
class Receiver:
    async def send_text(self,data):
        Path(sys.argv[2]).write_text(data,encoding='utf8')
async def run():
    turn=cm.new_round()
    await cm.record(turn,'qq','user','input',method='message')
    link=NapcatLink('42',gap_sec=0)
    await link.bind(Receiver())
    cm._store.append=lambda entry:os._exit(29)
    await link.send_items([text_item('sent'),text_item('draft')],recorder=SegmentRecorder(cm,turn,'qq',0))
asyncio.run(run())"""
        wire = self.root / "wire.json"
        rc = subprocess.run(
            [sys.executable, "-B", "-c", program, str(self.target), str(wire)], cwd=ROOT, timeout=15
        ).returncode
        self.assertEqual(rc, 29)
        self.assertEqual(json.loads(wire.read_bytes())["params"]["message"][0]["data"]["text"], "sent")
        cm = ConversationManager(persist_path=self.target)
        try:
            self.assertEqual([e.content for e in cm.entries()], ["input"])
            self.assertFalse(cm.pending_extract_entries() or cm._open)
        finally:
            cm.close()


if __name__ == "__main__":
    unittest.main()
