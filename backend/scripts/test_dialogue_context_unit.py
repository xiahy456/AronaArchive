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

"""通过真实编排、传输和存储路径验证插话、重置和撤回。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import AppConfig, ModelConfig
from app.conversation import ConversationManager
from app.draft import text_item
from app.life.journal import LifeJournal
from app.life.thought.loop import thought_tick_once
from app.memory_v2 import MemoryV2
from app.napcat import NapcatLink, QqPipeline
from app.orchestrator import Orchestrator
from app.planner.schema import IntentCard
from app.ws_handler import AppState, websocket_endpoint
from fastapi import WebSocketDisconnect
from test_thought_unit import _talk_state


class Socket:
    def __init__(self):
        self.frames = []
        self.first = asyncio.Event()
        self.disconnect = False

    async def send_text(self, data):
        if self.disconnect and self.frames:
            raise ConnectionError("模拟第二段断线")
        self.frames.append(json.loads(data))
        self.first.set()


class Integration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("ARONA_CHECK_DIR", ROOT.parent / ".temp"))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.history = cm = ConversationManager(persist_path=self.root / "history.db")
        self.addCleanup(cm.close)
        cfg = AppConfig(model=ModelConfig(enabled=False))
        cfg.proactive.relationship.enabled = False
        self.config = cfg
        self.planner = SimpleNamespace(enabled=True, plan=AsyncMock())
        self.orch = Orchestrator(
            cfg,
            model=MagicMock(),
            conversations=cm,
            planner=self.planner,
            knowledge=SimpleNamespace(enabled=False),
        )
        self.state = AppState(cfg, self.orch, cm)
        self.socket = Socket()
        self.link = self.orch.napcat = self.state.napcat = NapcatLink("42", gap_sec=0)
        await self.link.bind(self.socket)
        self.pipe = self.state.qq_inbox = QqPipeline(self.state, generate_sec=0.01, deliver_sec=0.02)
        self.addAsyncCleanup(self.pipe.close)

    async def test_real_interruption(self):
        self.link._gaps_enabled = True
        self.planner.plan.side_effect = [
            IntentCard(items=[text_item("好耶！"), text_item("被替换的草稿")], method="message"),
            IntentCard(items=[text_item("那当然啦")], method="message"),
        ]
        done = asyncio.Event()
        windows = []

        async def extract(*args, **kwargs):
            windows.append(self.history.pending_extract_entries())
            done.set()

        self.orch._maybe_extract = extract
        with patch("app.napcat.link.clause_gap_sec", return_value=2.0):
            await self.pipe.push("终于做完了", message_id="one")
            await asyncio.wait_for(self.socket.first.wait(), 3)
            await self.pipe.push("我喜欢这个反应", message_id="two")
            echo = self.socket.frames[0]["echo"]
            await self.link.receive_echo(dict(echo=echo, data=dict(message_id=123)))
            await asyncio.wait_for(done.wait(), 3)
        rows = self.history.entries()
        self.assertEqual([e.content for e in rows], ["终于做完了", "好耶！", "我喜欢这个反应", "那当然啦"])
        self.assertEqual(rows[1].qq_parts[0]["message_id"], "123")
        self.assertEqual(len({e.turn_id for e in rows}), 1)
        self.assertEqual([e.part_no for e in rows], [0, 1, 2, 3])
        self.assertEqual(len(windows), 1)
        self.assertEqual([r["seq"] for r in windows[0]], [1, 2, 3, 4])
        second = self.planner.plan.await_args.kwargs
        self.assertFalse(second["history"])
        self.assertEqual(second["turn_context"].sent, "好耶！")
        self.assertEqual(second["turn_context"].inputs, ("终于做完了", "我喜欢这个反应"))
        await self.pipe.recall("two")
        await self.pipe.recall("two")
        self.assertEqual([e.seq for e in self.history.entries()], [1, 2, 4])
        self.assertEqual(len(self.history.get_history()), 3)

    async def test_partial_cross_channel_and_active(self):
        self.planner.plan.return_value = IntentCard(
            items=[text_item("第一段"), text_item("未送达")], method="message"
        )
        self.socket.disconnect = True
        send = AsyncMock()
        await self.orch.handle_chat(session_id="s", content="下午好", options={}, send=send)
        send.assert_not_awaited()
        self.assertEqual(
            [(e.content, e.method) for e in self.history.entries()],
            [("下午好", "direct"), ("第一段", "message")],
        )
        self.socket.frames.clear()
        await self.link.bind(self.socket)
        result = await self.orch.handle_initiate(
            session_id="s",
            kind="thought",
            instruction="提醒老师",
            history_marker="她想提起：提醒老师",
            send=send,
        )
        self.assertEqual(result, "sent")
        self.assertEqual(self.orch.last_initiate_text, "第一段")
        self.assertEqual([e.content for e in self.history.entries()], ["下午好", "第一段", "第一段"])

    async def test_reset_during_generation(self):
        cm = self.history
        journal = LifeJournal(self.root / "journal.json")
        journal.dialogue = cm
        journal.append("spoke", "清空前的主动原话")
        self.orch.life_journal = journal
        started, release = asyncio.Event(), asyncio.Event()

        async def waiting(**kwargs):
            started.set()
            await release.wait()
            return IntentCard(items=[text_item("过期")], method="message")

        self.planner.plan.side_effect = waiting
        await self.pipe.push("旧话题", message_id="a")
        await asyncio.wait_for(started.wait(), 3)
        await self.state.reset_context()
        release.set()
        self.assertFalse(self.socket.frames)
        self.assertFalse(cm.get_history())
        self.assertNotIn("清空前的主动原话", self.orch._day_block())
        self.assertEqual(cm.entries()[0].qq_parts[0]["message_id"], "a")
        self.assertEqual(cm.memory_since(0)[0]["content"], "旧话题")
        self.assertFalse(self.pipe._turn.inputs or self.pipe._turn.carry)
        state = _talk_state(cm, datetime.now(), "aftertaste")

        async def reset_between_calls(text, *, system=None):
            self.assertIsInstance(system, str)
            self.assertNotIn("旧话题", text)
            await self.state.reset_context()
            return '{"thought":"过期","need":["recent_talk"]}'

        complete = AsyncMock(side_effect=reset_between_calls)
        await thought_tick_once(state, datetime.now(), complete=complete)
        complete.assert_awaited_once()
        self.assertFalse(state.thought.last_thought_at)

    async def test_inflight_memory_recall(self):
        cm = self.history
        cm.append("qq", "user", "测试", method="message", qq_parts=[dict(text="测试", message_id="r")])
        memory = MemoryV2(
            self.config.memory_v2,
            backend_dir=self.root,
            trace_path=self.root / "trace.jsonl",
            token_budget_state=400,
        )
        self.addCleanup(memory.db.close)
        memory.bind_dialogue(cm.memory_since, valid_refs=cm.valid_refs)
        started, release = asyncio.Event(), asyncio.Event()

        async def held(*args):
            started.set()
            await release.wait()
            return {
                "events": [dict(summary="过期原话", occurred_at="2026-01-01T12:00:00")],
                "commitments": [dict(what="过期承诺", current="过期原话")],
            }

        memory.extractor._injected_complete = True
        memory.extractor._complete = held
        await memory.extractor.start()
        self.addAsyncCleanup(memory.extractor.stop)
        memory.enqueue_window(cm.pending_extract_entries())
        await asyncio.wait_for(started.wait(), 3)
        await self.pipe.recall("r")
        release.set()
        await asyncio.wait_for(memory.extractor._queue.join(), 3)
        self.assertFalse(memory.commitments.active())
        self.assertFalse(memory.db.call(lambda db: db.execute("SELECT 1 FROM events").fetchone()))
        self.assertFalse(memory.scanner._dialogue_phase)

    async def test_send_and_persistence_failure(self):
        self.config.computer_use.enabled = True
        self.planner.plan.return_value = IntentCard(items=[text_item("断线")], method="direct")
        with self.assertRaises(ConnectionError):
            await self.orch.handle_chat(
                session_id="s", content="直连输入", options={}, send=AsyncMock(side_effect=ConnectionError())
            )
        self.assertEqual([e.content for e in self.history.entries()], ["直连输入"])
        self.assertFalse(self.history._open)
        self.planner.plan.return_value = IntentCard(
            items=[text_item("第一段"), text_item("不能继续")], method="message"
        )
        original = self.history._store.append

        def disk_full(entry):
            if entry.role == "assistant":
                raise OSError("磁盘满")
            return original(entry)

        done = asyncio.Event()

        async def finished(*args, **kwargs):
            done.set()

        self.orch._maybe_extract = finished
        with (
            patch.object(self.history._store, "append", disk_full),
            self.assertLogs("app.napcat.link", level="ERROR"),
        ):
            await self.pipe.push("收到", message_id="disk")
            await asyncio.wait_for(done.wait(), 3)
        self.assertFalse(self.pipe._busy or self.history._open)
        self.assertEqual(len(self.socket.frames), 1)
        self.assertEqual([e.content for e in self.history.entries()], ["直连输入", "收到"])

    async def test_deleted_journal_source(self):
        cm = self.history
        path = self.root / "journal.json"
        journal = LifeJournal(path)
        journal.dialogue = cm
        seq = cm.append("s", "assistant", "不能复活")
        journal.append("spoke", "不能复活", refs=((seq, 1),))
        self.assertIn("不能复活", journal.day_block())
        cm._store.delete_batch(None, cm.high_water, "manual")
        new = LifeJournal(path)
        new.dialogue = cm
        self.assertNotIn("不能复活", new.day_block())

    async def test_reset_boundary_in_memory(self):
        from app.memory_v2.extract import prepare_window, _format_window

        cm = self.history
        cm.append("s", "assistant", "之前")
        cm.clear()
        cm.append("s", "user", "刚才那样")
        text = _format_window(prepare_window(cm.pending_extract_entries()))
        self.assertLess(text.index("之前"), text.index("上下文已重置"))
        self.assertLess(text.index("上下文已重置"), text.index("刚才那样"))
        self.assertEqual([r["content"] for r in cm.get_history()], ["刚才那样"])

    async def test_cross_connection_reset(self):
        class Desktop:
            headers = {}

            def __init__(self):
                self.inbox = asyncio.Queue()
                self.outbox = asyncio.Queue()

            async def accept(self):
                pass

            async def send_text(self, data):
                await self.outbox.put(json.loads(data))

            async def receive_text(self):
                item = await self.inbox.get()
                if not item:
                    raise WebSocketDisconnect()
                return json.dumps(item)

            async def receive(self, kind):
                frame = await asyncio.wait_for(self.outbox.get(), 3)
                assert frame["type"] == kind, frame
                return frame

        self.config.life.thought.enabled = False
        self.config.computer_use.enabled = False
        self.config.listen.silence_commit_ms = 5000
        a, b = Desktop(), Desktop()
        tasks = [asyncio.create_task(websocket_endpoint(ws, self.state)) for ws in (a, b)]
        started = asyncio.Event()

        async def held(**kwargs):
            started.set()
            await asyncio.Event().wait()

        self.planner.plan.side_effect = held
        try:
            for ws in (a, b):
                await ws.receive("connected")
            await a.inbox.put(dict(type="chat", content="重置前的问题"))
            await asyncio.wait_for(started.wait(), 3)
            await b.inbox.put(dict(type="listen_state", state="on"))
            await b.inbox.put(dict(type="transcript", content="不能回填的语音", speaker="teacher"))
            await b.inbox.put(dict(type="ping"))
            await b.receive("pong")
            self.assertTrue(self.state.listen_uncommitted)
            await b.inbox.put(dict(type="clear_session"))
            self.assertIn("session cleared", str(await b.receive("result")))
            self.assertFalse(self.state.listen_uncommitted or self.history.get_history())
            self.planner.plan.side_effect = None
            self.planner.plan.return_value = IntentCard(items=[text_item("新回复")], method="direct")
            await a.inbox.put(dict(type="chat", content="新问题"))
            await a.receive("chat_response")
            self.assertFalse(self.planner.plan.await_args.kwargs["history"])
        finally:
            for ws in (a, b):
                await ws.inbox.put(None)
            await asyncio.wait_for(asyncio.gather(*tasks), 3)
        self.assertEqual([r["content"] for r in self.history.get_history()], ["新问题", "新回复"])
        self.assertEqual(
            [e.content for e in self.history.entries() if e.role == "user"], ["重置前的问题", "新问题"]
        )
        self.assertFalse(self.history._open)


if __name__ == "__main__":
    unittest.main()
