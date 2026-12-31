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

import asyncio
import io
import json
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
    configure_style_stats_logging,
    current_trace,
    log_llm_exchange,
    reset_trace,
    shutdown_logging,
    style_logging_ready,
    update_trace,
)
from app.style.inject import HEADER, RULES  # noqa: E402
from extract_interactive_drafts import (  # noqa: E402
    extract_llm_records,
    extract_records,
    iter_log_records,
    main as extract_main,
    merge_records,
)

RAW_IMAGE = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _fail(message: str) -> None:
    raise AssertionError(message)


def _loggers():
    return [
        logging.getLogger(),
        *(logging.getLogger(f"llm.{p.value}") for p in LlmPurpose),
        logging.getLogger("style.stats"),
        logging.getLogger("app.llm.response"),
        logging.getLogger("app.llm.response.style"),
    ]


def _flush_logs() -> None:
    loggers = _loggers()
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
    assert LLM_DETAIL_FILES[LlmPurpose.STYLE] == "llm-style.log"
    assert "style.log" not in LLM_DETAIL_FILES.values()
    for purpose, filename in LLM_DETAIL_FILES.items():
        if not filename.startswith("llm-") or not filename.endswith(".log"):
            _fail(f"unexpected detail filename for {purpose}: {filename}")
    print("  ok")


def test_routes_and_extracts() -> None:
    print("== main response log / per-purpose details / trace extraction ==")
    original_get_config = logging_mod.get_config
    logger_snapshots = [(logger, _snapshot_logger(logger)) for logger in _loggers()]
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
            assert style_logging_ready()
            main_handler = next(
                h for h in logging.getLogger().handlers if isinstance(h, RotatingFileHandler)
            )
            for name in ("app.llm.response", "app.llm.response.style"):
                response_logger = logging.getLogger(name)
                assert not response_logger.propagate
                assert response_logger.handlers.count(main_handler) == 1
            stats_logger = logging.getLogger("style.stats")
            assert not stats_logger.propagate
            assert [
                Path(h.baseFilename).resolve()
                for h in stats_logger.handlers
                if isinstance(h, RotatingFileHandler)
            ] == [(log_dir / "style.log").resolve()]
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
                {"role": "system", "content": "规划系统秘密\n" + RULES},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": HEADER + "\n- 习惯正文_810\n\n看这张图"},
                        {"type": "image_url", "image_url": {"url": RAW_IMAGE}},
                    ],
                },
            ]
            planner_id = log_llm_exchange(
                LlmPurpose.PLANNER,
                style_stats=True,
                prompt=planner_prompt,
                response='{"draft":"老师好。","arona_emotion":"smile"}',
                reasoning="先判断一下老师的意图。",
                model="deepseek-test",
                extra={"temperature": 0.2, "usage": {"prompt_tokens": 38}},
            )
            log_llm_exchange(
                LlmPurpose.RENDERER,
                prompt=[{"role": "system", "content": "渲染器提示词"}, {"role": "user", "content": "老师好。"}],
                response="老师好呀。",
                model="local-renderer.gguf",
            )
            log_llm_exchange(LlmPurpose.RENDERER, prompt=[], response="", model="local-renderer.gguf")
            event_prompt = [
                {"role": "system", "content": "事件提取系统"},
                {"role": "user", "content": "老师今天去了深圳。原文引用：" + HEADER},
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
            secret = "CREDENTIAL_SENTINEL_811"
            style_prompt = "STYLE_PROMPT_SENTINEL_812"
            style_reasoning = "STYLE_REASONING_SENTINEL_813"
            style_response = "STYLE_RESPONSE_SENTINEL_814"
            fail_prompt = "STYLE_FAIL_PROMPT_SENTINEL_815"
            nonstyle_prompt = "NONSTYLE_HABIT_SENTINEL_816"
            nonstyle_response = "NONSTYLE_RESPONSE_SENTINEL_817"
            nonstyle_reasoning = "NONSTYLE_REASONING_SENTINEL_818"
            begin_trace(trace_id="style-trace")
            style_call_id = log_llm_exchange(
                LlmPurpose.STYLE,
                prompt=[
                    {"role": "system", "content": RULES},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": style_prompt + "\n" + HEADER},
                            {"type": "image_url", "image_url": {"url": RAW_IMAGE}},
                        ],
                    },
                ],
                response=style_response,
                reasoning=style_reasoning,
                model="style-test",
                extra={
                    "task": "extract_address",
                    "authorization": secret,
                    "headers": secret,
                    "batch": 87,
                    "thinking": "enabled",
                    "max_tokens": 8192,
                    "read_timeout_sec": 240.0,
                    "usage": {"prompt_tokens": 56},
                    "status": "ok",
                },
            )
            fail_call_id = log_llm_exchange(
                LlmPurpose.STYLE,
                prompt=[{"role": "user", "content": fail_prompt}],
                response=None,
                reasoning=None,
                model="style-test",
                extra={
                    "task": "extract_address",
                    "authorization": secret,
                    "batch": 88,
                    "status": "error",
                    "reason": "synthetic_failure",
                    "http_status": 401,
                    "usage": {"prompt_tokens": 7, "evil": secret},
                },
                error=RuntimeError(secret),
            )
            reset_trace()
            other_ids = {}
            for purpose in (LlmPurpose.PLANNER, LlmPurpose.THOUGHT):
                other_ids[purpose] = log_llm_exchange(
                    purpose,
                    prompt={"messages": [{"role": "user", "content": HEADER + "\n- " + nonstyle_prompt}],
                            "headers": {"Authorization": secret}},
                    response=nonstyle_response,
                    reasoning=nonstyle_reasoning,
                    error=RuntimeError(secret),
                    extra={
                        "authorization": secret, "headers": {"Authorization": secret}, "api_key": secret,
                        "token": secret, "request": {"raw": secret}, "unexpected": secret, "mode": secret,
                        "purpose": secret, "call_id": secret, "trace_id": secret, "model": secret,
                        "temperature": secret, "max_tokens": secret, "thinking": secret, "elapsed_ms": secret,
                        "usage": {"prompt_tokens": 56, "api_key": 910987, "private": secret,
                                  "completion_tokens_details": {"reasoning_tokens": 31, "token": 910987}},
                    },
                )
            _flush_logs()
            main_text = (log_dir / "main.log").read_text(encoding="utf-8")
            detail_text = (log_dir / "llm-style.log").read_text(encoding="utf-8")
            stats_text = (log_dir / "style.log").read_text(encoding="utf-8")
            assert main_text.count(f"purpose=style call_id={style_call_id}") == 1
            assert main_text.count(f"purpose=style call_id={fail_call_id}") == 1
            assert f"trace_id=style-trace" in main_text
            assert style_response in main_text
            assert f"llm call failed purpose=style call_id={fail_call_id}" in main_text
            assert "reason=synthetic_failure" in main_text and "http_status=401" in main_text
            assert style_response not in stats_text
            assert style_reasoning not in main_text and style_reasoning not in stats_text
            assert style_prompt not in main_text and style_prompt not in stats_text
            assert fail_prompt not in main_text and fail_prompt not in stats_text
            assert style_prompt in detail_text and fail_prompt in detail_text
            assert style_reasoning in detail_text
            assert style_response in detail_text
            assert "[redacted data_url" in detail_text
            assert RAW_IMAGE not in detail_text and RAW_IMAGE not in main_text and RAW_IMAGE not in stats_text
            assert f"call_id: {style_call_id}" in detail_text and f"call_id: {fail_call_id}" in detail_text
            assert "reasoning: (none)" in detail_text
            assert "reason: synthetic_failure" in detail_text
            stats_rows = [
                json.loads(line[line.index("{"):])
                for line in stats_text.splitlines()
                if "{" in line
            ]
            sent_events = [row for row in stats_rows if row.get("call_id") in {style_call_id, fail_call_id}]
            assert len(sent_events) == 2
            assert [row for row in stats_rows if row.get("task") != "style"] == [
                next(row for row in stats_rows if row.get("call_id") == planner_id and row.get("prompt_tokens") == 38)
            ]
            assert {row["call_id"]: row["status"] for row in sent_events} == {
                style_call_id: "ok",
                fail_call_id: "error",
            }
            assert any(row.get("batch") == 87 and row.get("prompt_tokens") == 56 for row in sent_events)
            assert next(row for row in sent_events if row["call_id"] == fail_call_id)["reason"] == "synthetic_failure"
            assert '"batch":87' in stats_text
            for marker in (secret, style_prompt, style_reasoning, style_response, fail_prompt):
                assert marker not in stats_text, marker
            for marker in (secret, style_prompt, style_reasoning, fail_prompt, "习惯正文_810", "network down"):
                assert marker not in main_text, marker
            for file in log_dir.glob("*.log*"):
                text = file.read_text(encoding="utf8")
                assert not any(x in text for x in (secret, "910987", "network down", RAW_IMAGE)), file
                if file.name in {"main.log", "llm-style.log", "style.log"}:
                    continue
                for marker in (style_prompt, style_reasoning, style_response, fail_prompt):
                    assert marker not in text, (file.name, marker)
                for marker in (nonstyle_prompt, nonstyle_response, nonstyle_reasoning):
                    assert (marker in text) == (file.name in {"llm-planner.log", "llm-thought.log"}), file
            for purpose, call_id in other_ids.items():
                content = (log_dir / LLM_DETAIL_FILES[purpose]).read_text(encoding="utf8")
                record = next(msg for _, _, msg in iter_log_records(content) if f"call_id: {call_id}" in msg)
                assert '"reasoning_tokens": 31' in record and '"prompt_tokens": 56' in record
                assert "trace_id:" not in record and "error: RuntimeError" in record
                assert main_text.count(f"purpose={purpose.value} call_id={call_id}") == 1
            assert main_text.count(nonstyle_response) == len(other_ids)
            for marker in (secret, nonstyle_prompt, nonstyle_response, nonstyle_reasoning):
                if marker != nonstyle_response:
                    assert marker not in main_text, marker
                assert marker not in detail_text, marker
                assert marker not in stats_text, marker
            assert "http_status: 401" in detail_text
            assert "RuntimeError" not in detail_text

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
                "error: RuntimeError",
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
            assert main_text.count("llm response purpose=thought") == 1
            assert main_text.count("llm call failed purpose=thought") == 1

            for expected in (
                "llm.planner: planner:",
                "规划系统秘密",
                "习惯正文_810",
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
                HEADER,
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
                "error: RuntimeError",
                "purpose: thought",
            ):
                if expected not in thought_text:
                    _fail(f"thought detail log missing {expected!r}:\n{thought_text}")
            if "规划系统秘密" in thought_text:
                _fail("thought log contains planner prompt")

            if "总结系统" not in summary_text or "purpose: memory_summary" not in summary_text or "response:\n(empty)" not in summary_text:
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
        shutdown_logging()
        logging_mod.get_config = original_get_config  # type: ignore[assignment]
        for logger, snapshot in logger_snapshots:
            _restore_logger(logger, snapshot)
        reset_trace()
    print("  ok")


def test_parallel_traces_and_stats_only() -> None:
    print("== 并发追踪、主日志监听、统计专用入口 ==")
    console, captured = io.StringIO(), io.StringIO()
    root = logging.getLogger()
    response = logging.getLogger("app.llm.response")
    console_handler, observer = logging.StreamHandler(console), logging.StreamHandler(captured)
    root.addHandler(console_handler)
    response.addHandler(observer)

    async def run_pair():
        both_started = asyncio.Event()

        async def turn(key):
            trace = begin_trace(trace_id=key, request_json=key)
            try:
                update_trace(planner_prompt=[key], planner_reasoning=f"推理-{key}")
                if key == "first":
                    await both_started.wait()
                else:
                    both_started.set()
                planner = log_llm_exchange(
                    LlmPurpose.PLANNER,
                    prompt=[{"role": "user", "content": HEADER + "\n- " + key}],
                    response=json.dumps({"draft": key}), reasoning=trace.planner_reasoning,
                    style_stats=key == "first",
                )
                renderer = await asyncio.to_thread(
                    log_llm_exchange, LlmPurpose.RENDERER,
                    prompt=[{"role": "user", "content": f"草稿-{key}"}], response=f"成句-{key}",
                )
                assert current_trace() is trace and trace.planner_prompt == [key]
                return planner, renderer
            finally:
                reset_trace()

        return await asyncio.gather(turn("first"), turn("second"))

    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            full = Path(tmp) / "full"
            cfg = AppConfig(logging=LoggingConfig(dir=str(full), level="WARNING"))
            main_path = configure_logging(cfg)
            configure_logging(cfg)
            logging.getLogger("app.orchestrator").info("普通信息")
            logging.getLogger("app.orchestrator").warning("普通警告")
            calls = asyncio.run(run_pair())
            main = main_path.read_text(encoding="utf8")
            assert "普通信息" not in main and "普通警告" in main
            assert "普通信息" not in console.getvalue() and "普通警告" in console.getvalue()
            assert "llm response" not in console.getvalue() and HEADER not in console.getvalue()
            assert "推理-" not in main and HEADER not in main
            for key, pair in zip(("first", "second"), calls):
                for purpose, call_id in zip(("planner", "renderer"), pair):
                    marker = f"llm response purpose={purpose} call_id={call_id} trace_id={key}"
                    assert main.count(marker) == captured.getvalue().count(marker) == 1
                    text = (full / f"llm-{purpose}.log").read_text(encoding="utf8")
                    assert text.count(f"call_id: {call_id}") == 1
                    msg = next(msg for _, _, msg in iter_log_records(text) if f"call_id: {call_id}" in msg)
                    assert f"trace_id: {key}" in msg
            records = extract_llm_records(full)
            assert {(r.draft, r.renderer_text) for r in records} == {("first", "成句-first"), ("second", "成句-second")}
            assert (full / "style.log").read_text(encoding="utf8").count('"call_id"') == 1
            response.removeHandler(observer)
            before = {p: p.stat().st_size for p in full.iterdir()}
            isolated = Path(tmp) / "stats-only"
            cfg.logging.dir = str(isolated)
            stats = configure_style_stats_logging(cfg)
            assert not style_logging_ready()
            for purpose in (LlmPurpose.PLANNER, LlmPurpose.THOUGHT, LlmPurpose.STYLE):
                log_llm_exchange(
                    purpose, prompt=[{"role": "user", "content": "隔离提示"}], reasoning="隔离推理",
                    response="隔离返回", style_stats=True, error=RuntimeError("隔离异常"),
                )
            assert {p: p.stat().st_size for p in full.iterdir()} == before
            assert list(isolated.iterdir()) == [stats] and "隔离" not in console.getvalue()
            rows = stats.read_text(encoding="utf8")
            assert rows.count('"call_id"') == 3 and "隔离" not in rows
            shutdown_logging()
            cfg.logging.dir = str(full)
            configure_logging(cfg)
            reopened = log_llm_exchange(LlmPurpose.PLANNER, prompt=[], response="重开通用日志")
            assert main_path.read_text(encoding="utf8").count(f"call_id={reopened}") == 1
            assert (full / "llm-planner.log").read_text(encoding="utf8").count(f"call_id: {reopened}") == 1
    finally:
        shutdown_logging()
        root.removeHandler(console_handler)
        response.removeHandler(observer)
        console_handler.close()
        observer.close()


def test_rotation_reopen_and_levels() -> None:
    print("== style rotation / duplicate init / warning level / path conflict ==")
    original_get_config = logging_mod.get_config
    logger_snapshots = [(logger, _snapshot_logger(logger)) for logger in _loggers()]
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            log_dir = Path(tmp) / "logs"
            cfg = AppConfig(
                logging=LoggingConfig(
                    dir=str(log_dir),
                    filename="main.log",
                    level="WARNING",
                    max_bytes=700,
                    backup_count=30,
                )
            )
            logging_mod.get_config = lambda: cfg  # type: ignore[assignment]
            configure_logging(cfg)
            configure_logging(cfg)
            response_logger = logging.getLogger("app.llm.response.style")
            assert response_logger.propagate is False
            assert not any(
                isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler)
                for handler in response_logger.handlers
            )
            ids = []
            for i in range(25):
                call_id = log_llm_exchange(
                    LlmPurpose.STYLE,
                    prompt=[{"role": "user", "content": f"轮转提示词_{i}_" + "甲" * 260}],
                    response=f"轮转响应_{i}_" + "乙" * 260,
                    reasoning=f"轮转推理_{i}_" + "丙" * 180,
                    model="style-rotate",
                    extra={"task": "rotate", "batch": i, "status": "ok", "usage": {"prompt_tokens": i}},
                )
                ids.append((call_id, i))
            shutdown_logging()
            for prefix in ("main.log", "llm-style.log", "style.log"):
                files = sorted(log_dir.glob(prefix + "*"))
                assert len(files) >= 2, (prefix, files)
                assert any(path.name == prefix + ".1" for path in files)
            main_all = "\n".join(
                path.read_text(encoding="utf8") for path in sorted(log_dir.glob("main.log*"))
            )
            detail_all = "\n".join(
                path.read_text(encoding="utf8") for path in sorted(log_dir.glob("llm-style.log*"))
            )
            stats_all = [
                json.loads(line[line.index("{"):])
                for path in sorted(log_dir.glob("style.log*"))
                for line in path.read_text(encoding="utf8").splitlines()
                if "{" in line
            ]
            for call_id, i in ids:
                assert main_all.count(f"purpose=style call_id={call_id}") == 1
                assert detail_all.count(f"call_id: {call_id}") == 1
                assert stats_all.count(next(row for row in stats_all if row.get("call_id") == call_id)) == 1
                assert f"轮转响应_{i}_" in main_all
                assert f"轮转提示词_{i}_" in detail_all
            assert len([row for row in stats_all if str(row.get("task")) == "style"]) == 25

            configure_logging(cfg)
            configure_logging(cfg)
            reopened_id = log_llm_exchange(
                LlmPurpose.STYLE,
                prompt=[{"role": "user", "content": "重开后提示词"}],
                response="重开后响应",
                reasoning=None,
                model="style-rotate",
                extra={"task": "rotate", "batch": 999, "status": "ok"},
            )
            shutdown_logging()
            main_all = "\n".join(
                path.read_text(encoding="utf8") for path in sorted(log_dir.glob("main.log*"))
            )
            detail_all = "\n".join(
                path.read_text(encoding="utf8") for path in sorted(log_dir.glob("llm-style.log*"))
            )
            stats_all = [
                json.loads(line[line.index("{"):])
                for path in sorted(log_dir.glob("style.log*"))
                for line in path.read_text(encoding="utf8").splitlines()
                if "{" in line
            ]
            assert main_all.count(f"purpose=style call_id={reopened_id}") == 1, (
                reopened_id,
                [path.name for path in log_dir.glob("main.log*")],
                main_all[-1500:],
            )
            assert detail_all.count(f"call_id: {reopened_id}") == 1
            assert [row.get("call_id") for row in stats_all if row.get("call_id") == reopened_id] == [reopened_id]
            assert "重开后响应" in main_all and "reasoning: (none)" in detail_all

            conflict_dir = Path(tmp) / "conflict"
            for filename in ("llm-style.log", "llm-planner.log", "style.log"):
                conflict = AppConfig(logging=LoggingConfig(dir=str(conflict_dir), filename=filename))
                try:
                    configure_logging(conflict)
                except ValueError:
                    pass
                else:
                    _fail("main/detail log path conflict must be rejected")
    finally:
        shutdown_logging()
        logging_mod.get_config = original_get_config  # type: ignore[assignment]
        for logger, snapshot in logger_snapshots:
            _restore_logger(logger, snapshot)
    print("  ok")


def main() -> None:
    try:
        test_detail_file_map()
        test_routes_and_extracts()
        test_rotation_reopen_and_levels()
        test_parallel_traces_and_stats_only()
    finally:
        reset_trace()
    print("ALL PASS")


if __name__ == "__main__":
    main()
