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

"""Three parallel extractors. The only source is the dialogue window."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx

from app.logging_utils import LlmPurpose, log_llm_exchange
from app.query_time import format_extract_now

from .commitments import CommitmentBook
from .events import EventLog
from .prompts import commitment_system, event_system
from .retrieve import EventRetriever
from .trace import TraceLog
from .util import (
    api_key_ready,
    build_chat_payload,
    clamp_importance,
    has_ephemeral_time,
    loads_json_object,
    parse_timestamp,
    request_log_extra,
    truncate_at_sentence,
)

logger = logging.getLogger(__name__)

CompleteFn = Callable[[str, str, str, float], Awaitable[dict[str, Any]]]
CommitmentOutcomeFn = Callable[[int, bool, str], None]


def prepare_window(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep spoken user/assistant rows. Silent, undelivered, and proactive lines stay."""
    kept: list[dict[str, Any]] = []
    for row in rows:
        role = str(row.get("role") or "")
        if role not in {"user", "assistant"}:
            continue
        content = str(row.get("content") or "").strip()
        if not content:
            continue
        kept.append(
            {
                "role": role,
                "content": content,
                "time": str(row.get("time") or ""),
                "method": str(row.get("method") or ""),
                "seq": row.get("seq"),
                "epoch": row.get('epoch',0),
            }
        )
    return kept


def _format_window(rows: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for index, row in enumerate(rows, start=1):
        if index > 1 and row.get('epoch') != rows[index-2].get('epoch'):
            lines.append('【对话上下文已重置】')
        who = "老师" if row["role"] == "user" else "阿洛娜"
        stamp = row.get("time") or "时间不明"
        channel = row.get("method") or "direct"
        lines.append(f"{index}. [{stamp}][{channel}] {who}：{row['content']}")
    return "\n".join(lines)


def _trim(rows: list[dict[str, Any]], *, max_turns: int, max_chars: int) -> list[dict[str, Any]]:
    window = rows[-max(1, max_turns) :]
    while window and len(_format_window(window)) > max_chars:
        window = window[1:]
    return window


_source_refs = ContextVar("source_refs", default=())


class SourceChanged(Exception):
    pass


class Extractor:
    dialogue_version = staticmethod(lambda: 0)
    valid_refs = None

    def _check_source(self):
        refs = _source_refs.get()
        if refs and self.valid_refs is not None and not self.valid_refs(refs):
            raise SourceChanged("对话已撤回或过期")

    def __init__(
        self,
        *,
        events: EventLog,
        commitments: CommitmentBook,
        retriever: EventRetriever,
        trace: TraceLog,
        base_url: str,
        api_key: str,
        model: str,
        timeout_sec: float = 15,
        commitment_model: str = "",
        window_max_turns: int = 40,
        window_max_chars: int = 8000,
        retry_max: int = 2,
        calls_per_day: int = 3000,
        summary_max_chars: int = 300,
        extract_max_new: int = 3,
        current_max_chars: int = 200,
        enabled: bool = True,
        commitment_enabled: bool = True,
        on_commitments_done: CommitmentOutcomeFn | None = None,
        events_temperature: float = 0.1,
        events_thinking: bool = False,
        commitment_temperature: float = 0.1,
        commitment_thinking: bool = False,
        style_managed: bool = False,
        complete: CompleteFn | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.events = events
        self.commitments = commitments
        self.retriever = retriever
        self.trace = trace
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.commitment_model = commitment_model or model
        self.timeout_sec = float(timeout_sec)
        self.window_max_turns = int(window_max_turns)
        self.window_max_chars = int(window_max_chars)
        self.retry_max = max(0, int(retry_max))
        self.calls_per_day = max(0, int(calls_per_day))
        self.summary_max_chars = int(summary_max_chars)
        self.extract_max_new = max(0, int(extract_max_new))
        self.current_max_chars = int(current_max_chars)
        self.enabled = enabled
        self.commitment_enabled = bool(commitment_enabled)
        self.style_managed = bool(style_managed)
        self.on_commitments_done = on_commitments_done
        self.events_temperature = float(events_temperature)
        self.events_thinking = bool(events_thinking)
        self.commitment_temperature = float(commitment_temperature)
        self.commitment_thinking = bool(commitment_thinking)
        self._injected_complete = complete is not None
        self._complete = complete or self._http_complete
        self._clock = clock or datetime.now
        self._queue: asyncio.Queue[tuple[list[dict[str, Any]], int, tuple]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._calls = 0
        self._call_day = ""
        self._stopped = False

    def has_api(self) -> bool:
        if not self.enabled:
            return False
        if self._injected_complete:
            return True
        return api_key_ready(self.api_key)

    def enqueue(self, window: list[dict[str, Any]], *, turn_id: int = 0) -> None:
        refs = tuple(ref for row in window for ref in row.get("refs", ()))
        self._queue.put_nowait((prepare_window(window), int(turn_id or 0), refs))

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopped = False
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopped = True
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _loop(self) -> None:
        while not self._stopped:
            window, turn_id, refs = await self._queue.get()
            token = _source_refs.set(refs)
            try:
                self._check_source()
                await self.process(window, turn_id=turn_id)
            except SourceChanged:
                self._notify_commitments(turn_id, False, "source_changed")
            except Exception:
                self._notify_commitments(turn_id, False, "extract_failed")
                logger.exception("memory_v2 extract failed")
            finally:
                _source_refs.reset(token)
                self._queue.task_done()

    def _notify_commitments(self, turn_id: int, ok: bool, reason: str = "") -> None:
        if not turn_id or self.on_commitments_done is None:
            return
        try:
            self.on_commitments_done(turn_id, bool(ok), reason)
        except Exception:
            logger.exception("memory_v2 commitment schedule notify failed turn=%s", turn_id)

    async def _extract_commitments_layer(
        self,
        transcript: str,
        now: datetime,
        turn_id: int,
    ) -> None:
        try:
            await self._run_layer(
                "commitments", lambda: self._extract_commitments(transcript, now)
            )
        except Exception:
            self._notify_commitments(turn_id, False, "extract_failed")
            raise
        self._notify_commitments(turn_id, True)

    async def process(
        self,
        window: list[dict[str, Any]],
        *,
        turn_id: int = 0,
    ) -> None:
        rows = _trim(
            prepare_window(window),
            max_turns=self.window_max_turns,
            max_chars=self.window_max_chars,
        )
        if not rows:
            self._notify_commitments(turn_id, False, "empty_window")
            return
        if not self.has_api():
            logger.warning(
                "memory_v2 extract disabled: no API key; nothing was written"
            )
            self.trace.write({"kind": "extract", "skipped": "no_api_key"})
            self._notify_commitments(turn_id, False, "no_api_key")
            return
        transcript = _format_window(rows)
        now = self._clock()
        names = ["events"]
        tasks: list[Awaitable[None]] = [
            self._run_layer("events", lambda: self._extract_events(transcript, now))
        ]
        if self.commitment_enabled:
            names.append("commitments")
            tasks.append(self._extract_commitments_layer(transcript, now, turn_id))
        else:
            self._notify_commitments(turn_id, False, "disabled")
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for name, result in zip(names, results):
            if isinstance(result, Exception):
                logger.warning("memory_v2 %s extract failed: %s", name, result)

    async def _run_layer(self, name: str, factory: Callable[[], Awaitable[None]]) -> None:
        attempts = self.retry_max + 1
        last: Exception | None = None
        for _ in range(attempts):
            try:
                self._check_source()
                await factory()
                return
            except SourceChanged:
                raise
            except Exception as exc:
                last = exc
                logger.info("memory_v2 %s extract retry: %s", name, exc)
        if last is not None:
            raise last

    async def _extract_events(self, transcript: str, now: datetime) -> None:
        parsed = await self._call(
            self.model,
            event_system(self.style_managed),
            transcript,
            now,
            purpose=LlmPurpose.MEMORY_EVENT,
            temperature=self.events_temperature,
            thinking=self.events_thinking,
        )
        self._check_source()
        raw_events = parsed.get("events") or []
        if not isinstance(raw_events, list):
            return
        moment = now.timestamp()
        for item in raw_events:
            if not isinstance(item, dict):
                continue
            occurred = parse_timestamp(item.get("occurred_at"), now=now)
            if occurred is None:
                self.trace.write({"kind": "extract_drop", "layer": "events", "reason": "time"})
                continue
            if occurred > moment + 60:
                self.trace.write(
                    {"kind": "extract_drop", "layer": "events", "reason": "not_yet"}
                )
                continue
            summary = str(item.get("summary") or "").strip()
            if not summary:
                continue
            summary, cut = truncate_at_sentence(summary, self.summary_max_chars)
            if not summary:
                continue
            importance, clamped = clamp_importance(item.get("importance", 5))
            if cut or clamped:
                self.trace.write(
                    {
                        "kind": "extract_fix",
                        "layer": "events",
                        "truncated": cut,
                        "importance_clamped": clamped,
                    }
                )
            event = self.events.append(
                summary=summary,
                occurred_at=occurred,
                importance=importance,
                source_turn=str(item.get("source_turn") or ""),
                recorded_at=moment,
            )
            self.retriever.add_vector(event.id, event.summary)

    async def _extract_commitments(self, transcript: str, now: datetime) -> None:
        existing = self.commitments.active_whats()
        user = transcript
        if existing:
            user += "\n\n【已有承诺】\n" + "\n".join(f"- {line}" for line in existing)
        else:
            user += "\n\n【已有承诺】\n（无）"
        parsed = await self._call(
            self.commitment_model,
            commitment_system(self.style_managed),
            user,
            now,
            purpose=LlmPurpose.MEMORY_COMMITMENT,
            temperature=self.commitment_temperature,
            thinking=self.commitment_thinking,
        )
        self._check_source()
        if not isinstance(parsed, dict):
            raise ValueError("memory_v2 commitment response must be a JSON object")
        raw_items = parsed.get("commitments")
        if not isinstance(raw_items, list):
            raise ValueError(
                "memory_v2 commitment response must contain a commitments list"
            )
        known = {_norm(line) for line in existing}
        added = 0
        for item in raw_items:
            if added >= self.extract_max_new:
                self.trace.write(
                    {"kind": "extract_drop", "layer": "commitments", "reason": "max_new"}
                )
                break
            if not isinstance(item, dict):
                continue
            what = str(item.get("what") or "").strip()
            current = str(item.get("current") or "").strip()
            if not what or has_ephemeral_time(what):
                self.trace.write(
                    {"kind": "extract_drop", "layer": "commitments", "reason": "what"}
                )
                continue
            if _norm(what) in known:
                self.trace.write(
                    {"kind": "extract_drop", "layer": "commitments", "reason": "duplicate"}
                )
                continue
            if not current:
                self.trace.write(
                    {"kind": "extract_drop", "layer": "commitments", "reason": "current"}
                )
                continue
            current, cut = truncate_at_sentence(current, self.current_max_chars)
            if cut:
                self.trace.write(
                    {"kind": "extract_fix", "layer": "commitments", "truncated": True}
                )
            self.commitments.insert(
                what=what,
                current=current,
                created_at=now.timestamp(),
            )
            known.add(_norm(what))
            added += 1

    async def _call(
        self,
        model: str,
        system: str,
        transcript: str,
        now: datetime,
        *,
        purpose: LlmPurpose,
        temperature: float,
        thinking: bool,
    ) -> dict[str, Any]:
        self._note_call(now)
        user = f"{format_extract_now(now)}\n\n【对话片段】\n{transcript}"
        if self._injected_complete:
            return await self._complete(model, system, user, self.timeout_sec)
        return await self._http_complete(
            model,
            system,
            user,
            self.timeout_sec,
            purpose=purpose,
            temperature=temperature,
            thinking=thinking,
        )

    def _note_call(self, now: datetime) -> None:
        day = now.date().isoformat()
        if day != self._call_day:
            self._call_day = day
            self._calls = 0
        if self._calls >= self.calls_per_day:
            raise RuntimeError("memory_v2 extract daily call limit")
        self._calls += 1

    async def _http_complete(
        self,
        model: str,
        system: str,
        user: str,
        timeout: float,
        *,
        purpose: LlmPurpose = LlmPurpose.MEMORY_EVENT,
        temperature: float = 0.1,
        thinking: bool = False,
    ) -> dict[str, Any]:
        url = self.base_url.rstrip("/") + "/chat/completions"
        payload = build_chat_payload(
            model=model,
            system=system,
            user=user,
            temperature=temperature,
            thinking=thinking,
        )
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        extra = request_log_extra(payload)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                data = response.json()
            message = data["choices"][0]["message"] or {}
        except Exception as exc:
            log_llm_exchange(
                purpose,
                prompt=payload["messages"],
                response=None,
                model=model,
                error=exc,
                extra=extra,
            )
            raise

        raw_content = message.get("content")
        content = str(raw_content or "{}")
        reasoning = message.get("reasoning_content") or ""
        log_llm_exchange(
            purpose,
            prompt=payload["messages"],
            response=str(raw_content or ""),
            reasoning=reasoning if str(reasoning).strip() else None,
            model=model,
            extra=extra,
        )
        return loads_json_object(content)


def _norm(text: str) -> str:
    return "".join((text or "").split())
