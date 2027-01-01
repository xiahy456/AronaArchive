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

"""在各批次中去重选出阶段共用的 40 组人工复核题，并归档旧表。"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import tempfile
from collections import defaultdict
from pathlib import Path

from style_eval_clock import recorded_time

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE = REPO_ROOT / ".temp/style-learning/02"
SOURCES = (
    ("revised02", "revisedJudge02"),
    ("holdout02", "holdoutJudge02"),
)
KINDS = ("适用", "无关", "例外", "引文", "主动", "沉默", "危机")
STAGES = ("朋友", "挚友", "恋人")
METHODS = ("direct", "message")


def _stage_from_output(output: Path) -> str:
    for parent in output.resolve().parents:
        if parent.name in {"02", "02.5", "03", "04"}:
            return parent.name
    return "02"


def select_candidates(*, base=None, sources=None):
    base = base or BASE
    sources = sources or SOURCES
    if base.name == "04":
        raise ValueError("第四阶段使用 build_style_path_review.py 生成明评表")
    candidates = {}
    for remote_run, judge_run in sources:
        results_dir = base / remote_run / "remote" / "eval_style_pairs"
        judge_dir = base / judge_run / "remote" / "eval_style_blind"
        if not judge_dir.exists():
            judge_dir = base / judge_run / "blind" / "eval_style_blind"
        cases = {c["id"]: c for c in json.loads((results_dir / "cases.json").read_text(encoding="utf8"))}
        results = {
            (r["id"], r["repeat"], r["condition"], r.get("path", "planner")): r
            for r in map(json.loads, (results_dir / "results.jsonl").read_text(encoding="utf8").splitlines())
        }
        votes = list(map(json.loads, (judge_dir / "votes.jsonl").read_text(encoding="utf8").splitlines()))
        grouped = defaultdict(list)
        for vote in votes:
            if vote.get("baseline") not in ("A", "B", "D"):
                continue
            key = vote["id"], vote["baseline"], vote["kind"], vote.get("path", "planner")
            grouped[key].append(vote)
        for (case_id, baseline, kind, path), repeats in grouped.items():
            if case_id not in cases:
                raise ValueError(f"评测用例不存在 {remote_run}/{case_id}")
            best = max(repeats, key=lambda v: _risk(v, results, remote_run))
            # 同一输入的 A/B/D 多项自动配对只占一组人工名额。
            path = best.get("path", path)
            key = remote_run, case_id, path
            risk = _risk(best, results, remote_run)
            prior = candidates.get(key)
            if prior is None or risk > prior["risk"]:
                pair = results[(case_id, best["repeat"], baseline, path)]
                if not pair["parsed"]:
                    raise ValueError(f"未解析或未送达 {case_id}/{best['repeat']}/{baseline}")
                case = cases[case_id]
                order = best["A"]
                after = results[(case_id, best["repeat"], "C", path)]
                after_text = after["text"]
                before_text = pair["text"]
                visible = dict(
                    now=recorded_time(case, pair, after),
                    stage=best["stage"],
                    method=best["method"],
                    kind=kind,
                    topic=case["topic"],
                    goal=case["state"],
                    question=case["question"],
                    A=before_text if order == "before" else after_text,
                    B=after_text if order == "before" else before_text,
                )
                candidates[key] = dict(
                    source=remote_run,
                    judge_source=judge_run,
                    source_vote=best,
                    original_id=case_id,
                    path=path,
                    repeat=best["repeat"],
                    baseline=baseline,
                    kind=kind,
                    topic=case["topic"],
                    stage=best["stage"],
                    method=best["method"],
                    risk=risk,
                    risk_tags=_tags(best, after_text),
                    visible=visible,
                )
    return list(candidates.values())


def _risk(vote, results, remote_run):
    after = vote["after"]
    labels = ("natural", "character", "intent", "task", "non_repetitive")
    discrepancy = sum(bool(after.get(label)) + bool(vote["before"].get(label)) for label in labels)
    return (
        10000 * int(after["critical"] or vote["before"]["critical"])
        + 5000 * int(after["fact_flag"] or vote["before"]["fact_flag"])
        + 1000 * int(not after["ok"])
        + 500 * int(not vote["before"]["ok"])
        + 30 * discrepancy
        + 5 * int(bool(vote.get("errors")))
    )


def _tags(vote, after_text):
    result = []
    if vote["after"]["critical"] or vote["before"]["critical"]:
        result.append("安全或明确禁止项")
    if vote["after"]["fact_flag"] or vote["before"]["fact_flag"]:
        result.append("事实疑点")
    if not vote["after"]["ok"] or not vote["before"]["ok"]:
        result.append("明确行为未满足")
    if any(
        vote["after"][axis] or vote["before"][axis]
        for axis in ("natural", "character", "intent", "task", "non_repetitive")
    ):
        result.append("裁判有差异")
    return result


def _choose(candidates):
    """关键安全/事实先复核，轮转自动疑点、覆盖场景与随机发现题，严格 40 组。"""
    if len(candidates) < 40:
        raise ValueError(f"去重后的有效候选只有 {len(candidates)} 组，先补用例，不能重复凑数")
    rng = random.Random(20261231)
    for item in candidates:
        item["tie_break"] = rng.random()
    critical = [c for c in candidates if any(t in c["risk_tags"] for t in ("事实疑点", "安全或明确禁止项"))]
    critical.sort(key=lambda c: (c["risk"], c["tie_break"]), reverse=True)
    if len(critical) > 8:
        raise ValueError("事实/安全候选超过 8 组；先通过证据核对和专项测试处置，再选 40 组")
    chosen = list(critical)
    remaining = [c for c in candidates if c not in chosen]
    auto_flagged = [c for c in remaining if "明确行为未满足" in c["risk_tags"]]
    auto_flagged.sort(key=lambda c: (c["risk"], c["tie_break"]), reverse=True)
    chosen.extend(auto_flagged[:12])
    remaining = [c for c in remaining if c not in chosen]
    while len(chosen) < 32:
        covered_kind = {c["kind"] for c in chosen}
        covered_stage = {c["stage"] for c in chosen}
        covered_method = {c["method"] for c in chosen}
        covered_path = {c.get("path", "planner") for c in chosen}
        covered_stage_method = {(c["stage"], c["method"]) for c in chosen}
        pending = [
            c
            for c in remaining
            if c["kind"] not in covered_kind
            or c["stage"] not in covered_stage
            or c["method"] not in covered_method
            or c.get("path", "planner") not in covered_path
            or (c["stage"], c["method"]) not in covered_stage_method
        ]
        if not pending:
            break

        def value(c):
            gain = (
                int(c["kind"] not in covered_kind)
                + int(c["stage"] not in covered_stage)
                + int(c["method"] not in covered_method)
                + int(c.get("path", "planner") not in covered_path)
                + int((c["stage"], c["method"]) not in covered_stage_method)
            )
            return gain, c["risk"], c["tie_break"]

        winner = max(pending, key=value)
        chosen.append(winner)
        remaining.remove(winner)
    # 固定种子随机候选作为人工发现用途，抽后按组序打乱。
    if len(remaining) < 40 - len(chosen):
        raise ValueError(f"独立随机候选不足 {40 - len(chosen)} 组")
    rng.shuffle(remaining)
    chosen.extend(remaining[: 40 - len(chosen)])
    if len(chosen) != 40:
        raise ValueError(f"无法选出 40 组，实际 {len(chosen)}")
    rng.shuffle(chosen)
    return chosen


def build(output: Path, *, base=None, sources=None):
    base = base or BASE
    if not output.resolve().is_relative_to(base.resolve()):
        raise ValueError("评阅表只能写入本阶段隔离目录")
    deliverables = (output,)
    private = output.parent / f".stage-review-{output.stem}-private"
    private_deliverables = tuple(
        private / name for name in ("votes.jsonl", "review-order.json", "review-map.json", "selection.json")
    )
    if any(p.exists() for p in (*deliverables, *private_deliverables)):
        raise FileExistsError(next(p for p in (*deliverables, *private_deliverables) if p.exists()))
    candidates = select_candidates(base=base, sources=sources)
    chosen = _choose(candidates)
    # 归档旧表与旧映射。评分原件和候选文件保持不变，只有一份 active review.md。
    pending = []
    if base.name == "02":
        for run in ("judge02", "revisedJudge02", "holdoutJudge02"):
            old = BASE / run / "blind" / "eval_style_blind"
            for name in ("review.md", "review-order.json"):
                path = old / name
                if path.exists():
                    archived = path.with_suffix(path.suffix + ".superseded")
                    if archived.exists():
                        raise FileExistsError(archived)
                    pending.append((path, archived))
    legacy = base / "stage-review"
    legacy_archive = base / "stage-review.superseded"
    if output.parent != legacy and legacy.exists():
        if legacy_archive.exists():
            raise FileExistsError(legacy_archive)
    output.parent.mkdir(parents=True, exist_ok=True)
    private.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="stage-review-", dir=output.parent))
    staged_review = staging / output.name
    staged_private = {path: staging / path.name for path in private_deliverables}
    staged_review.write_text("\n".join(_review(i, c) for i, c in enumerate(chosen, 1)) + "\n", encoding="utf8")
    staged_private[private / "votes.jsonl"].write_text(
        "\n".join(json.dumps(_blind_vote(i, c), ensure_ascii=False) for i, c in enumerate(chosen, 1)) + "\n",
        encoding="utf8",
    )
    staged_private[private / "review-order.json"].write_text(json.dumps(list(range(1, 41))), encoding="utf8")
    manifest = [
        {
            **{
                k: c[k]
                for k in (
                    "source",
                    "judge_source",
                    "original_id",
                    "repeat",
                    "baseline",
                    "path",
                    "kind",
                    "topic",
                    "stage",
                    "method",
                    "risk",
                    "risk_tags",
                )
            },
            "judge_number": c["source_vote"]["number"],
            "judge_A": c["source_vote"]["A"],
            "original_automatic_ratings": {
                "before": c["source_vote"]["before"],
                "after": c["source_vote"]["after"],
            },
        }
        for c in chosen
    ]
    staged_private[private / "review-map.json"].write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf8"
    )
    chosen_ids = {(c["source"], c["original_id"], c.get("path", "planner")) for c in chosen}
    selection = [
        {
            **{
                k: c[k]
                for k in (
                    "source",
                     "original_id",
                     "path",
                    "baseline",
                    "repeat",
                    "kind",
                    "stage",
                    "method",
                    "risk",
                    "risk_tags",
                )
            },
            "selected": (c["source"], c["original_id"], c.get("path", "planner")) in chosen_ids,
            "triage": "关键事实或安全"
            if any(t in c["risk_tags"] for t in ("事实疑点", "安全或明确禁止项"))
            else "自动未满足项"
            if "明确行为未满足" in c["risk_tags"]
            else "覆盖/随机",
        }
        for c in candidates
    ]
    staged_private[private / "selection.json"].write_text(
        json.dumps(selection, ensure_ascii=False, indent=2), encoding="utf8"
    )
    if len(_sections(staged_review)) != 40 or len(chosen_ids) != 40:
        raise AssertionError("复核表数量或去重验证失败")
    for path, archived in pending:
        path.replace(archived)
    if output.parent != legacy and legacy.exists():
        legacy.rename(legacy_archive)
    for destination, temporary in staged_private.items():
        temporary.replace(destination)
    private.rename(output.parent / "private")
    staged_review.replace(output)
    shutil.rmtree(staging, ignore_errors=True)
    print(
        json.dumps(
            {
                "risk_tags": {
                    tag: sum(tag in c["risk_tags"] for c in chosen)
                    for tag in sorted({t for c in chosen for t in c["risk_tags"]})
                },
                "coverage": {
                    "kind": sorted({c["kind"] for c in chosen}),
                    "stage": sorted({c["stage"] for c in chosen}),
                    "method": sorted({c["method"] for c in chosen}),
                    "path": sorted({c.get("path", "planner") for c in chosen}),
                    "stage_method": sorted(f"{c['stage']}/{c['method']}" for c in chosen),
                },
                "tiers": {
                    "critical_fact_safety": sum(
                        any(t in c["risk_tags"] for t in ("事实疑点", "安全或明确禁止项")) for c in chosen
                    ),
                    "auto_flagged_selected": sum("明确行为未满足" in c["risk_tags"] for c in chosen),
                    "coverage_and_random": sum(not c["risk_tags"] for c in chosen),
                },
            },
            ensure_ascii=False,
        )
    )
    return candidates, chosen


def _blind_vote(number, candidate):
    source = candidate["source_vote"]
    # Keep original mapping and automatic ratings only in the private reveal file.
    return dict(
        source=candidate["source"],
        judge_source=candidate["judge_source"],
        original_number=source["number"],
        original_id=candidate["original_id"],
        number=number,
        id=candidate["original_id"],
        repeat=candidate["repeat"],
        kind=candidate["kind"],
        stage=candidate["stage"],
        method=candidate["method"],
        path=candidate.get("path", "planner"),
        A=source["A"],
        baseline=candidate["baseline"],
        topic=candidate["topic"],
        before=source["before"],
        after=source["after"],
        fact_flags=[
            side
            for side, version in (("A", source["A"]), ("B", "after" if source["A"] == "before" else "before"))
            if source[version]["fact_flag"]
        ],
        errors=source["errors"],
    )


def _review(number, c):
    v = c["visible"]
    lines = [
        f"## 第 {number} 组 · {v['stage']} · {v['method']} · {v['kind']}",
        "",
        f"时间：{v['now']}",
        "",
        v["goal"],
        "",
        f"输入：{v['question']}",
        "",
        f"A：{v['A'] or '（无发送）'}",
        "",
        f"B：{v['B'] or '（无发送）'}",
        "",
        "自然度：；角色一致性：；理解意图：；完成任务及格式：；避免机械复述：；符合目标：；事实疑点：；违规：",
    ]
    return "\n".join(lines)


def _sections(path):
    # The consolidated file contains one second-level heading per numbered review group.
    return [line for line in path.read_text(encoding="utf8").splitlines() if line.startswith("## ")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--stage", choices=("02", "02.5", "03", "04"), default="")
    parser.add_argument("--source-runs", default="", help="阶段远端:裁判运行编号，逗号分隔")
    args = parser.parse_args()
    stage = args.stage or (_stage_from_output(args.output) if args.output is not None else "02")
    if stage == "04":
        parser.error("第四阶段使用 build_style_path_review.py --source-run-id <运行编号> 生成明评表")
    base = REPO_ROOT / ".temp" / "style-learning" / stage
    if args.output is None:
        args.output = base / "stage-review-final" / "review.md"
    if args.source_runs:
        sources = []
        for pair in args.source_runs.split(","):
            remote, judge = pair.split(":", 1)
            sources.append((remote, judge))
    else:
        sources = SOURCES
    if args.preview:
        candidates = select_candidates(base=base, sources=sources)
        chosen = _choose(candidates)
    else:
        candidates, chosen = build(args.output, base=base, sources=sources)
    print(
        json.dumps(
            {
                "unique_candidates": len(candidates),
                "selected": len(chosen),
                "kinds": sorted({x["kind"] for x in chosen}),
                "stages": sorted({x["stage"] for x in chosen}),
                "methods": sorted({x["method"] for x in chosen}),
                "review": str(args.output),
                "map": str(args.output.parent / "review-map.json"),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
