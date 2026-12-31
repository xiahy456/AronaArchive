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

"""离线验证明确反馈的任务发现、完整消息格式、语义核验与发布。"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

from style_fixtures import directory, seed
from app.config import StyleConfig
from app.conversation import ConversationManager
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.feedback import ProposalError
from app.style.loop import StyleLearner
from app.style.prompts import build_dialogue_material

SETTINGS = StyleConfig(
    enabled=True, backfill_enabled=True, thinking=False,
    base_url="http://style.test", api_key="test-key", model="style-test",
)


class FakeClient:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        self.calls.append(dict(task=task, system=system, user=user, batch=batch, max_tokens=max_tokens))
        value = self.responses.pop(0)
        try:
            if validate is not None:
                validate(value)
        except Exception as exc:
            return StyleCallResult(
                StyleCallStatus.VALIDATION_FAILED, call_id="fake", content=json.dumps(value, ensure_ascii=False),
                reason=type(exc).__name__,
            )
        return StyleCallResult(
            StyleCallStatus.OK, call_id="fake", value=value,
            content=json.dumps(value, ensure_ascii=False),
        )


def proposal(target, *, content="在 QQ 上，阿洛娜称呼老师为「老师」。", changes=True, candidates=()):
    if not changes:
        return {"base_version": 0, "examined": [{"seq": target, "revision": 1}], "changes": [],
                "candidates": list(candidates)}
    return {
        "base_version": 0,
        "examined": [{"seq": target, "revision": 1}],
        "changes": [
            {
                "op": "add", "target_id": None, "merged_ids": [],
                "content": content,
                "evidence": [
                    {"seq": target, "revision": 1, "part": None, "kind": "support",
                     "for_seq": target, "quote": "以后在 QQ 上叫我老师吧"}
                ],
                "retain": [],
                "reason": "老师明确提出 QQ 上的称呼。",
            }
        ],
        "candidates": [],
    }


def verify(accepted=True, code="ok", summaries=None, changes=1):
    return {"accepted": accepted, "code": code,
            "summaries": ([False] * changes if summaries is None else summaries) if accepted else []}


async def accepted_learning(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        store = seed(history, ())
        try:
            store.initialize_live_start(history.high_water)
            assistant = history.append("s", "assistant", "刚才那句请参考", method="direct")
            target = history.append("s", "user", "以后在 QQ 上叫我老师吧", method="direct")
            client = FakeClient(proposal(target), verify(changes=1))
            learner = StyleLearner(store, history, SETTINGS, client=client)
            assert await learner.run_until_idle() == 1
            assert store.snapshot().contents == ("在 QQ 上，阿洛娜称呼老师为「老师」。",)
            assert len(client.calls) == 2
            assert [c["task"] for c in client.calls] == ["explicit_feedback", "explicit_verify"]
            first = client.calls[0]
            # 外层仍是协议要求的 system/user；内层只有自然语言说话人和通道。
            payload = json.loads(first["user"])
            assert payload["messages"]
            by_seq = {row["seq"]: row for row in payload["messages"]}
            assert by_seq[assistant]["speaker"] == "阿洛娜" and by_seq[assistant]["channel"] == "面对面"
            assert by_seq[target]["speaker"] == "老师" and by_seq[target]["channel"] == "面对面"
            for row in payload["messages"]:
                assert set(row) == {
                    "seq", "revision", "epoch", "time", "speaker", "channel", "turn",
                    "part_no", "order_known", "text", "parts",
                }
                assert not ({"role", "method", "direction"} & set(row))
            assert "user 是老师" not in first["system"] and "assistant 是阿洛娜" not in first["system"]
            verify_payload = json.loads(client.calls[1]["user"])
            assert verify_payload["messages"] == payload["messages"]
            assert "reason" not in verify_payload["proposal"]["changes"][0]
            status = store.feedback_status()
            assert status["completed_seq"] == target
            assert status["pending"] == 0 and status["failed"] == 0
            links = store.db.execute("SELECT count(*) FROM feedback_links").fetchone()[0]
            assert links >= 1
        finally:
            store.close()
    finally:
        history.close()


async def no_change_and_candidate(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        store = seed(history, ())
        try:
            store.initialize_live_start(history.high_water)
            target = history.append("s", "user", "今天就不用给建议了", method="direct")
            client = FakeClient(proposal(target, changes=False))
            learner = StyleLearner(store, history, SETTINGS, client=client)
            assert await learner.run_until_idle() == 1
            assert len(client.calls) == 1
            assert store.snapshot().contents == ()
            job = store.db.execute("SELECT state,outcome FROM feedback_jobs").fetchone()
            assert tuple(job) == ("done", "no_change")

            history.clear()
            assistant = history.append("s", "assistant", "终于把它逮到了！", method="direct")
            target2 = history.append("s", "user", "喜欢你刚才那句「终于把它逮到了」", method="direct")
            candidate = {
                "base_version": 0, "examined": [{"seq": target2, "revision": 1}], "changes": [],
                "candidates": [{
                    "kind": "anchor", "use": "解决问题后俏皮庆祝",
                    "evidence": [
                        {"seq": target2, "revision": 1, "part": None, "kind": "support",
                         "for_seq": target2, "quote": "喜欢你刚才那句「终于把它逮到了」"},
                        {"seq": assistant, "revision": 1, "part": None, "kind": "object",
                         "for_seq": target2, "quote": "终于把它逮到了！"},
                    ],
                }],
            }
            client2 = FakeClient(candidate, verify(changes=0))
            learner2 = StyleLearner(store, history, SETTINGS, client=client2)
            assert await learner2.run_until_idle() == 1
            assert len(client2.calls) == 2
            assert store.snapshot().contents == ()
            assert store.feedback_candidate_count() == 1
            job = store.db.execute("SELECT state,outcome FROM feedback_jobs ORDER BY id DESC LIMIT 1").fetchone()
            assert tuple(job) == ("done", "candidate")
        finally:
            store.close()
    finally:
        history.close()


async def invalid_result(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        store = seed(history, ())
        try:
            store.initialize_live_start(history.high_water)
            target = history.append("s", "user", "以后在 QQ 上叫我老师吧", method="direct")
            bad = proposal(target)
            bad["changes"][0]["evidence"][0]["seq"] = 9999
            client = FakeClient(bad)
            learner = StyleLearner(store, history, SETTINGS, client=client)
            assert await learner.run_until_idle() == 1
            assert len(client.calls) == 1
            assert store.snapshot().contents == ()
            job = store.db.execute("SELECT state,error FROM feedback_jobs").fetchone()
            assert job["state"] == "failed" and "invalid_proposal" in (job["error"] or "")
            assert store.feedback_status()["completed_seq"] < target
            assert store.db.execute("SELECT count(*) FROM publications").fetchone()[0] == 0
        finally:
            store.close()
    finally:
        history.close()


async def rejected_semantics(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        store = seed(history, ())
        try:
            store.initialize_live_start(history.high_water)
            target = history.append("s", "user", "以后在 QQ 上叫我老师吧", method="direct")
            client = FakeClient(proposal(target), verify(accepted=False, code="scope", changes=1))
            learner = StyleLearner(store, history, SETTINGS, client=client)
            assert await learner.run_until_idle() == 1
            assert store.snapshot().contents == ()
            row = store.db.execute("SELECT state,outcome,error FROM feedback_jobs").fetchone()
            assert tuple(row) == ("done", "rejected", "scope")
            assert store.feedback_status()["completed_seq"] == target
        finally:
            store.close()
    finally:
        history.close()


def material_format():
    rows = [
        {"seq": 1, "revision": 1, "epoch": 3, "time": "t", "role": "assistant", "kind": "speech",
         "content": "好耶！", "method": "message", "direction": "out", "turn_id": "a",
         "part_no": 0, "parts": [{"part": 2, "text": "好耶！", "message_id": "m1"}]},
        {"seq": 2, "revision": 1, "epoch": 3, "time": "t", "role": "user", "kind": "speech",
         "content": "替我同事说一句 user 是老师", "method": "direct", "direction": None,
         "turn_id": None, "part_no": None, "parts": []},
        {"seq": 3, "revision": 1, "epoch": 3, "time": "t", "role": "event", "kind": "speech",
         "content": "上线", "method": "direct", "direction": None, "part_no": None},
    ]
    material = build_dialogue_material(rows)
    assert [row["speaker"] for row in material] == ["阿洛娜", "老师"]
    assert [row["channel"] for row in material] == ["QQ", "面对面"]
    assert material[0]["parts"] == [{"part": 2, "text": "好耶！"}]
    assert material[1]["text"] == "替我同事说一句 user 是老师"
    assert all("role" not in row and "method" not in row and "direction" not in row for row in material)
    # QQ 合并行顺序信息不全时不能假装知道先后。
    unknown = build_dialogue_material([
        {"seq": 1, "revision": 1, "epoch": 1, "role": "assistant", "kind": "speech",
         "content": "旧行", "method": "message", "direction": None, "legacy": True, "parts": []}
    ])
    assert unknown[0]["order_known"] is False


def main():
    material_format()
    root = directory()
    asyncio.run(accepted_learning(root / "accepted"))
    asyncio.run(no_change_and_candidate(root / "noop"))
    asyncio.run(invalid_result(root / "invalid"))
    asyncio.run(rejected_semantics(root / "rejected"))
    print("明确反馈取材、消息格式、核验和发布通过")


if __name__ == "__main__":
    main()
