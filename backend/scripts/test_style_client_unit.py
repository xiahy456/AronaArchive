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

"""Style 客户端协议、思考超时、业务校验、故障分类、唯一日志与并发隔离。"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

import httpx  # noqa: E402

from app.config import AppConfig, LoggingConfig, PlannerConfig, StyleConfig  # noqa: E402
from app.logging_utils import configure_logging, shutdown_logging, style_logging_ready  # noqa: E402
from app.style.client import (  # noqa: E402
    DIRECT_READ_TIMEOUT_SEC,
    THINKING_READ_TIMEOUT_SEC,
    StyleCallStatus,
    StyleClient,
)

KEY = "CONFIG_KEY_SENTINEL_901"
BASE_URL = "https://style.client.test"
MODEL = "style-client-model"
SYSTEM = "SYSTEM_CANARY_900"
TASK = "extract_address"


def _cfg(log_dir: Path, thinking: bool = True, *, enabled: bool = True, **values) -> AppConfig:
    connection = dict(
        base_url=BASE_URL,
        api_key=KEY,
        model=MODEL,
        thinking=thinking,
        enabled=enabled,
    )
    connection.update(values)
    return AppConfig(
        style=StyleConfig(**connection),
        planner=PlannerConfig(thinking=True, base_url="https://planner.test", api_key="PLANNER_KEY", model="planner"),
        logging=LoggingConfig(dir=str(log_dir), filename="main.log", level="INFO", max_bytes=2_000_000, backup_count=2),
    )


def _response(request: httpx.Request, message: dict, *, usage: dict | None = None, finish_reason: str = "stop", status: int = 200, include_usage: bool = True) -> httpx.Response:
    choice: dict[str, object] = {"message": message, "finish_reason": finish_reason}
    outer: dict[str, object] = {"choices": [choice]}
    if include_usage:
        outer["usage"] = usage if usage is not None else {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    return httpx.Response(status, request=request, json=outer)


def _read_logs(log_dir: Path) -> tuple[str, str, list[dict]]:
    main = "\n".join(p.read_text(encoding="utf8") for p in sorted(log_dir.glob("main.log*")))
    detail = "\n".join(p.read_text(encoding="utf8") for p in sorted(log_dir.glob("llm-style.log*")))
    stats: list[dict] = []
    for path in sorted(log_dir.glob("style.log*")):
        for line in path.read_text(encoding="utf8").splitlines():
            if not line.strip():
                continue
            start = line.find("{")
            if start < 0:
                continue
            try:
                row = json.loads(line[start:])
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                stats.append(row)
    return main, detail, stats


def _assert_call_logged(main: str, detail: str, stats: list[dict], call_id: str, status: str) -> list[dict]:
    main_chunks = [chunk for chunk in main.split("llm ") if call_id in chunk]
    detail_chunks = [chunk for chunk in detail.split("llm.style: ") if f"call_id: {call_id}" in chunk]
    rows = [row for row in stats if row.get("call_id") == call_id]
    assert len(main_chunks) == 1, (call_id, main_chunks)
    assert len(detail_chunks) == 1, (call_id, detail_chunks)
    assert len(rows) == 1, (call_id, rows)
    assert rows[0].get("task") == "style" and rows[0].get("status") == status
    return rows


def payload_and_preflight() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        log_dir = Path(tmp) / "logs"
        cfg = _cfg(log_dir, thinking=True)
        assert cfg.style.thinking is True and cfg.planner.thinking is True
        configure_logging(cfg)
        assert style_logging_ready()
        sent: list[httpx.Request] = []
        bodies: list[dict] = []

        async def send(client, request, *args, **kwargs):
            body = json.loads(request.content)
            sent.append(request)
            bodies.append(body)
            index = len(sent) - 1
            return _response(
                request,
                {
                    "content": json.dumps({"address": f"ADR_{index}"}, ensure_ascii=False),
                    "reasoning_content": f"REASON_{index}",
                },
                usage={"prompt_tokens": 10 + index, "completion_tokens": 4, "total_tokens": 14 + index, "USAGE_SECRET": "USAGE_LEAK"},
            )

        async def scenario():
            with patch.object(httpx.AsyncClient, "send", send):
                disabled = StyleConfig(
                    enabled=False, base_url=BASE_URL, api_key=KEY, model=MODEL
                )
                missing = StyleConfig(enabled=True, base_url="", api_key="", model="")
                for item, expected in ((disabled, StyleCallStatus.DISABLED), (missing, StyleCallStatus.MISSING_CONFIG)):
                    result = await StyleClient(item).complete(
                        task=TASK, system=SYSTEM, user="USER_PREFLIGHT", max_tokens=512
                    )
                    assert result.status == expected and result.call_id is None and result.value is None
                assert not sent
                for kwargs in (
                    {"task": "Bad-Task", "system": SYSTEM, "user": "U", "max_tokens": 512},
                    {"task": TASK, "system": "", "user": "U", "max_tokens": 512},
                    {"task": TASK, "system": SYSTEM, "user": " ", "max_tokens": 512},
                    {"task": TASK, "system": SYSTEM, "user": "U", "max_tokens": True},
                    {"task": TASK, "system": SYSTEM, "user": "U", "max_tokens": 0},
                    {"task": TASK, "system": SYSTEM, "user": "U", "max_tokens": 512, "batch": "bad batch"},
                ):
                    bad = await StyleClient(cfg.style).complete(**kwargs)
                    assert bad.status == StyleCallStatus.INVALID_REQUEST and bad.call_id is None
                assert not sent
                default_style = StyleConfig(base_url=BASE_URL, api_key=KEY, model=MODEL)
                assert default_style.thinking is True
                calls = [
                    (default_style, 512, "enabled", 8192, 240.0),
                    (cfg.style, 8192, "enabled", 8192, 240.0),
                    (cfg.style, 10000, "enabled", 10000, 240.0),
                    (cfg.style.model_copy(update={"thinking": False}), 512, "disabled", 512, 60.0),
                    (cfg.style.model_copy(update={"thinking": False}), 10000, "disabled", 10000, 60.0),
                ]
                results = []
                for index, (settings, budget, mode, expected_budget, timeout) in enumerate(calls):
                    result = await StyleClient(settings).complete(
                        task=TASK,
                        system=SYSTEM,
                        user=f"USER_PAYLOAD_{index}",
                        max_tokens=budget,
                        batch=f"payload-{index}",
                    )
                    assert result.ok and result.reasoning_returned
                    assert not hasattr(result, "reasoning_content")
                    assert result.value == {"address": f"ADR_{index}"}
                    results.append((result, mode, expected_budget, index))
                shutdown_logging()
                before = len(sent)
                unavailable = await StyleClient(cfg.style).complete(
                    task=TASK, system=SYSTEM, user="NO_LOGS", max_tokens=512
                )
                assert unavailable.status == StyleCallStatus.LOGGING_UNAVAILABLE
                assert len(sent) == before
                assert not style_logging_ready()
                return results

        try:
            results = asyncio.run(scenario())
            assert len(sent) == 5 and cfg.planner.thinking is True
            for index, request in enumerate(sent):
                assert str(request.url) == BASE_URL + "/chat/completions"
                assert request.headers["authorization"] == "Bearer " + KEY
                timeout = request.extensions["timeout"]
                expected_read = 240.0 if index < 3 else 60.0
                assert timeout["read"] == expected_read
                assert timeout["connect"] == 10.0 and timeout["write"] == 10.0 and timeout["pool"] == 10.0
                body = bodies[index]
                assert body["model"] == MODEL
                assert body["messages"] == [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"USER_PAYLOAD_{index}"},
                ]
                assert body["response_format"] == {"type": "json_object"}
                assert body["thinking"] == {"type": "enabled" if index < 3 else "disabled"}
                assert body["max_tokens"] == (10000 if index in (2, 4) else 8192 if index < 3 else 512)
                assert "temperature" not in body
            # 真实 HTTP 构造的 Timeout 对象与实际读取预算一致。
            direct_timeout = StyleClient(cfg.style.model_copy(update={"thinking": False}))._timeout().as_dict()
            assert direct_timeout["read"] == DIRECT_READ_TIMEOUT_SEC == 60.0
            think_timeout = StyleClient(cfg.style)._timeout().as_dict()
            assert think_timeout["read"] == THINKING_READ_TIMEOUT_SEC == 240.0
            main, detail, stats = _read_logs(log_dir)
            assert len([row for row in stats if row.get("task") == "style"]) == 5
            log_text = main + detail + "\n".join(json.dumps(row) for row in stats)
            for secret in (KEY, "USAGE_LEAK", "PLANNER_KEY"):
                assert secret not in log_text
            for result, mode, expected_budget, index in results:
                rows = _assert_call_logged(main, detail, stats, result.call_id, "ok")
                assert rows[0]["thinking"] == mode
                assert rows[0]["max_tokens"] == expected_budget
                assert result.value["address"] in main
                assert f"task=extract_address batch=payload-{index} http_status=200 status=ok" in main
                assert f"batch: payload-{index}" in detail
                assert f"thinking: {mode}" in detail
                assert f"max_tokens: {expected_budget}" in detail
                assert "read_timeout_sec: " + ("240.0" if index < 3 else "60.0") in detail
                assert "USER_PAYLOAD_" not in main
                assert f"USER_PAYLOAD_{index}" not in "\n".join(json.dumps(row) for row in stats)
                assert f"USER_PAYLOAD_{index}" in detail
                assert f"REASON_{index}" in detail
                assert f"REASON_{index}" not in main
                assert f"ADR_{index}" not in json.dumps(stats)
        finally:
            shutdown_logging()


def results_and_failures() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        log_dir = Path(tmp) / "logs"
        cfg = _cfg(log_dir, thinking=True)
        configure_logging(cfg)
        secrets = [
            "HTTP_ERROR_SECRET_400",
            "HTTP_ERROR_SECRET_401",
            "HTTP_ERROR_SECRET_429",
            "HTTP_ERROR_SECRET_500",
            "TIMEOUT_ERROR_SECRET",
            "CONNECT_TIMEOUT_SECRET",
            "TRANSPORT_ERROR_SECRET",
            "VALIDATION_SECRET",
            "OUTER_ERROR_SECRET",
        ]
        calls: list[tuple[str, dict]] = []
        results: dict[str, object] = {}

        async def send(client, request, *args, **kwargs):
            body = json.loads(request.content)
            user = body["messages"][1]["content"]
            calls.append((user, body))
            if user == "CASE_NO_REASON":
                return _response(
                    request,
                    {"content": json.dumps({"address": "NO_REASON_OK"})},
                    usage=None,
                    include_usage=False,
                )
            if user == "CASE_DISABLED_REASON":
                return _response(
                    request,
                    {
                        "content": json.dumps({"address": "DISABLED_OK"}),
                        "reasoning_content": "DISABLED_REASON_CANARY",
                    },
                )
            if user == "CASE_EMPTY":
                return _response(
                    request,
                    {"content": "", "reasoning_content": "REASON_EMPTY_CANARY"},
                )
            if user == "CASE_WHITESPACE":
                return _response(request, {"content": " \n\t", "reasoning_content": "REASON_SPACE_CANARY"})
            if user == "CASE_BAD_JSON":
                return _response(request, {"content": "{not json", "reasoning_content": "REASON_BADJSON_CANARY"})
            if user == "CASE_ARRAY":
                return _response(request, {"content": '["address"]', "reasoning_content": "REASON_ARRAY_CANARY"})
            if user == "CASE_VALIDATION":
                return _response(
                    request,
                    {
                        "content": json.dumps({"address": "VALIDATION_INPUT"}),
                        "reasoning_content": "REASON_VALIDATION_CANARY",
                    },
                )
            if user == "CASE_REASONING_ONLY":
                return _response(
                    request,
                    {
                        "content": "",
                        "reasoning_content": '{"address":"FROM_REASONING_SECRET"}',
                    },
                )
            if user == "CASE_TRUNCATED":
                return _response(
                    request,
                    {"content": json.dumps({"address": "TRUNCATED_OK"}), "reasoning_content": "REASON_TRUNCATED"},
                    finish_reason="length",
                )
            if user == "CASE_FILTERED":
                return _response(
                    request,
                    {"content": json.dumps({"address": "FILTERED_OK"})},
                    finish_reason="content_filter",
                )
            if user == "CASE_OUTER_BAD":
                return httpx.Response(200, request=request, content=b"OUTER_ERROR_SECRET", headers={"content-type": "text/plain"})
            if user == "CASE_OUTER_ARRAY":
                return httpx.Response(200, request=request, json=[])
            if user == "CASE_EMPTY_CHOICES":
                return httpx.Response(200, request=request, json={"choices": []})
            if user == "CASE_MISSING_MESSAGE":
                return httpx.Response(200, request=request, json={"choices": [{}]})
            if user == "CASE_BAD_CONTENT_TYPE":
                return _response(
                    request,
                    {"content": 42, "reasoning_content": "REASON_BADTYPE_CANARY"},
                )
            if user.startswith("CASE_HTTP_"):
                status = int(user.rsplit("_", 1)[1])
                return httpx.Response(
                    status,
                    request=request,
                    json={"error": {"message": f"HTTP_ERROR_SECRET_{status}"}},
                )
            if user == "CASE_TIMEOUT":
                raise httpx.ReadTimeout("TIMEOUT_ERROR_SECRET", request=request)
            if user == "CASE_CONNECT_TIMEOUT":
                raise httpx.ConnectTimeout("CONNECT_TIMEOUT_SECRET", request=request)
            if user == "CASE_TRANSPORT":
                raise httpx.ConnectError("TRANSPORT_ERROR_SECRET", request=request)
            if user == "CASE_CANCELLED":
                raise asyncio.CancelledError()
            raise AssertionError(user)

        async def scenario():
            with patch.object(httpx.AsyncClient, "send", send):
                async def run_case(name: str, settings: StyleConfig | None = None, validator=None):
                    result = await StyleClient(settings or cfg.style).complete(
                        task=TASK,
                        system=SYSTEM,
                        user=name,
                        max_tokens=512,
                        batch="failure-batch",
                        validate=validator,
                    )
                    results[name] = result
                    return result

                no_reason = await run_case("CASE_NO_REASON")
                assert no_reason.status == StyleCallStatus.OK and no_reason.reasoning_returned is False
                assert no_reason.usage is None
                disabled_style = cfg.style.model_copy(update={"thinking": False})
                disabled_reason = await run_case("CASE_DISABLED_REASON", disabled_style)
                assert disabled_reason.ok and disabled_reason.reasoning_returned
                empty = await run_case("CASE_EMPTY")
                assert empty.status == StyleCallStatus.EMPTY_RESPONSE and empty.content == "" and empty.value is None
                whitespace = await run_case("CASE_WHITESPACE")
                assert whitespace.status == StyleCallStatus.EMPTY_RESPONSE and whitespace.content == " \n\t"
                invalid = await run_case("CASE_BAD_JSON")
                assert invalid.status == StyleCallStatus.INVALID_BUSINESS_JSON and invalid.content == "{not json"
                array = await run_case("CASE_ARRAY")
                assert array.status == StyleCallStatus.INVALID_BUSINESS_OBJECT and array.value is None
                validator_seen = []

                def validator(value):
                    validator_seen.append(dict(value))
                    raise ValueError("VALIDATION_SECRET")

                validation = await run_case("CASE_VALIDATION", validator=validator)
                assert validator_seen == [{"address": "VALIDATION_INPUT"}]
                assert validation.status == StyleCallStatus.VALIDATION_FAILED and validation.value is None
                reasoning_only = await run_case("CASE_REASONING_ONLY")
                assert reasoning_only.status == StyleCallStatus.EMPTY_RESPONSE
                assert reasoning_only.value is None and reasoning_only.reasoning_returned
                truncated = await run_case("CASE_TRUNCATED")
                assert truncated.status == StyleCallStatus.TRUNCATED and truncated.value is None
                assert truncated.content == json.dumps({"address": "TRUNCATED_OK"})
                filtered = await run_case("CASE_FILTERED")
                assert filtered.status == StyleCallStatus.FILTERED and filtered.value is None
                outer_bad = await run_case("CASE_OUTER_BAD")
                assert outer_bad.status == StyleCallStatus.INVALID_RESPONSE_JSON and outer_bad.content is None
                outer_array = await run_case("CASE_OUTER_ARRAY")
                assert outer_array.status == StyleCallStatus.INVALID_RESPONSE_STRUCTURE and outer_array.reason == "response_not_object"
                empty_choices = await run_case("CASE_EMPTY_CHOICES")
                assert empty_choices.status == StyleCallStatus.INVALID_RESPONSE_STRUCTURE and empty_choices.reason == "missing_choices"
                missing_message = await run_case("CASE_MISSING_MESSAGE")
                assert missing_message.status == StyleCallStatus.INVALID_RESPONSE_STRUCTURE and missing_message.reason == "missing_message"
                bad_type = await run_case("CASE_BAD_CONTENT_TYPE")
                assert bad_type.status == StyleCallStatus.INVALID_RESPONSE_STRUCTURE and bad_type.reason == "invalid_message_content"
                assert bad_type.reasoning_returned
                for status in (400, 401, 429, 500):
                    item = await run_case(f"CASE_HTTP_{status}")
                    assert item.status == StyleCallStatus.HTTP_ERROR and item.http_status == status
                    assert item.reason == "http_error" and item.content is None
                timeout = await run_case("CASE_TIMEOUT")
                assert timeout.status == StyleCallStatus.TIMEOUT and timeout.reason == "read_timeout"
                connect_timeout = await run_case("CASE_CONNECT_TIMEOUT")
                assert connect_timeout.status == StyleCallStatus.TIMEOUT and connect_timeout.reason == "connect_timeout"
                transport = await run_case("CASE_TRANSPORT")
                assert transport.status == StyleCallStatus.TRANSPORT_ERROR and transport.reason == "transport_error"
                try:
                    await run_case("CASE_CANCELLED")
                except asyncio.CancelledError:
                    pass
                else:
                    raise AssertionError("取消必须继续抛出")
                results["CASE_CANCELLED"] = None

        try:
            asyncio.run(scenario())
            assert len(calls) == len(results)
            # 关闭思考时服务仍返回 reasoning: 如实保留在明细且不改变请求模式。
            disabled_call = next(body for user, body in calls if user == "CASE_DISABLED_REASON")
            assert disabled_call["thinking"] == {"type": "disabled"}
            assert any(user == "CASE_DISABLED_REASON" for user, _ in calls)
            shutdown_logging()
            main, detail, stats = _read_logs(log_dir)
            all_text = "\n".join(
                path.read_text(encoding="utf8") for path in log_dir.glob("*.log*")
            )
            for secret in (KEY, "PLANNER_KEY", *secrets, "USAGE_LEAK"):
                assert secret not in all_text, secret
            assert "FROM_REASONING_SECRET" in detail
            assert "FROM_REASONING_SECRET" not in main
            assert "FROM_REASONING_SECRET" not in json.dumps(stats)
            assert main.count("purpose=style call_id=") == len(calls)
            assert detail.count("call_id: ") == len(calls)
            assert len([row for row in stats if row.get("task") == "style"]) == len(calls)
            for name, result in results.items():
                if result is None:
                    continue
                expected_status = "ok" if result.ok else "error"
                rows = _assert_call_logged(main, detail, stats, result.call_id, expected_status)
                if not result.ok:
                    assert rows[0].get("reason") == result.reason
            for name, result in results.items():
                if result is None:
                    continue
                if name == "CASE_NO_REASON":
                    assert "reasoning: (none)" in detail and "usage: (none)" in detail
                if name == "CASE_DISABLED_REASON":
                    assert "thinking: disabled" in detail
                    assert "reasoning: \"DISABLED_REASON_CANARY\"" in detail
                    assert "DISABLED_REASON_CANARY" not in main
                if name == "CASE_EMPTY":
                    assert "response:\n(empty)" in main and "response: (empty)" in detail
                    assert "reason=empty_response" in main
                if name == "CASE_WHITESPACE":
                    assert json.dumps(" \n\t", ensure_ascii=False) in main
                    assert json.dumps(" \n\t", ensure_ascii=False) in detail
                if name == "CASE_BAD_JSON":
                    assert "response:\n{not json" in main
                    assert "status=error reason=invalid_json" in main
                    assert 'response: "{not json"' in detail
                if name == "CASE_TRUNCATED":
                    assert "reason=truncated" in main and "finish_reason: length" in detail
                if name == "CASE_HTTP_401":
                    assert "reason=http_error" in main and "http_status=401" in main
                    assert "response: (none)" in detail and "http_status: 401" in detail
                if name == "CASE_TIMEOUT":
                    assert "reason=read_timeout" in main
                    assert "response: (none)" in detail and "reason: read_timeout" in detail
                if name == "CASE_CONNECT_TIMEOUT":
                    assert "reason=connect_timeout" in main
            cancelled_rows = [row for row in stats if row.get("call_id") and row.get("status") == "cancelled"]
            assert len(cancelled_rows) == 1 and cancelled_rows[0].get("reason") == "cancelled"
            cancelled_id = cancelled_rows[0]["call_id"]
            assert f"purpose=style call_id={cancelled_id}" in main and "status=cancelled" in main
            assert f"call_id: {cancelled_id}" in detail and "status: cancelled" in detail
        finally:
            shutdown_logging()


def retry_and_concurrency() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        log_dir = Path(tmp) / "logs"
        cfg = _cfg(log_dir, thinking=True)
        configure_logging(cfg)
        requests: list[str] = []
        slow_started = asyncio.Event()
        release_slow = asyncio.Event()

        async def send(client, request, *args, **kwargs):
            body = json.loads(request.content)
            user = body["messages"][1]["content"]
            requests.append(user)
            if user == "RETRY_SAME_TASK":
                if requests.count(user) == 1:
                    raise httpx.ReadTimeout("RETRY_SECRET", request=request)
                return _response(
                    request,
                    {"content": json.dumps({"address": "RETRY_OK"}), "reasoning_content": "RETRY_REASON"},
                    usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                )
            if user == "SLOW_USER":
                slow_started.set()
                await release_slow.wait()
                return _response(
                    request,
                    {"content": json.dumps({"address": "SLOW_ADDRESS"}), "reasoning_content": "SLOW_REASON"},
                )
            if user == "FAST_USER":
                return _response(
                    request,
                    {"content": json.dumps({"address": "FAST_ADDRESS"}), "reasoning_content": "FAST_REASON"},
                )
            raise AssertionError(user)

        async def scenario():
            with patch.object(httpx.AsyncClient, "send", send):
                client = StyleClient(cfg.style)
                first = await client.complete(
                    task=TASK, system=SYSTEM, user="RETRY_SAME_TASK", max_tokens=512, batch="retry-batch"
                )
                assert first.status == StyleCallStatus.TIMEOUT
                assert len(requests) == 1
                second = await client.complete(
                    task=TASK, system=SYSTEM, user="RETRY_SAME_TASK", max_tokens=512, batch="retry-batch"
                )
                assert second.ok and second.value == {"address": "RETRY_OK"}
                assert len(requests) == 2 and first.call_id != second.call_id
                slow_task = asyncio.create_task(
                    client.complete(task=TASK, system=SYSTEM, user="SLOW_USER", max_tokens=512, batch="concurrent")
                )
                await slow_started.wait()
                fast = await client.complete(
                    task=TASK, system=SYSTEM, user="FAST_USER", max_tokens=512, batch="concurrent"
                )
                assert fast.ok and fast.value == {"address": "FAST_ADDRESS"}
                release_slow.set()
                slow = await slow_task
                assert slow.ok and slow.value == {"address": "SLOW_ADDRESS"}
                assert len(requests) == 4
                return first, second, fast, slow

        try:
            first, second, fast, slow = asyncio.run(scenario())
            assert len({first.call_id, second.call_id, fast.call_id, slow.call_id}) == 4
            assert requests == ["RETRY_SAME_TASK", "RETRY_SAME_TASK", "SLOW_USER", "FAST_USER"]
            shutdown_logging()
            main, detail, stats = _read_logs(log_dir)
            assert len([row for row in stats if row.get("task") == "style"]) == 4
            _assert_call_logged(main, detail, stats, first.call_id, "error")
            _assert_call_logged(main, detail, stats, second.call_id, "ok")
            _assert_call_logged(main, detail, stats, fast.call_id, "ok")
            _assert_call_logged(main, detail, stats, slow.call_id, "ok")
            retry_rows = [row for row in stats if row.get("batch") == "retry-batch"]
            assert len(retry_rows) == 2 and {row["call_id"] for row in retry_rows} == {first.call_id, second.call_id}
            assert all(row.get("task") == "style" for row in retry_rows)
            assert main.count(f"call_id={first.call_id}") == 1
            assert "RETRY_SECRET" not in main + detail + json.dumps(stats)
            for result, marker, other in (
                (fast, "FAST_ADDRESS", "SLOW_ADDRESS"),
                (slow, "SLOW_ADDRESS", "FAST_ADDRESS"),
            ):
                main_chunk = next(chunk for chunk in main.split("llm call") if result.call_id in chunk)
                detail_chunk = next(chunk for chunk in detail.split("llm.style: ") if result.call_id in chunk)
                assert marker in main_chunk and marker in detail_chunk
                assert other not in detail_chunk
                if marker == "FAST_ADDRESS":
                    assert "FAST_REASON" in detail_chunk and "SLOW_REASON" not in detail_chunk
                    assert "FAST_USER" in detail_chunk and "SLOW_USER" not in detail_chunk
                else:
                    assert "SLOW_REASON" in detail_chunk and "FAST_REASON" not in detail_chunk
                    assert "SLOW_USER" in detail_chunk and "FAST_USER" not in detail_chunk
            for call_id in (fast.call_id, slow.call_id):
                rows = [row for row in stats if row.get("call_id") == call_id]
                assert len(rows) == 1 and rows[0].get("thinking") == "enabled"
                assert rows[0].get("max_tokens") == 8192
            for secret in (KEY, "PLANNER_KEY"):
                assert secret not in main + detail + json.dumps(stats)
        finally:
            shutdown_logging()


def main() -> None:
    try:
        payload_and_preflight()
        results_and_failures()
        retry_and_concurrency()
    finally:
        shutdown_logging()
    print("Style 客户端协议、超时、结果分类、故障、唯一日志和并发隔离通过")


if __name__ == "__main__":
    main()
