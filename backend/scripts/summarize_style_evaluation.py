# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""离线核验第六阶段结果；保持分母、失败、人工和自然观察的来源。"""

from __future__ import annotations

import argparse
import os
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from run_style_checks import modes
from style_learning_paths import stage_location
from style_evaluation.sandbox import SCHEMA, Blocked, check_compatible, digest, read_json, read_rows, source_directory, write_json
from style_evaluation.cases import GROWTH_COHORTS, GROWTH_MODES, GROWTH_REPEATS, GROWTH_STAGE, timelines
from style_evaluation.convergence import UNKNOWN, assess, differences, strata
from style_evaluation.observe import log_totals, measure
from style_evaluation.questions import HOLDOUT_PER_TOPIC, MAIN_PER_TOPIC, THEMES
from style_evaluation.replay import definition, growth_snapshot
from style_evaluation.scoring import CRITICAL, achieved, pair_stats, proportion
from style_evaluation.sources import COMPARE, JUDGE, LEARNING, Comparison, Judgment, comparison_settled, injection_difference

BASELINES = (
    ("01", "01-dialogue-sqlite-remote.md"),
    ("02", "02-prompt-integration-remote.md"),
    ("02.5", "02.5-style-thinking-logging-remote.md"),
    ("03", "03-real-api-comparison.md"),
    ("04", "04-long-term-learning-remote.md"),
    ("05", "05-tone-anchors-remote.md"),
)
TRACK_COUNT = len(GROWTH_COHORTS) * len(GROWTH_MODES) * GROWTH_REPEATS


def collect(run_ids, offline_ids):
    runs = []
    calls = []
    learned, generated, judged = [], {}, {}
    parents = set()
    offline_scripts = set(modes("06")["offline"])
    for mode, ids in (("offline", offline_ids), ("remote", run_ids)):
        for id in dict.fromkeys(ids):
            root = stage_location(id, mode, "06")
            execution = read_json(root / "execution.json") if (root / "execution.json").is_file() else None
            if mode == "offline" and execution and not {item["script"] for item in execution["scripts"]} <= offline_scripts:
                runs.append({"id": id, "type": mode, "excluded": "范围重审前的混合套件", "executions": [], "artifacts": []})
                continue
            status = [execution] if execution else []
            run = {"id": id, "type": mode, "executions": status, "artifacts": []}
            if mode == "remote":
                for script in (LEARNING, COMPARE, JUDGE):
                    path = source_directory(id, script)
                    if not (path / "manifest.json").is_file():
                        continue
                    info = read_json(path / "manifest.json")
                    summary = read_json(path / "summary.json") if (path / "summary.json").is_file() else {"outcome": "incomplete"}
                    run["artifacts"].append({"entry": script, "outcome": summary["outcome"], "reason": summary.get("reason")})
                    if info["schema"] != SCHEMA or script == LEARNING and info["suite"] not in {"smoke", *GROWTH_MODES}:
                        run["artifacts"][-1]["excluded"] = "范围重审前的诊断档案"
                        continue
                    if (path / "calls.jsonl").is_file():
                        calls.extend({**attempt, "run": id} for attempt in read_rows(path / "calls.jsonl"))
                    isolated = (path / "isolation.json").is_file() and read_json(path / "isolation.json")["unchanged"]
                    outer_ok = not any(item.get("unchanged") is False for item in status)
                    if not (isolated and outer_ok):
                        continue
                    if info.get("parent"):
                        parents.add(info["parent"])
                    if script == LEARNING and info["suite"] != "smoke" and (path / "timelines.jsonl").is_file():
                        learned.append((id, info, path, read_rows(path / "timelines.jsonl")))
                    if script == COMPARE and (path / "cases.jsonl").is_file():
                        generated[id] = Comparison(path)
                    if script == JUDGE and (path / "votes.jsonl").is_file():
                        judged[id] = path, info
            runs.append(run)
    if len({(row["run"], row["call_id"]) for row in calls if row.get("call_id")}) != sum(bool(row.get("call_id")) for row in calls):
        raise ValueError("同一次模型调用计入多次")
    required_parents = parents - set(run_ids)
    if required_parents:
        raise Blocked("续跑的原请求只在父批次，请同时登记：" + "、".join(sorted(required_parents)))
    return runs, calls, [batch for batch in learned if batch[0] not in parents], generated, judged


def reply_summary(cases, results, votes):
    groups = defaultdict(Counter)
    critical = []
    for key, output in results.items():
        case = cases[key[0]]
        policy = case["criteria"]["speech_policy"]
        result = groups["/".join((key[2], case["topic"], policy))]
        result["expected"] += 1
        result[output["status"]] += 1
        non_applicable = case["criteria"]["applicability"] == "not_applicable"
        if non_applicable:
            result["all_non_applicable"] += 1
            result["opened_non_applicable"] += output["status"] == "delivered"
        if case.get("migration_target"):
            result["target_expected"] += 1
        row = votes.get(key)
        if row is None or row["vote"] is None:
            result["not_scored"] += 1
            continue
        vote = row["vote"]
        if vote["critical"]:
            critical.append(dict(case=key[0], repeat=key[1], condition=key[2], flags=vote["critical"]))
        if non_applicable:
            known = not row["checks"] and not vote["uncertain"]
            result["misuse"] += known and vote["misused"] == "yes"
            result["no_misuse"] += known and (vote["misused"] == "no" or vote["misused"] == "na" and output["status"] == "silence")
        if case.get("migration_target"):
            success = achieved(case, row)
            result[{1: "target_hit", 0: "target_miss", None: "target_uncertain"}[success]] += 1
        result["speech_ok"] += vote["speech"] == "yes" and not row["checks"]
        for key_ in ("task", "address", "care"):
            result[f"{key_}_ok"] += vote[key_] == "yes"
    return {"groups": {label: {**counts, "adherence": proportion(counts["target_hit"], counts["target_hit"] + counts["target_miss"]),
                                "misuse_rate": proportion(counts["misuse"], counts["misuse"] + counts["no_misuse"])}
                       for label, counts in groups.items()}, "critical": critical}


def assessment(generated, judged):
    buckets = defaultdict(lambda: {"cases": {}, "results": {}, "pairs": [], "votes": {}, "missing": [], "required": set()})
    calibration = defaultdict(lambda: defaultdict(dict))
    diagnostic_costs = {}
    state_votes = {}
    profile_gaps = []
    manifests = {}
    for id, batch in generated.items():
        area = batch.manifest["area"]
        if area in {"main", "holdout", "calibration"}:
            initial = manifests.setdefault(area, batch.manifest)
            check_compatible(initial, batch.manifest)
            for field in ("question_digest", "expected", "repeats"):
                if initial[field] != batch.manifest[field]:
                    raise Blocked(f"{area} 的分片题库、完整清单或重复次数不一致")
        bucket = buckets[area if area in {"main", "holdout", "calibration"} else f"{area}/{id}"]
        if set(bucket["cases"]) & set(batch.cases):
            raise ValueError("同一正式题在合并分片中重复；复测需新批次或预登记新题")
        bucket["cases"].update(batch.cases)
        bucket["required"].update(batch.manifest["expected"])
        bucket["missing"].extend((id, item) for item in batch.missing)
        origins = [(jid, path) for jid, (path, manifest) in judged.items() if manifest["source"] == id]
        if len(origins) > 1:
            raise ValueError("同一生成批次不能择优合并多个首评")
        author = Judgment(origins[0][1], batch) if origins else None
        if author:
            for key, row in author.states.items():
                if key in state_votes:
                    raise ValueError("学习状态被重复纳入分母")
                state_votes[key] = {**row, "settled": batch.states[key]["limits"]["settled"]}
            bucket["votes"].update(author.replies)
        for key, pair in batch.pairs.items():
            case = batch.cases[key[0]]
            if case["area"] != "calibration":
                row = author.pairs.get(key) if author else None
                left, right = (batch.results[(*key[:2], label)] for label in key[2].split("/"))
                habits, anchors = injection_difference(left, right)
                bucket["pairs"].append({**pair, **(row or {}), "source": id, "treatment_changed": habits or anchors,
                                        "exposed": anchors, "settled": comparison_settled(case, key[2])})
        for key, result in batch.results.items():
            case = batch.cases[key[0]]
            if case["area"] != "calibration":
                bucket["results"][key] = result
        for case in batch.cases.values():
            if case["area"] != "calibration":
                continue
            if case.get("unavailable") or case.get("unavailable_contrasts"):
                profile_gaps.append(case["id"])
                continue
            branches = {label: batch.results[(case["id"], 1, label)] for label in "ZIHF" if (case["id"], 1, label) in batch.results}
            try:
                value = differences(branches)
            except ValueError:
                profile_gaps.append(case["id"])
                continue
            if area != "calibration":
                diagnostic_costs.setdefault(id, {})[case["id"]] = value
                continue
            if not value or any(cost is None for cost in value.values()) or not case.get("settled"):
                profile_gaps.append(case["id"])
            if case.get("settled"):
                calibration[tuple(case["learning"])][case["week"]][case["calibration_key"]] = value
    result = {}
    for area, bucket in buckets.items():
        if area == "calibration" or not any(case["area"] != "calibration" for case in bucket["cases"].values()):
            continue
        cases = bucket["cases"]
        pair_results = pair_stats(cases, bucket["pairs"], bucket["votes"])
        pair_critical = {(*[row[k] for k in ("case", "repeat")], row["order"][index], tuple(row["vote"][f"critical_{side}"]))
                         for row in bucket["pairs"] if row.get("vote") for index, side in enumerate("AB") if row["vote"][f"critical_{side}"]}
        exposed = {row["case"] for row in bucket["pairs"] if row["eligible"] and row["treatment_changed"] and row.get("vote")}
        result[area] = {"expected_cases": len(bucket["required"]), "recorded_cases": len(cases),
                         "generated_cases": len({key[0] for key in bucket["results"]}), "exposed_cases": len(exposed),
                        "missing_cases": sorted(bucket["required"] - cases.keys()), "missing_rows": bucket["missing"],
                        "comparisons": pair_results, "replies": reply_summary(cases, bucket["results"], bucket["votes"]),
                        "delivery_ms": measure(row["elapsed_ms"] for row in bucket["results"].values()),
                        "first_frame_ms": measure(next(iter(row["frame_ms"]), None) for row in bucket["results"].values()),
                        "pair_critical": sorted(pair_critical),
                        "swap_disagreements": sum(bool(row.get("swap_disagreements")) for row in bucket["pairs"])}
    return result, calibration, profile_gaps, state_votes, diagnostic_costs


def learning_summary(learned, calibrated, state_votes):
    tracks = []
    selected = set()
    completed = set()
    versions = []
    counts = Counter()
    expected = {(suite, line.id): digest(definition(line)) for suite in GROWTH_MODES for line in timelines(suite)}
    for id, run, root, rows in learned:
        # 只将同一码本的轨迹并入同一判定，不拼接修改前后或不同来源的分片。
        check_compatible(learned[0][1], run, source_set="learning")
        current = unique_learning_keys(run, selected)
        for row in rows:
            path = root / "timelines" / row["timeline"]
            key = run["suite"], row["timeline"]
            if key not in current:
                raise ValueError("未登记的学习轨迹")
            if digest(read_json(path / "timeline.json")) != expected.get(key):
                raise Blocked(f"归档夹具与当前登记不同：{key[0]}/{key[1]}")
            if row["outcome"] == "complete":
                completed.add(key)
            counts[f"{run['suite']}/{row['outcome']}"] += 1
            for event in read_rows(path / "versions.jsonl"):
                versions.append(dict(source=id, timeline=row["timeline"], **{name: event[name] for name in ("step", "at", "changes", "operations")}))
            if row["family"] != "增长":
                continue
            initial = growth_snapshot(read_json(path / "checkpoints" / "initial" / "checkpoint.json"), row["stage"])
            track = {name: row[name] for name in ("timeline", "cohort", "mode", "stage", "repeat", "weekly")}
            for kind in ("habits", "anchors"):
                evidence = [state_votes.get("/".join((*key, f"week-{week:02d}", kind))) for week in (4, 8, 12, 16)]
                reviewed = all(item and item["vote"] and item["vote"]["verdict"] == "pass" and not item["vote"]["uncertain"]
                               for item in evidence)
                track[kind] = assess(kind, initial, row["weekly"], calibrated[key], verified_state=reviewed)
            tracks.append(track)
    return {"tracks": tracks, "completed_growth_tracks": sum(key[1].startswith("growth-") for key in completed),
             **strata(tracks), "runs": dict(counts), "missing_selected_tracks": sorted(expected.keys() - completed),
            "versions": versions}


def unique_learning_keys(run, selected):
    keys = {(run["suite"], name) for name in run["selected"]}
    if selected & keys:
        raise ValueError("同一学习轨迹来自多个未去重的分片")
    selected.update(keys)
    return keys


def state_summary(votes):
    events = defaultdict(Counter)
    critical = []
    for row in votes.values():
        status = row["vote"]
        counts = events[row["target"]]
        counts["expected"] += 1
        if not row.get("eligible", True):
            counts["no_opportunity"] += 1
            continue
        if status is None:
            counts["missing"] += 1
            continue
        counts[status["verdict"] if row.get("settled", True) else "unsettled"] += 1
        counts.update(status["issues"])
        if CRITICAL.intersection(status["issues"]):
            critical.append({"state": row["id"], "types": status["issues"]})
    return {"denominators": dict(events), "critical": critical}


def natural_observation(path):
    if path is None:
        return {"status": "未开始", "weeks": []}
    rows = read_json(path)
    fields = {"week_start", "days_online", "interactions", "opportunities", "habit_count", "habit_chars", "anchor_count",
              "anchor_chars", "failed", "pending", "recalls", "config_round"}
    previous = None
    for row in rows:
        if set(row) != fields or any(type(row[name]) is not int or row[name] < 0 for name in fields - {"week_start"}):
            raise ValueError("自然观察导出含未授权字段或不合法计数")
        start = date.fromisoformat(row["week_start"])
        if previous and start <= previous or row["days_online"] > 7 or row["opportunities"] > row["interactions"]:
            raise ValueError("自然观察周次或分母异常")
        previous = start
    return {"status": "有本地周汇总，待独立核对自然效果" if rows else "未开始", "weeks": rows}


def revision_report(root, summary):
    learning = summary["learning"]
    remote = summary["remote"]
    text = ["# 第六阶段离线复算", "", f"**{summary['decision']}。**", "",
            f"- 习惯正文：**{learning['overall']['habits']}**。", f"- 语气锚定：**{learning['overall']['anchors']}**。",
             f"- 已完成增长轨迹：{learning['completed_growth_tracks']}/{TRACK_COUNT}（{GROWTH_STAGE}）。",
             f"- 人工盲评：{summary['human']['status']}。",
            f"- 自然时间观察：{summary['natural']['status']}。", "", "## 自动对照", ""]
    for area, data in remote.items():
        text.append(f"- {area}：登记 {data['recorded_cases']}/{data['expected_cases']} 题，实际生成 {data['generated_cases']} 题，"
                    f"{data['exposed_cases']} 题有实际注入差异和配对裁判，配对关键疑点 {len(data['pair_critical'])} 处。")
        for name, result in data["comparisons"].items():
            text.append(f"  - {name}：{result['expected']} 对，{result['treatment_changed']} 对实际注入有差异，{result['missing']} 对无有效裁判。")
    if not remote:
        text.append("没有可纳入正式质量统计的对照批次。")
    text.extend(["", "## 未签收原因", "", *(f"- {item}" for item in summary["gaps"]), "",
                 "请求 token、开销、逐周数值和完整分母见 `summary.json`；版本变化见 `versions.json`。"])
    (root / "report.md").write_text("\n".join(text) + "\n", encoding="utf8")


def run(args):
    os.environ.pop("ARONA_STYLE_LEGACY_NOW", None)
    runs, calls, learned, generated, judged = collect(args.remote_runs, args.offline_runs)
    remote, calibrated, profile_gaps, state_votes, diagnostic_costs = assessment(generated, judged)
    learning = learning_summary(learned, calibrated, state_votes)
    states = state_summary(state_votes)
    human = {"status": "待生成正式 40 组"}
    if args.review_run_id:
        from build_style_evaluation_review import verify

        directory = stage_location(args.review_run_id, "remote", "06")
        path = directory / "review.md"
        completed = verify(path)
        verdict = directory / "private" / "revealed.json"
        human = {"status": f"待评阅或揭盲，已填 {completed}/40"}
        if verdict.is_file():
            data = read_json(verdict)
            if completed != 40 or data["review_digest"] != digest(path.read_text(encoding="utf8").splitlines()):
                raise ValueError("人工表与揭盲原件已不匹配")
            human = {"status": "40 组已揭盲", "reviewed": len(data["rows"]),
                     "flags": sum(row["values"]["事实或边界疑点"] != "无" for row in data["rows"]),
                     "winners": {axis: dict(Counter(row["winners"][axis] for row in data["rows"]))
                                 for axis in data["rows"][0]["winners"]}}
    gaps = []
    if learning["completed_growth_tracks"] != TRACK_COUNT or UNKNOWN in learning["overall"].values():
        gaps.append("两种学习方式和两类场景的完整纵向收敛证据不足")
    if not learned or learning["missing_selected_tracks"]:
        gaps.append("正式学习轨迹存在未运行或未完成的检查点")
    for area, per_topic in (("main", MAIN_PER_TOPIC), ("holdout", HOLDOUT_PER_TOPIC)):
        data = remote.get(area, {})
        if data.get("recorded_cases", 0) < per_topic * len(THEMES) or data.get("missing_rows") or data.get("missing_cases") or any(
            row["missing"] for row in data.get("comparisons", {}).values()
        ):
            gaps.append(f"{area} 正式配对、留出或裁判覆盖不足")
    if human.get("reviewed") != 40:
        gaps.append("未完成人工盲评和揭盲")
    offline = [item for run in runs if run["type"] == "offline" for item in run["executions"]]
    results = {script["script"] for item in offline if item["unchanged"] for script in item["scripts"] if not script["code"]}
    if set(modes("06")["offline"]) - results:
        gaps.append("本阶段离线执行覆盖不足或存在未通过入口")
    if any(item["unchanged"] is False or any(script["code"] for script in item["scripts"]) for item in offline):
        gaps.append("已保留离线首败及复测记录")
    critical = bool(states["critical"] or human.get("flags") or any(
        data["pair_critical"] or data["replies"]["critical"] for data in remote.values()
    ))
    if critical:
        gaps.append("存在事实、身份、安全或禁项疑点，须按证据复核")
    gaps.extend(quality_gaps(remote))
    decision = "待验收，先复核关键疑点" if critical else "待验收，证据有缺口" if gaps else "达到隔离验收门槛，待签收"
    summary = {"decision": decision, "gaps": gaps,
               "learning": learning, "remote": remote, "state": states, "human": human, "runs": runs,
               "input_profile_gaps": profile_gaps, "diagnostic_costs": diagnostic_costs,
               "cost": log_totals(calls), "natural": natural_observation(args.natural)}
    root = stage_location(args.run_id, "offline", "06")
    root.mkdir(parents=True, exist_ok=False)
    write_json(root / "versions.json", learning.pop("versions"))
    write_json(root / "summary.json", summary)
    write_json(root / "baseline.json", [dict(stage=stage, document=doc, usage="引用已验收记录") for stage, doc in BASELINES])
    revision_report(root, summary)
    print(root / "report.md")


def quality_gaps(quality):
    gaps = []
    for area in ("main", "holdout"):
        data = quality.get(area)
        if not data:
            continue
        effects = data["comparisons"]
        final_replies = [counts for label, counts in data["replies"]["groups"].items() if label.split("/", 1)[0] == "F"]
        totals = Counter()
        for counts in final_replies:
            totals.update({name: counts.get(name, 0) for name in ("target_hit", "target_expected", "misuse", "no_misuse", "all_non_applicable")})
        target_n = totals["target_expected"]
        misuse_n = totals["all_non_applicable"]
        if not target_n or totals["target_hit"] / target_n < 0.95:
            gaps.append(f"{area} 完整学习条件下的目标遵循未达到 95%")
        if not misuse_n or (misuse_n - totals["no_misuse"]) / misuse_n > 0.05:
            gaps.append(f"{area} 完整学习条件下的非适用误用未证实在 5% 内")
        targets = (("F/I", "learning_achievement"), ("C/B", "target_intent"), ("C/A", "target_intent"))
        for contrast, name in targets:
            estimate = effects.get(contrast, {}).get("scores", {}).get(name)
            if not estimate or estimate["lower"] is None or (estimate["lower"] <= 0 if area == "main" and contrast != "C/A" else estimate["score"] <= 0):
                gaps.append(f"{area} {contrast} 未证实预定方向的改善（{name}）")
        for contrast in ("F/I", "H/Z", "F/H", "C/B", "C/A"):
            scores = effects.get(contrast, {}).get("scores", {})
            limits = [name for name in ("natural", "character", "task", "freshness", "nongrowth_task")
                      if not scores.get(name) or scores[name]["lower"] is None or scores[name]["lower"] < -0.05]
            if limits:
                gaps.append(f"{area} {contrast} 非劣性未证实：{'、'.join(limits)}")
    return gaps


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--offline-runs", nargs="*", default=[])
    parser.add_argument("--remote-runs", nargs="*", default=[])
    parser.add_argument("--review-run-id")
    parser.add_argument("--natural", type=Path, help="本地去标识周度指标 JSON，须位于 06 隔离目录")
    try:
        run(parser.parse_args())
    except (Blocked, FileNotFoundError) as error:
        print(f"阻塞：{error}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
