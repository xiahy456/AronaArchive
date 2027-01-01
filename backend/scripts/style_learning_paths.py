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

"""Style 学习验收的隔离目录约束；不依赖应用或第三方库。"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEARNING_ROOT = ROOT.parent / ".temp" / "style-learning"
STAGES = ("02", "02.5", "03", "04", "05", "06")
_RUN_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def selected_stage(stage: str | None = None) -> str:
    chosen = stage or os.environ.get("ARONA_STYLE_STAGE") or "02"
    if chosen not in STAGES:
        raise ValueError("未知 Style 验收阶段")
    return chosen


def stage_base(stage: str | None = None) -> Path:
    chosen = selected_stage(stage)
    base = LEARNING_ROOT / chosen
    return _unaliased(base) if chosen == "06" else base.resolve()


def _unaliased(path: Path) -> Path:
    if not path.is_absolute():
        path = Path.cwd() / path
    if ".." in path.parts:
        path = Path(os.path.abspath(path))
    for entry in (path, *path.parents):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("拒绝目录联接、符号链接或其他路径别名")
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            raise ValueError("拒绝硬链接文件")
    if path.resolve() != path:
        raise ValueError("拒绝目录别名")
    return path


def valid_run_id(run_id: str) -> bool:
    return bool(isinstance(run_id, str) and _RUN_ID.fullmatch(run_id) and run_id not in {".", ".."})


def stage_location(run_id: str, mode: str, stage: str | None = None) -> Path:
    if not valid_run_id(run_id):
        raise ValueError("非法编号")
    chosen = selected_stage(stage)
    if not valid_run_id(mode):
        raise ValueError("非法模式")
    base = stage_base(chosen)
    if chosen in STAGES[1:] and mode in {"baseline", "renderer", "portable"}:
        path = base / run_id / "offline" / mode
    elif chosen == "02.5" and mode == "blind":
        path = base / run_id / "remote" / mode
    elif chosen in STAGES[2:] and mode in {"offline", "remote", "blind"}:
        path = base / run_id / ("offline" if mode == "offline" else "remote")
    else:
        path = base / run_id / mode
    if chosen == "06":
        _unaliased(path)
    if path.resolve() != path or not path.is_relative_to(base):
        raise ValueError("拒绝目录别名")
    return path


def ensure_stage_path(path: str | Path, stage: str | None = None) -> Path:
    chosen = selected_stage(stage)
    resolved = _unaliased(Path(path)) if chosen == "06" else Path(path).resolve()
    base = stage_base(chosen)
    if not resolved.is_relative_to(base) or resolved == base:
        raise ValueError("请使用 run_style_checks.py 的隔离目录")
    return resolved
