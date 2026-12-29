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

"""只生成 D 和 E，使用 C 归档的场景、时间、人设和请求参数。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from eval_planner_rule23 import REPORT, RULE, collect_variants

SOURCE = REPORT / "evidence.zip"
DEST = REPORT.parent / "planner_de"
TITLE = "# 最终输出 (Final Ouptut)\n\n"
EN_STEPS = "## Thinking Mode Instructions\n"
ZH = """## 输出格式

你必须输出一个**合法的** JSON 对象，并且符合下方给出的 schema/示例。

JSON：{"draft": [{"text": "..."}, ...], "method": "direct" | "message"}

## 思考模式指令

1. 在 reasoning_content 中逐步思考。
2. **请在 reasoning_content 的最末尾、推理结束之前，写出完整且最终的 JSON 对象。** 这个 JSON 必须完全成型、合法，并且可以直接使用。不要将生成 JSON 推迟到最终答案阶段。
3. 在最终的 content 中，**直接输出你在推理末尾生成的完全相同的 JSON 对象**。不要改写或重新生成它，也不要用 Markdown 代码围栏把它包起来。不要在 content 中的 JSON 前后添加任何解释性文字。
4. 在输出 JSON 文本之前，先检查草稿是否满足上述全部要求。重点确保草稿不会重复最近已经说过的内容、不会捏造事实、会使用自然语言、会避免奉承，并能以自然的方式回应情绪。

## 约束

- reasoning_content 末尾的 JSON 与 content 中的 JSON 必须在**结构和值上完全一致**。
- 只输出 JSON schema 中列出的键；不要添加额外字段。
- 在最终的 content 中，只能输出合法的 JSON，不要输出任何其他内容。
- 最终的 content 字段必须包含该 JSON。content 为空不可接受。如果你即将以空的 content 结束，请将推理末尾的 JSON 复制到 content 中。
"""


def archived(name: str = "run.json") -> dict:
    with ZipFile(SOURCE) as archive:
        return json.loads(archive.read(name))


def prompts(c: str) -> dict:
    # D 仅调换末尾英文两行；E 按原文保留「3 复制、4 检查」。
    prefix, output = c.split(TITLE)
    header, body = output.split(EN_STEPS)
    first, second, copy, check, rest = body.split("\n", 4)
    if (not prefix.endswith(RULE + "\n\n") or not copy.startswith("3. In your final content,")
            or not check.startswith("4. Before outputting the JSON text,")):
        raise ValueError("归档的 C 版与预期不一致")
    d_steps = "\n".join((first, second, "3. " + check[3:], "4. " + copy[3:], rest))
    return {"D": prefix + TITLE + header + EN_STEPS + d_steps, "E": prefix + TITLE + ZH}


def build_spec(concurrency: int) -> dict:
    old = archived()
    source = old["manifest"]
    if (source["stage"] != "恋人" or source["knowledge"] or source["memory"] or source["renderer_enabled"]
            or len(old["records"]) != 660 or len(source["cases"]) != 660):
        raise ValueError("需要完整的恋人、无检索 C 版实验")
    cases = []
    for case in source["cases"]:
        if old["records"][case["id"] + "-C"]["variant"] != "C":
            raise ValueError("历史样本标签错误")
        # 同一场景在两通道互换先后，按轮次交替。旧题则按编号交替。
        index = int(case["scene"][1:]) + case["repeat"]
        if case["scene"].startswith("N") and case["method"] == "message":
            index += 1
        cases.append({**case, "order": "DE" if index % 2 == 0 else "ED"})
    return {**source, "system": prompts(source["system"]["C"]), "cases": cases,
            "concurrency": concurrency, "baseline_sha256": hashlib.sha256(SOURCE.read_bytes()).hexdigest()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--concurrency", type=int, default=14, choices=range(1, 25))
    args = parser.parse_args()
    asyncio.run(collect_variants(args.out, build_spec(args.concurrency)))
