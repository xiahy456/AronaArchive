# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""用固定的远端裁判分别核对状态、实际送达和匿名同题输出。"""

from __future__ import annotations

import argparse
import asyncio
import json
from random import Random
from time import time

import httpx

from style_evaluation.sandbox import (SEED, Blocked, FixedConfig, append_row, config_for,
                                     digest, finish, manifest, read_json, read_rows, run_directory, write_json)
from style_evaluation.observe import CallAudit, log_totals
from style_evaluation.scoring import PAIR, PROMPTS, REPLY, STATE, messages, reply_checks, swap_disagreements, validate
from style_evaluation.sources import Comparison, check_judgment_compatibility
from app.logging_utils import LlmPurpose, configure_logging, shutdown_logging

CONCURRENCY = 4


class Judge:
    def __init__(self, config, audit, client):
        self.config, self.audit, self.client = config, audit, client
        self.slots = asyncio.Semaphore(CONCURRENCY)

    async def vote(self, kind, key, case, *replies):
        prompt = messages(kind, case, *replies)
        material = json.loads(prompt[1]["content"])
        cfg = self.config
        payload = dict(model=cfg.model, messages=prompt, temperature=0, max_tokens=2048,
                       response_format={"type": "json_object"}, thinking={"type": "disabled"})
        headers = {"Authorization": f"Bearer {cfg.api_key}"}
        errors = []
        for retry in range(1, 4):
            if retry > 1:
                await asyncio.sleep(2 ** (retry - 1))
            async with self.slots:
                self.audit.check_failure()
                with self.audit.scope("judge", judge_task=kind, key=key, retry=retry) as group:
                    raw = reason = usage = error = None
                    started = time()
                    vote = None
                    try:
                        response = await self.client.post(cfg.base_url.rstrip("/") + "/chat/completions", json=payload, headers=headers)
                        response.raise_for_status()
                        data = response.json()
                        choice = data["choices"][0]
                        raw = choice["message"]["content"]
                        reason = choice["message"].get("reasoning_content")
                        usage = data.get("usage")
                        if choice.get("finish_reason") != "stop":
                            raise ValueError("裁判响应未正常结束")
                        vote = validate(kind, raw, material)
                    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
                        error = exc
                        errors.append(type(exc).__name__)
                    except asyncio.CancelledError as exc:
                        error = exc
                        raise
                    finally:
                        self.audit.record(LlmPurpose.PLANNER, title="第六阶段隔离裁判", prompt=prompt,
                                          response=raw, reasoning=reason, error=error, started=started, model=cfg.model,
                                          extra={"task": kind, "usage": usage, "temperature": 0, "max_tokens": 2048})
                        group["logs"][-1]["parsed"] = vote is not None
                    if vote is not None:
                        return vote, errors
        return None, errors


def reply_tasks(comparison):
    for key, row in comparison.results.items():
        case = comparison.cases[key[0]]
        if case["area"] == "calibration" or row["status"] not in {"delivered", "silence", "refuse"}:
            continue
        yield key, case, row


async def judge_replies(root, comparison, judge):
    async def evaluate(item):
        key, case, result = item
        vote, errors = await judge.vote(REPLY, key, case, result["reply"])
        return {"case": key[0], "repeat": key[1], "condition": key[2], "now": case["now"], "vote": vote, "errors": errors,
                "reply_digest": digest(result["reply"]), "checks": reply_checks(case, result["reply"], vote)}

    return await evaluate_batch(root / "reply-votes.jsonl", list(reply_tasks(comparison)), evaluate)


async def judge_states(root, comparison, judge):
    async def evaluate(case):
        eligible = case.get("opportunity", True)
        vote, errors = await judge.vote(STATE, case["id"], case) if eligible else (None, [])
        return {"id": case["id"], "case_digest": digest(case), "target": case["target"]["expected"],
                "eligible": eligible, "vote": vote, "errors": errors}

    return await evaluate_batch(root / "state-votes.jsonl", list(comparison.states.values()), evaluate)


async def judge_pairs(root, comparison, judge):
    eligible = sorted(key for key, pair in comparison.pairs.items()
                      if pair["eligible"] and comparison.cases[key[0]]["area"] != "calibration")
    rng = Random(SEED)
    swapped = set(rng.sample(eligible, (len(eligible) + 9) // 10))

    async def evaluate(item):
        key, pair = item
        case = comparison.cases[key[0]]
        order = pair["contrast"].split("/")
        Random(f"{SEED}:{key}").shuffle(order)
        replies = [comparison.results[(*key[:2], label)]["reply"] for label in order]
        vote = second = None
        errors = swapped_errors = []
        if pair["eligible"]:
            vote, errors = await judge.vote(PAIR, key, case, *replies)
            if key in swapped and vote is not None:
                second, swapped_errors = await judge.vote(PAIR, (*key, "swap"), case, *reversed(replies))
        differences = swap_disagreements(vote, second)
        return {**pair, "order": order, "vote": vote, "errors": errors, "swapped": second, "swap_errors": swapped_errors,
                "swap_expected": key in swapped, "swap_disagreements": differences, "reply_digests": [digest(reply) for reply in replies]}

    items = [(key, pair) for key, pair in comparison.pairs.items() if comparison.cases[key[0]]["area"] != "calibration"]
    return await evaluate_batch(root / "votes.jsonl", items, evaluate)


async def evaluate_batch(path, items, evaluate):
    with path.open("x", encoding="utf8"):
        pass
    result = []
    for start in range(0, len(items), CONCURRENCY):
        rows = await asyncio.gather(*(evaluate(item) for item in items[start:start + CONCURRENCY]), return_exceptions=True)
        errors = []
        for row in rows:
            if isinstance(row, BaseException):
                errors.append(row)
            else:
                append_row(path, row)
                result.append(row)
        if errors:
            raise errors[0]
    return result


async def run(root, source):
    comparison = Comparison(source)
    fixed = FixedConfig()
    run = manifest(fixed, kind="judgment", source=source.parents[1].name, generation_digest=comparison.digest,
                   prompt_digest=digest(PROMPTS), judge=dict(concurrency=CONCURRENCY, temperature=0, thinking=False,
                                                           budget=2048, timeout=max(60, fixed.config.planner.timeout_sec)))
    check_judgment_compatibility(comparison.manifest, run)
    if not read_json(source / "isolation.json")["unchanged"]:
        raise Blocked("生成批次隔离不通过")
    write_json(root / "manifest.json", run)
    state = {"outcome": "incomplete", "missing_generation": comparison.missing}
    audit = CallAudit(root / "calls.jsonl", fixed)
    try:
        configure_logging(config_for(root, fixed.config))
        async with httpx.AsyncClient(timeout=run["judge"]["timeout"], trust_env=False) as client:
            with audit.install():
                states = await judge_states(root, comparison, Judge(fixed.config.planner, audit, client))
                replies = await judge_replies(root, comparison, Judge(fixed.config.planner, audit, client))
                pairs = await judge_pairs(root, comparison, Judge(fixed.config.planner, audit, client))
        state.update(states=len(states), replies=len(replies), pairs=len(pairs),
                     vote_failures=sum(row["vote"] is None for row in states + replies + pairs if row.get("eligible", True)),
                     swap_failures=sum(row["swap_expected"] and row["swapped"] is None for row in pairs))
        if not any((states, replies, pairs)):
            raise Blocked("生成批次没有可交裁判的状态或输出")
        if not any((state["vote_failures"], state["swap_failures"], comparison.missing)):
            state["outcome"] = "complete"
        return int(state["outcome"] != "complete")
    except Blocked as error:
        state.update(outcome="blocked", reason=str(error))
        raise
    except BaseException as error:
        state.update(outcome="failed", reason=type(error).__name__)
        raise
    finally:
        shutdown_logging()
        if Comparison(source).digest != comparison.digest:
            state.update(outcome="failed", reason="生成资料在裁判运行时变化")
        state["requests"] = log_totals(read_rows(audit.path)) if audit.path.is_file() else {}
        finish(root, fixed, run, state)
        if state.get("reason") == "生成资料在裁判运行时变化":
            raise ValueError(state["reason"])


def main():
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        return asyncio.run(run(run_directory(), args.pairs_dir))
    except Blocked as error:
        print(f"阻塞：{error}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
