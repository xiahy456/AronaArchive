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

"""离线检查 D/E 变体、版本次序、评审归因和中英文自检标记。"""

from __future__ import annotations

import json
from collections import Counter

from analyze_planner_de import batch_ids, measure, rule
from eval_planner_de import TITLE, archived, build_spec
from judge_planner_de import MATCHES, ORDERS, blind_keys


def main() -> None:
    phases = batch_ids({t: {"started_at": "2026-12-29T" + t + ":00+08:00"}
                        for t in ("17:12", "16:36", "22:08", "16:45", "17:15")})
    assert list(phases.values()) == ["batch_1", "batch_1", "batch_2", "batch_2", "batch_3"]
    spec = build_spec(14)
    prior = archived()["manifest"]
    c = prior["system"]["C"]
    d, e = spec["system"]["D"], spec["system"]["E"]
    assert len({p.split(TITLE)[0] for p in (c, d, e)}) == 1
    lines = c.splitlines(keepends=True)
    indices = [i for i, (a, b) in enumerate(zip(lines, d.splitlines(keepends=True))) if a != b]
    assert indices == [129, 130]
    lines[129], lines[130] = "3. " + lines[130][3:], "4. " + lines[129][3:]
    assert d == "".join(lines)
    assert d.index("3. Before outputting") < d.index("4. In your final content")
    assert e.index("3. 在最终的 content") < e.index("4. 在输出 JSON 文本之前")
    assert all(a["user"] == b["user"] for a, b in zip(spec["cases"], prior["cases"]))
    assert set(spec["system"]) == set("DE")
    assert Counter(c["order"] for c in spec["cases"]) == {"DE": 330, "ED": 330}
    counts = Counter((c["repeat"], c["method"], c["order"]) for c in spec["cases"] if c["scene"][0] == "N")
    assert len(counts) == 12 and set(counts.values()) == {50}
    assert Counter(order for _, order in blind_keys().values()) == {"DE": 50, "ED": 50}
    assert len(set(ORDERS)) == 6
    row = {v: {"empty": False} for v in "CDE"}
    row["replies"] = {"C": "甲", "D": "乙", "E": "丙"}
    for a, b in MATCHES:
        votes = {a+b: dict(quality="R", natural="L"), b+a: dict(quality="L", natural="R")}
        verdict = rule.compare(row, votes, a, b)
        assert verdict["quality"] == b and verdict["natural"] == a and verdict["quality_avg"] == 1
    msg = json.dumps(dict(draft=[dict(text="检查")], method="message"), ensure_ascii=False)
    record = dict(id="test", variant="E", latency_sec=0, content=msg)
    def score(trace: str) -> dict:
        return measure(dict(record, reasoning_content=trace), {"method": "message"}, spec["emotions"])
    assert not score(msg)["after_broad"]
    assert score(msg + " check passed")["copy_after_broad"]
    assert not score(msg + " check passed")["copy_after_check_marker"]
    assert score(msg + " 自检 " + msg)["check_then_final_copy"]
    assert not score(msg + " 自检")["exact_at_end"]
    print("变体、同批顺序、归档复用、换位盲评与 JSON 位置检查通过")


if __name__ == "__main__":
    main()
