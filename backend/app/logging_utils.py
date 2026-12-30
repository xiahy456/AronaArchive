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

import json
import logging
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from .config import get_config
from .image_input import redact_image_fields
from .style.inject import HEADER, RULES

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
    LlmPurpose.STYLE: "style.log",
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


@dataclass
class InteractionTrace:
    trace_id: str = ""
    started_at: float = 0.0
    request_json: str | None = None
    planner_prompt: Any = None
    planner_reasoning: str | None = None
    planner_json: str | None = None
    renderer_prompt: Any = None
    renderer_text: str | None = None
    protected: bool = False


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
    if fields.get("protected"):
        trace.protected = True
        trace.request_json = trace.planner_prompt = trace.planner_json = trace.planner_reasoning = None
        trace.renderer_prompt = trace.renderer_text = None
    if trace.protected:
        return
    for key, value in fields.items():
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
    reasoning_text = reasoning
    if isinstance(reasoning, str):
        reasoning_text = reasoning.strip() or None
    if reasoning_text not in (None, ""):
        sections.append(f"reasoning:\n{pretty_json(reasoning_text)}")
    sections.append(f"response:\n{pretty_json(response)}")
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
) -> str:
    """主日志中的单次 LLM response 记录，只带定位信息，不重复 prompt/reasoning。"""
    header = f"llm response purpose={purpose.value} call_id={call_id}"
    if model:
        header += f" model={model}"
    if trace_id:
        header += f" trace_id={trace_id}"
    rendered = "(empty)" if response == "" else pretty_json(response)
    return f"{header}\nresponse:\n{rendered}"


def _error_text(error: BaseException | str) -> str:
    text = str(error).strip()
    if text:
        return text
    if isinstance(error, BaseException):
        return type(error).__name__
    return "unknown error"


def format_llm_failure(
    *,
    purpose: LlmPurpose,
    call_id: str,
    error: BaseException | str,
    model: str | None = None,
    trace_id: str | None = None,
) -> str:
    header = f"llm call failed purpose={purpose.value} call_id={call_id}"
    if model:
        header += f" model={model}"
    if trace_id:
        header += f" trace_id={trace_id}"
    return f"{header}\nerror: {_error_text(error)}"


def log_style_event(task: str, *, started: float | None = None, error=None, **metrics) -> None:
    """只接受内部枚举和数值。未知参数、异常消息、模型返回的私有字段都不格式化。"""
    logger = logging.getLogger("llm.style")
    logger.propagate = False
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    now = time.time()
    allowed = {"publish", "snapshot", "reset", "restore", "reconcile", "pause", "resume",
               "planner", "thought", "renderer", "style", "init"}
    row = dict(task=task if task in allowed else "unknown", start=started or now, end=now,
               elapsed_ms=round((now - (started or now)) * 1000, 2),
               status="error" if error is not None else "ok")
    if error is not None:
        row["reason"] = type(error).__name__ if isinstance(error, Exception) else "unavailable"
    for k in ("batch", "progress", "changed", "version", "generation", "habits", "chars", "tokens_est",
              "anchors", "anchor_chars", "anchor_tokens_est", "personal_anchors", "personal_anchor_chars",
              "personal_anchor_tokens_est", "prompt_tokens", "completion_tokens", "total_tokens"):
        if type(metrics.get(k)) is int:
            row[k] = metrics[k]
    if isinstance(metrics.get("evidence"), (list, tuple)):
        row["evidence"] = [n for n in metrics["evidence"] if type(n) is int]
    logger.info("%s", json.dumps(row, ensure_ascii=False, separators=(",", ":")))


def log_style_input(task: str, block: str, anchors: str = "", version: int | None = None):
    # 与 prompt 的中文预算换算保持一致；服务商的整次用量单独记录。
    log_style_event(task, version=version, habits=block.count("\n- "), chars=len(block),
                    tokens_est=round(len(block) / 1.6), anchors=anchors.count("- "),
                    anchor_chars=len(anchors), anchor_tokens_est=round(len(anchors) / 1.6),
                    personal_anchors=0, personal_anchor_chars=0, personal_anchor_tokens_est=0)


def _has_style_material(prompt: Any) -> bool:
    if isinstance(prompt, str):
        return HEADER in prompt or RULES in prompt
    if isinstance(prompt, (tuple, list)):
        return any(_has_style_material(part) for part in prompt)
    if isinstance(prompt, dict):
        return any(_has_style_material(prompt.get(key)) for key in ("messages", "content", "text"))
    return False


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
    protected: bool = False,
    started: float | None = None,
) -> str:
    """含个性化材料的请求只写用量等元数据；其余用途沿用原日志契约。"""
    if not isinstance(purpose, LlmPurpose):
        purpose = LlmPurpose(purpose)
    call_id = uuid.uuid4().hex[:12]
    trace = current_trace()
    if purpose == LlmPurpose.STYLE or protected or (trace and trace.protected) or _has_style_material(prompt):
        usage = (extra or {}).get("usage")
        metrics = {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")} if isinstance(usage, dict) else {}
        if purpose == LlmPurpose.STYLE:
            for key in ("batch", "progress", "version", "changed", "evidence"):
                metrics[key] = (extra or {}).get(key)
        log_style_event(purpose.value, started=started, error=error, **metrics)
        return call_id
    trace_id = trace.trace_id if trace is not None else ""
    if isinstance(reasoning, str):
        reasoning_text = reasoning.strip()
    elif reasoning is None:
        reasoning_text = ""
    else:
        reasoning_text = str(reasoning).strip()

    metadata: dict[str, Any] = {
        "call_id": call_id,
        "purpose": purpose.value,
    }
    if model:
        metadata["model"] = model
    if trace_id:
        metadata["trace_id"] = trace_id
    if error is not None:
        metadata["error"] = _error_text(error)
    if extra:
        metadata.update(extra)

    message = format_llm_exchange(
        title=title or _LLM_TITLES[purpose],
        prompt=redact_image_fields(prompt),
        response=response,
        reasoning=reasoning_text or _NONE,
        extra=metadata,
    )
    detail_logger = logging.getLogger(f"llm.{purpose.value}")
    # 详细 prompt/reasoning 只属于分类文件；即使尚未 configure_logging 也不得漏到 root/lastResort。
    if not detail_logger.handlers:
        detail_logger.addHandler(logging.NullHandler())
    detail_logger.setLevel(logging.INFO)
    detail_logger.propagate = False
    if error is None:
        detail_logger.info("%s", message)
    else:
        detail_logger.error("%s", message)

    response_logger = logging.getLogger(_LLM_RESPONSE_LOGGER)
    if response is not None:
        response_logger.info(
            "%s",
            format_llm_response(
                purpose=purpose,
                call_id=call_id,
                response=response,
                model=model,
                trace_id=trace_id,
            ),
        )
    if error is not None:
        response_logger.warning(
            "%s",
            format_llm_failure(
                purpose=purpose,
                call_id=call_id,
                error=error,
                model=model,
                trace_id=trace_id,
            ),
        )
    return call_id


def format_interactive_log(
    payload: dict[str, Any],
    *,
    elapsed: float | None = None,
) -> str:
    """Multi-line interactive information block for one chat_response."""
    trace = current_trace()
    if trace and trace.protected:
        return f"interactive information: trace={trace.trace_id} style=protected"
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


def configure_logging() -> Path:
    """Attach console + rotating file handlers to the root logger (idempotent)."""
    config = get_config()
    level_name = (config.logging.level or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    formatter = logging.Formatter(_LOG_FORMAT)

    log_dir = config.logging_dir_abs_path
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = config.logging_file_abs_path

    root = logging.getLogger()
    root.setLevel(level)

    has_console = False
    has_file = False
    for handler in root.handlers:
        handler.setLevel(level)
        handler.setFormatter(formatter)
        if _is_console_handler(handler):
            has_console = True
        if _is_target_file_handler(handler, log_path):
            has_file = True

    if not has_console:
        console = logging.StreamHandler()
        console.setLevel(level)
        console.setFormatter(formatter)
        root.addHandler(console)

    if not has_file:
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=config.logging.max_bytes,
            backupCount=config.logging.backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    # 每种 LLM 用途独立轮转文件，不向 root/console 传播完整 prompt 与 reasoning。
    for purpose, filename in LLM_DETAIL_FILES.items():
        detail_logger = logging.getLogger(f"llm.{purpose.value}")
        detail_logger.setLevel(logging.INFO)
        detail_logger.propagate = False
        detail_path = log_dir / filename
        has_detail_file = False
        for handler in detail_logger.handlers:
            if isinstance(handler, RotatingFileHandler):
                handler.setLevel(logging.INFO)
                handler.setFormatter(formatter)
            if _is_target_file_handler(handler, detail_path):
                has_detail_file = True
        if not has_detail_file:
            detail_handler = RotatingFileHandler(
                detail_path,
                maxBytes=config.logging.max_bytes,
                backupCount=config.logging.backup_count,
                encoding="utf-8",
            )
            detail_handler.setLevel(logging.INFO)
            detail_handler.setFormatter(formatter)
            detail_logger.addHandler(detail_handler)

    # Keep app pipeline logs visible even if uvicorn tweaks root handlers later.
    for name in _APP_LOGGERS:
        logging.getLogger(name).setLevel(level)

    return log_path
