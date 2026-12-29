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

"""离线检查配对样例、原始字段和推理中 JSON 的识别，不调用 API。"""

from __future__ import annotations

import json
import re
from collections import Counter

from analyze_planner_reasoning import inspect_record
from eval_planner_reasoning import PlannerClient, manifest
from app.config import PlannerConfig
from app.planner.prompts import select_planner_system


def main() -> None:
    spec = manifest(PlannerClient(PlannerConfig(thinking=True), renderer_enabled=False), 4)
    assert spec["stage"] == "恋人" and not spec["memory"] and not spec["knowledge"]
    a, b = spec["system"]["A"], spec["system"]["B"]
    assert a == select_planner_system(renderer_enabled=False, stage="恋人")
    assert a.split("# 硬性约束")[0] == b.split("# 最终输出")[0]
    a_constraints = a.split("# 硬性约束", 1)[1].split("\n# 最终输出", 1)[0]
    b_constraints = b.split("# 硬性约束", 1)[1]
    a_numbers = re.findall(r"(?m)^(\d+)\. ", a_constraints)
    b_numbers = re.findall(r"(?m)^(\d+)\. ", b_constraints)
    assert a_numbers[:-1] == b_numbers[:-1] and a_numbers[-1] == b_numbers[-1]
    a_last = list(re.finditer(r"(?m)^(\d+)\. ", a_constraints))[-1]
    b_last = list(re.finditer(r"(?m)^(\d+)\. ", b_constraints))[-1]
    assert a_constraints[: a_last.start()].rstrip() == b_constraints[: b_last.start()].rstrip()
    assert "## Thinking Mode Instructions" not in b and "在 responce 中原样复制" in b
    counts = Counter((c["method"], c["order"]) for c in spec["cases"])
    assert len(counts) == 4 and set(counts.values()) == {5}
    for c in spec["cases"]:
        assert "【长期记忆】\n（无）" in c["user"] and "【基沃托斯世界观下的相关知识】\n（无）" in c["user"]
        assert c["input"] in c["user"] and c["expect"] not in c["user"]

    def score(reasoning, content, method="message", silence=False):
        record = {"id": "00", "variant": "A", "latency_sec": 0,
                  "reasoning_content": reasoning, "content": content}
        return inspect_record(record, {"method": method, "silence": silence}, spec["emotions"])

    msg = '{"draft":[{"text":"带有 } 和 [ 的句子"}],"method":"message"}'
    empty = '{"draft":[],"method":"message"}'
    hit = score("先写 " + empty + " 改为 " + msg + "\n", msg)
    assert hit["exact_at_end"] and hit["checks_ok"] and hit["all_texts_in_order"]
    after = score(msg + "。", msg)
    assert after["same_literal"] and not after["json_at_end"]
    diff = score(msg, json.dumps(json.loads(msg)))
    assert diff["same_values"] and not diff["same_literal"]
    assert not score(msg + " 重新考虑 " + empty, msg)["same_values"]
    part = score('draft: [{"text":"带有 } 和 [ 的句子"}]', msg)
    assert part["array_only_match"] and not part["full_json"]
    assert not score('{"text":"你好"}', msg)["full_json"]
    assert score(None, empty, silence=True)["checks_ok"]
    assert not score(None, empty)["checks_ok"]
    assert not score("", None, silence=True)["json_object"]
    assert not score("", "```" + msg + "```")["json_object"]
    assert not score("", '{"draft":[],"draft":[],"method":"message"}')["json_object"]
    assert score("", '{"draft":[{"text":"你好","emotion":"shy"}],"method":"message"}')["issues"] == ["schema", "emotion"]
    assert score("", msg.replace("message", "direct"), "direct")["issues"] == ["direct_first_emotion"]
    print("Planner 配对样例和离线指标检查通过")


if __name__ == "__main__":
    main()
