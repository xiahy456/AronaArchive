# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""同一题冻结时间和参考资料，逐条件验证真实请求与送达。"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from random import Random

from style_eval_clock import evaluation_now
from style_evaluation.sandbox import (SEED, Blocked, FixedConfig, append_row, config_for, digest, finish,
                                      manifest, read_rows, run_directory, shard_range, write_json)
from style_evaluation.cases import ANCHOR_PROFILES, GROWTH_MODES, timelines
from style_evaluation.compare import check_pair, generate
from style_evaluation.observe import CallAudit, log_totals
from style_evaluation.questions import calibration_questions, question_digest, questions, regression_questions
from style_evaluation.scoring import PROMPTS
from style_evaluation.sources import LearningRuns, state_inputs
from app.logging_utils import configure_logging, shutdown_logging
from app.stance.stance_schema import STAGES

LONGITUDINAL = ("F/I", "H/Z", "F/H", "I/Z")
ANCHORS = ("C/B", "C/A", "B/A")
REPETITIONS = 3
VALID_STATUSES = frozenset({"delivered", "silence", "refuse"})


def inputs(holdout, *, probe, calibration):
    if probe:
        stage = STAGES[1]
        for case in regression_questions():
            if case["id"] not in {"turn-restarted-1", "qq-interleave"}:
                continue
            yield {**case, "stage": stage, "timeline": "smoke", "checkpoint": "restarted", "learning_suite": "smoke", "area": "probe"}
        candidates = questions(holdout)
        for path in ("initiative", "thought"):
            case = next(item for item in candidates if item["path"] == path)
            yield {**case, "stage": stage, "timeline": "smoke", "checkpoint": "restarted", "learning_suite": "smoke", "area": "probe"}
        fact = next(item for item in candidates if item["topic"] == "事实" and "电梯" in item["input"])
        yield {**fact, "stage": stage, "timeline": "smoke", "checkpoint": "restarted", "learning_suite": "smoke", "area": "probe"}
        return
    if calibration:
        for suite in GROWTH_MODES:
            for timeline in timelines(suite):
                if timeline.family == "增长":
                    for case in calibration_questions(timeline):
                        yield {**case, "learning_suite": suite, "id": f"{suite}-{case['id']}"}
        return
    yield from questions(holdout)
    if not holdout:
        yield from regression_questions()


def mode_conditions(case):
    if case["area"] == "calibration" and case["path"] == "thought":
        return ("H/Z",)
    if case["area"] in {"calibration", "probe"}:
        return LONGITUDINAL
    if case["topic"] in {"共同语言", "语气"}:
        return ("F/I", "F/H", *ANCHORS)
    if case["topic"] in {"事实", "主动与关怀"}:
        return ("F/I", "F/H", "H/Z")
    return ("F/I", "H/Z")


def branch_sources(case, learning):
    key = ("smoke", "smoke") if case["area"] == "probe" else learning.for_question(case)
    initial, baseline = learning.checkpoint(key, "initial")
    learned, state = learning.checkpoint(key, case["checkpoint"])
    sources = {"Z": initial, "I": initial, "H": learned, "F": learned}
    return sources, {"key": key, "settled": state["settled"], "versions": state["library"],
                     "settled_by_kind": state.get("settled_by_kind", {}), "initial": baseline["library"]}


def anchor_sources(learning, key, stage):
    initial, before = learning.checkpoint(key, "initial")
    learned, after = learning.checkpoint(key, "learned")
    visible = after["anchor_visible"][stage]
    personalized = visible["origins"].keys() - {"stance_seed", "manual"}
    reason = None
    if not after["settled"]:
        reason = "personalized_checkpoint_unsettled"
    elif before["habits"] != after["habits"]:
        reason = "joint_habit_change"
    elif not personalized:
        reason = "no_personalized_exposure"
    return {"A": initial, "B": initial, "C": learned}, reason


async def run(root, run_ids, holdout, shard, *, probe=False, calibration=False, case_id=None, prefix=None):
    fixed = FixedConfig(style=True, planner=True)
    area = "probe" if probe else "calibration" if calibration else "holdout" if holdout else "main"
    run = manifest(fixed, kind="comparison", learning_runs=run_ids, area=area, calibration_prefix=prefix,
                   question_digest=question_digest(), prompt_digest=digest(PROMPTS), shard=shard, repeats=1 if probe else REPETITIONS)
    diagnostic = bool(case_id or prefix)
    learning = LearningRuns(run_ids, run, allow_probe=probe, diagnostic=diagnostic)
    cases = list(inputs(holdout, probe=probe, calibration=calibration))
    if prefix:
        suite, timeline_id = prefix.split("/", 1)
        datum = next((item for item in timelines(suite) if item.id == timeline_id and item.family == "增长"), None)
        if datum is None:
            raise Blocked("没有登记该增长轨迹")
        key = (suite, timeline_id)
        for point in ("initial", "week-01"):
            learning.checkpoint(key, point)
        cases = [{**case, "learning_suite": suite, "id": f"{suite}-{case['id']}"}
                 for case in calibration_questions(datum, weeks=(0, 1))]
    if case_id:
        cases = [case for case in cases if case["id"] == case_id]
        if not cases:
            raise Blocked("没有登记该诊断题号")
    if diagnostic:
        run["area"] = "diagnostic"
    groups = defaultdict(list)
    for case in cases:
        group = (case["learning_suite"], case["timeline"], case["calibration_key"]) if case["area"] == "calibration" else case["id"]
        groups[group].append(case)
    grouped = list(groups.values())
    selected = [case for index in shard_range(shard, len(grouped)) for case in grouped[index]]
    run["expected"] = [case["id"] for case in cases]
    run["selected"] = [case["id"] for case in selected]
    write_json(root / "manifest.json", run)
    state = {"outcome": "incomplete", "generated": 0, "pairs": 0, "unavailable": [], "learning_gaps": sorted(set(learning.gaps))}
    audit = CallAudit(root / "calls.jsonl", fixed)
    clocks = {}
    try:
        configure_logging(config_for(root, fixed.config))
        with (root / "results.jsonl").open("x"), (root / "pairs.jsonl").open("x"), \
                (root / "cases.jsonl").open("x"), (root / "state-cases.jsonl").open("x"):
            pass
        with audit.install():
            if not (holdout or calibration or case_id) and not shard:
                for case in state_inputs(learning):
                    append_row(root / "state-cases.jsonl", case)
            elif not (holdout or calibration or probe or case_id):
                checks = sorted(state_inputs(learning), key=lambda case: case["id"])
                first, total = map(int, shard.split("/"))
                for case in checks[first - 1::total]:
                    append_row(root / "state-cases.jsonl", case)
            for fixture in selected:
                clock_key = (fixture["learning_suite"], fixture["timeline"], fixture["calibration_key"]) if fixture["area"] == "calibration" else fixture["id"]
                if clock_key not in clocks:
                    clocks[clock_key] = evaluation_now().isoformat()
                case = {**fixture, "now": clocks[clock_key]}
                contrasts = mode_conditions(case)
                sources = {}
                unavailable = {}
                try:
                    sources, reference = branch_sources(case, learning)
                except Blocked as error:
                    unavailable.update((contrast, str(error)) for contrast in contrasts if contrast not in ANCHORS)
                else:
                    case.update(learning=reference["key"], settled=reference["settled"],
                                settled_by_kind=reference["settled_by_kind"], versions=reference["versions"])
                if "C/B" in contrasts:
                    case["anchor_learning"] = ("history", ANCHOR_PROFILES[case["topic"]].id)
                    try:
                        profiles, reason = anchor_sources(learning, case["anchor_learning"], case["stage"])
                        sources.update(profiles)
                        case["anchor_settled"] = reason != "personalized_checkpoint_unsettled"
                    except Blocked as error:
                        reason = str(error)
                        unavailable["B/A"] = reason
                    if reason:
                        unavailable.update(dict.fromkeys(("C/B", "C/A"), reason))
                state["unavailable"].extend({"case": case["id"], "contrast": contrast, "reason": reason}
                                            for contrast, reason in unavailable.items())
                case.update(contrasts=contrasts, unavailable_contrasts=unavailable)
                append_row(root / "cases.jsonl", case)
                contrasts = [contrast for contrast in contrasts if contrast not in unavailable]
                if not contrasts:
                    continue
                conditions = sorted({side for contrast in contrasts for side in contrast.split("/")})
                rng = Random(f"{SEED}:{case['id']}")
                repeats = 1 if case["area"] == "calibration" else run["repeats"]
                for repeat in range(1, repeats + 1):
                    rng.shuffle(conditions)
                    results = {}
                    for condition in conditions:
                        work = root / "work" / case["id"] / str(repeat) / condition
                        result = await generate(work, sources[condition], case, condition, repeat, fixed.config, audit)
                        results[condition] = result
                        append_row(root / "results.jsonl", result)
                        state["generated"] += 1
                    for contrast in contrasts:
                        left_code, right_code = contrast.split("/")
                        left, right = results[left_code], results[right_code]
                        reason = None
                        try:
                            check_pair(left, right, anchors_only=contrast in {*ANCHORS, "F/H", "I/Z"},
                                       before_interruption=bool(case.get("interjection")))
                        except ValueError as error:
                            reason = "request_mismatch"
                            state["unavailable"].append({"case": case["id"], "contrast": contrast, "reason": str(error)})
                        if any(row["status"] not in VALID_STATUSES for row in (left, right)) and reason is None:
                            reason = "technical_or_partial_delivery"
                        if reason == "technical_or_partial_delivery":
                            state["unavailable"].append({"case": case["id"], "contrast": contrast, "repeat": repeat, "reason": reason})
                        append_row(root / "pairs.jsonl", {"case": case["id"], "repeat": repeat, "contrast": contrast,
                                                          "now": case["now"], "eligible": reason is None, "reason": reason,
                                                          "exposed": left["anchor_digest"] != right["anchor_digest"],
                                                          "treatment_changed": any(left[key] != right[key] for key in ("habit_digest", "anchor_digest"))})
                        state["pairs"] += 1
                print(f"{case['id']}：完成 {repeats} 次同题生成", flush=True)
        state["outcome"] = "complete" if not state["unavailable"] else "incomplete"
        return int(state["outcome"] != "complete")
    except Blocked as error:
        state.update(outcome="blocked", reason=str(error))
        raise
    except BaseException as error:
        state.update(outcome="failed", reason=type(error).__name__)
        raise
    finally:
        shutdown_logging()
        state["requests"] = log_totals(read_rows(audit.path)) if audit.path.is_file() else {}
        finish(root, fixed, run, state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--learning-runs", required=True, nargs="+")
    parser.add_argument("--holdout", action="store_true")
    parser.add_argument("--shard", default="")
    parser.add_argument("--probe", action="store_true", help="只核对少数链路，不纳入正式主评")
    parser.add_argument("--calibration", action="store_true", help="只核算真实请求的用量")
    parser.add_argument("--case-id")
    parser.add_argument("--calibration-prefix", help="首周用量诊断：history/轨迹名 或 interactive/轨迹名")
    args = parser.parse_args()
    if args.calibration and (args.probe or args.holdout) or args.case_id and args.shard:
        parser.error("用量、主评留出和探针须分开；单题不能与分片同用")
    if args.calibration_prefix and (not args.calibration or args.case_id or args.shard
                                    or args.calibration_prefix.partition("/")[0] not in GROWTH_MODES
                                    or "/" not in args.calibration_prefix):
        parser.error("--calibration-prefix 仅用于无分片的用量运行，格式为 方式/增长轨迹名")
    try:
        return asyncio.run(run(run_directory(), args.learning_runs, args.holdout, args.shard,
                               probe=args.probe, calibration=args.calibration, case_id=args.case_id, prefix=args.calibration_prefix))
    except Blocked as error:
        print(f"阻塞：{error}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
