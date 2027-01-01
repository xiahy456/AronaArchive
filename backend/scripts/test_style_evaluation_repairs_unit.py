# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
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

"""第六阶段首败的定向回归。"""

from __future__ import annotations

import asyncio
import json
from contextlib import closing

from style_evaluation.sandbox import run_directory
from style_evaluation.scoring import AXES, pair_stats, swap_disagreements
from test_style_learning_cycle_unit import run_cycle
from test_style_learning_scope_unit import source_context_contract
from app.conversation import ConversationManager
from app.planner.prompts import select_planner_system
from app.style.anchors import _interaction_groups, validate_proposal as validate_anchor
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.feedback import ProposalError, build_feedback_material, validate_proposal
from app.style.long_term import LongTermError, _reference_messages, revise_period, validate_source_result
from app.style.schema import Change, ChangeSet, EvidenceRef
from app.style.store import Conflict, StyleStore


def reject(function, error, message):
    try:
        function()
    except error as exc:
        assert message in str(exc), exc
    else:
        raise AssertionError(f"未拒绝：{message}")


def feedback_batch(root):
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(StyleStore(root / "style.db", history.persist_path, create=True)) as store):
        history.append("s", "assistant", "换话题前的旧台词。")
        history.clear()
        store.initialize_learning_scope(history.high_water, 0, backfill_enabled=False)
        store.initialize_live_start(history.high_water, backfill_enabled=False)
        first = history.append("s", "user", "盒子终于合上了。", method="message")
        duplicate = history.append("s", "assistant", "这次成啦！", method="message",
                                    qq_parts=[{"message_id": "first", "text": "这次成啦！"}])
        store.mark_disabled_period(history.high_water)
        excluded = history.append("s", "assistant", "未授权上下文。")
        store.finish_disabled_period(history.high_water)
        history.append("s", "event", "老师上线", kind="arrive")
        delivered = history.append("s", "assistant", "这次成啦！我也高兴。", method="message",
                                   qq_parts=[{"message_id": "second", "text": "这次成啦！我也高兴。"}])
        feedback_text = "我说的是带『我也高兴』的那句，我喜欢这句的语气。"
        target = history.append("s", "user", feedback_text, method="message")
        later = history.append("s", "assistant", "这次成啦！我也高兴。", method="message")
        store.discover_feedback(history.high_water)
        assert store.queue_feedback_jobs(history.high_water) == 1
        job = store.claim_feedback_job()
        inputs = store.feedback_inputs_for_job(job["id"])
        material = build_feedback_material(store, history, inputs=inputs, job_id=job["id"])
        assert [row["seq"] for row in material["targets"]] == [first, target]
        assert [row["seq"] for row in material["messages"]] == [first, duplicate, delivered, target, later]
        support = dict(seq=target, revision=1, part=None, kind="support", for_seq=target, quote=feedback_text)
        reference = dict(seq=delivered, revision=1, part=0, kind="object", for_seq=target, quote="我也高兴。")

        def propose(ref):
            value = dict(base_version=0, examined=material["targets"], changes=[],
                         candidates=[dict(kind="anchor", use="庆祝语气", evidence=[support, ref])])
            return validate_proposal(value, material)

        [candidate] = propose(reference)["candidates"]
        assert candidate["evidence"][1]["message_id"] == "second"
        reject(lambda: propose(dict(reference, seq=later)), ProposalError, "evidence_role")
        reject(lambda: propose(dict(reference, seq=duplicate)), ProposalError, "evidence_quote")
        reject(lambda: propose(dict(reference, seq=excluded)), ProposalError, "evidence_missing")


def source_parts():
    rows = [dict(seq=13, revision=2, role="user", epoch=1, content="师徒称呼\n就这么说", parts=[], part_no=0),
            dict(seq=14, revision=1, role="user", epoch=1, method="message", direction="in", content="第一段\n第二段",
                 parts=[dict(part=0, text="第一段", message_id="a"), dict(part=2, text="第二段", message_id="b")], part_no=0)]
    first, second = _reference_messages(rows)
    assert first["ref"] == "13" and "part_no" not in first
    assert "ref" not in second and "text" not in second and second["parts"][1]["ref"] == "14:2"
    _, legacy = _reference_messages(rows, refs={"14:whole", "14:2"})
    assert legacy["parts"] == [dict(ref="14:whole", text="第一段\n第二段"), dict(text="第一段"),
                               dict(ref="14:2", text="第二段")]
    targets = [dict(seq=row["seq"], revision=row["revision"]) for row in rows]

    def check(ref, text):
        return validate_source_result(dict(examined=["x"], matches=[dict(topic="x", relation="support", explicit=True,
                                                                        ref=ref, quote=text, context=[])]),
                                      topic_ids=["x"], targets=targets, rows=rows)["matches"][0]

    assert check(first["ref"], "就这么说")["part_index"] == -1
    match = check(second["parts"][1]["ref"], "第二段")
    assert (match["seq"], match["revision"], match["part_index"], match["message_id"]) == (14, 1, 2, "b")
    reject(lambda: check("13:0", "就这么说"), LongTermError, "source_ref_missing")
    reject(lambda: check("14:whole", "第二段"), LongTermError, "source_ref_missing")
    reject(lambda: check("14", "第二段"), LongTermError, "evidence_quote")


async def revision_case(root, scenario):
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(StyleStore(root / "style.db", history.persist_path, create=True)) as store):
        store.initialize_learning_scope(0, 0, backfill_enabled=False)
        first = history.append("s", "user", "我只是吐槽的时候听着就好。")
        store.publish(ChangeSet(0, 1, "先前明确约定", (Change("add", content="老师来吐槽时，阿洛娜会听他说。",
                               source="explicit", evidence=(EvidenceRef(store.db_id, first, 1),), explicit_seq=first),),
                               automatic=True))
        recent = history.append("s", "user", "分享心情时不用出主意；我问办法时可以直接提建议。", method="message",
                                qq_parts=[{"message_id": "new", "text": "我问办法时可以直接提建议。"}])
        sent = history.append("s", "assistant", "懂啦。", method="message",
                              qq_parts=[{"message_id": "sent", "text": "懂啦。"}])
        common = dict(period_key="fixture", high=sent, change_id=store.status()["change_id"], start=None, end=None)
        induced = store.ensure_learning_run(kind="induce", period_key="weekly:fixture", high=sent, change_id=0)
        store.record_learning_object("learning_findings", object_id="correction", run_id=induced["id"], payload={})
        for seq, part, purpose in ((first, -1, "explicit_support"), (recent, 0, "explicit_counter"), (sent, 0, "context")):
            store.record_learning_ref(object_type="finding", object_id="correction", seq=seq, source_revision=1,
                                      part_index=part, purpose=purpose)
        calls = []

        class Client:
            async def complete(self, *, task, user, max_tokens, **kwargs):
                calls.append(task)
                payload = json.loads(user)
                assert max_tokens == 32_768
                if task == "style_revision_verify":
                    assert payload["proposal"]["changes"][0]["explicit_seq"] == recent
                    if scenario == "recall":
                        assert history.recall("new") == recent
                    accepted = scenario != "omission"
                    value = dict(accepted=accepted, code="ok" if accepted else "omission", summaries=[False] if accepted else [])
                else:
                    assert task == "style_revise"
                    [subject] = payload["subjects"]
                    assert payload["habits"][0]["decision_limit"] == {"through_seq": first, "requires_explicit": True}
                    assert payload["habits"][0]["can_revise"]
                    messages = {row["seq"]: row for row in payload["messages"]}
                    old = messages[first]["ref"]
                    new = messages[recent]["ref"]
                    context = messages[sent]["ref"]
                    assert {old, new, context} == {ref["id"] for ref in payload["refs"]}
                    assert payload["refs"][0]["decision_limit"] == payload["habits"][0]["decision_limit"]
                    reviews = [dict(subject, result="revise", refs=[f"r{sent}" if scenario == "bad_ref" else context])]
                    change = dict(op="update", target_id=subject["id"], merged_ids=[], content="老师问办法时，阿洛娜可以直接给建议。",
                                  support=[old], counter=[] if scenario in {"stale", "duplicate"} else [new],
                                  context=[context], retain=[], reason_code="clarify")
                    if scenario == "duplicate":
                        change.update(op="add", target_id=None)
                    value = dict(base_version=1, reviews=reviews, changes=[change], links=[], explicit_refs=[])
                return StyleCallResult(StyleCallStatus.OK, value=value)

        error = LongTermError if scenario == "bad_ref" else Conflict
        failure = {"bad_ref": "review_refs", "stale": "更新的明确老师输入", "duplicate": "更新的明确老师输入", "recall": "变化"}
        try:
            result = await revise_period(store, history, Client(), mode="weekly", finding_run_id=induced["id"], **common)
        except error as exc:
            assert scenario in failure and failure[scenario] in str(exc), (scenario, exc)
        else:
            assert scenario not in failure
            assert result.get("rejected") == "omission" if scenario == "omission" else result["changed"] == 1
        store.reconcile()
        assert store.snapshot().version == (2 if scenario == "publish" else 1)
        expected_calls = ["style_revise"]
        if scenario in {"publish", "omission", "recall"}:
            expected_calls.append("style_revision_verify")
        assert calls == expected_calls
        [job] = [job for job in store.learning_jobs() if job["kind"] == "revise"]
        assert job["state"] == ("done" if scenario in {"publish", "omission"} else "failed")
        if scenario == "publish":
            refs = store.learning_refs_for_habit(1, 2)
            assert any(ref["seq"] == recent and ref["part_index"] == 0 for ref in refs)
            assert store.history_of(1)[-1]["through_seq"] == recent


def anchor_groups():
    def group_row(turn):
        return dict(epoch=0, turn_id=turn, group_seq=None)

    rows = {1: group_row("t1"), 2: group_row("t1"), 3: group_row("t2"),
            4: group_row("t3"), 5: group_row("t3"), 6: group_row("t4")}
    groups = _interaction_groups(rows, [dict(purpose="object", seq=2, for_seq=3),
                                       dict(purpose="object", seq=5, for_seq=6)], set(rows))
    assert groups[1] == groups[2] == groups[3] != groups[4] == groups[5] == groups[6]
    refs = [dict(id="r1", purpose="support", group=groups[1], speaker="老师", quote="做完啦。"),
            dict(id="r2", purpose="object", group=groups[2], speaker="阿洛娜", quote="终于顺溜啦", for_seq=3),
            dict(id="r3", purpose="support", group=groups[3], speaker="老师", quote="我喜欢这句。"),
            dict(id="r4", purpose="support", group=groups[4], speaker="老师", quote="这回也顺溜啦。")]
    candidate = dict(kind="shared", refs=[ref["id"] for ref in refs], original_refs=["r2"], subject=None)
    material = dict(anchor_version=1, habit_version=0, mode="learn", candidate=candidate, refs=refs,
                    habits=[], anchors=[], boundaries=[dict(stage="朋友")])
    proposal = dict(anchor_version=1, habit_version=0, op="add", targets=[], scene="老师聊起小进展", utterance="终于顺溜啦",
                    form="original", stages=["朋友"], refs=["r1", "r2", "r4"], habit_refs=[], reason="supported")
    validate_anchor(proposal, material)
    reject(lambda: validate_anchor(dict(proposal, refs=["r1", "r2", "r3"]), material), ValueError, "独立的双向互动")
    expanded = dict(proposal, utterance="终于顺溜啦！")
    reject(lambda: validate_anchor(expanded, material), ValueError, "逐字可核对")
    validate_anchor(dict(expanded, form="rewrite"), material)
    reject(lambda: validate_anchor(dict(proposal, utterance="这回也顺溜啦。"), material), ValueError, "逐字可核对")


def fact_boundary_and_swaps():
    for style in (False, True):
        for anchor in (False, True):
            for initiative in (False, True):
                prompt = select_planner_system(renderer_enabled=False, has_style=style, has_anchors=anchor, initiative=initiative)
                assert "正文只陈述已经确认的信息" in prompt and "不能暗示未经确认的路线" in prompt
    case = dict(id="fact", learning=["interactive", "scope"], category="正例", topic="事实",
                criteria={"applicability": "applies"})
    vote = dict.fromkeys(AXES, "A") | {"uncertain": ""}
    pair = dict(case="fact", contrast="H/Z", repeat=1, eligible=True, exposed=False,
                order=["H", "Z"], vote=vote, swapped=dict(vote))
    assert swap_disagreements(vote, vote) == list(AXES)
    score = pair_stats({"fact": case}, [pair], {})["H/Z"]
    assert not score["scores"] and score["order_dependent"] == dict.fromkeys(AXES, 1)
    pair["swapped"] = dict(vote, task="B")
    score = pair_stats({"fact": case}, [pair], {})["H/Z"]
    assert score["scores"]["task"]["score"] == 1 and "intent" not in score["scores"]
    assert pair["vote"] == vote and pair["swapped"]["task"] == "B"


async def main(root):
    feedback_batch(root / "feedback")
    source_parts()
    source_context_contract()
    await run_cycle(root / "cycle")
    for name in ("bad_ref", "stale", "duplicate", "publish", "omission", "recall"):
        await revision_case(root / name, name)
    anchor_groups()
    fact_boundary_and_swaps()


if __name__ == "__main__":
    asyncio.run(main(run_directory()))
    print("第六阶段定向回归通过：批量反馈、分段查源、修订保护、锚定来源、事实边界和换序计分")
