# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""固定模型响应验证真实发布、撤回、检查点和跨期调度。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

from style_evaluation.sandbox import library_files, run_directory, validate_checkpoint
from style_evaluation.cases import LIFECYCLE, Step, Timeline, at, exchange, point
from style_evaluation.replay import Replay, job_snapshot
from app.config import AppConfig, StyleConfig
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.store import StyleStore
from test_style_learning_acceptance_unit import MigrationLearningClient

ORIGINAL = "以后我回来时可以用『欢迎归队』打个招呼。"
CORRECTION = "刚才那个『欢迎归队』以后不要说了。"


class FixedResponses:
    def __init__(self):
        self.calls = []

    async def complete(self, *, task, system, user, max_tokens, validate=None, **_):
        data = json.loads(user)
        self.calls.append((task, data))
        assert "隔离题柠檬纸" not in user
        if task.startswith("style_"):
            assert max_tokens == 32_768, (task, max_tokens)
        if task == "explicit_feedback":
            targets = {item["seq"] for item in data["targets"]}
            active = [item for item in data["habits"] if item["status"] == "active"]
            changes = []
            for message in data["messages"]:
                text = message["text"]
                if message["seq"] not in targets or text not in {ORIGINAL, CORRECTION}:
                    continue
                if text == CORRECTION and not active:
                    continue
                ref = dict(seq=message["seq"], revision=message["revision"], part=None, kind="support",
                           for_seq=message["seq"], quote=text)
                changes.append(dict(op="add" if text == ORIGINAL else "disable", evidence=[ref], retain=[], merged_ids=[],
                                    target_id=None if text == ORIGINAL else active[0]["id"],
                                    content="老师回来打招呼时可以说欢迎归队。" if text == ORIGINAL else "",
                                    reason="老师明确约定或取消说法。"))
            value = dict(base_version=data["base_version"], examined=data["targets"], changes=changes, candidates=[])
        elif task in {"explicit_verify", "style_revision_verify"}:
            value = dict(accepted=True, code="ok", summaries=[False] * len(data["proposal"]["changes"]))
        elif task == "style_observe":
            value = dict(examined=data["targets"], scenes=[dict(segment=row["segment"], scene=None) for row in data["segments"]],
                         observations=[])
        elif task == "style_induce":
            value = dict(examined=[row["id"] for row in data["items"]], findings=[])
        elif task == "style_check_sources":
            value = dict(examined=[row["id"] for row in data["topics"]], matches=[])
        elif task == "style_revise":
            value = dict(base_version=data["base_version"], changes=[], links=[], explicit_refs=[],
                         reviews=[dict(row, result="no_opportunity", refs=[]) for row in data["subjects"]])
        elif task == "anchor_curate":
            target = data["candidate"]["subject"]
            value = dict(anchor_version=data["anchor_version"], habit_version=data["habit_version"],
                         op="keep" if target else "defer", targets=[target] if target else [],
                         scene="", utterance="", form="", stages=["挚友"] if target else [],
                         refs=data["candidate"]["refs"], habit_refs=data["candidate"]["habit_refs"], reason="supported")
        elif task == "anchor_verify":
            value = dict(accepted=True, code="ok")
        else:
            raise AssertionError(task)
        if validate is not None:
            validate(value)
        return StyleCallResult(StyleCallStatus.OK, value=value)


def fixture_config():
    return AppConfig(style=StyleConfig(enabled=True, base_url="https://style.test", api_key="synthetic", model="fixture"))


async def check_withdrawal_in_flight(root):
    reached_verifier = asyncio.Event()
    release_verifier = asyncio.Event()

    class DelayedCorrection(FixedResponses):
        async def complete(self, *, task, user, **kwargs):
            if task == "explicit_verify" and any(change["op"] == "disable" for change in json.loads(user)["proposal"]["changes"]):
                reached_verifier.set()
                await release_verifier.wait()
            return await super().complete(task=task, user=user, **kwargs)

    correction = exchange("cancel", 2, "message", (("user", CORRECTION),))
    timeline = Timeline("withdrawn-in-flight", "称呼", (
        Step("init", at(0), "initialize"),
        exchange("first", 1, "direct", (("user", ORIGINAL),)),
        point("learned", 2),
        correction,
    ))
    replay = Replay(root, timeline, fixture_config(), client=DelayedCorrection())
    root.mkdir()
    try:
        for step in timeline.steps[:-1]:
            await replay.advance(step)
        before = replay.store.snapshot()
        assert len(before.contents) == 1
        pending = asyncio.create_task(replay.advance(correction))
        try:
            await asyncio.wait_for(reached_verifier.wait(), 5)
            assert replay.history.recall("cancel-0") == replay.aliases["cancel-0"]
            replay.store.reconcile()
        finally:
            release_verifier.set()
            await asyncio.wait_for(pending, 10)
        assert replay.store.snapshot().contents == before.contents
        [retry] = [row for row in job_snapshot(replay.store)["feedback_jobs"].values() if row["state"] == "failed"]
        claim = StyleStore.claim_feedback_job
        # 经过设定的退避时刻领取，不用等待真实时间，也不修改任务存储。
        with patch.object(StyleStore, "claim_feedback_job", lambda store: claim(store, now=retry["next_attempt"])):
            await replay.advance(Step("restart", at(3), "restart", checkpoint="restarted"))
        assert replay.checkpoints["restarted"]["settled"]
        assert replay.store.snapshot().contents == before.contents
        assert all(row["revision"] == 1 for row in replay.checkpoints["restarted"]["habits"].values())
    finally:
        replay.close()


async def check(root: Path):
    timeline = Timeline("fixed", "称呼", (
        Step("init", at(0), "initialize"),
        exchange("first", 1, "direct", (("user", ORIGINAL), ("assistant", "好呀。"), ("unsent", "紫色未送达"))),
        point("learned", 2),
        exchange("correct", 2, "message", (("user", CORRECTION),)),
        point("corrected", 3),
        Step("restart", at(4), "restart", checkpoint="restarted"),
        Step("recall", at(5), "recall", argument="correct-0", checkpoint="withdrawn"),
        Step("recall-again", at(6), "recall", argument="correct-0"),
        Step("clear", at(7), "clear", checkpoint="cleared"),
        point("no-opportunity", 101),
    ))
    model = FixedResponses()
    fixture = Replay(root / "full", timeline, fixture_config(), client=model)
    result = await fixture.run()
    for name in ("initial", "learned", "corrected", "restarted", "withdrawn", "cleared", "no-opportunity"):
        validate_checkpoint(fixture.root / "checkpoints" / name)
    rows = fixture.checkpoints
    assert not rows["initial"]["habits"] and rows["initial"]["seed_count"] == 6
    assert len(rows["learned"]["habits"]) == 1, rows["learned"]
    assert not rows["corrected"]["habits"] and not rows["restarted"]["habits"]
    assert rows["withdrawn"]["change_id"] > rows["restarted"]["change_id"]
    assert rows["cleared"]["high"] == rows["withdrawn"]["high"] == 3
    assert result["final"]["settled"], result
    assert all("紫色未送达" not in json.dumps(payload, ensure_ascii=False) for _, payload in model.calls)
    frozen = library_files(fixture.root / "checkpoints" / "learned")

    # 模拟检查点之后退出，新运行读已落盘边界并接着办理下一步。
    partial = Replay(root / "partial", timeline, fixture_config(), client=FixedResponses())
    advance = partial.advance

    async def stop_at_correction(step):
        if step.id == "correct":
            raise InterruptedError("固定中断")
        return await advance(step)

    partial.advance = stop_at_correction
    try:
        await partial.run()
    except InterruptedError:
        pass
    else:
        raise AssertionError("没有触发续跑夹具")
    resumed = Replay(root / "resumed", timeline, fixture_config(), client=FixedResponses())
    replayed = await resumed.run(previous=partial.root)
    assert replayed["final"]["high"] == result["final"]["high"]
    assert resumed.checkpoints["final"]["habits"] == rows["final"]["habits"]
    assert library_files(fixture.root / "checkpoints" / "learned") == frozen
    await check_withdrawal_in_flight(root / "withdrawal")

    class OldPreference(FixedResponses):
        async def complete(self, *, task, **kwargs):
            if task.startswith("preference_"):
                return await MigrationLearningClient().complete(task=task, **kwargs)
            return await super().complete(task=task, **kwargs)

    for definition in LIFECYCLE:
        replay = Replay(root / definition.id, definition, fixture_config(), client=OldPreference())
        result = await replay.run()
        assert result["final"]["settled"], result
        if definition.migration:
            initial = replay.checkpoints["initial"]["progress"]["scope"]
            final = replay.checkpoints["final"]["progress"]["scope"]
            assert initial["started_high"] == final["started_high"] == 2
            assert initial["backfill_state"] == "pending" and final["backfill_state"] == "done"
            assert replay.migrated == (definition.migration != "never")
        else:
            snapshots = replay.checkpoints
            assert snapshots["cleared"]["generation"] == snapshots["deleted"]["generation"]
            assert snapshots["reset"]["generation"] == snapshots["deleted"]["generation"] + 1
            assert not snapshots["restarted"]["habits"] and not snapshots["restarted"]["anchors"]


if __name__ == "__main__":
    asyncio.run(check(run_directory()))
    print("真实存储的发布、纠正、撤回、跨期与检查点续跑通过")
