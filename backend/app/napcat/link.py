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

"""One live Napcat socket. Outbound draft items are serialized and spaced."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import WebSocket

from ..draft import DraftItem, stored_content
from ..conversation import ConversationManager, DialogueRound
from ..style.service import StyleService
from ..emoji_catalog import lookup_emoji
from .protocol import build_send_mface, build_send_private

logger = logging.getLogger(__name__)

# Wait band before a QQ sticker, in seconds.
EMOJI_GAP_RANGE_SEC = (1.0, 2.5)


@dataclass(frozen=True)
class SendOutcome:
    """What an item stream managed to put on the wire."""

    sent: tuple[DraftItem, ...]
    remainder: tuple[DraftItem, ...]
    completed: bool
    interrupted: bool = False


@dataclass(frozen=True)
class SegmentRecorder:
    history: ConversationManager
    turn: DialogueRound
    session_id: str
    changes: int
    style: StyleService | None = None
    style_guard: str = ""

    def active(self):
        return self.turn.epoch == self.history.epoch and self.changes == self.history.changes

    async def ready(self):
        if self.style_guard and (not self.style or not await self.style.valid(self.style_guard)):
            return False
        return self.active()

    async def record(self, item):
        return await self.history.record(self.turn, self.session_id, "assistant",
                                         stored_content([item], method="message"), method="message")


def clause_gap_sec(next_text: str) -> float:
    """Seconds to wait before the next clause, from its character count."""
    n = len(next_text or "")
    if n <= 0:
        return 0.0
    return round(random.uniform(0.1 * n, 0.5 * n), 2)


def sticker_gap_sec() -> float:
    """Seconds to wait before a QQ sticker, from the configured band."""
    return round(random.uniform(*EMOJI_GAP_RANGE_SEC), 2)


def _deliverable_items(items: list[DraftItem]) -> list[DraftItem]:
    """Text items keep their words; emotion items must be known stickers."""
    out: list[DraftItem] = []
    for item in items:
        if item.kind == "text":
            if item.value.strip():
                out.append(DraftItem("text", item.value.strip()))
        elif lookup_emoji(item.value) is not None:
            out.append(item)
        else:
            logger.info(
                "qq emotion skipped reason=unknown_emoji_id value=%s", item.value
            )
    return out


def _sticker_frame(user_qq_id: str, emoji: object) -> dict | None:
    package = getattr(emoji, "package_id_value", None)
    emoji_id = str(getattr(emoji, "emoji_id", "") or "").strip()
    key = str(getattr(emoji, "key", "") or "").strip()
    summary = str(getattr(emoji, "summary", "") or "").strip()
    if not callable(package) or not emoji_id or not key or not summary:
        return None
    return build_send_mface(
        user_qq_id,
        emoji_package_id=package(),
        emoji_id=emoji_id,
        key=key,
        summary=summary,
    )


class NapcatLink:
    def __init__(self, user_qq_id: str, *, gap_sec: float | None = None) -> None:
        """gap_sec=0 disables waits (tests). Any other value enables dynamic gaps."""
        self.user_qq_id = str(user_qq_id or "").strip()
        self._gaps_enabled = gap_sec is None or float(gap_sec) > 0
        self._ws: WebSocket | None = None
        self._send_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._receipts = {}

    @property
    def connected(self) -> bool:
        return self._ws is not None and bool(self.user_qq_id)

    async def bind(self, websocket: WebSocket) -> None:
        old = self._ws
        self._ws = websocket
        if old is not None and old is not websocket:
            self._fail_pending()
            try:
                await old.close()
            except Exception:
                logger.info("napcat replaced an older socket")

    def unbind(self, websocket: WebSocket) -> None:
        if self._ws is websocket:
            self._ws = None
            self._fail_pending()

    def complete_echo(self, frame: dict[str, Any]) -> None:
        echo = str(frame.get("echo") or "")
        fut = self._pending.get(echo)
        if fut is None or fut.done():
            return
        fut.set_result(frame)

    async def receive_echo(self, frame):
        self.complete_echo(frame)
        receipt = self._receipts.pop(str(frame.get("echo")), None)
        data = frame.get("data")
        if receipt and isinstance(data, dict) and data.get("message_id") is not None:
            history, saved = receipt
            seq = await asyncio.shield(saved)
            if seq:
                await history.attach_message_id(seq, str(data["message_id"]))

    def _fail_pending(self) -> None:
        self._receipts.clear()
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_result({})

    async def get_file(
        self,
        file_id: str = "",
        *,
        file: str = "",
        timeout: float = 20.0,
    ) -> dict[str, Any] | None:
        """Ask Napcat for one file and wait for the matching echo."""
        params: dict[str, str] = {}
        if str(file_id or "").strip():
            params["file_id"] = str(file_id).strip()
        elif str(file or "").strip():
            params["file"] = str(file).strip()
        else:
            return None
        ws = self._ws
        if ws is None:
            return None
        echo = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[echo] = fut
        frame = {"action": "get_file", "params": params, "echo": echo}
        async with self._send_lock:
            if not await self._send_frame(ws, frame):
                self._pending.pop(echo, None)
                return None
        try:
            result = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            logger.info("napcat get_file timeout")
            return None
        finally:
            self._pending.pop(echo, None)
        if not result:
            return None
        return result

    async def _wait_gap(self, seconds: float, interrupt: asyncio.Event | None) -> bool:
        """True when the gap elapsed. False when interrupt is set."""
        if interrupt is not None and interrupt.is_set():
            return False
        if seconds <= 0:
            return True
        if interrupt is None:
            await asyncio.sleep(seconds)
            return True
        try:
            await asyncio.wait_for(interrupt.wait(), seconds)
        except asyncio.TimeoutError:
            return True
        return False

    async def send_items(
        self,
        items: list[DraftItem],
        *,
        interrupt: asyncio.Event | None = None,
        recorder: SegmentRecorder | None = None,
    ) -> SendOutcome:
        """Send draft items in order. A raised interrupt keeps the unsent tail."""
        queue = _deliverable_items(items)
        if not queue or not self.user_qq_id:
            return SendOutcome((), tuple(queue), False, False)
        sent: list[DraftItem] = []
        async with self._send_lock:
            ws = self._ws
            if ws is None:
                return SendOutcome((), tuple(queue), False, False)

            def _stop(index: int, *, interrupted: bool) -> SendOutcome:
                return SendOutcome(
                    tuple(sent),
                    tuple(queue[index:]),
                    False,
                    interrupted,
                )

            for index, item in enumerate(queue):
                if interrupt is not None and interrupt.is_set():
                    return _stop(index, interrupted=True)
                if index and self._gaps_enabled:
                    gap = (
                        sticker_gap_sec()
                        if item.kind == "emotion"
                        else clause_gap_sec(item.value)
                    )
                    if not await self._wait_gap(gap, interrupt):
                        return _stop(index, interrupted=True)
                if item.kind == "emotion":
                    sticker = lookup_emoji(item.value)
                    if sticker is None:
                        continue
                    frame = _sticker_frame(self.user_qq_id, sticker)
                    if frame is None:
                        logger.info(
                            "qq emotion undelivered reason=incomplete_sticker value=%s",
                            item.value,
                        )
                        continue
                else:
                    frame = build_send_private(self.user_qq_id, item.value)
                if recorder and not await recorder.ready():
                    return _stop(index, interrupted=True)
                if interrupt and interrupt.is_set():
                    return _stop(index, interrupted=True)
                saved = None
                if recorder:
                    saved = asyncio.get_running_loop().create_future()
                    echo = frame["echo"]
                    self._receipts[echo] = (recorder.history, saved)
                    asyncio.get_running_loop().call_later(60, self._receipts.pop, echo, None)
                seq = None
                try:
                    if not await self._send_frame(ws, frame):
                        return _stop(index, interrupted=False)
                    sent.append(item)
                    if recorder:
                        try:
                            seq = await recorder.record(item)
                        except Exception:
                            logger.exception('QQ 已发送但持久化失败，停止后续分段。轮次=%s',recorder.turn.id)
                            return _stop(index+1,interrupted=False)
                finally:
                    if saved is not None and not saved.done():
                        saved.set_result(seq)
            return SendOutcome(tuple(sent), (), True, False)

    async def _send_frame(self, ws: WebSocket, frame: dict) -> bool:
        if self._ws is not ws:
            logger.info("napcat send aborted reason=socket_replaced")
            return False
        try:
            await ws.send_text(json.dumps(frame, ensure_ascii=False))
        except Exception:
            logger.exception("napcat send failed")
            self.unbind(ws)
            return False
        return True
