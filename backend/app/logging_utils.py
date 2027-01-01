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

"""Shared helpers for structured pipeline logging."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from .config import AppConfig, get_config
from .image_input import redact_image_fields
from .style.inject import failure_code

_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


class LlmPurpose(str, Enum):
    """按用途区分的 LLM 调用类别。"""

    PLANNER = "planner"
    STYLE = "style"
    THOUGHT = "thought"
    RENDERER = "renderer"
    COMPUTER_USE_VISION = "computer_use_vision"
    COMPUTER_USE_ROUTE = "computer_use_route"
    SCREEN_GLANCE = "screen_glance"
    TURNTAKING_ROUTER = "turntaking_router"
    STANCE = "stance"
    MEMORY_GATE = "memory_gate"
    MEMORY_FILTER = "memory_filter"
    MEMORY_EVENT = "memory_event"
    MEMORY_STATE = "memory_state"
    MEMORY_COMMITMENT = "memory_commitment"
    MEMORY_SUMMARY = "memory_summary"


LLM_DETAIL_FILES: dict[LlmPurpose, str] = {
    LlmPurpose.STYLE: "llm-style.log",
    LlmPurpose.PLANNER: "llm-planner.log",
    LlmPurpose.THOUGHT: "llm-thought.log",
    LlmPurpose.RENDERER: "llm-renderer.log",
    LlmPurpose.COMPUTER_USE_VISION: "llm-computer-use-vision.log",
    LlmPurpose.COMPUTER_USE_ROUTE: "llm-computer-use-route.log",
    LlmPurpose.SCREEN_GLANCE: "llm-screen-glance.log",
    LlmPurpose.TURNTAKING_ROUTER: "llm-turntaking-router.log",
    LlmPurpose.STANCE: "llm-stance.log",
    LlmPurpose.MEMORY_GATE: "llm-memory-gate.log",
    LlmPurpose.MEMORY_FILTER: "llm-memory-filter.log",
    LlmPurpose.MEMORY_EVENT: "llm-memory-event.log",
    LlmPurpose.MEMORY_STATE: "llm-memory-state.log",
    LlmPurpose.MEMORY_COMMITMENT: "llm-memory-commitment.log",
    LlmPurpose.MEMORY_SUMMARY: "llm-memory-summary.log",
}

_LLM_TITLES: dict[LlmPurpose, str] = {
    LlmPurpose.STYLE: "Style",
    LlmPurpose.PLANNER: "planner",
    LlmPurpose.THOUGHT: "thought",
    LlmPurpose.RENDERER: "renderer",
    LlmPurpose.COMPUTER_USE_VISION: "computer_use vision",
    LlmPurpose.COMPUTER_USE_ROUTE: "computer_use route",
    LlmPurpose.SCREEN_GLANCE: "screen glance",
    LlmPurpose.TURNTAKING_ROUTER: "turntaking router",
    LlmPurpose.STANCE: "stance",
    LlmPurpose.MEMORY_GATE: "memory gate",
    LlmPurpose.MEMORY_FILTER: "memory filter",
    LlmPurpose.MEMORY_EVENT: "memory event",
    LlmPurpose.MEMORY_STATE: "memory state",
    LlmPurpose.MEMORY_COMMITMENT: "memory commitment",
    LlmPurpose.MEMORY_SUMMARY: "memory summary",
}

_LLM_RESPONSE_LOGGER = "app.llm.response"
_STYLE_STATS_LOGGER = "style.stats"
_STYLE_STATS_FILE = "style.log"
_STYLE_RESPONSE_LOGGER = "app.llm.response.style"
_RESPONSE_LOGGERS = (_LLM_RESPONSE_LOGGER, _STYLE_RESPONSE_LOGGER)
_SAFE_TOKEN = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_SAFE_BATCH = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_SAFE_CALL_ID = re.compile(r"^[0-9a-f]{12}$")
_LOG_LOCK = threading.RLock()
_MANAGED_HANDLER = "_arona_managed_handler"

_APP_LOGGERS = (
    "app",
    "app.main",
    "app.ws_handler",
    "app.orchestrator",
    "app.model_loader",
    "app.knowledge",
    "app.memory.store",
    "app.memory.extractor",
    "app.turntaking",
    "app.turntaking.router",
    "app.turntaking.llm_router",
    "app.image_input",
    "app.computer_use",
    "app.life",
)


_NONE = "(none)"

_trace: ContextVar[InteractionTrace | None] = ContextVar(
    "interaction_trace", default=None
)


@dataclass(slots=True)
class InteractionTrace:
    trace_id: str = ""
    started_at: float = 0.0
    request_json: str | None = None
    planner_prompt: Any = None
    planner_reasoning: str | None = None
    planner_json: str | None = None
    renderer_prompt: Any = None
    renderer_text: str | None = None


def begin_trace(
    *,
    started_at: float | None = None,
    request_json: str | None = None,
    trace_id: str | None = None,
) -> InteractionTrace:
    trace = InteractionTrace(
        trace_id=trace_id or uuid.uuid4().hex[:12],
        started_at=started_at if started_at is not None else time.perf_counter(),
        request_json=request_json,
    )
    _trace.set(trace)
    return trace


def current_trace() -> InteractionTrace | None:
    return _trace.get()


def update_trace(**fields: Any) -> None:
    trace = _trace.get()
    if trace is None:
        return
    for key, value in fields.items():
        if key in InteractionTrace.__slots__:
            setattr(trace, key, value)


def reset_trace() -> None:
    _trace.set(None)


def pretty_json(value: Any) -> str:
    """Pretty-print JSON-like values; fall back to original text or (none)."""
    if value is None:
        return _NONE
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, indent=2)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return _NONE
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return value
        return json.dumps(parsed, ensure_ascii=False, indent=2)
    return json.dumps(value, ensure_ascii=False, indent=2)


def _render_response(response: Any) -> str:
    if response == "":
        return "(empty)"
    if isinstance(response, str) and not response.strip():
        return json.dumps(response, ensure_ascii=False)
    return pretty_json(response)


def format_llm_exchange(
    *,
    title: str,
    prompt: Any,
    response: Any,
    reasoning: Any = None,
    extra: dict[str, Any] | None = None,
) -> str:
    """Multi-line remote-LLM exchange, same indent style as interactive logs."""
    sections = [f"prompt:\n{pretty_json(prompt)}"]
    if reasoning is not None and (not isinstance(reasoning, str) or reasoning.strip()):
        sections.append(f"reasoning:\n{pretty_json(reasoning)}")
    sections.append(f"response:\n{_render_response(response)}")
    if extra:
        for key, value in extra.items():
            if isinstance(value, bool):
                rendered = "true" if value else "false"
            elif isinstance(value, (dict, list)):
                rendered = pretty_json(value)
            else:
                rendered = str(value)
            sections.append(f"{key}: {rendered}")
    return f"{title}:\n" + "\n\n".join(sections)


def format_llm_response(
    *,
    purpose: LlmPurpose,
    call_id: str,
    response: Any,
    model: str | None = None,
    trace_id: str | None = None,
    failure: str | None = None,
) -> str:
    """主日志中的单次 LLM response 记录，只带定位信息，不重复 prompt/reasoning。"""
    header = f"llm response purpose={purpose.value} call_id={call_id}"
    if model:
        header += f" model={model}"
    if trace_id:
        header += f" trace_id={trace_id}"
    if failure:
        header += f" error={failure}"
    return f"{header}\nresponse:\n{_render_response(response)}"


def format_llm_failure(
    *,
    purpose: LlmPurpose,
    call_id: str,
    failure: str,
    model: str | None = None,
    trace_id: str | None = None,
) -> str:
    header = f"llm call failed purpose={purpose.value} call_id={call_id}"
    if model:
        header += f" model={model}"
    if trace_id:
        header += f" trace_id={trace_id}"
    return f"{header}\nerror: {failure}"


def _safe_token(value: Any) -> str:
    return value if isinstance(value, str) and _SAFE_TOKEN.fullmatch(value) else ""


def _safe_style_batch(value: Any) -> str | int | None:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and _SAFE_BATCH.fullmatch(value):
        return value
    return None


_USAGE_COUNTS = frozenset({
    "prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens",
    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "cached_tokens", "reasoning_tokens",
    "audio_tokens", "text_tokens", "image_tokens", "accepted_prediction_tokens", "rejected_prediction_tokens",
})
_USAGE_DETAILS = frozenset({
    "prompt_tokens_details", "completion_tokens_details", "input_tokens_details", "output_tokens_details",
})
_STYLE_COUNTS = (
    "http_status", "version", "progress", "changed", "habits", "chars", "tokens_est", "anchors",
    "anchor_chars", "anchor_tokens_est", "personal_anchors", "personal_anchor_chars",
    "personal_anchor_tokens_est", "prompt_tokens", "completion_tokens", "total_tokens",
    "anchor_version", "seed_anchors", "seed_anchor_chars", "seed_anchor_tokens_est",
    "manual_anchors", "manual_anchor_chars", "manual_anchor_tokens_est", "anchor_overhead_chars",
    "generation", "pending", "failed", "attempts", "queue_age_ms",
)


def _safe_usage(value: Any, *, depth: int = 0) -> dict[str, Any] | None:
    """只保留有限整数用量，避免把服务任意扩展字段带入日志。"""
    if not isinstance(value, dict) or depth > 2:
        return None
    result: dict[str, Any] = {}
    for key, item in value.items():
        if key in _USAGE_COUNTS and type(item) is int and item >= 0:
            result[key] = item
        elif key in _USAGE_DETAILS and isinstance(item, dict):
            nested = _safe_usage(item, depth=depth + 1)
            if nested:
                result[key] = nested
    return result or None


def _llm_log_fields(extra: dict[str, Any] | None) -> dict[str, Any]:
    """通用调用只取请求参数和用量。编号、用途、错误信息均由日志入口提供。"""
    if not isinstance(extra, dict):
        return {}
    fields: dict[str, Any] = {}
    for key, allowed in (("mode", ("generate", "warmup")), ("thinking", ("enabled", "disabled"))):
        if isinstance(extra.get(key), str) and extra[key] in allowed:
            fields[key] = extra[key]
    for key in ("temperature", "read_timeout_sec", "elapsed_ms"):
        value = extra.get(key)
        if type(value) in (int, float) and math.isfinite(value) and value >= 0:
            fields[key] = value
    budget = extra.get("max_tokens")
    if type(budget) is int and budget >= 0:
        fields["max_tokens"] = budget
    usage = _safe_usage(extra.get("usage"))
    if usage:
        fields["usage"] = usage
    return fields


def _style_log_fields(extra: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(extra, dict):
        return {}
    result = _llm_log_fields(extra)
    for key in ("task", "thinking", "finish_reason", "status", "reason"):
        token = _safe_token(extra.get(key))
        if token:
            result[key] = token
    call_id = extra.get("call_id")
    if isinstance(call_id, str) and _SAFE_CALL_ID.fullmatch(call_id):
        result["call_id"] = call_id
    batch = _safe_style_batch(extra.get("batch"))
    if batch is not None:
        result["batch"] = batch
    for key in _STYLE_COUNTS:
        value = extra.get(key)
        if type(value) is int and value >= 0:
            result[key] = value
    evidence = extra.get("evidence")
    if isinstance(evidence, (list, tuple)):
        result["evidence"] = [item for item in evidence[:100] if type(item) is int]
    usage = result.get("usage")
    if usage:
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if key in usage and key not in result:
                result[key] = usage[key]
    return result


def _style_outcome(error: Any, fields: dict[str, Any]) -> tuple[str, str]:
    status = fields.get("status") or ("error" if error is not None else "ok")
    reason = fields.get("reason", "")
    if error is not None and not reason:
        if isinstance(error, BaseException):
            reason = _safe_token(type(error).__name__.lower()) or "error"
        else:
            reason = "error"
    return status, reason


def log_style_event(
    task: str, *, started: float | None = None, ended: float | None = None, error=None, **metrics
) -> None:
    """只接受内部枚举和数值。未知参数、异常消息、模型返回的私有字段都不格式化。"""
    logger = _isolated_logger(_STYLE_STATS_LOGGER)
    now = time.time() if ended is None else ended
    allowed = {"publish", "snapshot", "reset", "restore", "reconcile", "pause", "resume",
               "planner", "thought", "renderer", "style", "init", "upgrade", "feedback",
               "discover", "verify", "migration", "reject", "gap", "anchor_init", "anchor_snapshot", "anchor_job"}
    fields = _style_log_fields(metrics)
    status, reason = _style_outcome(error, fields)
    if status not in {"ok", "error", "cancelled"}:
        status = "error" if error is not None else "ok"
    start = now if started is None else started
    row = dict(task=task if task in allowed else "unknown", start=start, end=now,
               elapsed_ms=round(max(0, now - start) * 1000, 2), status=status)
    if reason:
        row["reason"] = reason
    if task in {"anchor_init", "planner", "thought"}:
        if metrics.get("stage") in ("朋友", "挚友", "恋人"):
            row["stage"] = metrics["stage"]
    if task == "thought" and type(metrics.get("hop")) is int and metrics["hop"] in (1, 2):
        row["hop"] = metrics["hop"]
    if task == "anchor_init":
        if metrics.get("outcome") in ("seeded", "already_used"):
            row["outcome"] = metrics["outcome"]
    for key in ("call_id", "batch", "max_tokens", *_STYLE_COUNTS):
        if key in fields:
            row[key] = fields[key]
    if fields.get("thinking") in ("enabled", "disabled", "unknown"):
        row["thinking"] = fields["thinking"]
    if isinstance(metrics.get("evidence"), (list, tuple)):
        row["evidence"] = [n for n in metrics["evidence"] if type(n) is int]
    logger.info("%s", json.dumps(row, ensure_ascii=False, separators=(",", ":")))


def format_style_response(
    *,
    call_id: str,
    response: Any,
    model: str | None = None,
    trace_id: str | None = None,
    extra: dict[str, Any] | None = None,
    error: Any = None,
) -> str:
    """主日志中的 Style 返回记录：不重复 prompt/reasoning，不展开异常正文。"""
    fields = _style_log_fields(extra)
    status, reason = _style_outcome(error, fields)
    failed = error is not None or response is None
    header = (
        f"llm call failed purpose=style call_id={call_id}"
        if response is None
        else f"llm response purpose=style call_id={call_id}"
    )
    if model:
        header += f" model={model}"
    if trace_id:
        header += f" trace_id={trace_id}"
    for key in ("task", "batch", "http_status", "status", "reason"):
        value = fields.get(key)
        if value is None and key == "status":
            value = status
        if value is None and key == "reason":
            value = reason if failed or status != "ok" else ""
        if value not in (None, ""):
            header += f" {key}={value}"
    if response is None:
        return header
    return f"{header}\nresponse:\n{_render_response(response)}"


def format_style_detail(
    *,
    title: str,
    prompt: Any,
    response: Any,
    reasoning: Any = None,
    model: str | None = None,
    extra: dict[str, Any] | None = None,
    error: Any = None,
    call_id: str = "",
) -> str:
    """Style 专属明细：提示词和返回原文可核对，其他字段仅限白名单。"""
    fields = _style_log_fields(extra)
    status, reason = _style_outcome(error, fields)
    redacted = redact_image_fields(prompt)
    prompt_text = pretty_json(redacted)
    if reasoning is None:
        reasoning_text = "(none)"
    elif reasoning == "":
        reasoning_text = "(empty)"
    else:
        reasoning_text = json.dumps(str(reasoning), ensure_ascii=False)
    if response is None:
        response_text = "(none)"
    elif response == "":
        response_text = "(empty)"
    elif isinstance(response, str):
        response_text = json.dumps(response, ensure_ascii=False)
    else:
        response_text = json.dumps(response, ensure_ascii=False)
    sections = [
        f"prompt:\n{prompt_text}",
        f"reasoning: {reasoning_text}",
        f"response: {response_text}",
    ]
    metadata: dict[str, Any] = {"call_id": call_id, "purpose": "style"}
    for key in ("task", "batch", "model", "thinking", "max_tokens", "read_timeout_sec", "elapsed_ms",
                "finish_reason", "usage", "http_status", "status", "reason"):
        if key == "model":
            value = model
        elif key == "status":
            value = fields.get("status", status)
        elif key == "reason":
            value = fields.get("reason", reason)
        else:
            value = fields.get(key)
        if value in (None, "", {}):
            if key == "status":
                value = status
            elif key == "reason":
                value = reason if reason else None
            elif key == "usage":
                value = "(none)"
            else:
                continue
        if value is None:
            continue
        if isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, (dict, list)):
            rendered = pretty_json(value)
        else:
            rendered = str(value)
        metadata[key] = rendered
    for key, value in metadata.items():
        sections.append(f"{key}: {value}")
    return f"{title}:\n" + "\n\n".join(sections)



def log_style_input(task: str, block: str, *, version: int | None = None,
                    anchor_snapshot=None, call_id: str | None = None, hop: int | None = None,
                    stage: str = ""):
    """按实际注入行统计输入规模，不记录正文。"""
    examples = anchor_snapshot.examples if anchor_snapshot else ()
    groups = {"seed": [], "manual": [], "personal": []}
    for example in examples:
        group = {"stance_seed": "seed", "manual": "manual"}.get(example.origin, "personal")
        groups[group].append(len(example.line))
    metrics = {}
    for group, lengths in groups.items():
        chars = sum(lengths)
        metrics.update({f"{group}_anchors": len(lengths), f"{group}_anchor_chars": chars,
                        f"{group}_anchor_tokens_est": round(chars / 1.6)})
    anchor_chars = len(anchor_snapshot.block) if anchor_snapshot else 0
    if anchor_chars:
        anchor_chars += 2  # 与下一资料段之间的换行
    log_style_event(task, version=version, call_id=call_id, hop=hop, stage=stage,
                    habits=block.count("\n- "), chars=len(block),
                    tokens_est=round(len(block) / 1.6), anchors=len(examples), anchor_chars=anchor_chars,
                    anchor_tokens_est=round(anchor_chars / 1.6),
                    anchor_version=anchor_snapshot.version if anchor_snapshot else None,
                    anchor_overhead_chars=anchor_chars - sum(sum(lengths) for lengths in groups.values()), **metrics)


def _isolated_logger(name: str) -> logging.Logger:
    """未配置文件时也不向 root、控制台或 lastResort 泄漏模型内容。"""
    logger = logging.getLogger(name)
    logger.propagate = False
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    return logger


def _log_style_call(
    *,
    call_id: str,
    prompt: Any,
    response: Any,
    reasoning: Any,
    model: str | None,
    extra: dict[str, Any] | None,
    error: BaseException | str | None,
    title: str | None,
    started: float | None,
    trace: InteractionTrace | None,
) -> str:
    trace_id = trace.trace_id if trace is not None else ""
    fields = _style_log_fields(extra)
    if response is None and error is None:
        fields.update(status="error", reason="missing_response")
        error = "missing_response"
    status, reason = _style_outcome(error, fields)
    detail_logger = _isolated_logger(f"llm.{LlmPurpose.STYLE.value}")
    detail = format_style_detail(
        title=title or _LLM_TITLES[LlmPurpose.STYLE],
        prompt=prompt,
        response=response,
        reasoning=reasoning,
        model=model,
        extra=fields,
        error=error,
        call_id=call_id,
    )
    if error is None:
        detail_logger.info("%s", detail)
    else:
        detail_logger.error("%s", detail)

    response_logger = _isolated_logger(_STYLE_RESPONSE_LOGGER)
    main_record = format_style_response(
        call_id=call_id,
        response=response,
        model=model,
        trace_id=trace_id,
        extra=fields,
        error=error,
    )
    if error is None:
        response_logger.info("%s", main_record)
    else:
        response_logger.warning("%s", main_record)

    metrics = dict(fields)
    metrics.pop("task", None)
    metrics["call_id"] = call_id
    metrics["status"] = status
    if reason:
        metrics["reason"] = reason
    log_style_event(
        LlmPurpose.STYLE.value,
        started=started,
        error=error,
        **metrics,
    )
    return call_id


def log_llm_exchange(
    purpose: LlmPurpose,
    *,
    prompt: Any,
    response: Any = None,
    reasoning: Any = None,
    model: str | None = None,
    extra: dict[str, Any] | None = None,
    error: BaseException | str | None = None,
    title: str | None = None,
    style_stats: bool = False,
    started: float | None = None,
    call_id: str | None = None,
) -> str:
    """按调用用途写明细和主日志；实际使用习惯的调用另计一次完成统计。"""
    if not isinstance(purpose, LlmPurpose):
        purpose = LlmPurpose(purpose)
    if isinstance(prompt, dict):
        prompt = prompt.get("messages")
    trace = current_trace()
    call_id = call_id or uuid.uuid4().hex[:12]
    if purpose == LlmPurpose.STYLE:
        return _log_style_call(
            call_id=call_id,
            prompt=prompt,
            response=response,
            reasoning=reasoning,
            model=model,
            extra=extra,
            error=error,
            title=title,
            started=started,
            trace=trace,
        )
    ended = time.time()
    trace_id = trace.trace_id if trace is not None else ""
    failed = error is not None or response is None
    fields = _llm_log_fields(extra)
    if started is not None:
        fields["elapsed_ms"] = round(max(0, ended - started) * 1000, 2)
    status = getattr(getattr(error, "response", None), "status_code", None)
    if type(status) is int and 100 <= status <= 599:
        fields["http_status"] = status

    metadata: dict[str, Any] = {
        "call_id": call_id,
        "purpose": purpose.value,
    }
    if model:
        metadata["model"] = model
    if trace_id:
        metadata["trace_id"] = trace_id
    failure = failure_code(error) if failed else None
    if failure:
        metadata["error"] = failure
    metadata.update(fields)

    message = format_llm_exchange(
        title=title or _LLM_TITLES[purpose],
        prompt=redact_image_fields(prompt),
        response=response,
        reasoning=reasoning if isinstance(reasoning, str) and reasoning.strip() else _NONE,
        extra=metadata,
    )
    detail_logger = _isolated_logger(f"llm.{purpose.value}")
    detail_logger.log(logging.ERROR if failed else logging.INFO, "%s", message)

    response_logger = _isolated_logger(_LLM_RESPONSE_LOGGER)
    common = dict(purpose=purpose, call_id=call_id, model=model, trace_id=trace_id)
    if response is None:
        record = format_llm_failure(failure=failure or "missing_response", **common)
    else:
        record = format_llm_response(response=response, failure=failure, **common)
    response_logger.log(logging.WARNING if failed else logging.INFO, "%s", record)

    if style_stats and purpose in (LlmPurpose.PLANNER, LlmPurpose.THOUGHT, LlmPurpose.RENDERER):
        if isinstance(error, asyncio.CancelledError):
            fields.update(status="cancelled", reason="cancelled")
        elif response is None and error is None:
            fields.update(status="error", reason="missing_response")
        log_style_event(
            purpose.value, call_id=call_id, started=started, ended=ended, error=error,
            **fields,
        )
    return call_id


def format_interactive_log(
    payload: dict[str, Any],
    *,
    elapsed: float | None = None,
) -> str:
    """Multi-line interactive information block for one chat_response."""
    trace = current_trace()
    if elapsed is None:
        started = trace.started_at if trace is not None else 0.0
        elapsed = (time.perf_counter() - started) if started else 0.0
    return (
        "interactive information:\n"
        f"request:\n{pretty_json(trace.request_json if trace else None)}\n\n"
        f"response:\n{pretty_json(payload)}\n\n"
        f"elapsed: {elapsed:.3f}s"
    )


def preview(text: str | None, max_len: int = 200) -> str:
    """Collapse whitespace and truncate for compact log lines."""
    s = " ".join((text or "").split())
    if len(s) <= max_len:
        return s
    return s[: max_len - 1] + "…"


def preview_list(items: list[str] | None, *, item_max: int = 80, list_max: int = 3) -> str:
    """Format a short preview of a string list for logs."""
    if not items:
        return "[]"
    shown = [preview(x, item_max) for x in items[:list_max]]
    extra = len(items) - list_max
    body = "; ".join(shown)
    if extra > 0:
        return f"[{body}; +{extra} more]"
    return f"[{body}]"


def _is_console_handler(handler: logging.Handler) -> bool:
    return isinstance(handler, logging.StreamHandler) and not isinstance(
        handler, logging.FileHandler
    )


def _is_target_file_handler(handler: logging.Handler, log_path: Path) -> bool:
    if not isinstance(handler, RotatingFileHandler):
        return False
    try:
        return Path(handler.baseFilename).resolve() == log_path.resolve()
    except Exception:
        return False


class _MainFileFilter(logging.Filter):
    """模型返回始终写入主文件，常规日志遵守 logging.level。"""

    def __init__(self, level: int) -> None:
        super().__init__()
        self.level = level

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name in _RESPONSE_LOGGERS:
            return record.levelno >= logging.INFO
        return record.levelno >= self.level


def _mark_managed(handler: logging.Handler) -> logging.Handler:
    setattr(handler, _MANAGED_HANDLER, True)
    return handler


def _remove_managed_logger_handlers(
    logger: logging.Logger,
    *,
    target: Path | None = None,
    keep: logging.Handler | None = None,
) -> None:
    for handler in list(logger.handlers):
        if not getattr(handler, _MANAGED_HANDLER, False) or handler is keep:
            continue
        if target is not None and _is_target_file_handler(handler, target):
            continue
        logger.removeHandler(handler)
        try:
            handler.flush()
            handler.close()
        except Exception:
            pass


def _configure_isolated_logger(
    name: str,
    log_path: Path,
    *,
    config: AppConfig,
    formatter: logging.Formatter,
    level: int = logging.INFO,
) -> RotatingFileHandler:
    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False
    _remove_managed_logger_handlers(logger, target=log_path)
    target_handler = None
    for handler in logger.handlers:
        if not _is_target_file_handler(handler, log_path):
            continue
        if target_handler is None:
            target_handler = handler
        elif getattr(handler, _MANAGED_HANDLER, False):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
    if target_handler is None:
        target_handler = _mark_managed(
            RotatingFileHandler(
                log_path,
                maxBytes=config.logging.max_bytes,
                backupCount=config.logging.backup_count,
                encoding="utf-8",
            )
        )
        logger.addHandler(target_handler)
    target_handler.setLevel(level)
    target_handler.setFormatter(formatter)
    target_handler.maxBytes = config.logging.max_bytes
    target_handler.backupCount = config.logging.backup_count
    return target_handler


def _bind_response_loggers(main_handler: logging.Handler | None) -> None:
    """两个响应 logger 共用 root 的文件处理器，保留评测脚本挂接的监听器。"""
    root = logging.getLogger()
    for name in _RESPONSE_LOGGERS:
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        for handler in list(logger.handlers):
            if handler is not main_handler and isinstance(handler, RotatingFileHandler) and (
                handler in root.handlers or getattr(handler, _MANAGED_HANDLER, False)
            ):
                logger.removeHandler(handler)
        if main_handler is not None and main_handler not in logger.handlers:
            logger.addHandler(main_handler)
        elif not logger.handlers:
            logger.addHandler(logging.NullHandler())


def configure_logging(config: AppConfig | None = None) -> Path:
    """初始化主日志、用途明细和 Style 统计；可重复调用，也可显式传入配置副本。"""
    cfg = config or get_config()
    level_name = (cfg.logging.level or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    formatter = logging.Formatter(_LOG_FORMAT)

    log_path = cfg.logging_file_abs_path
    log_dir = cfg.logging_dir_abs_path
    detail_paths = {purpose: log_dir / filename for purpose, filename in LLM_DETAIL_FILES.items()}
    stats_path = log_dir / _STYLE_STATS_FILE
    targets = [log_path, *detail_paths.values(), stats_path]
    if len({path.resolve() for path in targets}) != len(targets):
        raise ValueError("日志文件路径冲突：主日志、用途明细和 Style 统计必须使用不同文件")

    with _LOG_LOCK:
        log_dir.mkdir(parents=True, exist_ok=True)
        root = logging.getLogger()
        root.setLevel(level)

        has_console = False
        main_handler: logging.Handler | None = None
        for handler in list(root.handlers):
            managed = getattr(handler, _MANAGED_HANDLER, False)
            if managed and isinstance(handler, RotatingFileHandler) and not _is_target_file_handler(handler, log_path):
                root.removeHandler(handler)
                try:
                    handler.flush()
                    handler.close()
                except Exception:
                    pass
                continue
            if managed:
                handler.setFormatter(formatter)
                if isinstance(handler, RotatingFileHandler):
                    handler.maxBytes = cfg.logging.max_bytes
                    handler.backupCount = cfg.logging.backup_count
            if _is_console_handler(handler):
                has_console = True
                handler.setLevel(level)
                if managed:
                    handler.setFormatter(formatter)
            elif _is_target_file_handler(handler, log_path):
                if main_handler is None:
                    main_handler = handler
                    handler.setLevel(min(level, logging.INFO))
                    handler.setFormatter(formatter)
                    handler.maxBytes = cfg.logging.max_bytes
                    handler.backupCount = cfg.logging.backup_count
                    filter_ = next(
                        (f for f in handler.filters if isinstance(f, _MainFileFilter)), None
                    )
                    if filter_ is None:
                        handler.addFilter(_MainFileFilter(level))
                    else:
                        filter_.level = level
                elif managed:
                    root.removeHandler(handler)
                    try:
                        handler.close()
                    except Exception:
                        pass

        if not has_console:
            console = _mark_managed(logging.StreamHandler())
            console.setLevel(level)
            console.setFormatter(formatter)
            root.addHandler(console)
        if main_handler is None:
            main_handler = _mark_managed(
                RotatingFileHandler(
                    log_path,
                    maxBytes=cfg.logging.max_bytes,
                    backupCount=cfg.logging.backup_count,
                    encoding="utf-8",
                )
            )
            main_handler.setLevel(min(level, logging.INFO))
            main_handler.setFormatter(formatter)
            main_handler.addFilter(_MainFileFilter(level))
            root.addHandler(main_handler)

        # 每种 LLM 用途独立轮转文件，不向 root/console 传播完整 prompt 与 reasoning。
        for purpose, detail_path in detail_paths.items():
            _configure_isolated_logger(
                f"llm.{purpose.value}", detail_path, config=cfg, formatter=formatter
            )
        _configure_isolated_logger(
            _STYLE_STATS_LOGGER, stats_path, config=cfg, formatter=formatter
        )

        _bind_response_loggers(main_handler)

        # Keep app pipeline logs visible even if uvicorn tweaks root handlers later.
        for name in _APP_LOGGERS:
            logging.getLogger(name).setLevel(level)

        return log_path


def configure_style_stats_logging(config: AppConfig | None = None) -> Path:
    """仅启用 Style 运行统计轮转文件；评测脚本据此不保存模型原文或推理。"""
    cfg = config or get_config()
    formatter = logging.Formatter(_LOG_FORMAT)
    stats_path = cfg.logging_dir_abs_path / _STYLE_STATS_FILE
    with _LOG_LOCK:
        # 同进程从完整日志切换到隔离评测时，也要解除旧的主文件和明细绑定。
        shutdown_logging()
        cfg.logging_dir_abs_path.mkdir(parents=True, exist_ok=True)
        _configure_isolated_logger(
            _STYLE_STATS_LOGGER, stats_path, config=cfg, formatter=formatter
        )
    return stats_path


def shutdown_logging() -> None:
    """刷新并关闭本模块托管的处理器。用于独立脚本、测试及受控重启。"""
    with _LOG_LOCK:
        root = logging.getLogger()
        _bind_response_loggers(None)
        names = [
            root,
            *(logging.getLogger(f"llm.{purpose.value}") for purpose in LlmPurpose),
            logging.getLogger(_STYLE_STATS_LOGGER),
        ]
        managed: list[logging.Handler] = []
        for logger in names:
            for handler in list(logger.handlers):
                if getattr(handler, _MANAGED_HANDLER, False):
                    if handler not in managed:
                        managed.append(handler)
                    logger.removeHandler(handler)
            if logger is not root and not logger.handlers:
                logger.addHandler(logging.NullHandler())
        for handler in managed:
            try:
                handler.flush()
            except Exception:
                pass
            try:
                handler.close()
            except Exception:
                pass


def style_logging_ready() -> bool:
    """检查真正的 Style 请求是否同时拥有主日志、明细与统计落盘处理器。"""
    with _LOG_LOCK:
        required = (
            f"llm.{LlmPurpose.STYLE.value}",
            _STYLE_STATS_LOGGER,
            _STYLE_RESPONSE_LOGGER,
        )
        root = logging.getLogger()
        for name in required:
            logger = logging.getLogger(name)
            if not any(isinstance(handler, RotatingFileHandler) for handler in logger.handlers):
                return False
        response = logging.getLogger(_STYLE_RESPONSE_LOGGER)
        main_handler = next(
            (handler for handler in response.handlers if isinstance(handler, RotatingFileHandler)),
            None,
        )
        if main_handler is None or main_handler not in root.handlers:
            return False
        return True
