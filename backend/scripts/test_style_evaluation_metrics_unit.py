# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""独立收敛、缺失计量、题簇重抽样的手算夹具。"""

from __future__ import annotations

from style_evaluation.convergence import STABLE, GROWING, UNKNOWN, assess, strata
from style_evaluation.observe import log_totals, usage_pair, version_changes
from style_evaluation.scoring import interval, proportion


def tracks(habit_rate, anchor_rate, *, measured=True):
    def snapshot(week):
        return dict(week=week, interactions=10, days=5, negative=2, opportunities=5, unfinished=False,
                    generation=1, learned_habits=int(week > 0), learned_anchors=int(week > 0),
                    habits=int(week > 0), habit_chars=30 + habit_rate * week,
                    anchor_library=6 + int(week > 0), anchor_library_chars=160 + anchor_rate * week,
                    anchor_chars=160 + anchor_rate * week, added_habits=int(week == 1), added_anchors=int(week == 1))

    rows = [snapshot(week) for week in range(17)]
    calibrated = {week: {name: dict(planner_habits=50, planner_anchors=60, thought_hop_1=51, thought_hop_2=53)
                         for name in "abc"} for week in range(0, 17, 4)} if measured else {}
    return rows[0], rows[1:], calibrated


def main():
    for parameters, expected in (((10, 0), (STABLE, STABLE)), ((20, 0), (GROWING, STABLE)),
                                 ((0, 21), (STABLE, GROWING)), ((20, 21), (GROWING, GROWING))):
        args = tracks(*parameters)
        decisions = [assess(kind, *args, verified_state=True) for kind in ("habits", "anchors")]
        assert tuple(row["verdict"] for row in decisions) == expected, decisions
        assert decisions[0]["blocks"][-1]["change"]["habit_chars"]["per_100"] == parameters[0] * 10
    for kind in ("habits", "anchors"):
        assert assess(kind, *tracks(0, 0, measured=False), verified_state=True)["verdict"] == UNKNOWN
    initial, weeks, costs = tracks(0, 0)
    weeks[-1]["unfinished"] = True
    assert assess("habits", initial, weeks, costs, verified_state=True)["verdict"] == UNKNOWN
    weeks[-1]["settled_by_kind"] = {"habits": True, "anchors": False}
    assert assess("habits", initial, weeks, costs, verified_state=True)["verdict"] == STABLE
    assert assess("anchors", initial, weeks, costs, verified_state=True)["verdict"] == UNKNOWN
    weeks[-1]["unfinished"] = False
    weeks[-1]["generation"] = 2
    assert assess("anchors", initial, weeks, costs, verified_state=True)["verdict"] == UNKNOWN
    assert strata([])["overall"] == {"habits": UNKNOWN, "anchors": UNKNOWN}
    assert usage_pair({"input_tokens": 40, "completion_tokens": True}) == {"input_tokens": 40, "output_tokens": None}
    stats = log_totals([dict(task="planner", call_id="a", attempt_id=1, retry=1, transport_error="ReadTimeout"),
                        dict(task="planner", call_id="b", attempt_id=2, retry=2, http_status=200, parsed=True, input_tokens=400)])
    assert stats["planner"]["input"]["total"] == 400 and stats["planner"]["input"]["missing"] == 1
    assert stats["planner"]["first"] == stats["planner"]["retries"] == 1
    old = {"habits": {1: {"content": "原文", "revision": 1}}, "anchors": {}}
    new = {"habits": {1: {"content": "原文", "revision": 2}}, "anchors": {}}
    assert version_changes(old, new)["habits"]["metadata_only"] == [1]
    assert not version_changes(old, new)["habits"]["added"]
    scores = interval([("a", "one", "case", 1)] * 8 + [("a", "two", "other", -1)])
    assert scores["score"] == 0 and scores["cases"] == scores["clusters"] == 2
    assert scores["lower"] == -1 and scores["upper"] == 1
    shared_source = interval([("共同语言", "one", "case-1", 1), ("语气", "one", "case-2", 1)])
    assert shared_source["clusters"] == 1 and shared_source["lower"] is None
    assert proportion(0, 10)["upper"] > 0 and proportion(0, 0) is None
    print("两项独立收敛、缺失 token、去重计量和成对区间通过")


if __name__ == "__main__":
    main()
