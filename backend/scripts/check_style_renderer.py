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

"""仅记录已有 GGUF 路径的运行情况；回复质量只使用远端评测。"""

from __future__ import annotations

import json

from style_fixtures import HABITS, ROOT, directory
from app.config import load_config
from app.model_loader import ModelLoader
from app.prompt import build_messages, build_renderer_messages
from app.style.inject import render


def main():
    path = directory()
    cfg = load_config()
    cfg.model.enabled = True
    cfg.model.n_gpu_layers = 0
    cfg.model.gguf_path = str((ROOT / cfg.model.gguf_path).resolve())
    model = ModelLoader()
    model.load(cfg)
    model.warmup()
    print("模板", model._llm.chat_format)
    cases = ("拿下！", "这次真的成功啦！", "船长，今天的船帆好漂亮呀", "老师，我在听呢", "嗯，接着说吧")
    rows = []
    for draft in cases:
        row = {"draft": draft}
        for styled in (False, True):
            messages = build_renderer_messages(cfg, draft=draft, has_style=styled)
            row["style" if styled else "base"] = model.generate(messages, cfg)
        rows.append(row)
        print(row)
    local = build_messages(
        cfg,
        user_text="我把那个难题解开了！",
        history=[],
        memories=[],
        knowledge=[],
        teacher_method="direct",
        style_block=render(HABITS),
    )
    results = {}
    generator = ROOT.parent / "models/AronaLM-Generator-V2.0/AronaLM-Generator-V2.0.Q4_K_M.gguf"
    for weight in (None, generator):
        if weight:
            if not weight.is_file():
                print("缺少 Generator 权重")
                continue
            cfg.model.gguf_path = str(weight)
            model = ModelLoader()
            model.load(cfg)
        output = [model.generate(local, cfg) for _ in range(3)]
        results[cfg.gguf_abs_path.name] = output
        print("本地回落", cfg.gguf_abs_path.name, output)
    (path / "renderer.json").write_text(
        json.dumps(dict(rows=rows, local=results), ensure_ascii=False), encoding="utf8"
    )
    try:
        model.generate(
            build_messages(
                cfg,
                user_text="长文本测试",
                history=[],
                memories=[],
                knowledge=[],
                style_block=render(["测试" * 5000]),
            ),
            cfg,
        )
    except ValueError as exc:
        assert "超限" in str(exc)
    else:
        raise AssertionError("未识别超限")
    assert all(all(values) for values in results.values())
    assert len(rows) == len(cases)


if __name__ == "__main__":
    main()
