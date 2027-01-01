# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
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

"""Style 评测时钟：生成时采集本机时间，复核时使用原始记录。"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch


def evaluation_now() -> datetime:
    """同一批对照共用本地时间，精度与对话库一致。"""
    return datetime.now().replace(microsecond=0)


def recorded_time(case: dict, *results: dict) -> str:
    """校验题面与配对结果，旧版无时间的归档需显式提供原时钟。"""
    stamp = case.get("now")
    if all("now" not in row for row in (case, *results)):
        stamp = os.environ.get("ARONA_STYLE_LEGACY_NOW")
        if not stamp:
            raise ValueError("旧归档未保存时间，请核实原始评测记录后设置 ARONA_STYLE_LEGACY_NOW")
    elif any(row.get("now") != stamp for row in results):
        raise ValueError(f"题面和配对结果时间不一致：{case['id']}")
    if not isinstance(stamp, str) or datetime.fromisoformat(stamp).isoformat() != stamp:
        raise ValueError(f"无效的评测时间：{stamp!r}")
    return stamp


@contextmanager
def replay_clock(now: datetime):
    """隔离脚本内同步取材、模型时间和落库时间，日志和超时仍用真实时钟。

    补丁对当前进程生效；并发任务须在同一个上下文内共享时钟。
    """
    class ReplayDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    with (
        patch("app.query_time.datetime", ReplayDateTime),
        patch("app.conversation.datetime", ReplayDateTime),
        patch("app.orchestrator.datetime", ReplayDateTime),
    ):
        yield
