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

"""检查对话评测的配对、换位盲评解码与按场景重采样，全程离线。"""

from __future__ import annotations

import json
from collections import Counter

from analyze_planner_dialogue import oral_report, pair_rows, summarize
from eval_planner_dialogue import base, build_spec, read
from judge_planner_dialogue import judge_input, oral_jobs, prepare


def main() -> None:
    spec = build_spec(14)
    old = read(base.CASES.with_name("run.json"))["manifest"]
    assert spec["system"] == old["system"] and spec["stage"] == "恋人"
    assert not spec["memory"] and not spec["knowledge"]
    assert len({c["id"] for c in spec["cases"]}) == 660
    main_cases = [c for c in spec["cases"] if c["scene"].startswith("N")]
    counts = Counter((c["method"], c["order"], c["repeat"]) for c in main_cases)
    assert len(counts) == 12 and set(counts.values()) == {50}
    assert all(c["expect"] not in c["user"] for c in main_cases)
    for c in spec["cases"]:
        if c["scene"].startswith("R"):
            assert c["user"] == old["cases"][int(c["scene"][1:]) - 1]["user"]

    spec["cases"] = [next(c for c in main_cases if c["method"] == "message")]
    cid = spec["cases"][0]["id"]
    records = {}
    for v, text in zip("AB", ("第一句", "第二句")):
        content = json.dumps({"draft": [{"text": text + "。"}, {"emotion": "shy"}], "method": "message"})
        records[f"{cid}-{v}"] = {"content": content, "variant": v, "latency_sec": 1, "id": cid,
                                "reasoning_content": "不可给裁判"}
    run = {"manifest": spec, "records": records}
    pair = prepare(run)[cid]
    prompt = judge_input(pair, "BA")
    assert prompt.endswith("左：\n第二句\n\n右：\n第一句")
    assert "不可给裁判" not in prompt and cid not in prompt and "shy" not in prompt
    results = {cid + "-AB": {"content": '{"quality":"L","natural":"L"}'},
               cid + "-BA": {"content": '{"quality":"R","natural":"L"}'}}
    row = pair_rows(run, {"pairs": prepare(run), "results": results})[0]
    assert row["quality"] == "A" and row["natural"] == "U" and row["natural_avg"] == 0
    assert row["A"]["emotion_error"] and row["B"]["chars"] == 3
    data = summarize([row, row, dict(row, scene="N_other", quality="B", quality_avg=1)])
    assert data["scenes"] == 2 and data["quality"]["net"] == 0
    records[cid + "-B"]["content"] = records[cid + "-A"]["content"]
    row = pair_rows(run, {"pairs": prepare(run), "results": results})[0]
    assert row["quality"] == row["natural"] == "T"
    tasks = oral_jobs(run)
    labels = {key: {"content": json.dumps({"problems": [{"tag": "tail", "quote": quote, "why": "多余"}]})}
              for key, quote in zip(sorted(tasks), ["第一句", "不在原文"])}
    scored = oral_report(run, {"tasks": tasks, "results": labels}, [row])
    assert scored["tail"]["A"] == 1 and scored["tail"]["B"] == 0
    assert scored["invalid_quotes_or_tags"] == [cid + "-B"]
    records[cid + "-B"]["content"] = ""
    row = pair_rows(run, {"pairs": prepare(run), "results": results})[0]
    assert row["quality"] == "A" and row["natural"] == "T" and row["natural_avg"] == 0
    print("场景平衡、旧题输入、评审隔离、左右换位与场景重采样检查通过")


if __name__ == "__main__":
    main()
