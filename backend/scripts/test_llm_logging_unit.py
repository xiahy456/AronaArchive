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

"""Unit tests for LLM response and per-purpose detail log routing.

Run from backend/:
  python scripts/test_llm_logging_unit.py
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import sys
import tempfile
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

import app.logging_utils as logging_mod  # noqa: E402
from app.config import AppConfig, LoggingConfig  # noqa: E402
from app.logging_utils import (  # noqa: E402
    LLM_DETAIL_FILES,
    LlmPurpose,
    begin_trace,
    configure_logging,
    log_llm_exchange,
    reset_trace,
)
from extract_interactive_drafts import (  # noqa: E402
    extract_llm_records,
    extract_records,
    main as extract_main,
    merge_records,
)

RAW_IMAGE = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _fail(message: str) -> None:
    raise AssertionError(message)


def _flush_logs() -> None:
    loggers = [logging.getLogger(), *(logging.getLogger(f"llm.{p.value}") for p in LlmPurpose)]
    for logger in loggers:
        for handler in list(logger.handlers):
            try:
                handler.flush()
            except Exception:
                pass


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


def test_detail_file_map() -> None:
    print("== LLM detail file map ==")
    names = [LLM_DETAIL_FILES[purpose] for purpose in LlmPurpose]
    if len(names) != len(set(names)):
        _fail(f"detail filenames must be unique: {names}")
    for purpose, filename in LLM_DETAIL_FILES.items():
        if purpose == LlmPurpose.STYLE:
            assert filename == "style.log"
            continue
        if not filename.startswith("llm-") or not filename.endswith(".log"):
            _fail(f"unexpected detail filename for {purpose}: {filename}")
    print("  ok")


def test_routes_and_extracts() -> None:
    print("== main response log / per-purpose details / trace extraction ==")
    original_get_config = logging_mod.get_config
    root = logging.getLogger()
    root_snapshot = _snapshot_logger(root)
    detail_snapshots = {
        purpose: _snapshot_logger(logging.getLogger(f"llm.{purpose.value}"))
        for purpose in LlmPurpose
    }
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            log_dir = Path(tmp) / "logs"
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
            configure_logging()
            for filename in LLM_DETAIL_FILES.values():
                if not (log_dir / filename).is_file():
                    _fail(f"missing detail log file: {filename}")
            for purpose in LlmPurpose:
                detail_logger = logging.getLogger(f"llm.{purpose.value}")
                files = [
                    Path(h.baseFilename)
                    for h in detail_logger.handlers
                    if isinstance(h, RotatingFileHandler)
                ]
                expected = (log_dir / LLM_DETAIL_FILES[purpose]).resolve()
                if files.count(expected) != 1:
                    _fail(
                        f"logger {detail_logger.name} should have one handler for "
                        f"{expected}, got {files}"
                    )
                if detail_logger.propagate:
                    _fail(f"detail logger {detail_logger.name} must not propagate")

            begin_trace(trace_id="trace-test", request_json='{"type":"chat","content":"好"}')
            planner_prompt = [
                {"role": "system", "content": "规划系统秘密"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "看这张图"},
                        {"type": "image_url", "image_url": {"url": RAW_IMAGE}},
                    ],
                },
            ]
            log_llm_exchange(
                LlmPurpose.PLANNER,
                prompt=planner_prompt,
                response='{"draft":"老师好。","arona_emotion":"smile"}',
                reasoning="先判断一下老师的意图。",
                model="deepseek-test",
                extra={"temperature": 0.2},
            )
            log_llm_exchange(
                LlmPurpose.RENDERER,
                prompt=[{"role": "system", "content": "渲染器提示词"}],
                response="老师好呀。",
                model="local-renderer.gguf",
            )
            event_prompt = [
                {"role": "system", "content": "事件提取系统"},
                {"role": "user", "content": "老师今天去了深圳。"},
            ]
            log_llm_exchange(
                LlmPurpose.MEMORY_EVENT,
                prompt=event_prompt,
                response='{"events":[]}',
                model="memory-test",
            )
            try:
                raise RuntimeError("network down")
            except RuntimeError as exc:
                log_llm_exchange(
                    LlmPurpose.THOUGHT,
                    prompt=[{"role": "system", "content": "思考系统"}],
                    response=None,
                    model="thought-test",
                    error=exc,
                )
            log_llm_exchange(
                LlmPurpose.MEMORY_SUMMARY,
                prompt=[{"role": "system", "content": "总结系统"}],
                response="",
                model="summary-test",
            )
            reset_trace()
            secret = "STYLE_PRIVATE_SENTINEL"
            for purpose in (LlmPurpose.STYLE, LlmPurpose.PLANNER, LlmPurpose.THOUGHT):
                prompt = [{"role": "user", "content": [{"type": "text", "text": "【与老师相处时形成的习惯】\n- " + secret}]}]
                log_llm_exchange(purpose, prompt=prompt, response=secret, reasoning=secret,
                                 error=RuntimeError(secret), extra={"authorization": secret, "batch": 87,
                                                                    "usage": {"prompt_tokens": 56}})
                assert secret in prompt[0]["content"][0]["text"]
            _flush_logs()
            assert all(secret not in file.read_text(encoding="utf8") for file in log_dir.glob("*.log*"))
            assert '"batch":87' in (log_dir / "style.log").read_text(encoding="utf8")

            main_text = (log_dir / "main.log").read_text(encoding="utf-8")
            planner_text = (log_dir / "llm-planner.log").read_text(encoding="utf-8")
            renderer_text = (log_dir / "llm-renderer.log").read_text(encoding="utf-8")
            event_text = (log_dir / "llm-memory-event.log").read_text(encoding="utf-8")
            thought_text = (log_dir / "llm-thought.log").read_text(encoding="utf-8")
            summary_text = (log_dir / "llm-memory-summary.log").read_text(encoding="utf-8")
            gate_text = (log_dir / "llm-memory-gate.log").read_text(encoding="utf-8")

            for expected in (
                "llm response purpose=planner call_id=",
                "trace_id=trace-test",
                '"draft": "老师好。"',
                "llm response purpose=renderer call_id=",
                "老师好呀。",
                "llm response purpose=memory_event call_id=",
                '"events": []',
                "llm response purpose=memory_summary call_id=",
                "response:\n(empty)",
                "llm call failed purpose=thought call_id=",
                "error: network down",
            ):
                if expected not in main_text:
                    _fail(f"main log missing {expected!r}:\n{main_text}")
            for hidden in (
                "规划系统秘密",
                "先判断一下老师的意图。",
                "事件提取系统",
                "思考系统",
                "data:image",
            ):
                if hidden in main_text:
                    _fail(f"main log must not duplicate LLM details {hidden!r}:\n{main_text}")
            if "llm response purpose=thought" in main_text:
                _fail(f"failed thought call must not fake a response:\n{main_text}")

            for expected in (
                "llm.planner: planner:",
                "规划系统秘密",
                "先判断一下老师的意图。",
                '"draft": "老师好。"',
                "[redacted data_url",
                "call_id: ",
                "purpose: planner",
                "model: deepseek-test",
                "trace_id: trace-test",
                "temperature: 0.2",
            ):
                if expected not in planner_text:
                    _fail(f"planner detail log missing {expected!r}:\n{planner_text}")
            if RAW_IMAGE in planner_text or "data:image/png" in planner_text:
                _fail(f"raw image data must not be logged:\n{planner_text}")

            for expected in (
                "llm.renderer: renderer:",
                "渲染器提示词",
                "老师好呀。",
                "trace_id: trace-test",
                "reasoning:\n(none)",
            ):
                if expected not in renderer_text:
                    _fail(f"renderer detail log missing {expected!r}:\n{renderer_text}")

            for expected in (
                "llm.memory_event: memory event:",
                "事件提取系统",
                "老师今天去了深圳。",
                '"events": []',
                "purpose: memory_event",
                "reasoning:\n(none)",
            ):
                if expected not in event_text:
                    _fail(f"memory event detail log missing {expected!r}:\n{event_text}")
            if "规划系统秘密" in event_text:
                _fail("memory event log contains planner prompt")

            for expected in (
                "llm.thought: thought:",
                "思考系统",
                "response:\n(none)",
                "error: network down",
                "purpose: thought",
            ):
                if expected not in thought_text:
                    _fail(f"thought detail log missing {expected!r}:\n{thought_text}")
            if "规划系统秘密" in thought_text:
                _fail("thought log contains planner prompt")

            if "总结系统" not in summary_text or "purpose: memory_summary" not in summary_text:
                _fail(f"memory summary detail log missing prompt:\n{summary_text}")
            if gate_text.strip():
                _fail(f"unused purpose log should stay empty:\n{gate_text}")

            records = extract_llm_records(log_dir)
            if len(records) != 1:
                _fail(f"expected one trace record, got {records}")
            record = records[0]
            if record.draft != "老师好。":
                _fail(f"planner draft not extracted: {record}")
            if record.renderer_text != "老师好呀。":
                _fail(f"renderer text not extracted: {record}")

            legacy = extract_records(
                "2026-12-25 10:00:00,000 [INFO] app.ws_handler: interactive information:\n"
                "request:\n"
                '{"type": "chat", "content": "好"}\n\n'
                "planner_prompt:\n"
                "[]\n\n"
                "planner_json:\n"
                '{"draft": "旧草稿"}\n\n'
                "renderer_text:\n"
                "旧渲染\n\n"
                "response:\n"
                "{}\n\n"
                "elapsed: 0.100s\n"
            )
            if len(legacy) != 1 or legacy[0].draft != "旧草稿" or legacy[0].renderer_text != "旧渲染":
                _fail(f"legacy interactive extraction broke: {legacy}")
            merged = merge_records(legacy, records)
            if len(merged) != 2 or merged[0].renderer_text != "旧渲染":
                _fail(f"legacy/detail merge order is wrong: {merged}")

            legacy_log = log_dir / "legacy-main.log"
            legacy_log.write_text(
                "2026-12-24 09:00:00,000 [INFO] app.ws_handler: interactive information:\n"
                "request:\n"
                '{"type": "chat", "content": "早"}\n\n'
                "planner_prompt:\n"
                "[]\n\n"
                "planner_json:\n"
                '{"draft": "旧草稿"}\n\n'
                "renderer_text:\n"
                "旧渲染\n\n"
                "response:\n"
                "{}\n\n"
                "elapsed: 0.100s\n",
                encoding="utf-8",
            )
            output = log_dir / "out.txt"
            code = extract_main(
                [
                    "--input",
                    str(legacy_log),
                    "--llm-log-dir",
                    str(log_dir),
                    "--output",
                    str(output),
                ]
            )
            if code != 0:
                _fail(f"extract CLI returned {code}")
            out_text = output.read_text(encoding="utf-8")
            if "旧草稿" not in out_text or "老师好。" not in out_text or "老师好呀。" not in out_text:
                _fail(f"extract CLI output missing records:\n{out_text}")
    finally:
        logging_mod.get_config = original_get_config  # type: ignore[assignment]
        _restore_logger(root, root_snapshot)
        for purpose, snapshot in detail_snapshots.items():
            _restore_logger(logging.getLogger(f"llm.{purpose.value}"), snapshot)
        reset_trace()
    print("  ok")


def main() -> None:
    try:
        test_detail_file_map()
        test_routes_and_extracts()
    finally:
        reset_trace()
    print("ALL PASS")


if __name__ == "__main__":
    main()
