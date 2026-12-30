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

"""Turn a parsed urge into one thought impulse. Does not speak."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..impulse import offer_impulse
from ..policy import SIMMER_SEC
from ..state import Impulse
from .schema import THOUGHT_HISTORY_PREFIX, InnerThought


def maybe_offer_thought(
    engine: Any,
    parsed: InnerThought,
    *,
    now: datetime,
    motive_pending: bool = False,
    hold_speech: bool = False,
    style_guard: str = "",
) -> bool:
    """Enqueue speech when she decided to say it. A pending motive or a fresh line yields."""
    about = (parsed.about or "").strip()
    if hold_speech or motive_pending or not parsed.speak or not about:
        return False
    created = now.replace(microsecond=0) - timedelta(seconds=SIMMER_SEC)
    impulse = Impulse(
        kind="thought",
        created_at=created,
        hint=about,
        instruction="",
        history_marker=f"{THOUGHT_HISTORY_PREFIX}{about}",
        allow_speak=True,
        from_thought=True,
        style_guard=style_guard,
    )
    return offer_impulse(engine, impulse)
