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

"""第 2.5 阶段独立 Style API 探针：默认开启、显式开启/关闭及三方日志核对。"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from app.config import BACKEND_DIR, StyleConfig, load_config  # noqa: E402
from app.logging_utils import configure_logging, shutdown_logging  # noqa: E402
from app.style.client import DIRECT_READ_TIMEOUT_SEC, THINKING_READ_TIMEOUT_SEC, StyleClient  # noqa: E402
from style_learning_paths import ensure_stage_path  # noqa: E402

SYSTEM = "从老师的发言中找出老师明确希望被怎样称呼。只输出一个 JSON 对象，唯一字段为 address，值是老师要求使用的称呼原文。没有明确要求时，值为空字符串。"
POSITIVE_USER = "老师：以后在 QQ 上叫我「Sensei」吧。"
NEGATIVE_USER = "老师：今天在 QQ 上聊得很开心。"
EXPECTED = {"positive": {"address": "Sensei"}, "negative": {"address": ""}}
MAX_TOKENS = 512
_LOG_LINE = re.compile(r"(?m)(?=^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} \[)")


def _validate_address(value: dict) -> None:
    if set(value) != {"address"} or not isinstance(value.get("address"), str):
        raise ValueError("address schema")


def _variants(original: StyleConfig) -> dict[str, StyleConfig]:
    values = {
        key: getattr(original, key)
        for key in ("enabled", "backfill_enabled", "base_url", "api_key", "model")
    }
    default = StyleConfig(**values)
    if default.thinking is not True:
        raise AssertionError("旧配置省略 thinking 后必须默认开启")
    return {
        "default": default,
        "enabled": original.model_copy(update={"thinking": True}),
        "disabled": original.model_copy(update={"thinking": False}),
    }


def _records(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [part for part in _LOG_LINE.split(path.read_text(encoding="utf-8")) if part.strip()]


def _one(records: list[str], needle: str) -> str | None:
    matched = [row for row in records if needle in row]
    return matched[0] if len(matched) == 1 else None


def _failed_marker(text: str, markers: tuple[str, ...]) -> str:
    return next((marker for marker in markers if marker and marker in text), "")


def _write_summary(root: Path, summary: dict) -> None:
    (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf8")


async def run(root: Path) -> int:
    summary: dict = {"phase": "02.5", "status": "blocked", "requests": 0, "results": []}
    if BACKEND_DIR != ROOT or not (ROOT / "config.yaml").is_file():
        summary["reason"] = "未找到源码后端的 backend/config.yaml"
        _write_summary(root, summary)
        print(json.dumps({"status": summary["status"], "reason": summary["reason"]}, ensure_ascii=False))
        return 2
    loaded = load_config(ROOT / "config.yaml")
    original = loaded.style
    summary["model"] = original.model
    summary["source_config"] = "backend/config.yaml"
    if not original.enabled:
        summary["reason"] = "style.enabled=false"
        _write_summary(root, summary)
        print(json.dumps({"status": summary["status"], "reason": summary["reason"]}, ensure_ascii=False))
        return 2
    if original.missing:
        summary["reason"] = "缺少 Style 配置字段"
        summary["missing"] = list(original.missing)
        _write_summary(root, summary)
        print(json.dumps({"status": summary["status"], "missing": summary["missing"]}, ensure_ascii=False))
        return 2
    variants = _variants(original)
    cfg = loaded.model_copy(deep=True)
    cfg.logging.dir = str(root / "logs")
    log_dir = Path(cfg.logging_dir_abs_path).resolve()
    if not log_dir.is_relative_to(root.resolve()):
        raise RuntimeError("日志目录未隔离")
    configure_logging(cfg)
    if not log_dir.is_dir():
        raise RuntimeError("日志未初始化")

    jobs = [
        (repeat, mode, case)
        for repeat in range(3)
        for mode in ("default", "enabled", "disabled")
        for case in ("positive", "negative")
    ]
    random.Random(20261231).shuffle(jobs)
    capture: list[dict] = []
    original_send = httpx.AsyncClient.send
    active = {"mode": "", "case": "", "repeat": 0, "api_key": original.api_key}

    async def observe(client, request, *args, **kwargs):
        body = json.loads(request.content)
        row = {
            "body": body,
            "timeout": dict(request.extensions.get("timeout") or {}),
            "auth_ok": request.headers.get("authorization") == "Bearer " + active["api_key"],
            "mode": active["mode"],
            "case": active["case"],
            "repeat": active["repeat"],
        }
        try:
            response = await original_send(client, request, *args, **kwargs)
        except Exception as exc:
            row["error"] = type(exc).__name__
            capture.append(row)
            raise
        row["http_status"] = response.status_code
        try:
            outer = response.json()
            row["inner"] = outer if isinstance(outer, dict) else None
        except (ValueError, UnicodeDecodeError):
            row["inner"] = None
        capture.append(row)
        return response

    results: list[dict] = []
    observations: list[dict] = []
    try:
        with patch.object(httpx.AsyncClient, "send", observe):
            for repeat, mode, case in jobs:
                user = POSITIVE_USER if case == "positive" else NEGATIVE_USER
                active.update(mode=mode, case=case, repeat=repeat)
                before = len(capture)
                settings = variants[mode]
                result = await StyleClient(settings).complete(
                    task="extract_address",
                    system=SYSTEM,
                    user=user,
                    max_tokens=MAX_TOKENS,
                    batch=f"probe025-{repeat}-{case}",
                    validate=_validate_address,
                )
                if len(capture) != before + 1:
                    raise AssertionError(f"单次调用实际 HTTP 尝试数异常: {len(capture) - before}")
                expected_thinking = "disabled" if mode == "disabled" else "enabled"
                expected_timeout = DIRECT_READ_TIMEOUT_SEC if mode == "disabled" else THINKING_READ_TIMEOUT_SEC
                expected_tokens = MAX_TOKENS if mode == "disabled" else max(8192, MAX_TOKENS)
                expected_body = {
                    "model": original.model,
                    "messages": [
                        {"role": "system", "content": SYSTEM},
                        {"role": "user", "content": user},
                    ],
                    "max_tokens": expected_tokens,
                    "response_format": {"type": "json_object"},
                    "thinking": {"type": expected_thinking},
                }
                seen = capture[-1]
                request_issues = []
                if seen.get("body") != expected_body:
                    request_issues.append("请求体不一致")
                timeout = seen.get("timeout", {})
                if timeout.get("read") != expected_timeout:
                    request_issues.append("读取超时不一致")
                if any(timeout.get(key) != 10.0 for key in ("connect", "write", "pool")):
                    request_issues.append("其他超时不一致")
                if not seen.get("auth_ok"):
                    request_issues.append("认证头不一致")
                actual = result.value
                case_ok = result.ok and actual == EXPECTED[case]
                observations.append({"capture": seen, "result": result})
                row = {
                    "mode": mode,
                    "case": case,
                    "repeat": repeat,
                    "call_id": result.call_id,
                    "status": result.status.value,
                    "reason": result.reason,
                    "expected": EXPECTED[case],
                    "actual": actual,
                    "case_ok": case_ok,
                    "reasoning_returned": result.reasoning_returned,
                    "finish_reason": result.finish_reason,
                    "usage": result.usage,
                    "http_status": result.http_status,
                    "expected_thinking": expected_thinking,
                    "expected_max_tokens": expected_tokens,
                    "expected_read_timeout": expected_timeout,
                    "actual_read_timeout": timeout.get("read"),
                    "request_ok": not request_issues,
                    "request_issues": request_issues,
                    "logs_ok": False,
                }
                results.append(row)
    finally:
        shutdown_logging()

    try:
        main_records = _records(log_dir / "arona-backend.log")
        detail_records = _records(log_dir / "llm-style.log")
        stats_rows = []
        stats_path = log_dir / "style.log"
        stats_raw = stats_path.read_text(encoding="utf-8") if stats_path.is_file() else ""
        if stats_raw:
            for line in stats_raw.splitlines():
                if "{" not in line:
                    continue
                try:
                    value = json.loads(line[line.index("{"):])
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict) and value.get("task") == "style":
                    stats_rows.append(value)
        for row, observed in zip(results, observations, strict=True):
            call_id = row["call_id"]
            if not call_id:
                continue
            seen = observed["capture"]
            inner = seen.get("inner") or {}
            message = {}
            try:
                message = inner["choices"][0]["message"] or {}
            except (KeyError, IndexError, TypeError):
                pass
            content = message.get("content") if isinstance(message, dict) else None
            reasoning = message.get("reasoning_content") if isinstance(message, dict) else None
            reasoning = reasoning if isinstance(reasoning, str) else None
            mode_type = "disabled" if row["mode"] == "disabled" else "enabled"
            detail = _one(detail_records, f"call_id: {call_id}")
            main = _one(main_records, f"purpose=style call_id={call_id}")
            stats = next((item for item in stats_rows if item.get("call_id") == call_id), None)
            issues = []
            if main is None:
                issues.append("主日志缺少唯一记录")
            else:
                if f"model={original.model}" not in main:
                    issues.append("主日志模型缺失")
                if content is not None and isinstance(content, str):
                    if "llm response purpose=style" not in main:
                        issues.append("主日志未标响应")
                    if content == "" and "(empty)" not in main:
                        issues.append("主日志未标空响应")
                    if not content.strip() and content != "" and json.dumps(content, ensure_ascii=False) not in main:
                        issues.append("主日志空白响应不一致")
                elif "llm call failed purpose=style" not in main:
                    issues.append("主日志未标失败")
                if _failed_marker(main, (SYSTEM, POSITIVE_USER, NEGATIVE_USER)):
                    issues.append("主日志泄漏 prompt")
                if _failed_marker(stats_raw, (SYSTEM, POSITIVE_USER, NEGATIVE_USER)):
                    issues.append("统计泄漏 prompt")
                if reasoning and len(reasoning) > 8 and reasoning in main:
                    issues.append("主日志泄漏 reasoning")
            if detail is None:
                issues.append("明细缺少唯一记录")
            else:
                expected_lines = [
                    f"call_id: {call_id}",
                    "purpose: style",
                    "task: extract_address",
                    f"model: {original.model}",
                    f"thinking: {mode_type}",
                    f"max_tokens: {row['expected_max_tokens']}",
                    f"read_timeout_sec: {row['expected_read_timeout']}",
                    f'batch: probe025-{row["repeat"]}-{row["case"]}',
                ]
                for expected_line in expected_lines:
                    if expected_line not in detail:
                        issues.append(f"明细字段缺失: {expected_line.split(':')[0]}")
                if SYSTEM not in detail or (POSITIVE_USER if row["case"] == "positive" else NEGATIVE_USER) not in detail:
                    issues.append("明细 prompt 不完整")
                if reasoning is None:
                    if "reasoning: (none)" not in detail:
                        issues.append("明细缺失推理标记不正确")
                else:
                    if f"reasoning: {json.dumps(reasoning, ensure_ascii=False)}" not in detail:
                        issues.append("明细 reasoning 不一致")
                if content is None:
                    if "response: (none)" not in detail:
                        issues.append("明细无响应标记不正确")
                elif content == "":
                    if "response: (empty)" not in detail:
                        issues.append("明细空响应标记不正确")
                elif f"response: {json.dumps(content, ensure_ascii=False)}" not in detail:
                    issues.append("明细 response 不一致")
                if original.api_key and (
                    original.api_key in main or original.api_key in detail or original.api_key in stats_raw
                ):
                    issues.append("日志泄漏凭据")
            if stats is None:
                issues.append("统计缺少唯一 event")
            else:
                if stats.get("status") != ("ok" if observed["result"].ok else "error"):
                    issues.append("统计状态不一致")
                if stats.get("thinking") != mode_type:
                    issues.append("统计思考模式不一致")
                usage = row.get("usage") or {}
                for token in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    if token in usage and stats.get(token) != usage[token]:
                        issues.append("统计用量不一致")
            if row["request_ok"] and row["case_ok"] and not issues:
                row["logs_ok"] = True
            row["log_issues"] = issues
        all_ok = bool(results) and all(
            row["request_ok"] and row["case_ok"] and row["logs_ok"] for row in results
        )
        summary.update(
            status="pass" if all_ok else "failed",
            requests=len(results),
            results=results,
            logs={
                "main": str((log_dir / "arona-backend.log").relative_to(root)),
                "detail": str((log_dir / "llm-style.log").relative_to(root)),
                "stats": str((log_dir / "style.log").relative_to(root)),
            },
        )
        _write_summary(root, summary)
        print(
            json.dumps(
                {
                    "status": summary["status"],
                    "requests": len(results),
                    "reasoning_returned": sum(bool(row["reasoning_returned"]) for row in results),
                    "summary": str(root / "summary.json"),
                },
                ensure_ascii=False,
            )
        )
        return 0 if all_ok else 1
    finally:
        for observed in observations:
            observed["capture"].clear()
        capture.clear()


def main() -> int:
    value = os.environ.get("ARONA_CHECK_DIR")
    if not value:
        raise SystemExit("请使用 run_style_checks.py 的隔离目录")
    return asyncio.run(run(ensure_stage_path(value, os.environ.get("ARONA_STYLE_STAGE") or "02.5")))


if __name__ == "__main__":
    raise SystemExit(main())
