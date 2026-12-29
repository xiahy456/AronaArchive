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

"""离线验证 C 的单条差异、历史复用、检查顺序和换位归因。"""

from __future__ import annotations

import json
from zipfile import ZipFile

from analyze_planner_rule23 import compare, measurements, order_features
from eval_planner_rule23 import REPORT, RULE, baseline, build_spec
from judge_planner_rule23 import blind_keys, oral_jobs, prepare


def main() -> None:
    old = baseline()
    spec = build_spec(old, 14)
    assert set(spec["system"]) == {"C"}
    old_lines = old["manifest"]["system"]["A"].splitlines(keepends=True)
    lines = spec["system"]["C"].splitlines(keepends=True)
    assert len(old_lines) == len(lines)
    assert [line for line, prior in zip(lines, old_lines) if line != prior] == [RULE + "\n"]
    assert "response" in RULE and "responce" not in RULE
    assert spec["cases"] == [dict(c, order="C") for c in old["manifest"]["cases"]]
    assert len(blind_keys()) == 100
    with ZipFile(REPORT / "evidence.zip") as archive:
        run = json.loads(archive.read("run.json"))
        jobs = oral_jobs(run, "C")
        assert jobs == json.loads(archive.read("oral.json"))["tasks"]
        assert all(key.endswith("-C") for key in jobs)
        pairs = prepare(run)
        historical = baseline("judge.json")["pairs"]
        assert all(pairs[k]["replies"][v] == historical[k]["replies"][v] for k in pairs for v in "AB")
    obj = json.dumps({"draft": [{"text": "检查"}], "method": "message"}, ensure_ascii=False)
    assert not any(order_features(obj).values())
    assert all(order_features("自检" + obj + obj + "检查").values())
    case = {"method": "message"}
    rec = {"id": "01", "variant": "C", "reasoning_content": obj + "自检", "content": obj, "latency_sec": 0}
    checks = measurements(rec, case, spec["emotions"])
    assert checks["copy_after_check_marker"] and not checks["exact_at_end"]
    checks = measurements(dict(rec, content=obj.replace("检查", "改写")), case, spec["emotions"])
    assert checks["changed_text"] and not checks["changed_emotion"] and not checks["same_literal"]
    row = {v: {"empty": False} for v in "ABC"}
    row["replies"] = dict(A="甲", B="乙", C="丙")
    for other in "AB":
        votes = {other + "C": dict(quality="L", natural="R"), "C" + other: dict(quality="R", natural="L")}
        result = compare(row, votes, other)
        assert result["quality"] == other and result["natural"] == "C" and result["quality_avg"] == -1
    print("第 23 条差异、仅生成 C、历史复用、自检位置与换位评审验证通过")


if __name__ == "__main__":
    main()
