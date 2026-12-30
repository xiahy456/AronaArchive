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

"""停服后手动迁移旧对话。三个模式均不修改用户配置。"""

from __future__ import annotations

import argparse
import os
import sys
from contextlib import ExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if os.name == "nt" and (ROOT / "python/Library/bin").is_dir():
    _dll = os.add_dll_directory(str(ROOT / "python/Library/bin"))

import sqlite3
from app.config import load_config
from app.dialogue_lifecycle import exclusive, require_stopped
from app.dialogue_migration import migrate, protected_source


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true")
    group.add_argument("--verify-only", action="store_true")
    parser.add_argument("--source")
    parser.add_argument("--target")
    args = parser.parse_args(argv)
    try:
        config = load_config()
    except Exception:
        print("配置无法解析，请检查后端配置文件和 conversation 段", file=sys.stderr)
        return 2
    try:
        source, target = config.dialogue_paths(args.source, args.target)
        print(f"源文件：{source}\n目标库：{target}")
        with ExitStack() as stack:
            for path in sorted([source, target]):
                stack.enter_context(exclusive(path))
            require_stopped(config)
            raw = stack.enter_context(protected_source(source))
            migrate(source, target, raw, config.conversation, dry=args.dry_run, verify_only=args.verify_only)
    except (OSError, sqlite3.Error, ValueError, TypeError, EOFError) as exc:
        print(f"迁移停止：{exc}。请保持停服，核对路径和备份。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
