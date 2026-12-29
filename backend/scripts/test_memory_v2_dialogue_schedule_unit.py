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

"""Post-dialogue commitment countdown, reset, outcome, and fallback checks.

Run from backend/:
  python scripts/test_memory_v2_dialogue_schedule_unit.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import (  # noqa: E402
    AppConfig,
    MemoryV2CommitmentConfig,
    MemoryV2Config,
    MemoryV2StorageConfig,
)
from app.conversation import ConversationManager  # noqa: E402
from app.memory_v2 import MemoryV2  # noqa: E402
from app.orchestrator import ChatPlan, Orchestrator  # noqa: E402


def _fail(message: str) -> None:
    raise AssertionError(message)


def _memory(tmp: Path, *, interval: int = 1) -> MemoryV2:
    storage = MemoryV2StorageConfig(
        db_path=str(tmp / "memory.db"),
        events_fts=str(tmp / "events_fts"),
        chroma_path=str(tmp / "chroma"),
    )
    memory = MemoryV2(
        MemoryV2Config(
            storage=storage,
            commitment=MemoryV2CommitmentConfig(scan_after_dialogue_sec=interval),
        ),
        backend_dir=tmp,
        trace_path=tmp / "trace.jsonl",
        token_budget_state=400,
    )
    memory.extractor._injected_complete = True
    memory.scanner._injected_complete = True
    memory.scanner.pending_commitment = lambda: False
    memory.scanner.offer = lambda _payload: True
    return memory


def _trace(memory: MemoryV2) -> list[dict[str, Any]]:
    return memory.trace.read_rows()


def _wait_rows(memory: MemoryV2, action: str) -> list[dict[str, Any]]:
    return [
        row
        for row in _trace(memory)
        if row.get("kind") == "dialogue_wait" and row.get("action") == action
    ]


async def _wait_for(predicate, message: str, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    _fail(message)


async def _stop_task(task: asyncio.Task[Any]) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


def test_configuration() -> None:
    print("== configuration ==")
    default = MemoryV2CommitmentConfig()
    if default.scan_after_dialogue_sec != 240:
        _fail(f"default countdown should be 240, got {default.scan_after_dialogue_sec}")
    for bad in (0, -1):
        try:
            MemoryV2CommitmentConfig(scan_after_dialogue_sec=bad)
        except Exception:
            continue
        _fail(f"countdown accepted invalid value {bad}")
    example_data = yaml.safe_load(
        (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    )
    example = AppConfig.model_validate(example_data)
    if example.memory_v2.commitment.scan_after_dialogue_sec != 240:
        _fail("config.example.yaml countdown should be 240")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory = _memory(Path(tmp), interval=37)
        if memory.scanner.scan_after_dialogue_sec != 37:
            _fail("scan_after_dialogue_sec did not reach scanner")
    print("  ok")


def test_timer_starts_only_after_commitment_returns() -> None:
    print("== timer starts after commitment layer returns ==")

    async def _run() -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            memory = _memory(Path(tmp))
            memory.scanner.scan_after_dialogue_sec = 0.16
            commitment_started = asyncio.Event()
            commitment_gate = asyncio.Event()
            event_started = asyncio.Event()
            event_gate = asyncio.Event()
            calls = {"commitments": 0, "events": 0}
            scans: list[str] = []
            scan_times: list[float] = []

            async def extract_complete(
                model: str, system: str, user: str, timeout: float
            ) -> dict[str, Any]:
                del model, user, timeout
                if "托付" in system:
                    calls["commitments"] += 1
                    commitment_started.set()
                    await commitment_gate.wait()
                    return {"commitments": []}
                calls["events"] += 1
                event_started.set()
                await event_gate.wait()
                return {"events": []}

            async def scan_complete(
                model: str, prompt: str, timeout: float
            ) -> dict[str, Any]:
                del model, timeout
                scans.append(prompt)
                scan_times.append(time.monotonic())
                return {"inject": [], "edits": [], "next_after_sec": 14400}

            memory.extractor._complete = extract_complete
            memory.scanner._complete = scan_complete
            memory.scanner.dialogue = lambda _since: [
                {
                    "role": "user",
                    "content": "第一轮新对话",
                    "time": "2026-12-30T01:00:00",
                    "method": "direct",
                }
            ]
            await memory.extractor.start()
            scanner_task = asyncio.create_task(memory.scanner.run())
            try:
                turn = memory.begin_dialogue_turn("s1")
                memory.enqueue_window(
                    [
                        {
                            "role": "user",
                            "content": "第一轮新对话",
                            "time": "2026-12-30T01:00:00",
                            "method": "direct",
                        }
                    ],
                    turn_id=turn,
                )
                await asyncio.wait_for(commitment_started.wait(), 1)
                await asyncio.wait_for(event_started.wait(), 1)
                await asyncio.sleep(0.03)
                if scans or _wait_rows(memory, "start"):
                    _fail("countdown/model call must wait for commitment extraction")
                commitment_gate.set()
                started = time.monotonic()
                await _wait_for(
                    lambda: bool(_wait_rows(memory, "start")),
                    "countdown did not start after commitment returned",
                )
                await asyncio.sleep(0.07)
                if scans:
                    _fail("countdown fired too early after commitment returned")
                if event_gate.is_set():
                    _fail("test must keep event layer blocked")
                event_gate.set()
                await _wait_for(lambda: len(scans) == 1, "post-dialogue scan missing")
                elapsed = scan_times[0] - started
                if elapsed < 0.13:
                    _fail(f"scan fired too early: {elapsed:.3f}s")
                if elapsed > 0.7:
                    _fail(f"scan took too long: {elapsed:.3f}s")
                if "第一轮新对话" not in scans[0]:
                    _fail("post-dialogue prompt did not use the latest dialogue")
                row = [r for r in _trace(memory) if r.get("kind") == "scan"][-1]
                if row.get("trigger") != "post_dialogue" or row.get("turn_id") != turn:
                    _fail(f"scan trigger metadata wrong: {row}")
                await asyncio.sleep(0.08)
                if len(scans) != 1:
                    _fail(f"countdown must fire once, got {len(scans)}")
                starts = _wait_rows(memory, "start")
                if len(starts) != 1:
                    _fail(f"countdown should start once, got {starts}")
            finally:
                commitment_gate.set()
                event_gate.set()
                memory.scanner.stop()
                await asyncio.wait_for(scanner_task, 1)
                await memory.extractor.stop()

    asyncio.run(_run())
    print("  ok")


def test_new_dialogue_resets_existing_countdown() -> None:
    print("== new dialogue resets countdown ==")

    async def _run() -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            memory = _memory(Path(tmp))
            memory.scanner.scan_after_dialogue_sec = 0.15
            second_started = asyncio.Event()
            second_gate = asyncio.Event()
            scans: list[str] = []
            scan_times: list[float] = []
            dialogue = [
                {
                    "role": "user",
                    "content": "第一轮",
                    "time": "2026-12-30T01:00:00",
                    "method": "direct",
                }
            ]

            async def extract_complete(
                model: str, system: str, user: str, timeout: float
            ) -> dict[str, Any]:
                del model, timeout
                if "托付" not in system:
                    return {"events": []}
                if "第二轮" in user:
                    second_started.set()
                    await second_gate.wait()
                return {"commitments": []}

            async def scan_complete(
                model: str, prompt: str, timeout: float
            ) -> dict[str, Any]:
                del model, timeout
                scans.append(prompt)
                scan_times.append(time.monotonic())
                return {"inject": [], "edits": [], "next_after_sec": 14400}

            memory.extractor._complete = extract_complete
            memory.scanner._complete = scan_complete
            memory.scanner.dialogue = lambda _since: list(dialogue)
            await memory.extractor.start()
            scanner_task = asyncio.create_task(memory.scanner.run())
            try:
                first = memory.begin_dialogue_turn("s1")
                memory.enqueue_window(
                    [
                        {
                            "role": "user",
                            "content": "第一轮",
                            "time": "2026-12-30T01:00:00",
                            "method": "direct",
                        }
                    ],
                    turn_id=first,
                )
                await _wait_for(
                    lambda: bool(_wait_rows(memory, "start")),
                    "first countdown did not start",
                )
                await asyncio.sleep(0.07)
                second = memory.begin_dialogue_turn("s2")
                dialogue.append(
                    {
                        "role": "user",
                        "content": "第二轮",
                        "time": "2026-12-30T01:00:05",
                        "method": "direct",
                    }
                )
                memory.enqueue_window(
                    [
                        {
                            "role": "user",
                            "content": "第二轮",
                            "time": "2026-12-30T01:00:05",
                            "method": "direct",
                        }
                    ],
                    turn_id=second,
                )
                await asyncio.wait_for(second_started.wait(), 1)
                await asyncio.sleep(0.12)
                if scans:
                    _fail("old countdown fired while new extraction was running")
                second_gate.set()
                released = time.monotonic()
                await _wait_for(
                    lambda: len(_wait_rows(memory, "start")) == 2,
                    "second countdown did not start",
                )
                await asyncio.sleep(0.08)
                if scans:
                    _fail("second countdown fired before full timeout")
                await _wait_for(lambda: len(scans) == 1, "second countdown did not fire")
                elapsed = scan_times[0] - released
                if elapsed < 0.12:
                    _fail(f"second countdown was not restarted in full: {elapsed:.3f}s")
                if "第二轮" not in scans[0]:
                    _fail("scan did not use the latest conversation")
                await asyncio.sleep(0.04)
                if len(scans) != 1:
                    _fail(f"reset should still lead to one scan, got {len(scans)}")
                cancels = _wait_rows(memory, "cancel")
                if not any(
                    row.get("turn_id") == first and row.get("reason") == "new_dialogue"
                    for row in cancels
                ):
                    _fail(f"old countdown cancellation not traced: {cancels}")
            finally:
                second_gate.set()
                memory.scanner.stop()
                await asyncio.wait_for(scanner_task, 1)
                await memory.extractor.stop()

    asyncio.run(_run())
    print("  ok")


def test_stale_extraction_result_is_ignored() -> None:
    print("== late old extraction cannot arm or reset the timer ==")

    async def _run() -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            memory = _memory(Path(tmp))
            memory.scanner.scan_after_dialogue_sec = 0.11
            old_started = asyncio.Event()
            old_gate = asyncio.Event()
            new_started = asyncio.Event()
            new_gate = asyncio.Event()
            scans: list[str] = []

            async def extract_complete(
                model: str, system: str, user: str, timeout: float
            ) -> dict[str, Any]:
                del model, timeout
                if "托付" not in system:
                    return {"events": []}
                if "旧一轮" in user:
                    old_started.set()
                    await old_gate.wait()
                else:
                    new_started.set()
                    await new_gate.wait()
                return {"commitments": []}

            async def scan_complete(
                model: str, prompt: str, timeout: float
            ) -> dict[str, Any]:
                del model, timeout
                scans.append(prompt)
                return {"inject": [], "edits": [], "next_after_sec": 14400}

            memory.extractor._complete = extract_complete
            memory.scanner._complete = scan_complete
            memory.scanner.dialogue = lambda _since: [
                {"role": "user", "content": "旧一轮 新一轮", "time": "t", "method": "direct"}
            ]
            await memory.extractor.start()
            scanner_task = asyncio.create_task(memory.scanner.run())
            try:
                old = memory.begin_dialogue_turn("s1")
                memory.enqueue_window(
                    [{"role": "user", "content": "旧一轮", "time": "t", "method": "direct"}],
                    turn_id=old,
                )
                await asyncio.wait_for(old_started.wait(), 1)
                new = memory.begin_dialogue_turn("s2")
                memory.enqueue_window(
                    [{"role": "user", "content": "新一轮", "time": "t", "method": "direct"}],
                    turn_id=new,
                )
                old_gate.set()
                await asyncio.wait_for(new_started.wait(), 1)
                if any(row.get("turn_id") == old for row in _wait_rows(memory, "start")):
                    _fail("stale commitment result must not start a countdown")
                await asyncio.sleep(0.14)
                if scans:
                    _fail("timer must not fire from stale extraction result")
                new_gate.set()
                await _wait_for(
                    lambda: any(
                        row.get("turn_id") == new for row in _wait_rows(memory, "start")
                    ),
                    "latest turn did not arm countdown",
                )
                await _wait_for(lambda: len(scans) == 1, "latest timer did not fire")
                await asyncio.sleep(0.03)
                if len(scans) != 1 or "新一轮" not in scans[0]:
                    _fail(f"wrong scan count/prompt after stale result: {scans}")
            finally:
                old_gate.set()
                new_gate.set()
                memory.scanner.stop()
                await asyncio.wait_for(scanner_task, 1)
                await memory.extractor.stop()

    asyncio.run(_run())
    print("  ok")


def test_post_dialogue_empty_and_scheduled_suppression() -> None:
    print("== empty commitments still scan; active dialogue pauses scheduled scans ==")

    async def _run() -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            memory = _memory(Path(tmp))
            calls: list[tuple[str, str]] = []

            async def scan_complete(
                model: str, prompt: str, timeout: float
            ) -> dict[str, Any]:
                del model, prompt, timeout
                calls.append(("post", ""))
                return {"inject": [], "edits": [], "next_after_sec": 1}

            memory.scanner._complete = scan_complete
            now = time.time()
            await memory.scanner.scan_once(
                now, trigger="post_dialogue", turn_id=99
            )
            if len(calls) != 1:
                _fail(f"post-dialogue scan must call model with empty active list: {calls}")
            row = [r for r in _trace(memory) if r.get("kind") == "scan"][-1]
            if row.get("trigger") != "post_dialogue" or "no_active" in (row.get("skipped") or []):
                _fail(f"post-dialogue empty scan metadata wrong: {row}")
            if row.get("next_after_sec") != 300 or row.get("clamped") is not True:
                _fail(f"model interval clamp must remain in force: {row}")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            memory = _memory(Path(tmp))
            memory.scanner.scan_after_dialogue_sec = 0.12
            called: list[dict[str, Any]] = []

            async def scan_complete(
                model: str, prompt: str, timeout: float
            ) -> dict[str, Any]:
                del model, prompt, timeout
                called.append({"n": len(called) + 1})
                return {"inject": [], "edits": [], "next_after_sec": 14400}

            memory.scanner._complete = scan_complete
            memory.commitments.set_next_scan_at(time.time() - 30)
            turn = memory.begin_dialogue_turn("s")
            scanner_task = asyncio.create_task(memory.scanner.run())
            try:
                await asyncio.sleep(0.08)
                if called:
                    _fail("overdue autonomous scan must stay paused during dialogue")
                memory.scanner.settle_dialogue(turn, True)
                await _wait_for(lambda: len(called) == 1, "post-dialogue scan did not run")
                await asyncio.sleep(0.06)
                if len(called) != 1:
                    _fail(f"overdue + post-dialogue must merge into one scan: {called}")
                row = [r for r in _trace(memory) if r.get("kind") == "scan"][-1]
                if row.get("trigger") != "post_dialogue" or row.get("turn_id") != turn:
                    _fail(f"merged scan origin wrong: {row}")
                next_at = memory.commitments.next_scan_at()
                if next_at is None or next_at < time.time() + 1000:
                    _fail("autonomous schedule was not restored after post-dialogue scan")
            finally:
                memory.scanner.stop()
                await asyncio.wait_for(scanner_task, 1)

    asyncio.run(_run())
    print("  ok")


def test_inflight_scan_keeps_new_countdown_and_stop_wakes_waiter() -> None:
    print("== in-flight scan does not overwrite new countdown; stop wakes run ==")

    async def _run() -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            memory = _memory(Path(tmp))
            memory.scanner.scan_after_dialogue_sec = 0.14
            first_started = asyncio.Event()
            first_gate = asyncio.Event()
            scans: list[tuple[str, float]] = []

            async def scan_complete(
                model: str, prompt: str, timeout: float
            ) -> dict[str, Any]:
                del model, prompt, timeout
                scans.append((str(len(scans) + 1), time.monotonic()))
                if len(scans) == 1:
                    first_started.set()
                    await first_gate.wait()
                return {"inject": [], "edits": [], "next_after_sec": 14400}

            memory.scanner._complete = scan_complete
            scanner_task = asyncio.create_task(memory.scanner.run())
            try:
                first = memory.begin_dialogue_turn("s1")
                memory.scanner.settle_dialogue(first, True)
                await asyncio.wait_for(first_started.wait(), 1)
                second = memory.begin_dialogue_turn("s2")
                memory.scanner.settle_dialogue(second, True)
                released = time.monotonic()
                # Let the old scan finish and write its own next_scan_at.
                first_gate.set()
                await _wait_for(
                    lambda: len(scans) == 2,
                    "new countdown did not fire after in-flight scan",
                )
                elapsed = scans[1][1] - released
                if elapsed < 0.12:
                    _fail(f"old scan overwrote the new countdown: {elapsed:.3f}s")
                await asyncio.sleep(0.04)
                if len(scans) != 2:
                    _fail(f"scan should fire once per timer: {scans}")
                last = [r for r in _trace(memory) if r.get("kind") == "scan"][-1]
                if last.get("trigger") != "post_dialogue" or last.get("turn_id") != second:
                    _fail(f"second timer did not retain its turn: {last}")
            finally:
                first_gate.set()
                memory.scanner.stop()
                await asyncio.wait_for(scanner_task, 1)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            memory = _memory(Path(tmp), interval=60)
            scanner_task = asyncio.create_task(memory.scanner.run())
            await asyncio.sleep(0.02)
            memory.scanner.stop()
            await asyncio.wait_for(scanner_task, 0.5)

    asyncio.run(_run())
    print("  ok")


def test_extraction_outcomes() -> None:
    print("== malformed, empty, disabled, and no-key extraction outcomes ==")

    async def _run() -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            memory = _memory(Path(tmp), interval=5)
            memory.extractor.retry_max = 1
            commitment_calls = {"n": 0}

            async def bad_complete(
                model: str, system: str, user: str, timeout: float
            ) -> dict[str, Any]:
                del model, user, timeout
                if "托付" in system:
                    commitment_calls["n"] += 1
                    return {"commitments": "not-a-list"}
                return {"events": []}

            memory.extractor._complete = bad_complete
            turn = memory.begin_dialogue_turn("bad")
            memory.scanner.dialogue_extracting(turn)
            kept_next = time.time() + 5000
            memory.commitments.set_next_scan_at(kept_next)
            await memory.extractor.process(
                [{"role": "user", "content": "吃药", "time": "t", "method": "direct"}],
                turn_id=turn,
            )
            if commitment_calls["n"] != 2:
                _fail(f"malformed response must exhaust retries, got {commitment_calls}")
            if _wait_rows(memory, "start"):
                _fail("malformed commitment result must not arm countdown")
            cancels = _wait_rows(memory, "cancel")
            if not any(
                row.get("turn_id") == turn and row.get("reason") == "extract_failed"
                for row in cancels
            ):
                _fail(f"failed extraction cancellation not traced: {cancels}")
            if abs((memory.commitments.next_scan_at() or 0) - kept_next) > 0.01:
                _fail("failed extraction must keep the previous autonomous schedule")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            memory = _memory(Path(tmp))
            called = {"events": 0, "commitments": 0}
            memory.extractor.retry_max = 0

            async def empty_complete(
                model: str, system: str, user: str, timeout: float
            ) -> dict[str, Any]:
                del model, user, timeout
                if "托付" in system:
                    called["commitments"] += 1
                    return {"commitments": []}
                called["events"] += 1
                return {"events": []}

            memory.extractor._complete = empty_complete
            turn = memory.begin_dialogue_turn("empty")
            memory.scanner.dialogue_extracting(turn)
            await memory.extractor.process([], turn_id=turn)
            if called != {"events": 0, "commitments": 0}:
                _fail(f"empty window must not call a model: {called}")
            if not any(
                row.get("turn_id") == turn and row.get("reason") == "empty_window"
                for row in _wait_rows(memory, "cancel")
            ):
                _fail("empty window cancellation not traced")

            turn = memory.begin_dialogue_turn("empty-valid")
            memory.scanner.dialogue_extracting(turn)
            await memory.extractor.process(
                [{"role": "user", "content": "没有新承诺", "time": "t", "method": "direct"}],
                turn_id=turn,
            )
            starts = _wait_rows(memory, "start")
            if not any(row.get("turn_id") == turn for row in starts):
                _fail("valid empty commitments list must still arm countdown")
            if called["commitments"] != 1:
                _fail(f"valid empty list should call commitment model once: {called}")

            turn = memory.begin_dialogue_turn("nokey")
            memory.scanner.dialogue_extracting(turn)
            memory.extractor._injected_complete = False
            memory.extractor.api_key = ""
            await memory.extractor.process(
                [{"role": "user", "content": "提醒我", "time": "t", "method": "direct"}],
                turn_id=turn,
            )
            if not any(
                row.get("turn_id") == turn and row.get("reason") == "no_api_key"
                for row in _wait_rows(memory, "cancel")
            ):
                _fail("no-key extraction must release waiting dialogue")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            storage = MemoryV2StorageConfig(
                db_path=str(Path(tmp) / "memory.db"),
                events_fts=str(Path(tmp) / "events_fts"),
                chroma_path=str(Path(tmp) / "chroma"),
            )
            memory = MemoryV2(
                MemoryV2Config(
                    storage=storage,
                    commitment=MemoryV2CommitmentConfig(enabled=False),
                ),
                backend_dir=Path(tmp),
                trace_path=Path(tmp) / "trace.jsonl",
                token_budget_state=400,
            )
            memory.extractor._injected_complete = True
            memory.scanner._injected_complete = True
            calls = {"events": 0, "commitments": 0}

            async def disabled_complete(
                model: str, system: str, user: str, timeout: float
            ) -> dict[str, Any]:
                del model, user, timeout
                if "托付" in system:
                    calls["commitments"] += 1
                    return {"commitments": []}
                calls["events"] += 1
                return {"events": []}

            memory.extractor._complete = disabled_complete
            turn = memory.begin_dialogue_turn("disabled")
            await memory.extractor.process(
                [{"role": "user", "content": "提醒我", "time": "t", "method": "direct"}],
                turn_id=turn,
            )
            if calls != {"events": 1, "commitments": 0}:
                _fail(f"disabled commitment layer must not call its model: {calls}")
            if _wait_rows(memory, "start"):
                _fail("disabled commitment layer must not arm countdown")

    asyncio.run(_run())
    print("  ok")


def test_orchestrator_turn_handoff() -> None:
    print("== orchestrator carries the same turn into extraction ==")

    async def _run() -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            cfg = AppConfig(
                memory_v2=MemoryV2Config(
                    storage=MemoryV2StorageConfig(
                        db_path=str(root / "memory.db"),
                        events_fts=str(root / "events_fts"),
                        chroma_path=str(root / "chroma"),
                    ),
                    commitment=MemoryV2CommitmentConfig(scan_after_dialogue_sec=37),
                )
            )
            memory = MemoryV2(
                cfg.memory_v2,
                backend_dir=root,
                trace_path=root / "trace.jsonl",
                token_budget_state=400,
            )
            memory.extractor._injected_complete = True
            memory.scanner._injected_complete = True
            memory.scanner.pending_commitment = lambda: False
            memory.scanner.offer = lambda _payload: True

            async def extract_complete(
                model: str, system: str, user: str, timeout: float
            ) -> dict[str, Any]:
                del model, user, timeout
                if "托付" in system:
                    return {"commitments": []}
                return {"events": []}

            memory.extractor._complete = extract_complete
            conversations = ConversationManager(persist_path=None)
            orch = Orchestrator(
                cfg,
                model=MagicMock(),
                conversations=conversations,
                memory_v2=memory,
                knowledge=MagicMock(),
            )
            await memory.extractor.start()
            try:
                turn = orch.begin_dialogue_turn("s")
                plan = ChatPlan(
                    session_id="s",
                    user_text="下午提醒我吃药",
                    action="silence",
                    dialogue_turn=turn,
                )
                await orch.commit_chat(plan, spoken="", delivered=False)
                if memory.scanner._dialogue_turn != turn:
                    _fail("commit_chat did not submit the input turn")
                if memory.scanner._dialogue_phase != "extracting":
                    _fail(
                        f"turn should be extracting, got {memory.scanner._dialogue_phase}"
                    )
                await _wait_for(
                    lambda: any(
                        row.get("turn_id") == turn for row in _wait_rows(memory, "start")
                    ),
                    "orchestrator turn did not arm countdown",
                )

                next_turn = orch.begin_dialogue_turn("s")
                await orch._enqueue_v2_window("s", "", dialogue_turn=next_turn)
                if not any(
                    row.get("turn_id") == next_turn and row.get("reason") == "empty_window"
                    for row in _wait_rows(memory, "cancel")
                ):
                    _fail("empty v2 window did not release the new input turn")
            finally:
                await memory.extractor.stop()

    asyncio.run(_run())
    print("  ok")


def test_qq_uses_input_turn() -> None:
    print("== qq pipeline begins input turn and hands it to commit ==")

    async def _run() -> None:
        sys.path.insert(0, str(ROOT / "scripts"))
        import test_napcat_unit as nap

        class RecordingOrch(nap._PlanOrch):
            def __init__(self) -> None:
                super().__init__()
                self.next_turn = 0
                self.begins: list[str] = []
                self.abandons: list[tuple[int, str]] = []
                self.commit_turn = 0

            def begin_dialogue_turn(self, session_id: str = "") -> int:
                self.next_turn += 1
                self.begins.append(session_id)
                return self.next_turn

            def abandon_dialogue_turn(self, turn_id: int, reason: str) -> None:
                self.abandons.append((turn_id, reason))

            async def prepare_chat(self, **kwargs):
                plan = await super().prepare_chat(**kwargs)
                plan.dialogue_turn = int(kwargs.get("dialogue_turn") or 0)
                return plan

            async def commit_chat(self, plan, **kwargs):
                self.commit_turn = int(kwargs.get("dialogue_turn") or plan.dialogue_turn)
                await super().commit_chat(plan, **kwargs)

        orch = RecordingOrch()
        pipe = nap.QqPipeline(
            nap._qq_state(orch, nap._FastLink()),
            generate_sec=0.04,
            deliver_sec=0.07,
        )
        try:
            await pipe.push("QQ 里的一条消息", message_id="1")
            if orch.begins != ["qq"]:
                _fail(f"qq push should begin one turn synchronously: {orch.begins}")
            await nap._wait_for(lambda: bool(orch.commits), "qq commit did not happen")
        finally:
            await pipe.close()
        if orch.commit_turn != 1:
            _fail(f"qq commit did not receive input turn 1: {orch.commit_turn}")
        if orch.abandons:
            _fail(f"committed qq turn should not be abandoned: {orch.abandons}")

        orch = RecordingOrch()
        pipe = nap.QqPipeline(
            nap._qq_state(orch, nap._FastLink()),
            generate_sec=1.0,
            deliver_sec=1.0,
        )
        try:
            await pipe.push("先留下", message_id="keep")
            await pipe.push("再撤回", message_id="drop")
            await pipe.recall("drop")
            await pipe.recall("keep")
        finally:
            await pipe.close()
        abandoned = dict(orch.abandons)
        if abandoned.get(2) != "qq_recall":
            _fail(f"recalled last input should abandon turn 2: {orch.abandons}")

    asyncio.run(_run())
    print("  ok")


def main() -> None:
    test_configuration()
    test_timer_starts_only_after_commitment_returns()
    test_new_dialogue_resets_existing_countdown()
    test_stale_extraction_result_is_ignored()
    test_post_dialogue_empty_and_scheduled_suppression()
    test_inflight_scan_keeps_new_countdown_and_stop_wakes_waiter()
    test_extraction_outcomes()
    test_orchestrator_turn_handoff()
    test_qq_uses_input_turn()
    print("all post-dialogue commitment scheduling checks passed")


if __name__ == "__main__":
    main()
