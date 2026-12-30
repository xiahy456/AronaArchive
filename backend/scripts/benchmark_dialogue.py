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

"""比较固定窗口下的 SQLite 虚拟机执行步数、峰值内存和延迟。"""

from __future__ import annotations

import json
import asyncio
import os
import statistics
import sys
import time
import tracemalloc
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.conversation import ConversationManager
from app.draft import text_item
from app.life.thought.context import _dialogue
from app.life.thought.sources import _format_messages
from app.napcat.link import NapcatLink, SegmentRecorder
from app.planner.prompts import build_planner_user_message
from app.stance.stance_loop import format_day_transcript


def dense():
    now = datetime(2026, 12, 30, 12)
    cm = ConversationManager()
    try:
        for i in range(4096):
            cm.append(
                "s",
                "user" if i % 2 else "assistant",
                "合成发言" + str(i) + "，这里是一条用于容量检验的测试消息。",
                at=now,
            )
        window = cm.get_planner_history(now=now)
        state = SimpleNamespace(orchestrator=SimpleNamespace(conversations=cm))
        recent, extended, _ = _dialogue(state, now, 12)
        assert len(window) == len(recent) == len(extended) == 4096
        blocks = dict(
            planner=build_planner_user_message(
                user_text="测试", history=window, now=now, memories=[], knowledge=[]
            ),
            thought="\n".join(_format_messages(recent)),
            stance=format_day_transcript(cm, now.date())[0],
        )
        assert all(text.count("合成发言") == 4096 for text in blocks.values())
        with cm._store.transaction(write=True) as db:
            db.execute("UPDATE dialogue_entries SET occurred_at=NULL")
        assert len(cm.memory_since(now.timestamp())) == 4096
        assert len(cm.get_planner_history(now=now)) == 12
        return {
            k: dict(chars=len(text), estimated_tokens=round(len(text) / 1.6)) for k, text in blocks.items()
        }
    finally:
        cm.close()


async def transport(cm):
    class Sink:
        async def send_text(self, data):
            assert json.loads(data)["action"] == "send_private_msg"

    link = NapcatLink("42", gap_sec=0)
    await link.bind(Sink())
    samples = []
    for _ in range(30):
        start = time.perf_counter()
        turn = cm.new_round()
        await cm.record(turn, "qq", "user", "收", method="message")
        outcome = await link.send_items(
            [text_item("发")], recorder=SegmentRecorder(cm, turn, "qq", cm.changes)
        )
        assert outcome.completed and len(turn.seqs) == 2
        cm.finish_round(turn)
        samples.append((time.perf_counter() - start) * 1000)
    return samples


def measure(root, n):
    path = root / f"{n}.db"
    assert not path.exists()
    history = ConversationManager(persist_path=path)
    now = datetime(2026, 12, 30, 12)
    with history._store.transaction(write=True) as db:
        db.execute(
            """WITH RECURSIVE numbers(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM numbers WHERE i<?)
            INSERT INTO dialogue_entries(role,kind,content,action,time,session_id,method,occurred_at,epoch)
            SELECT 'user','speech','旧发言','','2020-01-01T12:00:00','s','direct',1577851200,0 FROM numbers""",
            (n - 32,),
        )
        db.execute("UPDATE dialogue_meta SET used=1")
    for i in range(32):
        history.append(
            "s", "assistant" if i % 2 else "user", f"新发言{i}", at=now - timedelta(seconds=32 - i)
        )
    history.close()
    start = time.perf_counter()
    history = ConversationManager(persist_path=path)
    opened = time.perf_counter() - start
    statements = set()
    db = history._store.reader
    db.set_trace_callback(lambda sql: statements.add(sql) if sql.startswith("SELECT") else None)
    steps = 0

    def tick():
        nonlocal steps
        steps += 100
        return 0

    def query():
        assert len(history.get_history()) == 12
        assert len(history.get_planner_history(now=now)) == 32
        assert len(history.thought_window(now, 12)[1]) == 32
        assert len(history.between(now.timestamp() - 3600, unknown=True)) == 32
        assert not history.pending_extract_entries()

    db.set_progress_handler(tick, 100)
    query()
    db.set_progress_handler(None, 0)
    db.set_trace_callback(None)
    plans = {sql: [row[-1] for row in db.execute("EXPLAIN QUERY PLAN " + sql)] for sql in statements}
    tracemalloc.start()
    query()
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    timings = []
    for _ in range(50):
        start = time.perf_counter()
        query()
        timings.append(1000 * (time.perf_counter() - start))
    writes = []
    for _ in range(30):
        start = time.perf_counter()
        history.append(
            "s", "user", "新消息", method="message", qq_parts=[dict(message_id="m", text="新消息")]
        )
        assert history.remove_qq_message("m")
        writes.append(1000 * (time.perf_counter() - start))
    sends = asyncio.run(transport(history))
    wal_bytes = Path(str(path) + "-wal").stat().st_size
    start = time.perf_counter()
    assert len(history._store.delete_batch(now.timestamp() - 86400, history.high_water, "retention")) == 500
    batch_ms = (time.perf_counter() - start) * 1000
    history.close()
    (root / f"{n}-samples.json").write_text(
        json.dumps(dict(query_ms=timings, write_recall_ms=writes, transport_ms=sends)), encoding="utf8"
    )
    return dict(
        rows=n,
        bytes=path.stat().st_size,
        open_ms=opened * 1000,
        steps=steps,
        peak=peak,
        p50_ms=statistics.median(timings),
        p95_ms=sorted(timings)[47],
        write_recall_p95_ms=sorted(writes)[28],
        transport_p95_ms=sorted(sends)[28],
        batch_ms=batch_ms,
        wal_bytes=wal_bytes,
        plans=plans,
    )


if __name__ == "__main__":
    root = Path(os.environ["ARONA_CHECK_DIR"])
    results = [measure(root, n) for n in (2000, 100000, 1000000)]
    (root / "measurements.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    for row in results:
        print({k: v for k, v in row.items() if k != "plans"})
    assert results[-1]["steps"] < results[0]["steps"] * 2
    assert results[-1]["peak"] < results[0]["peak"] * 2
    sizes = dense()
    print(sizes)
    (root / "dense.json").write_text(json.dumps(sizes), encoding="utf8")
