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

"""单独调用只读 GGUF，核对实际 Renderer 输入和生成。"""

from __future__ import annotations

import os
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import load_config
from app.conversation import ConversationManager
from app.model_loader import ModelLoader
from app.prompt import build_renderer_messages


def main():
    dest = Path(os.environ["ARONA_CHECK_DIR"])
    cfg = load_config()
    cfg.model.enabled = True
    cfg.model.n_gpu_layers = 0
    cfg.model.gguf_path = str((ROOT / cfg.model.gguf_path).resolve())
    model = ModelLoader()
    model.load(cfg)
    with closing(ConversationManager(persist_path=dest / "dialogue.db")) as history:
        history.append("s", "user", "清空前的测试短语")
        for i in range(2):
            if i:
                history.clear()
            messages = build_renderer_messages(
                cfg, draft="老师，恭喜你拿到一等奖！", history=history.get_history()
            )
            assert "清空前的测试短语" not in str(messages)
            result = model.generate(messages)
            assert result and "清空前的测试短语" not in result
            print(Path(cfg.model.gguf_path).name, "清空后" if i else "清空前", result)


if __name__ == "__main__":
    main()
