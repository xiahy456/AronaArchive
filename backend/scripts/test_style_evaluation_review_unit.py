# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""离线核对裁判输入及阶段唯一的 40 组选样。"""

from __future__ import annotations

import json

from build_style_evaluation_review import render, select
from style_evaluation.questions import questions
from style_evaluation.scoring import AXES, CONTEXT, CRITERIA, PAIR, REPLY, STATE, messages, validate
from style_evaluation.sources import comparison_settled, injection_difference


def reject(function):
    try:
        function()
    except ValueError:
        return
    raise AssertionError("应拒绝无效归档或裁判输出")


def main():
    primary, holdout = questions(), questions(True)
    assert len(primary) == 40 and len(holdout) == 24
    assert len({(case["input"], str(case["previous"])) for case in primary + holdout}) == 64
    case = dict(primary[0], now="2027-01-02T10:05:04")
    reply = dict(channel="direct", frames=[], silence=True)
    prompt = messages(PAIR, dict(case, private="hidden", model="hidden"), reply, reply)
    payload = json.loads(prompt[1]["content"])
    assert set(payload) == {"A", "B", "context", "criteria"} and set(payload["context"]) == set(CONTEXT)
    assert set(payload["criteria"]) == set(CRITERIA) and "hidden" not in prompt[1]["content"]
    pair_vote = dict.fromkeys(AXES, "tie") | {"critical_A": [], "critical_B": [], "uncertain": ""}
    assert validate(PAIR, json.dumps(pair_vote), payload) == pair_vote
    reject(lambda: validate(PAIR, json.dumps({**pair_vote, "intent": "A"}), payload))
    reject(lambda: validate(PAIR, json.dumps(pair_vote)[:-1] + ', "intent": "tie"}', payload))
    reject(lambda: validate(PAIR, json.dumps(pair_vote)[:-1] + ', "number": NaN}', payload))
    reject(lambda: validate(PAIR, json.dumps(pair_vote)[:-1], payload))
    state = dict(target={}, materials=[{"id": "m1"}], prior=[], current=[{"id": "h1"}], limits={})
    reject(lambda: validate(STATE, '{"verdict":"pass","issues":[],"items":["A"],"refs":[],"uncertain":""}', state))
    assert set(json.loads(messages(REPLY, case, reply)[1]["content"])) == {"context", "criteria", "reply"}
    thought = {"path": "thought", "habit_digest": "same", "thought": [{"request": [{"content": "system"}, {"content": "user"}]}], "planner": []}
    no_actual_anchors = dict(thought, anchor_digest="different")
    assert injection_difference(thought, no_actual_anchors) == (False, False)
    plan = {"request": ["planner"], "anchor_block": "版本一", "background": "相同动机"}
    assert injection_difference(dict(thought, planner=[plan]),
                                dict(thought, planner=[dict(plan, anchor_block="版本二")])) == (False, True)
    assert injection_difference(dict(thought, planner=[plan]),
                                dict(thought, planner=[dict(plan, anchor_block="版本二", background="另一动机")])) == (False, False)
    state = {"settled": False, "settled_by_kind": {"habits": True}}
    assert comparison_settled(state, "H/Z") and not comparison_settled(state, "F/I")
    groups = []
    for index, item in enumerate(primary + holdout):
        groups.append(dict(sources=["fake", "judge"], key=[item["id"], 1, "F/I"], identity=item["id"], family=item["id"],
                           priority=3 if index in {58, 59} else 1, coverage=[item["channel"], item["stage"], item["topic"]],
                           context={name: case["now"] if name == "now" else item[name] for name in CONTEXT},
                           goal=item["criteria"]["goal"], speech=item["criteria"]["speech_policy"], sides=[reply, reply]))
    chosen = select(groups)
    assert len(chosen) == len({row["identity"] for row in chosen}) == 40
    assert sum(row["priority"] == 3 for row in chosen) == 2
    text = render(chosen)
    assert "F/I" not in text and "fake" not in text and text.count("\n## ") == 40
    reject(lambda: select(groups[:39]))
    print("40/24 独立题、匿名裁判契约、40 组去重和优先选样通过")


if __name__ == "__main__":
    main()
