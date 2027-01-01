# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""各自评估习惯正文与语气锚定；始终保留缺测原因。"""

from __future__ import annotations

from collections import defaultdict
from statistics import mean

from .cases import GROWTH_COHORTS, GROWTH_MODES, GROWTH_REPEATS, GROWTH_STAGE

HABIT_LIMITS = {"habits": 2.5, "habit_chars": 150, "planner_habits": 100, "thought_hop_1": 100, "thought_hop_2": 100}
ANCHOR_LIMITS = {"anchor_library": 2.5, "anchor_library_chars": 200, "anchor_chars": 200, "planner_anchors": 125}
BLOCKS = 4
WEEKS_PER_BLOCK = 4
STABLE, GROWING, UNKNOWN = "趋于稳定", "仍在增长", "证据不足"


def input_tokens(row, path):
    calls = row["planner"] if path == "planner" else row["thought"][:1]
    # 只接受已解析的同一跳，重试仍完整计入调用成本。
    for call in reversed(calls):
        if call["parsed"] and len(call["http"]) == 1:
            return call["http"][0].get("input_tokens")
    return None


def differences(branches):
    from .compare import check_pair

    if not {"H", "Z"} <= branches.keys():
        return {}
    if branches["H"]["path"] == "thought":
        check_pair(branches["H"], branches["Z"])
        first = [input_tokens(branches[label], "thought") for label in ("H", "Z")]
        calibrated = {row["profile"]: row.get("input_tokens") for row in branches["H"].get("calibration", [])}
        delta = [calibrated.get(label) for label in ("with", "without")]
        return {
            "thought_hop_1": first[0] - first[1] if None not in first else None,
            "thought_hop_2": delta[0] - delta[1] if None not in delta else None,
        }
    if branches.keys() != {"Z", "I", "H", "F"}:
        return {}
    for left, right in (("I", "Z"), ("F", "H"), ("H", "Z"), ("F", "I")):
        check_pair(branches[left], branches[right], anchors_only=(left, right) in {("I", "Z"), ("F", "H")})
    z, i, h, f = (input_tokens(branches[label], "planner") for label in "ZIHF")
    if None not in (z, i, h, f):
        return {"planner_habits": h-z, "planner_initial": i-z, "planner_current": f-h,
                "planner_anchors": (f-h)-(i-z), "planner_total": f-i}
    return {}


def at_boundary(metrics, week, name):
    return {key: value[name] for key, value in metrics.get(week, {}).items() if value.get(name) is not None}


def matched_cost(start, end, name, metrics):
    previous = at_boundary(metrics, start, name)
    current = at_boundary(metrics, end, name)
    paired = [current[key] - previous[key] for key in previous.keys() & current.keys()]
    return {"n": len(paired), "value": mean(paired) if paired else None}


def assess(kind, initial, weeks, calibrated, *, verified_state=False):
    limits = HABIT_LIMITS if kind == "habits" else ANCHOR_LIMITS
    additions = "added_habits" if kind == "habits" else "added_anchors"
    learned = "learned_habits" if kind == "habits" else "learned_anchors"
    if [row["week"] for row in weeks] != list(range(1, BLOCKS * WEEKS_PER_BLOCK + 1)):
        return {"verdict": UNKNOWN, "reasons": ["缺少 16 个连续周"]}
    if len({row["generation"] for row in [initial, *weeks]}) != 1:
        return {"verdict": UNKNOWN, "reasons": ["不能跨重置代次计算增长"]}
    blocks = []
    snapshots = [initial, *weeks]
    for period in range(BLOCKS):
        left, right = period * WEEKS_PER_BLOCK, (period + 1) * WEEKS_PER_BLOCK
        week_rows = snapshots[left + 1:right + 1]
        n = sum(row["interactions"] for row in week_rows)
        opportunities = sum(row["opportunities"] for row in week_rows)
        exceptions = sum(row["negative"] for row in week_rows)
        enough = (n >= 40 and opportunities >= 12 and exceptions >= 4
                   and all(row["interactions"] >= 10 and row["days"] >= 3
                           and row.get("settled_by_kind", {}).get(kind, not row["unfinished"]) for row in week_rows))
        change = {}
        for metric in limits:
            if metric in snapshots[left] and metric in snapshots[right]:
                change[metric] = {"n": n, "value": snapshots[right][metric] - snapshots[left][metric]}
            else:
                change[metric] = matched_cost(left, right, metric, calibrated)
        change[additions] = {"n": n, "value": sum(row[additions] for row in week_rows)}
        for key, row in change.items():
            row["per_100"] = 100 * row["value"] / n if n and row["value"] is not None else None
            row["sufficient"] = enough and row["n"] >= (3 if key.startswith(("planner_", "thought_")) else 1)
        blocks.append({"first": left + 1, "last": right, "interactions": n, "opportunities": opportunities, "exceptions": exceptions,
                       "covered": enough, "change": change})
    w1, _w2, w3, w4 = [row["change"] for row in blocks]
    growth = [key for key, limit in limits.items() if all(row[key]["sufficient"]
              and row[key]["per_100"] is not None and row[key]["per_100"] > limit for row in (w3, w4))]
    reasons = []
    if not all(row["covered"] for row in blocks):
        reasons.append("观察块的有效互动、验证机会或队列完成度不足")
    if not any(row[learned] for row in weeks[:-1]):
        reasons.append("未确认学成且后续有机会")
    missing = [key for key in limits if any(not block[key]["sufficient"] for block in (w1, w3, w4))]
    if missing:
        reasons.append("缺少可配对的连续观测：" + "、".join(missing))
    noisy = any((row[additions]["per_100"] or 0) > 5 for row in (w3, w4))
    if noisy:
        reasons.append("后期新增或频繁替换超界")
    if not verified_state:
        reasons.append("尚未核实后期没有漏学、错误失效或合并丢例外")
    if growth:
        verdict = GROWING
    elif not reasons and all(abs(row[key]["per_100"]) <= limit and (
        w1[key]["per_100"] <= limit or row[key]["per_100"] <= w1[key]["per_100"] / 2
    ) for key, limit in limits.items() for row in (w3, w4)):
        verdict = STABLE
    else:
        verdict = UNKNOWN
        if not reasons:
            reasons.append("后期速度、方向或绝对净变化未满足预定范围")
    return {"verdict": verdict, "reasons": reasons, "growing": growth, "blocks": blocks, "turnover": noisy}


def strata(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row["cohort"], row["mode"], row["stage"])].append(row)
    aggregate = {}
    for key, group in grouped.items():
        values = {}
        for kind in ("habits", "anchors"):
            verdicts = [row[kind]["verdict"] for row in group]
            common = {metric for row in group for metric in row[kind].get("growing", ())
                      if sum(metric in other[kind].get("growing", ()) for other in group) >= 2}
            independent = len({row["repeat"] for row in group})
            values[kind] = {"verdict": GROWING if common else STABLE if independent == GROWTH_REPEATS and all(v == STABLE for v in verdicts) else UNKNOWN,
                            "tracks": len(group), "independent": independent, "growing": sorted(common)}
        aggregate["/".join(key)] = values
    overall = {}
    for kind in ("habits", "anchors"):
        labels = [values[kind]["verdict"] for values in aggregate.values()]
        required = {"/".join((cohort, mode, GROWTH_STAGE)) for cohort in GROWTH_COHORTS for mode in GROWTH_MODES}
        overall[kind] = GROWING if GROWING in labels else STABLE if aggregate.keys() == required and all(x == STABLE for x in labels) else UNKNOWN
    return {"strata": aggregate, "overall": overall}
