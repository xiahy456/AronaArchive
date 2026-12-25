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

"""memory_v2 per-layer thinking/temperature config and reasoning log routing.

Run from backend/:
  python scripts/test_memory_v2_llm_config_unit.py
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

import app.logging_utils as logging_mod  # noqa: E402
from app.config import (  # noqa: E402
    AppConfig,
    LoggingConfig,
    MemoryV2CommitmentConfig,
    MemoryV2Config,
    MemoryV2EventsConfig,
    MemoryV2StatesConfig,
    MemoryV2StorageConfig,
)
from app.logging_utils import LlmPurpose, configure_logging  # noqa: E402
from app.memory_v2 import MemoryV2  # noqa: E402
from app.memory_v2.util import THINKING_MIN_TOKENS  # noqa: E402


def _fail(message: str) -> None:
    raise AssertionError(message)


def _memory(
    tmp: Path,
    *,
    events_cfg: MemoryV2EventsConfig | None = None,
    states_cfg: MemoryV2StatesConfig | None = None,
    commit_cfg: MemoryV2CommitmentConfig | None = None,
) -> MemoryV2:
    storage = MemoryV2StorageConfig(
        db_path=str(tmp / "memory.db"),
        events_fts=str(tmp / "events_fts"),
        chroma_path=str(tmp / "chroma"),
    )
    return MemoryV2(
        MemoryV2Config(
            storage=storage,
            events=events_cfg or MemoryV2EventsConfig(),
            states=states_cfg or MemoryV2StatesConfig(),
            commitment=commit_cfg or MemoryV2CommitmentConfig(),
        ),
        backend_dir=tmp,
        trace_path=tmp / "memory_v2-trace.jsonl",
        token_budget_state=400,
    )


def _snapshot_logger(logger: logging.Logger):
    return (
        list(logger.handlers),
        logger.level,
        logger.propagate,
        [(handler, handler.level, handler.formatter) for handler in logger.handlers],
    )


def _restore_logger(logger: logging.Logger, snapshot) -> None:
    handlers, level, propagate, states = snapshot
    for handler in list(logger.handlers):
        if handler not in handlers:
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
    for handler in handlers:
        if handler not in logger.handlers:
            logger.addHandler(handler)
    for handler, handler_level, formatter in states:
        handler.setLevel(handler_level)
        handler.setFormatter(formatter)
    logger.setLevel(level)
    logger.propagate = propagate


def _flush_logs() -> None:
    loggers = [logging.getLogger(), *(logging.getLogger(f"llm.{p.value}") for p in LlmPurpose)]
    for logger in loggers:
        for handler in list(logger.handlers):
            try:
                handler.flush()
            except Exception:
                pass


def test_defaults_validation_and_propagation() -> None:
    print("== memory_v2 layer config defaults and propagation ==")
    default = MemoryV2Config()
    for name, layer in (
        ("events", default.events),
        ("states", default.states),
        ("commitment", default.commitment),
    ):
        if layer.temperature != 0.1:
            _fail(f"{name}.temperature default should be 0.1, got {layer.temperature}")
        if layer.thinking is not False:
            _fail(f"{name}.thinking default should be false, got {layer.thinking}")

    example_data = yaml.safe_load(
        (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    )
    example = AppConfig.model_validate(example_data)
    for name, layer in (
        ("events", example.memory_v2.events),
        ("states", example.memory_v2.states),
        ("commitment", example.memory_v2.commitment),
    ):
        if layer.temperature != 0.1 or layer.thinking is not False:
            _fail(f"config.example.yaml {name} defaults are wrong: {layer}")

    for factory in (
        MemoryV2EventsConfig,
        MemoryV2StatesConfig,
        MemoryV2CommitmentConfig,
    ):
        for bad in (-0.1, 2.1, float("nan"), float("inf")):
            try:
                factory(temperature=bad)
            except Exception:
                continue
            _fail(f"{factory.__name__} accepted invalid temperature {bad!r}")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory = _memory(
            Path(tmp),
            events_cfg=MemoryV2EventsConfig(temperature=0.25, thinking=True),
            states_cfg=MemoryV2StatesConfig(temperature=0.35, thinking=False),
            commit_cfg=MemoryV2CommitmentConfig(temperature=0.45, thinking=True),
        )
        if (
            memory.extractor.events_temperature != 0.25
            or memory.extractor.events_thinking is not True
        ):
            _fail("events config did not reach extractor")
        if (
            memory.extractor.commitment_temperature != 0.45
            or memory.extractor.commitment_thinking is not True
        ):
            _fail("commitment extract config did not reach extractor")
        if (
            memory.state_updater.temperature != 0.35
            or memory.state_updater.thinking is not False
        ):
            _fail("states config did not reach state updater")
        if (
            memory.scanner.temperature != 0.45
            or memory.scanner.thinking is not True
        ):
            _fail("commitment scan config did not reach scanner")
    print("  ok")


class _MessageResponse:
    def __init__(self, message: dict[str, Any]) -> None:
        self._message = message

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"choices": [{"message": self._message}]}


def _fake_client_type(captured: list[dict[str, Any]]):
    class _Client:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args, kwargs

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *args: object) -> None:
            del args

        async def post(
            self,
            url: str,
            headers: dict[str, str],
            json: dict[str, Any],
        ) -> _MessageResponse:
            del url, headers
            captured.append(json)
            system = str(json["messages"][0]["content"])
            if "写成事件" in system:
                return _MessageResponse(
                    {
                        "content": '{"events": []}',
                        "reasoning_content": "事件推理：先看时间。",
                    }
                )
            if "老师托付给阿洛娜" in system:
                return _MessageResponse(
                    {
                        "content": '{"commitments": []}',
                        "reasoning_content": "承诺抽取推理：检查已有承诺。",
                    }
                )
            if "你安排阿洛娜什么时候" in system:
                return _MessageResponse(
                    {
                        "content": '{"inject": [], "edits": [], "next_after_sec": 14400}',
                        "reasoning_content": "承诺扫描推理：看下一次提醒时间。",
                    }
                )
            if "你维护一张关于老师的长期状态表" in system:
                return _MessageResponse(
                    {
                        "content": '{"states": []}',
                        "reasoning_content": "状态推理：只留长期处境。",
                    }
                )
            raise AssertionError(f"unknown memory_v2 system prompt: {system[:40]}")

    return _Client


async def _exercise_all_layers(
    memory: MemoryV2, captured: list[dict[str, Any]], now: float
) -> None:
    memory.extractor.api_key = "sk-test"
    memory.extractor._clock = lambda: datetime.fromtimestamp(now)
    memory.extractor._injected_complete = False
    memory.extractor._complete = memory.extractor._http_complete

    memory.state_updater.api_key = "sk-test"
    memory.state_updater._clock = lambda: now
    memory.state_updater._injected_complete = False
    memory.state_updater._complete = memory.state_updater._http_complete
    memory.bind_dialogue(
        lambda _since: [
            {
                "role": "user",
                "content": "刚到上海",
                "at": now - 60,
                "time": "2026-10-28 17:00:00",
                "method": "direct",
            }
        ]
    )

    memory.scanner.api_key = "sk-test"
    memory.scanner._clock = lambda: now
    memory.scanner._injected_complete = False
    memory.scanner._complete = memory.scanner._http_complete
    memory.scanner.pending_commitment = lambda: False
    memory.scanner.offer = lambda _payload: True
    memory.commitments.insert(
        what="老师要阿洛娜每天晚饭后提醒吃药。频率是一天一次。",
        current="老师2026年10月28日说出的这件事。",
        commitment_id="cm_llm",
    )
    memory.commitments.set_next_scan_at(now)

    await memory.extractor.process(
        [
            {
                "role": "user",
                "content": "我到广州了",
                "time": "2026-10-28T18:00:00",
                "method": "direct",
            }
        ]
    )
    await memory.state_updater.run_once("message")
    await memory.scanner.scan_once(now)


def _by_kind(captured: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for payload in captured:
        system = str(payload["messages"][0]["content"])
        if "写成事件" in system:
            found["events"] = payload
        elif "老师托付给阿洛娜" in system:
            found["commitment_extract"] = payload
        elif "你安排阿洛娜什么时候" in system:
            found["commitment_scan"] = payload
        elif "你维护一张关于老师的长期状态表" in system:
            found["states"] = payload
    if set(found) != {
        "events",
        "commitment_extract",
        "commitment_scan",
        "states",
    }:
        _fail(f"missing memory_v2 remote calls: {sorted(found)}")
    return found


def _check_payload(
    name: str,
    payload: dict[str, Any],
    *,
    temperature: float,
    thinking: bool,
) -> None:
    if payload.get("temperature") != temperature:
        _fail(f"{name} temperature={payload.get('temperature')}, want {temperature}")
    expected_type = "enabled" if thinking else "disabled"
    if payload.get("thinking") != {"type": expected_type}:
        _fail(f"{name} thinking={payload.get('thinking')}, want {expected_type}")
    expected_tokens = THINKING_MIN_TOKENS if thinking else 2048
    if payload.get("max_tokens") != expected_tokens:
        _fail(f"{name} max_tokens={payload.get('max_tokens')}, want {expected_tokens}")
    if payload.get("response_format") != {"type": "json_object"}:
        _fail(f"{name} must keep JSON response format")


async def _run_http_cases() -> None:
    original_get_config = logging_mod.get_config
    original_client = httpx.AsyncClient
    root_logger = logging.getLogger()
    root_snapshot = _snapshot_logger(root_logger)
    detail_snapshots = {
        purpose: _snapshot_logger(logging.getLogger(f"llm.{purpose.value}"))
        for purpose in LlmPurpose
    }
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            log_dir = root / "logs"
            cfg = AppConfig(
                logging=LoggingConfig(
                    dir=str(log_dir),
                    filename="main.log",
                    level="INFO",
                    max_bytes=1024 * 1024,
                    backup_count=2,
                )
            )
            logging_mod.get_config = lambda: cfg  # type: ignore[assignment]
            configure_logging()

            captured: list[dict[str, Any]] = []
            httpx.AsyncClient = _fake_client_type(captured)  # type: ignore[misc]
            now = 1_762_000_000.0

            enabled_memory = _memory(
                root / "enabled",
                events_cfg=MemoryV2EventsConfig(temperature=0.25, thinking=True),
                states_cfg=MemoryV2StatesConfig(temperature=0.35, thinking=True),
                commit_cfg=MemoryV2CommitmentConfig(temperature=0.45, thinking=True),
            )
            await _exercise_all_layers(enabled_memory, captured, now)
            enabled = _by_kind(captured)
            for name, payload in enabled.items():
                expected_temp = {
                    "events": 0.25,
                    "states": 0.35,
                    "commitment_extract": 0.45,
                    "commitment_scan": 0.45,
                }[name]
                _check_payload(name, payload, temperature=expected_temp, thinking=True)

            _flush_logs()
            main_text = (log_dir / "main.log").read_text(encoding="utf-8")
            event_text = (log_dir / "llm-memory-event.log").read_text(encoding="utf-8")
            state_text = (log_dir / "llm-memory-state.log").read_text(encoding="utf-8")
            commitment_text = (log_dir / "llm-memory-commitment.log").read_text(
                encoding="utf-8"
            )

            for expected in (
                "reasoning:\n事件推理：先看时间。",
                "thinking: enabled",
                "temperature: 0.25",
            ):
                if expected not in event_text:
                    _fail(f"event detail log missing {expected!r}:\n{event_text}")
            for expected in (
                "reasoning:\n状态推理：只留长期处境。",
                "thinking: enabled",
                "temperature: 0.35",
            ):
                if expected not in state_text:
                    _fail(f"state detail log missing {expected!r}:\n{state_text}")
            for expected in (
                "reasoning:\n承诺抽取推理：检查已有承诺。",
                "reasoning:\n承诺扫描推理：看下一次提醒时间。",
                "thinking: enabled",
                "temperature: 0.45",
            ):
                if expected not in commitment_text:
                    _fail(f"commitment detail log missing {expected!r}:\n{commitment_text}")
            for text, name, foreign in (
                (event_text, "event", "状态推理"),
                (state_text, "state", "事件推理"),
                (commitment_text, "commitment", "事件推理"),
            ):
                if foreign in text:
                    _fail(f"{name} detail log contains another purpose's reasoning")
            if "推理：" in main_text:
                _fail(f"reasoning must stay in detail logs, not main log:\n{main_text}")

            captured.clear()
            disabled_memory = _memory(
                root / "disabled",
                events_cfg=MemoryV2EventsConfig(temperature=0.11, thinking=False),
                states_cfg=MemoryV2StatesConfig(temperature=0.22, thinking=False),
                commit_cfg=MemoryV2CommitmentConfig(temperature=0.33, thinking=False),
            )
            await _exercise_all_layers(disabled_memory, captured, now)
            disabled = _by_kind(captured)
            for name, payload in disabled.items():
                expected_temp = {
                    "events": 0.11,
                    "states": 0.22,
                    "commitment_extract": 0.33,
                    "commitment_scan": 0.33,
                }[name]
                _check_payload(name, payload, temperature=expected_temp, thinking=False)
    finally:
        httpx.AsyncClient = original_client  # type: ignore[misc]
        logging_mod.get_config = original_get_config
        _restore_logger(root_logger, root_snapshot)
        for purpose, snapshot in detail_snapshots.items():
            _restore_logger(logging.getLogger(f"llm.{purpose.value}"), snapshot)


def main() -> None:
    test_defaults_validation_and_propagation()
    print("== memory_v2 payloads and reasoning detail logs ==")
    asyncio.run(_run_http_cases())
    print("  ok")
    print("all memory_v2 llm config checks passed")


if __name__ == "__main__":
    main()
