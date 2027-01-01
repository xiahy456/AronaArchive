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

"""用固定响应跑通观察、归纳、查源、修订和自动发布的离线链路。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

from style_fixtures import directory
from app.conversation import ConversationManager
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.long_term import (
    LongTermError,
    check_sources_period,
    induce_period,
    observe_period,
    revise_period,
    validate_induction_result,
    validate_revision_result,
)
from app.style.store import StyleStore


class CycleClient:
    def __init__(self):
        self.calls = []
        self.budgets = {}

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        payload = json.loads(user)
        self.calls.append((task, payload))
        self.budgets[task] = max_tokens
        if task == "style_observe":
            teacher = next(item for item in payload["targets"] if item["seq"] == 2)
            value = {
                "examined": payload["targets"],
                "scenes": [{"segment": item["segment"], "scene": "称呼交流"}
                           for item in payload["segments"]],
                "observations": [{
                    "segment": payload["segments"][0]["segment"],
                    "fact": "老师提出称呼要求",
                    "teacher": "老师说出以后适用的称呼",
                    "arona": "阿洛娜已经自然回应",
                    "possible": "可能形成表达约定",
                    "alternative": None,
                    "refs": [
                        {"seq": teacher["seq"], "revision": teacher["revision"], "part": 1,
                         "kind": "support", "for_seq": None, "quote": "以后叫我老师吧"},
                        {"seq": 1, "revision": 1, "part": None, "kind": "object",
                         "for_seq": teacher["seq"], "quote": "好呀，老师。"},
                    ],
                }],
            }
        elif task == "style_induce":
            item = payload["items"][0]
            support = next(
                ref["id"] for ref in payload["refs"]
                if ref["id"] in item["refs"] and ref["speaker"] == "老师"
            )
            value = {
                "examined": [entry["id"] for entry in payload["items"]],
                "findings": [{
                    "id": "f1", "content": "在老师提出称呼约定时，阿洛娜会自然接住这个称呼。",
                    "scope": "称呼交流",
                    "alternative": "也可能只是这一次的自然回应",
                    "groups": [[support]], "counter": [], "context": [],
                }],
            }
        elif task == "style_check_sources":
            topic = payload["topics"][0]["id"]
            target = payload["targets"][0]
            message = next(row for row in payload["messages"] if row["seq"] == target["seq"])
            value = {
                "examined": [item["id"] for item in payload["topics"]],
                "matches": [{
                    "topic": topic, "relation": "support", "explicit": True,
                    "ref": next(part["ref"] for part in message["parts"] if part["text"] == "以后叫我老师吧"),
                    "quote": "以后叫我老师吧", "context": [],
                }],
            }
        elif task == "style_revise":
            support = next(ref["id"] for ref in payload["refs"] if ref["speaker"] == "老师")
            value = {
                "base_version": payload["base_version"],
                "reviews": [],
                "changes": [{
                    "op": "add", "target_id": None, "merged_ids": [],
                    "content": "平时对话里，阿洛娜会称呼老师为「老师」。",
                    "support": [support], "counter": [], "context": [], "retain": [],
                    "reason_code": "new",
                }],
                "links": [], "explicit_refs": [],
            }
        elif task == "style_revision_verify":
            value = {"accepted": True, "code": "ok",
                     "summaries": [False] * len(payload["proposal"]["changes"])}
        else:
            raise AssertionError(f"unexpected task: {task}")
        if validate is not None:
            validate(value)
        return StyleCallResult(
            StyleCallStatus.OK, call_id=f"cycle-{len(self.calls)}", value=value,
            content=json.dumps(value, ensure_ascii=False),
        )


async def run_cycle(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        history.append("s", "assistant", "好呀，老师。", at=datetime(2026, 12, 31, 12, 0))
        teacher_seq = history.append(
            "s", "user", "", method="message", at=datetime(2026, 12, 31, 12, 0, 2),
            qq_parts=[{"message_id": "qq-first", "text": "想起来一件事。"},
                      {"message_id": "qq-preference", "text": "以后叫我老师吧"}],
        )
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        try:
            store.initialize_learning_scope(0, history.changes, backfill_enabled=False)
            client = CycleClient()
            common = dict(
                start=datetime(2026, 12, 31).timestamp(),
                end=datetime(2027, 1, 1).timestamp(),
                high=history.high_water, change_id=history.changes,
            )
            observed = await observe_period(
                store, history, client, kind="daily", period_key="2026-12-31", **common
            )
            assert observed["observations"] == 1
            induced = await induce_period(
                store, history, client, period_key="2026-12-31", mode="weekly", **common
            )
            assert induced["findings"] == 1
            checked = await check_sources_period(
                store, history, client, period_key="2026-12-31", mode="weekly",
                finding_run_id=induced["run"], **common
            )
            assert len(checked["matches"]) == 1
            revised = await revise_period(
                store, history, client, mode="weekly", period_key="2026-12-31",
                finding_run_id=induced["run"], **common
            )
            assert revised["changed"] == 1
            assert "称呼老师" in store.snapshot().block
            [(habit_id, habit)] = store.list().items()
            assert habit["source"] == "explicit"
            assert store.db.execute("SELECT through_seq FROM decisions").fetchone()[0] == teacher_seq
            [evidence] = store.evidence(habit_id, habit["revision"])
            assert (evidence["seq"], evidence["source_revision"], evidence["message_id"]) == (
                teacher_seq, 1, "qq-preference",
            )
            assert [task for task, _payload in client.calls] == [
                "style_observe", "style_induce", "style_check_sources",
                "style_revise", "style_revision_verify",
            ]
            assert set(client.budgets.values()) == {32_768}
        finally:
            store.close()
    finally:
        history.close()


def revision_contract():
    """首次修订没有 subjects 时，候选只能走 add，不能伪装成旧习惯 review。"""
    valid = {
        "base_version": 0,
        "reviews": [],
        "changes": [{
            "op": "add", "target_id": None, "merged_ids": [],
            "content": "面对面交流中，阿洛娜称呼老师为「老师」。",
            "support": ["r1"], "counter": [], "context": [], "retain": [],
            "reason_code": "new",
        }],
        "links": [], "explicit_refs": [],
    }
    checked = validate_revision_result(
        valid, base_version=0, subjects=[], ref_ids={"r1"}, habit_ids=set()
    )
    assert checked["changes"][0]["op"] == "add"
    invalid = dict(valid)
    invalid["reviews"] = [{
        "id": "finding:one", "revision": 1, "result": "keep", "refs": ["r1"]
    }]
    try:
        validate_revision_result(invalid, base_version=0, subjects=[], ref_ids={"r1"}, habit_ids=set())
    except LongTermError as exc:
        assert exc.args[0] == "review_shape"
    else:
        raise AssertionError("首次修订不能把 finding id 写入 reviews")


def correction_contract():
    subjects = [{"id": 1, "revision": 1}]
    change = {
        "op": "update", "target_id": 1, "merged_ids": [], "content": "平常地应声。",
        "support": ["r2"], "counter": [], "context": [],
        "retain": [{"id": 1, "revision": 1, "refs": ["r1"]}], "reason_code": "clarify",
    }
    proposal = {
        "base_version": 1, "reviews": [dict(subjects[0], result="revise", refs=["r2"])],
        "changes": [change], "links": [], "explicit_refs": ["r2"],
    }
    options = dict(base_version=1, subjects=subjects, ref_ids={"r1", "r2"}, habit_ids={1})
    assert validate_revision_result(proposal, **options)["changes"] == [change]
    for bad_change, code in (
        (dict(change, retain=["r1"]), "revision_retain"),
        (dict(change, retain="仍平常地应声。"), "revision_retain"),
        (dict(change, op="disable", counter=["r2"], retain=[]), "revision_content"),
    ):
        try:
            validate_revision_result(dict(proposal, changes=[bad_change]), **options)
        except LongTermError as exc:
            assert exc.args[0] == code
        else:
            raise AssertionError(f"修订不应接受 {code}")


def induction_contract():
    """归纳的 examined 只能原样回显字符串 ID，不能变成模型自定义的审查对象。"""
    valid = {"examined": ["item-1"], "findings": []}
    checked = validate_induction_result(valid, item_ids=["item-1"], ref_ids=set())
    assert checked["examined"] == ["item-1"]
    invalid = {"examined": [{"id": "item-1", "status": "跳过"}], "findings": []}
    try:
        validate_induction_result(invalid, item_ids=["item-1"], ref_ids=set())
    except LongTermError as exc:
        assert exc.args[0] == "induce_examined"
    else:
        raise AssertionError("归纳 examined 不能接受对象数组")
    finding = {"id": "f1", "content": "可能的共识", "scope": "某个场合", "alternative": None,
               "counter": [], "context": []}
    options = dict(item_ids=["item-1"], ref_ids={"r1", "r2", "r3"}, interactions={"r1": "i1", "r2": "i1", "r3": "i2"})
    assert validate_induction_result(dict(valid, findings=[dict(finding, groups=[["r1", "r2"], ["r3"]])]), **options)
    for groups, error in (([["r1"], ["r1"]], "finding_duplicate_source"),
                          ([["r1", "r1"]], "finding_duplicate_source"),
                          ([["r1"], ["r2"]], "finding_duplicate_interaction")):
        try:
            validate_induction_result(dict(valid, findings=[dict(finding, groups=groups)]), **options)
        except LongTermError as exc:
            assert str(exc) == error
        else:
            raise AssertionError("同一原文或轮次不能作为独立支持重复计证")


def main():
    induction_contract()
    revision_contract()
    correction_contract()
    asyncio.run(run_cycle(directory() / "style_learning_cycle"))
    print("长期学习五步模型链路和自动发布通过")


if __name__ == "__main__":
    main()

