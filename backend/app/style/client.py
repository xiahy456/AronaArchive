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

"""Style 独立 API 客户端：统一请求协议、思考开关、结果分类与调用日志。"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

import httpx

from ..config import StyleConfig
from ..logging_utils import LlmPurpose, log_llm_exchange, style_logging_ready

THINKING_MIN_TOKENS = 8192
STYLE_EXTRACT_MAX_TOKENS = 16384
THINKING_READ_TIMEOUT_SEC = 240.0
DIRECT_READ_TIMEOUT_SEC = 60.0
CONNECT_TIMEOUT_SEC = 10.0
WRITE_TIMEOUT_SEC = 10.0
POOL_TIMEOUT_SEC = 10.0

_TASK_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_BATCH_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_USAGE_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_FINISH_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def _no_duplicate_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("non-finite JSON number")


class StyleCallStatus(str, Enum):
    OK = "ok"
    DISABLED = "disabled"
    MISSING_CONFIG = "missing_config"
    INVALID_REQUEST = "invalid_request"
    LOGGING_UNAVAILABLE = "logging_unavailable"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    TRANSPORT_ERROR = "transport_error"
    HTTP_ERROR = "http_error"
    INVALID_RESPONSE_JSON = "invalid_response_json"
    INVALID_RESPONSE_STRUCTURE = "invalid_response_structure"
    TRUNCATED = "truncated"
    FILTERED = "filtered"
    EMPTY_RESPONSE = "empty_response"
    INVALID_BUSINESS_JSON = "invalid_business_json"
    INVALID_BUSINESS_OBJECT = "invalid_business_object"
    VALIDATION_FAILED = "validation_failed"


@dataclass(frozen=True)
class StyleCallResult:
    """一次调用的业务结果；只携带最终 content，不携带服务推理正文。"""

    status: StyleCallStatus
    call_id: str | None = None
    value: dict[str, Any] | None = None
    content: str | None = None
    reasoning_returned: bool = False
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    http_status: int | None = None
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == StyleCallStatus.OK and self.value is not None


def _safe_usage(value: Any, *, depth: int = 0) -> dict[str, Any] | None:
    if not isinstance(value, dict) or depth > 2:
        return None
    result: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _USAGE_KEY_RE.fullmatch(key):
            continue
        if type(item) is int and item >= 0:
            result[key] = item
        elif isinstance(item, dict):
            nested = _safe_usage(item, depth=depth + 1)
            if nested:
                result[key] = nested
    return result or None


def _finish_reason(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and _FINISH_RE.fullmatch(value):
        return value
    return "unknown" if isinstance(value, str) and value else None


def _timeout_reason(exc: BaseException) -> str:
    for cls, name in (
        (httpx.ReadTimeout, "read_timeout"),
        (httpx.WriteTimeout, "write_timeout"),
        (httpx.PoolTimeout, "pool_timeout"),
        (httpx.ConnectTimeout, "connect_timeout"),
    ):
        if isinstance(exc, cls):
            return name
    return "timeout"


class StyleClient:
    """单次调用入口。业务方负责是否显式重试、校验证据以及提交结果。"""

    def __init__(self, config: StyleConfig) -> None:
        self.config = config

    def _validate(
        self,
        *,
        task: str,
        system: str,
        user: str,
        max_tokens: int,
        batch: str | None,
        validate: Callable[[dict[str, Any]], None] | None,
    ) -> str | None:
        if not isinstance(task, str) or not _TASK_RE.fullmatch(task):
            return "invalid_task"
        if not isinstance(system, str) or not system.strip():
            return "invalid_system_message"
        if not isinstance(user, str) or not user.strip():
            return "invalid_user_message"
        if type(max_tokens) is not int or max_tokens <= 0:
            return "invalid_max_tokens"
        if batch is not None and (not isinstance(batch, str) or not _BATCH_RE.fullmatch(batch)):
            return "invalid_batch"
        if validate is not None and not callable(validate):
            return "invalid_validator"
        return None

    def _timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=CONNECT_TIMEOUT_SEC,
            read=THINKING_READ_TIMEOUT_SEC if self.config.thinking else DIRECT_READ_TIMEOUT_SEC,
            write=WRITE_TIMEOUT_SEC,
            pool=POOL_TIMEOUT_SEC,
        )

    async def complete(
        self,
        *,
        task: str,
        system: str,
        user: str,
        max_tokens: int,
        batch: str | None = None,
        validate: Callable[[dict[str, Any]], None] | None = None,
    ) -> StyleCallResult:
        invalid = self._validate(
            task=task, system=system, user=user, max_tokens=max_tokens, batch=batch, validate=validate
        )
        if invalid is not None:
            return StyleCallResult(StyleCallStatus.INVALID_REQUEST, reason=invalid)
        if not self.config.enabled:
            return StyleCallResult(StyleCallStatus.DISABLED, reason="disabled")
        if self.config.missing:
            return StyleCallResult(StyleCallStatus.MISSING_CONFIG, reason="missing_config")
        if not style_logging_ready():
            return StyleCallResult(StyleCallStatus.LOGGING_UNAVAILABLE, reason="logging_unavailable")

        thinking = bool(self.config.thinking)
        token_budget = max(THINKING_MIN_TOKENS, max_tokens) if thinking else max_tokens
        model = self.config.model
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": token_budget,
            "response_format": {"type": "json_object"},
            "thinking": {"type": "enabled" if thinking else "disabled"},
        }
        timeout = self._timeout()
        read_timeout = THINKING_READ_TIMEOUT_SEC if thinking else DIRECT_READ_TIMEOUT_SEC
        url = self.config.base_url.rstrip("/") + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }
        call_id = uuid.uuid4().hex[:12]
        started_wall = time.time()
        started = time.perf_counter()

        def finish(
            status: StyleCallStatus,
            *,
            value: dict[str, Any] | None = None,
            content: str | None = None,
            reasoning: str | None = None,
            reasoning_returned: bool = False,
            finish_reason: str | None = None,
            usage: dict[str, Any] | None = None,
            http_status: int | None = None,
            reason: str | None = None,
        ) -> StyleCallResult:
            ok = status == StyleCallStatus.OK
            log_status = "ok" if ok else ("cancelled" if status == StyleCallStatus.CANCELLED else "error")
            reason = None if ok else (reason or status.value)
            elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            extra: dict[str, Any] = {
                "task": task,
                "thinking": "enabled" if thinking else "disabled",
                "max_tokens": token_budget,
                "read_timeout_sec": read_timeout,
                "elapsed_ms": elapsed_ms,
                "status": log_status,
            }
            if batch is not None:
                extra["batch"] = batch
            if finish_reason is not None:
                extra["finish_reason"] = finish_reason
            if usage is not None:
                extra["usage"] = usage
            if http_status is not None:
                extra["http_status"] = http_status
            if reason is not None:
                extra["reason"] = reason
            log_llm_exchange(
                LlmPurpose.STYLE,
                prompt=payload["messages"],
                response=content,
                reasoning=reasoning,
                model=model,
                extra=extra,
                error=None if ok else reason,
                started=started_wall,
                call_id=call_id,
            )
            return StyleCallResult(
                status=status,
                call_id=call_id,
                value=value if ok else None,
                content=content,
                reasoning_returned=reasoning_returned,
                finish_reason=finish_reason,
                usage=usage,
                http_status=http_status,
                reason=reason,
            )

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(url, headers=headers, json=payload)
        except asyncio.CancelledError:
            finish(StyleCallStatus.CANCELLED, reason="cancelled")
            raise
        except httpx.TimeoutException as exc:
            return finish(StyleCallStatus.TIMEOUT, reason=_timeout_reason(exc))
        except httpx.HTTPError:
            return finish(StyleCallStatus.TRANSPORT_ERROR, reason="transport_error")

        http_status = response.status_code
        if not response.is_success:
            return finish(StyleCallStatus.HTTP_ERROR, http_status=http_status, reason="http_error")
        try:
            data = response.json()
        except (ValueError, UnicodeDecodeError):
            return finish(
                StyleCallStatus.INVALID_RESPONSE_JSON,
                http_status=http_status,
                reason="invalid_response_json",
            )
        if not isinstance(data, dict):
            return finish(
                StyleCallStatus.INVALID_RESPONSE_STRUCTURE,
                http_status=http_status,
                reason="response_not_object",
            )
        usage = _safe_usage(data.get("usage"))
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return finish(
                StyleCallStatus.INVALID_RESPONSE_STRUCTURE,
                usage=usage,
                http_status=http_status,
                reason="missing_choices",
            )
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict):
            return finish(
                StyleCallStatus.INVALID_RESPONSE_STRUCTURE,
                usage=usage,
                http_status=http_status,
                reason="missing_message",
            )
        reasoning_value = message.get("reasoning_content")
        reasoning_returned = isinstance(reasoning_value, str)
        reasoning = reasoning_value if reasoning_returned else None
        finish_reason = _finish_reason(choice.get("finish_reason"))
        content_value = message.get("content")
        if not isinstance(content_value, str):
            return finish(
                StyleCallStatus.INVALID_RESPONSE_STRUCTURE,
                reasoning=reasoning,
                reasoning_returned=reasoning_returned,
                finish_reason=finish_reason,
                usage=usage,
                http_status=http_status,
                reason="invalid_message_content",
            )
        base = {
            "content": content_value,
            "reasoning": reasoning,
            "reasoning_returned": reasoning_returned,
            "finish_reason": finish_reason,
            "usage": usage,
            "http_status": http_status,
        }
        if finish_reason in {"length", "max_tokens"}:
            return finish(StyleCallStatus.TRUNCATED, reason="truncated", **base)
        if finish_reason == "content_filter":
            return finish(StyleCallStatus.FILTERED, reason="content_filtered", **base)
        if not content_value.strip():
            return finish(StyleCallStatus.EMPTY_RESPONSE, reason="empty_response", **base)
        try:
            parsed = json.loads(
                content_value,
                object_pairs_hook=_no_duplicate_pairs,
                parse_constant=_reject_constant,
            )
        except (json.JSONDecodeError, TypeError, ValueError):
            return finish(StyleCallStatus.INVALID_BUSINESS_JSON, reason="invalid_json", **base)
        if not isinstance(parsed, dict):
            return finish(StyleCallStatus.INVALID_BUSINESS_OBJECT, reason="not_json_object", **base)
        if validate is not None:
            try:
                validate(parsed)
            except Exception:
                return finish(StyleCallStatus.VALIDATION_FAILED, reason="validation_failed", **base)
        return finish(StyleCallStatus.OK, value=parsed, **base)
