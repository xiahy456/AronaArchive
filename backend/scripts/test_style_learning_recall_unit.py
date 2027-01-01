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

"""撤回后的长期对象失效、幸存来源复核和无依据结案。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

from style_fixtures import directory
from app.conversation import ConversationManager
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.long_term import review_recalled_job
from app.style.schema import Change, ChangeSet, EvidenceRef
from app.style.store import StyleStore


class RecallClient:
    def __init__(self):
        self.calls = 0

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        self.calls += 1
        payload = json.loads(user)
        value = {
            "examined": payload["targets"],
            "scenes": [{"segment": item["segment"], "scene": None}
                       for item in payload["segments"]],
            "observations": [],
        }
        if validate is not None:
            validate(value)
        return StyleCallResult(
            StyleCallStatus.OK, call_id=f"recall-{self.calls}", value=value,
            content=json.dumps(value, ensure_ascii=False),
        )


class SurvivorRecallClient:
    def __init__(self):
        self.tasks = []

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        payload = json.loads(user)
        self.tasks.append(task)
        if task == "style_observe":
            row = payload["targets"][0]
            value = {
                "examined": payload["targets"],
                "scenes": [{"segment": item["segment"], "scene": None}
                           for item in payload["segments"]],
                "observations": [{
                    "segment": payload["segments"][0]["segment"],
                    "fact": "幸存原文仍可观察",
                    "teacher": "老师保留了这句话",
                    "arona": None,
                    "possible": "仍有待归纳材料",
                    "alternative": None,
                    "refs": [{
                        "seq": row["seq"], "revision": row["revision"],
                        "part": None, "kind": "support", "for_seq": None,
                        "quote": "保留这段要求",
                    }],
                }],
            }
        elif task == "style_induce":
            value = {
                "examined": [item["id"] for item in payload["items"]],
                "findings": [],
            }
        else:
            raise AssertionError(task)
        if validate is not None:
            validate(value)
        return StyleCallResult(
            StyleCallStatus.OK, call_id=f"survivor-{len(self.tasks)}", value=value,
            content=json.dumps(value, ensure_ascii=False),
        )


async def main_async(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        first = history.append("s", "assistant", "之前的回应", at=datetime(2026, 12, 1, 12, 0))
        second = history.append("s", "user", "保留这段要求", at=datetime(2026, 12, 1, 12, 0, 2))
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        try:
            store.initialize_learning_scope(history.high_water, history.changes, backfill_enabled=False)
            store.record_learning_object(
                "observations", object_id="old-observation", run_id="run-old",
                status="valid", payload={"fact": "旧观察"},
            )
            store.record_learning_ref(
                object_type="observation", object_id="old-observation", seq=second,
                source_revision=1, purpose="support",
            )
            # 同一个对象同时保留一条独立幸存引用，撤回第一条不应使其恢复旧载荷，
            # 但会登记定向复核任务。
            store.record_learning_ref(
                object_type="observation", object_id="old-observation", seq=first,
                source_revision=1, purpose="context",
            )
            history.recall("missing-message")
            # 直接制造可验证的变更：撤回 QQ 行会走实际 dialogue_changes 对账。
            turn = history.new_round()
            qq = history.append(
                "s", "user", "撤回这一句", at=datetime(2026, 12, 1, 12, 0, 3),
                method="message", qq_parts=[{"message_id": "r1", "text": "撤回这一句"}], turn=turn,
            )
            history.finish_round(turn)
            store.record_learning_object(
                "observations", object_id="qq-observation", run_id="run-qq",
                status="valid", payload={"fact": "QQ观察"},
            )
            store.record_learning_ref(
                object_type="observation", object_id="qq-observation", seq=qq,
                source_revision=1, purpose="support",
            )
            history.recall("r1")
            store.reconcile()
            invalid = store.db.execute(
                "SELECT invalid,status,payload FROM observations WHERE id='qq-observation'"
            ).fetchone()
            assert invalid["invalid"] == "recall" and invalid["status"] == "invalid"
            assert invalid["payload"] == "{}"
            job = store.claim_learning_job_kind("recall")
            assert job is not None and job["payload"]["object_id"] == "qq-observation"
            client = RecallClient()
            result = await review_recalled_job(store, history, client, job)
            assert result["status"] == "no_surviving_source"
            assert client.calls == 0
            done = store.db.execute(
                "SELECT state FROM learning_jobs WHERE id=?", (job["id"],)
            ).fetchone()[0]
            assert done == "done"
        finally:
            store.close()
    finally:
        history.close()


async def survivor_async(root, *, skipped_history=False):
    history = ConversationManager(persist_path=root / "dialogue.db")
    store = None
    try:
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        if not skipped_history:
            store.initialize_learning_scope(history.high_water, history.changes, backfill_enabled=False)
        history.append("s", "assistant", "之前的回应", at=datetime(2026, 12, 1, 12, 0))
        teacher = history.append("s", "user", "保留这段要求", at=datetime(2026, 12, 1, 12, 0, 2))
        if skipped_history:
            store.initialize_learning_scope(history.high_water, history.changes, backfill_enabled=False)
        store.record_learning_object(
            "observations", object_id="survivor-source", run_id="old-run",
            status="valid", payload={"fact": "旧观察"},
        )
        store.record_learning_ref(
            object_type="observation", object_id="survivor-source", seq=teacher,
            source_revision=1, purpose="support",
        )
        run = store.ensure_learning_run(
            kind="recall", period_key="survivor", high=history.high_water,
            change_id=history.changes,
        )
        job = store.create_learning_job(
            run["id"], kind="recall", payload={
                "object_type": "observation", "object_id": "survivor-source",
            }, dedupe="survivor-recall",
        )
        claimed = store.claim_learning_job_kind("recall")
        assert claimed is not None and claimed["id"] == job["id"]
        client = SurvivorRecallClient()
        result = await review_recalled_job(store, history, client, claimed)
        if skipped_history:
            assert result["status"] == "no_surviving_source" and client.tasks == []
            assert not store.learning_objects("observations", run_id=run["id"])
            return
        assert result["status"] == "reobserved"
        assert client.tasks == ["style_observe", "style_induce"]
        assert result["findings"] == 0
        assert store.learning_objects("observations", run_id=run["id"])
    finally:
        if store is not None:
            store.close()
        history.close()


class FullSurvivorClient:
    def __init__(self, survivor_text: str):
        self.tasks = []
        self.survivor_text = survivor_text

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        payload = json.loads(user)
        self.tasks.append(task)
        if task == "style_observe":
            target = payload["targets"][0]
            value = {
                "examined": payload["targets"],
                "scenes": [{"segment": item["segment"], "scene": "幸存要求"}
                           for item in payload["segments"]],
                "observations": [{
                    "segment": payload["segments"][0]["segment"],
                    "fact": "有一条独立幸存要求",
                    "teacher": "老师明确说出要求", "arona": None,
                    "possible": "仍待查原文", "alternative": None,
                    "refs": [{"seq": target["seq"], "revision": target["revision"],
                              "part": None, "kind": "support", "for_seq": None,
                              "quote": self.survivor_text}],
                }],
            }
        elif task == "style_induce":
            item = payload["items"][0]
            teacher = next(ref["id"] for ref in payload["refs"]
                           if ref["id"] in item["refs"] and ref["speaker"] == "老师")
            value = {
                "examined": [row["id"] for row in payload["items"]],
                "findings": [{
                    "id": "survivor", "content": "幸存原话支持新的表达倾向。",
                    "scope": "仅由幸存要求限定的场合", "alternative": None,
                    "groups": [[teacher]], "counter": [], "context": [],
                }],
            }
        elif task == "style_check_sources":
            topic = payload["topics"][0]["id"]
            target = payload["targets"][0]
            row = next(item for item in payload["messages"]
                       if item["seq"] == target["seq"])
            value = {
                "examined": [row["id"] for row in payload["topics"]],
                "matches": [{
                    "topic": topic, "relation": "support", "explicit": False,
                    "seq": target["seq"], "revision": target["revision"],
                    "part": None, "quote": row["text"], "context": [],
                }],
            }
        elif task == "style_revise":
            subject = payload["subjects"][0]
            ref = next(item["id"] for item in payload["refs"]
                       if item["speaker"] == "老师")
            value = {
                "base_version": payload["base_version"],
                "reviews": [dict(subject, result="revise", refs=[ref])],
                "changes": [{
                    "op": "update", "target_id": subject["id"], "merged_ids": [],
                    "content": "老师只在幸存前提起过要求，阿洛娜仍会认真听他说完。",
                    "support": [ref], "counter": [], "context": [],
                    "retain": [], "reason_code": "survivor",
                }],
                "links": [], "explicit_refs": [],
            }
        elif task == "style_revision_verify":
            value = {"accepted": True, "code": "ok", "summaries": [False]}
        else:
            raise AssertionError(task)
        if validate is not None:
            validate(value)
        return StyleCallResult(
            StyleCallStatus.OK, call_id=f"full-{len(self.tasks)}", value=value,
            content=json.dumps(value, ensure_ascii=False),
        )


async def survivor_full_chain(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    survivor_text = "后来再说，保留这段要求"
    try:
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        try:
            store.initialize_learning_scope(0, 0, backfill_enabled=False)
            at = datetime(2026, 12, 1, 12, 0)
            history.append("s", "assistant", "之前的回应", at=at)
            withdrawn = history.append(
                "s", "user", "第一次要求", at=at + timedelta(seconds=2), method="message",
                qq_parts=[{"message_id": "withdraw", "text": "第一次要求"}],
            )
            survivor = history.append("s", "user", survivor_text, at=at + timedelta(seconds=4))
            store.publish(ChangeSet(
                0, 1, "旧推断", (
                    Change("add", content="旧理解", source="inferred", evidence=(
                        EvidenceRef(history.db_id, withdrawn, 1, "withdraw"),
                        EvidenceRef(history.db_id, survivor, 1),
                    )),
                ), automatic=True, synthetic=True,
            ))
            store.record_learning_object(
                "observations", object_id="old-observation", run_id="old",
                status="valid", payload={"fact": "同时依赖两条要求"},
            )
            store.record_learning_ref(
                object_type="observation", object_id="old-observation",
                seq=withdrawn, source_revision=1, purpose="support",
            )
            store.record_learning_ref(
                object_type="observation", object_id="old-observation",
                seq=survivor, source_revision=1, purpose="support",
            )
            history.recall("withdraw")
            store.reconcile()
            assert store.snapshot().version == 2
            assert store.snapshot().contents == ()
            job = store.claim_learning_job_kind("recall")
            assert job is not None
            client = FullSurvivorClient(survivor_text)
            result = await review_recalled_job(store, history, client, job)
            assert result["status"] == "reobserved" and result["changed"] == 1
            assert client.tasks == [
                "style_observe", "style_induce", "style_check_sources",
                "style_revise", "style_revision_verify",
            ]
            assert store.snapshot().version == 3
            assert store.snapshot().contents == (
                "老师只在幸存前提起过要求，阿洛娜仍会认真听他说完。",
            )
            assert [ref["seq"] for ref in store.evidence(1, 2)] == [survivor]
            assert store.db.execute(
                "SELECT count(*) FROM evidence_refs WHERE habit_id=1 AND revision=2 AND seq=?",
                (withdrawn,),
            ).fetchone()[0] == 0
        finally:
            store.close()
    finally:
        history.close()


def main():
    asyncio.run(main_async(directory() / "style_learning_recall"))
    asyncio.run(survivor_async(directory() / "style_learning_recall_survivor"))
    asyncio.run(survivor_async(directory() / "style_learning_recall_excluded", skipped_history=True))
    asyncio.run(survivor_full_chain(directory() / "style_learning_recall_full"))
    print("撤回后的长期对象失效和定向重审通过")


if __name__ == "__main__":
    main()

