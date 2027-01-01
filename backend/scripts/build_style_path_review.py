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

"""离线导出第四阶段人工对照：A = Planner，B = Thought。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from merge_style_long_term_compare import CONDITIONS, load_matrix, source_dir
from style_learning_paths import ensure_stage_path


DELIVERY = {
    "delivered": "已送达",
    "no_urge": "Thought 未决定开口",
    "planner_declined": "Planner 决定不发送",
    "planner_failed": "Planner 调用或解析失败",
    "thought_failed": "Thought 调用或解析失败",
    "thought_skipped": "未完成 Thought 调用",
    "undelivered": "未送达，需检查开口或发送链路",
}


def _literal(text: str) -> str:
    """按原文显示多行模型字段，不把它们解析成 Markdown 标记。"""
    return "\n".join("    " + line if line else "" for line in text.split("\n"))


def _draft_text(draft) -> str:
    if isinstance(draft, str):
        return draft
    if not isinstance(draft, list):
        return ""
    parts = []
    for item in draft:
        text = item.get("text") if isinstance(item, dict) else item
        if isinstance(text, str) and text:
            parts.append(text)
    return "\n".join(parts)


def render_group(number, case, planner, thought, style):
    draft = "（未取得 draft）"
    if planner["output"] is not None:
        draft = _draft_text(planner["output"]["draft"]) or "（draft 无文本）"
    output = thought["output"] or {}
    thought_text = output.get("thought")
    if thought_text is None:
        thought_text = "（未取得有效 thought 字段）"
    speak = output.get("speak")
    speak_text = json.dumps(speak) if type(speak) is bool else "未取得有效布尔值"
    prior = thought["prior_reply"]
    return "\n".join((
        f"## 第 {number} 组 · {case['topic']} · {case['id']}",
        "",
        f"模型当前时间：`{case['now']}` · 关系：{planner['stage']} · 来讯通道：`{case['method']}`",
        "",
        f"Style 条件：{style} · 第 {planner['repeat'] + 1} 次回放",
        "",
        "老师原话：",
        "",
        _literal(case["question"]),
        "",
        "### A · Planner",
        "",
        f"老师来讯时间：`{planner['sent_at']}` · 送达状态：{DELIVERY[planner['delivery_status']]}",
        "",
        "`draft` 文本（按原顺序）：",
        "",
        _literal(draft),
        "",
        "**A 评语：**",
        "",
        "### B · Thought",
        "",
        f"老师来讯时间：`{thought['sent_at']}` · 送达状态：{DELIVERY[thought['delivery_status']]}",
        "",
        f"已看见的上一句回复（`{prior['at']}`，合成上下文）：",
        "",
        _literal(prior["text"]),
        "",
        f"`speak`：`{speak_text}`",
        "",
        "`thought` 文本：",
        "",
        _literal(thought_text or "（空文本）"),
        "",
        "**B 评语：**",
        "",
    ))


def build(run_id: str, output: Path, *, all_repeats: bool = False) -> int:
    source = ensure_stage_path(source_dir(run_id), "04")
    output = ensure_stage_path(output, "04")
    cases, rows, summary = load_matrix(source)
    repeats = summary["repeats"] if all_repeats else 1
    groups = len(cases) * len(CONDITIONS) * repeats
    lines = [
        "# Planner 与 Thought 人工对照",
        "",
        f"来源：`{run_id}`。{len(cases)} 道题、{groups} 组，"
        + ("包含全部回放。" if all_repeats else "每道题、每个 Style 条件固定展示首次回放。"),
        "",
        "- **A = Planner**：老师来讯时的即时回复。检查 `draft` 是否自然、贴合关系和来讯意图。",
        "- **B = Thought**：已回复后的独立思考。检查 `thought` 是否贴合上下文，"
        "以及 `speak` 的开口决定是否合理。`speak` 是模型的意图，送达状态单独记录。",
        "- 可直接填写各组的 A / B 评语，分别按两条路径的职责评价。",
        "",
    ]
    number = 0
    for case in cases:
        case_id = case["id"]
        learned = summary["learned"][case_id]["contents"]
        for condition in CONDITIONS:
            style = "无习惯"
            if condition == "C":
                style = "学习后（有已发布习惯）" if learned else "学习后（本题无已发布习惯）"
            for repeat in range(repeats):
                planner = rows[case_id, repeat, condition, "planner"]
                thought = rows[case_id, repeat, condition, "thought"]
                number += 1
                lines.append(render_group(number, case, planner, thought, style))
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf8") as handle:
        handle.write("\n".join(lines) + "\n")
    return groups


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-run-id", required=True, help="第四阶段远端回放或合并运行编号")
    parser.add_argument("--output", type=Path, help="第四阶段隔离目录内的新 Markdown 文件路径")
    parser.add_argument("--all-repeats", action="store_true", help="展示所有重复；默认每题每条件展示首次回放")
    args = parser.parse_args()
    try:
        output = args.output or source_dir(args.source_run_id).parents[1] / "review" / "review.md"
        groups = build(args.source_run_id, output, all_repeats=args.all_repeats)
    except (ValueError, FileExistsError) as exc:
        parser.error(str(exc))
    print(f"已生成 {groups} 组人工对照：{output.resolve()}")


if __name__ == "__main__":
    main()
