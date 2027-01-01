# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""关联实际请求、模型用途日志、提交版本和任务状态。"""

from __future__ import annotations

import json
import logging
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter, time
from unittest.mock import patch

import httpx

from .sandbox import Blocked, append_row, digest
from app.life.thought.client import ThoughtClient
from app.logging_utils import current_trace, log_llm_exchange
from app.planner.client import PlannerClient
from app.query_time import format_clock_stamp
from app.style.client import THINKING_MIN_TOKENS, StyleClient
from app.style.inject import ANCHOR_HEADER, HEADER


def section(text: str, header: str) -> str:
    lines = text.splitlines()
    positions = [index for index, line in enumerate(lines) if line == header]
    if not positions:
        return ""
    if len(positions) != 1:
        raise ValueError(f"重复资料区段：{header}")
    start = end = positions[0]
    while end + 1 < len(lines) and lines[end + 1].startswith("- "):
        end += 1
    return "\n".join(lines[start:end + 1])


def usage_pair(usage):
    usage = usage if isinstance(usage, dict) else {}
    incoming = usage.get("prompt_tokens", usage.get("input_tokens"))
    outgoing = usage.get("completion_tokens", usage.get("output_tokens"))
    return {key: value if type(value) is int and value >= 0 else None
            for key, value in (("input_tokens", incoming), ("output_tokens", outgoing))}


def cache_usage(usage):
    if not isinstance(usage, dict):
        return {}
    details = usage.get("prompt_tokens_details")
    cached = usage.get("prompt_cache_hit_tokens")
    if cached is None and isinstance(details, dict):
        cached = details.get("cached_tokens")
    return {key: value for key, value in (("cached_input_tokens", cached),
                                           ("uncached_input_tokens", usage.get("prompt_cache_miss_tokens")))
            if type(value) is int and value >= 0}


def payload_settings(cfg, task, context):
    if task == "style":
        client = StyleClient(cfg.style)
        budget = context["budget"]
        return cfg.style, (None, max(THINKING_MIN_TOKENS, budget) if cfg.style.thinking else budget,
                           cfg.style.thinking, client._timeout().read)
    if task == "judge":
        return cfg.planner, (0, 2048, False, max(60, cfg.planner.timeout_sec))
    if task in {"thought", "thought_calibration"}:
        client = ThoughtClient(cfg.planner, cfg.life.thought)
        return cfg.planner, (cfg.planner.temperature, client._complete_max_tokens(),
                             client._thinking_enabled(), client._timeout_sec())
    return cfg.planner, (cfg.planner.temperature, PlannerClient(cfg.planner)._plan_max_tokens(),
                         cfg.planner.thinking, cfg.planner.timeout_sec)


class InjectionListener(logging.Handler):
    def __init__(self, current):
        super().__init__()
        self.current = current

    def emit(self, record):
        group = self.current.get()
        if group is not None:
            stats = json.loads(record.getMessage())
            if stats.get("call_id") and "habits" in stats:
                group["inputs"][stats["call_id"]] = stats


class CallAudit:
    """只在受控评测进程内使用；完整消息仍由用途日志写入。"""

    def __init__(self, path, fixed=None):
        self.path = path
        self.fixed = fixed
        self.current = ContextVar("style06_calls", default=None)
        self.step = None
        self.allowed = None
        self.boundary = None
        self.failure = None
        self.sequence = 0

    @contextmanager
    def install(self):
        original = httpx.AsyncClient.send
        listener = InjectionListener(self.current)
        logger = logging.getLogger("style.stats")
        logger.addHandler(listener)

        async def send(client, request, **kwargs):
            group = self.current.get()
            if group is None:
                raise RuntimeError("未登记用途的评测请求")
            payload = json.loads(request.content)
            group["wire"].append(payload["messages"])
            try:
                if self.fixed is not None:
                    self.fixed.check()
                    expected, settings = payload_settings(self.fixed.config, group["task"], group["context"])
                    temperature, budget, thinking, timeout = settings
                    if (payload["model"] != expected.model or payload.get("temperature") != temperature
                            or payload.get("max_tokens") != budget or payload.get("response_format") != {"type": "json_object"}
                            or payload.get("thinking") != {"type": "enabled" if thinking else "disabled"}
                            or request.extensions.get("timeout", {}).get("read") != timeout
                            or request.url != httpx.URL(expected.base_url.rstrip("/") + "/chat/completions")):
                        raise ValueError("实际请求与固定任务配置不一致")
            except ValueError as error:
                group["blocked"] = error
                raise
            self.sequence += 1
            row = {"attempt_id": self.sequence, "model": payload["model"],
                   "temperature": payload.get("temperature"), "max_tokens": payload.get("max_tokens"),
                   "thinking": payload.get("thinking", {}).get("type"),
                   "read_timeout": request.extensions.get("timeout", {}).get("read")}
            group["http"].append(row)
            start = perf_counter()
            try:
                response = await original(client, request, **kwargs)
                row["http_status"] = response.status_code
                if response.status_code in {401, 403}:
                    group["blocked"] = Blocked(f"{group['task']} 服务拒绝认证或权限：{response.status_code}")
                if response.is_success and response.is_stream_consumed:
                    try:
                        data = response.json()
                        row.update(usage_pair(data.get("usage")))
                        row.update(cache_usage(data.get("usage")))
                        row["finish_reason"] = data["choices"][0].get("finish_reason")
                    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                        pass
                return response
            except BaseException as error:
                row["transport_error"] = type(error).__name__
                raise
            finally:
                row["request_ms"] = round((perf_counter() - start) * 1000, 3)

        try:
            with (
                patch.object(httpx.AsyncClient, "send", send),
                patch("app.planner.client.log_llm_exchange", self.record),
                patch("app.life.thought.client.log_llm_exchange", self.record),
                patch("app.style.client.log_llm_exchange", self.record),
            ):
                yield
        finally:
            logger.removeHandler(listener)

    @contextmanager
    def scope(self, task, **context):
        group = dict(task=task, context={**(self.step or {}), **context}, http=[], inputs={}, logs=[], wire=[], blocked=None)
        token = self.current.set(group)
        try:
            yield group
        finally:
            self.current.reset(token)
            if group["blocked"] and not group["http"]:
                append_row(self.path, {**group["context"], "task": task, "error": "request_blocked", "attempt_id": None})
                self.failure = group["blocked"]
                raise group["blocked"]
            if len(group["http"]) != len(group["logs"]):
                for http in group["http"]:
                    append_row(self.path, {**group["context"], **http, "task": task, "error": "unmatched_log"})
                raise ValueError(f"{task} 实际请求数与用途日志数不一致")
            for http, log, wire in zip(group["http"], group["logs"], group["wire"], strict=True):
                if wire != log["prompt"]:
                    raise ValueError("实际请求与同号用途日志提示词不一致")
                inputs = group["inputs"].get(log["call_id"], {})
                append_row(self.path, {**group["context"], **http, **log["metadata"], "task": task,
                                       "call_id": log["call_id"], "injection": inputs,
                                       "parsed": log.get("parsed"), "started_at": log["started_at"]})
            if group["blocked"] is not None:
                self.failure = group["blocked"]
                raise group["blocked"]

    def check_failure(self):
        if self.failure is not None:
            raise self.failure

    def record(self, purpose, *, prompt, response=None, **kwargs):
        call_id = log_llm_exchange(purpose, prompt=prompt, response=response, **kwargs)
        self.note(call_id, prompt=prompt, response=response, purpose=purpose.value,
                  started_at=kwargs.get("started"), error=kwargs.get("error"))
        return call_id

    def note(self, call_id, *, purpose, prompt=None, response=None, started_at=None, error=None, **metadata):
        group = self.current.get()
        if group is None:
            raise RuntimeError("模型日志未落在评测作用域内")
        trace = current_trace()
        group["logs"].append(dict(call_id=call_id, prompt=prompt, response=response, started_at=started_at or time(),
                                  metadata=dict(purpose=purpose, trace_id=trace.trace_id if trace else None,
                                                error=type(error).__name__ if error else None, **metadata)))

    def style_client(self, config):
        return AuditedStyleClient(config, self)


class AuditedStyleClient(StyleClient):
    def __init__(self, config, audit):
        super().__init__(config)
        self.audit = audit

    async def complete(self, *, task, system, user, **kwargs):
        payload = json.loads(user)
        allowed = self.audit.allowed
        seqs = set()

        def check(value):
            if isinstance(value, list):
                for item in value:
                    check(item)
            elif isinstance(value, dict):
                seq = value.get("seq")
                if type(seq) is int:
                    seqs.add(seq)
                    if allowed is not None and (seq not in allowed or value.get("revision", allowed[seq]) != allowed[seq]):
                        self.audit.failure = ValueError(f"{task} 请求引用了本步不可见的来源 seq={seq}")
                        raise self.audit.failure
                for item in value.values():
                    check(item)

        check(payload)
        boundary = self.audit.boundary
        batch = kwargs.get("batch") or ""
        is_backfill = "backfill" in batch or batch.startswith("initial:")
        if boundary is not None and (is_backfill and any(seq > boundary["started_high"] for seq in seqs)
                                     or any(seq > boundary["high"] for seq in seqs)):
            self.audit.failure = ValueError(f"{task} 请求越过学习边界")
            raise self.audit.failure
        failure = None
        validator = kwargs.get("validate")

        def validate(value):
            nonlocal failure
            try:
                validator(value)
            except ValueError as error:
                failure = str(error) if str(error) else type(error).__name__
                raise

        if validator is not None:
            kwargs["validate"] = validate
        with self.audit.scope("style", style_task=task, batch=kwargs.get("batch"), budget=kwargs["max_tokens"],
                              source_seqs=sorted(seqs)) as group:
            result = await super().complete(task=task, system=system, user=user, **kwargs)
            if result.call_id:
                [record] = group["logs"]
                value = result.value or {}
                record["metadata"].update(status=result.status.value, accepted=value.get("accepted"), code=value.get("code"),
                                          validation_error=failure,
                                          counts={key: len(value[key]) for key in
                                                  ("changes", "candidates", "observations", "findings", "matches", "reviews", "items")
                                                  if isinstance(value.get(key), list)})
                record["parsed"] = result.ok
            else:
                append_row(self.audit.path, {**group["context"], "task": "style", "status": result.status.value,
                                             "attempt_id": None, "call_id": None})
            return result


def audit_prompt(group, *, now, habits, anchors, purpose):
    for log in group["logs"]:
        system, user = (message["content"] for message in log["prompt"])
        if isinstance(user, list):
            user = "\n".join(item["text"] for item in user if item.get("type") == "text")
        lines = user.splitlines()
        clocks = [line.removeprefix("【当前时间】").strip() or (lines[index + 1] if index + 1 < len(lines) else "")
                  for index, line in enumerate(lines) if line.startswith("【当前时间】")]
        if clocks != [format_clock_stamp(now)]:
            raise ValueError("实际请求未使用同题评测时钟")
        if section(user, HEADER) != habits or section(user, ANCHOR_HEADER) != anchors:
            raise ValueError("实际注入与已固定快照不一致")
        if purpose == "thought" and "【语气锚定】" in system:
            raise ValueError("Thought 收到了语气锚定说明")


def log_totals(rows):
    groups = {}
    for row in rows:
        if row.get("attempt_id") is None:
            continue
        task = row.get("style_task") or row.get("judge_task") or row["task"]
        if row.get("hop") is not None:
            task += f":{row['hop']}"
        groups.setdefault(task, []).append(row)
    return {task: {
        "requests": len(attempts), "http_ok": sum(200 <= row.get("http_status", 0) < 300 for row in attempts),
        "parsed": sum(row.get("parsed") is True for row in attempts),
        "unknown_parse": sum(row.get("parsed") is None for row in attempts),
        "first": sum(is_first(row) for row in attempts if "call_id" in row),
        "first_parsed": sum(is_first(row) and row.get("parsed") is True for row in attempts if "call_id" in row),
        "retries": sum(not is_first(row) for row in attempts if "call_id" in row),
        "rejected": sum(row.get("accepted") is False for row in attempts),
        "failures": dict(Counter(row.get("status") or row.get("transport_error") or row.get("http_status", "parse")
                                 for row in attempts if row.get("parsed") is False or row.get("transport_error")
                                 or row.get("http_status", 0) >= 400)),
        "input": measure(row.get("input_tokens") for row in attempts),
        "cached_input": measure(row.get("cached_input_tokens") for row in attempts),
        "uncached_input": measure(row.get("uncached_input_tokens") for row in attempts),
        "output": measure(row.get("output_tokens") for row in attempts),
        "latency_ms": measure(row.get("request_ms") for row in attempts),
    } for task, attempts in groups.items()}


def is_first(row):
    if "retry" in row:
        return row["retry"] == 1
    batch = row.get("batch") or ""
    if batch.startswith(("a", "f")) and batch[1:2].isdigit():
        return batch.endswith("-1")
    return True


def measure(values):
    from math import ceil
    from statistics import median

    data = list(values)
    measured = sorted(value for value in data if value is not None)
    return {"n": len(measured), "missing": len(data) - len(measured), "total": sum(measured) if measured else None,
            "p50": median(measured) if measured else None,
            "p95": measured[ceil(len(measured) * 0.95) - 1] if measured else None}


def version_state(store, stage_list):
    """只从已提交库读取，元数据检查不会消耗首次使用资格。"""
    with store._transaction() as meta:
        store._current(meta)
        anchor = store.anchors.meta()
        habits = store._active_habits(meta["head"])
        items = store.anchors.items(anchor["head"])
        members = {key: item for key, item in items.items() if item["invalid"] is None}
        snapshots = {stage: store.anchors.snapshot(meta, stage) for stage in stage_list}
        pending = {table: dict(store.db.execute(
            f"SELECT state,count(*) FROM {table} WHERE generation=? GROUP BY state", (meta["generation"],)
        )) for table in ("feedback_jobs", "learning_jobs", "anchor_jobs")}
        return {
            "generation": meta["generation"], "habit_head": meta["head"], "anchor_head": anchor["head"],
            "change_id": meta["change_id"], "high": store._current(meta), "serial": anchor["serial"],
            "usage": anchor["usage"], "seed_version": anchor["seed_version"], "seed_count": anchor["seed_count"],
            "paused": bool(meta["paused"]), "habits": habits, "anchors": members, "jobs": pending,
            "habit_text_chars": sum(len(item["content"]) for item in habits.values()),
            "habit_chars": len(store._habit_snapshot(meta).block),
            "anchor_visible": {stage: {"count": len(snapshot.examples), "chars": len(snapshot.block),
                                       "origins": dict(Counter(example.origin for example in snapshot.examples))}
                               for stage, snapshot in snapshots.items()},
        }


def version_changes(before, after):
    result = {}
    for kind, text_fields in (("habits", ("content",)), ("anchors", ("scene", "utterance"))):
        old, new = before.get(kind, {}), after[kind]
        added, removed = new.keys() - old.keys(), old.keys() - new.keys()
        common = old.keys() & new.keys()
        changed = {key for key in common if any(old[key][field] != new[key][field] for field in text_fields)}
        refreshed = {key for key in common if key not in changed and old[key].get("revision") != new[key].get("revision")}
        compatible = {key for key in common if kind == "anchors"
                      and old[key].get("compatible") != new[key].get("compatible")}
        result[kind] = {"added": sorted(added), "removed": sorted(removed), "edited": sorted(changed),
                        "metadata_only": sorted(refreshed), "visibility_changed": sorted(compatible)}
    return result
