# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""第六阶段：用固定远端配置推进虚构时间线。"""

from __future__ import annotations

import argparse
import asyncio
from random import Random

from style_evaluation.sandbox import (
    SEED, Blocked, FixedConfig, append_row, check_compatible, config_for, digest, finish, manifest,
    read_json, read_rows, run_directory, shard_range, source_directory, write_json,
)
from style_evaluation.cases import timelines
from style_evaluation.observe import CallAudit, log_totals
from style_evaluation.replay import Replay, definition
from app.logging_utils import configure_logging, shutdown_logging

ENTRY = "eval_style_evaluation"


async def run(root, suite, shard, parent, *, timeline_id=None):
    interactive = suite == "interactive"
    fixed = FixedConfig(style=True, planner=interactive or suite == "smoke")
    data = list(timelines(suite))
    Random(SEED).shuffle(data)
    selected = [item for item in data if item.id == timeline_id] if timeline_id else [data[index] for index in shard_range(shard, len(data))]
    if not selected:
        raise Blocked(f"没有登记时间线 {timeline_id}")
    run = manifest(fixed, kind="learning", suite=suite, shard=shard, parent=parent or None,
                   dataset=digest([definition(timeline) for timeline in data]), synthetic=True,
                   expected=[timeline.id for timeline in data], selected=[timeline.id for timeline in selected])
    previous = source_directory(parent, ENTRY) if parent else None
    if previous is not None:
        source = read_json(previous / "manifest.json")
        check_compatible(source, run)
        if any(source[name] != run[name] for name in ("suite", "dataset", "selected")):
            raise Blocked("续跑必须使用同一套件及分片")
        if (previous / "summary.json").is_file() and read_json(previous / "summary.json")["outcome"] == "complete":
            raise Blocked("来源已完整完成，无需续跑")
    write_json(root / "manifest.json", run)
    audit = CallAudit(root / "calls.jsonl", fixed)
    rows = []
    state = {"outcome": "incomplete", "timelines": rows}
    try:
        with audit.install():
            for timeline in selected:
                target = root / "timelines" / timeline.id
                origin = previous / "timelines" / timeline.id if previous is not None else None
                if origin is not None and not (origin / "resume.json").is_file():
                    if origin.exists():
                        raise Blocked(f"{timeline.id} 未到达可核验的续跑检查点")
                    origin = None
                configure_logging(config_for(root / "logs-by-timeline" / timeline.id, fixed.config))
                try:
                    replay = Replay(target, timeline, fixed.config, audit, interactive=interactive)
                    row = await replay.run(previous=origin)
                finally:
                    shutdown_logging()
                row["outcome"] = "complete" if row["final"]["settled"] and not row["failures"] else "incomplete"
                row["resumed"] = origin is not None
                append_row(root / "timelines.jsonl", row)
                rows.append(row)
                print(f"{timeline.id}：{row['outcome']}；提交边界 {row['final']['high']}", flush=True)
                if suite == "smoke":
                    from style_evaluation.probe import smoke_compare

                    configure_logging(config_for(root / "probe", fixed.config))
                    try:
                        state["probe"] = await smoke_compare(root, target, fixed.config, audit)
                    finally:
                        shutdown_logging()
        if all(row["outcome"] == "complete" for row in rows) and state.get("probe", {}).get("chain_ok", True):
            state["outcome"] = "complete"
    except Blocked as error:
        state.update(outcome="blocked", reason=str(error))
        raise
    except BaseException as error:
        state.update(outcome="failed", reason=type(error).__name__)
        raise
    finally:
        state["requests"] = log_totals(read_rows(audit.path)) if audit.path.is_file() else {}
        finish(root, fixed, run, state)
    return int(state["outcome"] != "complete")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", required=True, choices=("smoke", "history", "interactive"))
    parser.add_argument("--shard", default="")
    parser.add_argument("--timeline")
    parser.add_argument("--resume-from", default="")
    args = parser.parse_args()
    if args.timeline and (args.shard or args.suite == "smoke"):
        parser.error("--timeline 只能在 history 或 interactive 下替代 --shard")
    try:
        return asyncio.run(run(run_directory(), args.suite, args.shard, args.resume_from, timeline_id=args.timeline))
    except Blocked as error:
        print(f"阻塞：{error}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
