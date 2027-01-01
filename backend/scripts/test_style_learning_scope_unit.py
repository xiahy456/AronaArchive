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

"""第四阶段观察材料和严格来源引用校验。"""

from __future__ import annotations

import asyncio
import json
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace

from style_fixtures import directory
from app.config import StyleConfig
from app.conversation import ConversationManager
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.long_term import (
    LongTermError,
    observation_material,
    validate_source_result,
    validate_observation_result,
    observe_period,
)
from app.style.long_term_loop import StyleLongTermWorker
from app.style.loop import StyleLearner
from app.style.store import StyleStore


SETTINGS = StyleConfig(
    enabled=True, backfill_enabled=True, thinking=False,
    base_url="http://style.test", api_key="test", model="style-test",
)


class FakeClient:
    def __init__(self, value):
        self.value = value
        self.calls = []

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        self.calls.append((task, system, json.loads(user), max_tokens, batch))
        if validate is not None:
            validate(self.value)
        return StyleCallResult(
            StyleCallStatus.OK, call_id="observe-fake", value=self.value,
            content=json.dumps(self.value, ensure_ascii=False),
        )


def build_history(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    now = datetime(2026, 12, 31, 12, 0)
    assistant = history.append("s", "assistant", "好呀，老师。", at=now)
    target = history.append("s", "user", "以后叫我老师吧", at=now + timedelta(seconds=2))
    return history, assistant, target


async def accepted(root):
    history, assistant, target = build_history(root)
    try:
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        try:
            store.initialize_learning_scope(
                history.high_water, history.changes, backfill_enabled=True
            )
            material = observation_material(
                history,
                start=datetime(2026, 12, 31).timestamp(),
                end=datetime(2027, 1, 1).timestamp(),
                high=history.high_water,
            )
            valid = {
                "examined": material["targets"],
                "scenes": [{"segment": item["segment"], "scene": "称呼交流"}
                           for item in material["segments"]],
                "observations": [{
                    "segment": "s1",
                    "fact": "老师提出称呼要求",
                    "teacher": "提出以后使用称呼",
                    "arona": "之前成功发出回应",
                    "possible": "可能形成表达约定",
                    "alternative": None,
                    "refs": [
                        {"seq": target, "revision": 1, "part": None, "kind": "support",
                         "for_seq": None, "quote": "以后叫我老师吧"},
                        {"seq": assistant, "revision": 1, "part": None, "kind": "object",
                         "for_seq": target, "quote": "好呀，老师。"},
                    ],
                }],
            }
            checked = validate_observation_result(valid, material)
            assert len(checked["observations"]) == 1
            client = FakeClient(valid)
            result = await observe_period(
                store, history, client, kind="daily", period_key="2026-12-30",
                start=datetime(2026, 12, 31).timestamp(),
                end=datetime(2027, 1, 1).timestamp(),
                high=history.high_water,
                change_id=history.changes,
            )
            assert result["observations"] == 1
            assert store.learning_status()["runs"]["done"] >= 1
        finally:
            store.close()
    finally:
        history.close()


def rejected_quote(root):
    history, _assistant, target = build_history(root)
    try:
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        try:
            store.initialize_learning_scope(
                history.high_water, history.changes, backfill_enabled=True
            )
            material = observation_material(
                history,
                start=datetime(2026, 12, 31).timestamp(),
                end=datetime(2027, 1, 1).timestamp(),
                high=history.high_water,
            )
            bad = {
                "examined": material["targets"],
                "scenes": [{"segment": item["segment"], "scene": None}
                           for item in material["segments"]],
                "observations": [{
                    "segment": "s1", "fact": "x", "teacher": "x", "arona": "x",
                    "possible": None, "alternative": None,
                    "refs": [{"seq": target, "revision": 1, "part": None,
                              "kind": "support", "for_seq": None, "quote": "伪造原文"}],
                }],
            }
            try:
                validate_observation_result(bad, material)
            except LongTermError:
                pass
            else:
                raise AssertionError("伪造观察引用未被拒绝")
        finally:
            store.close()
    finally:
        history.close()


def source_context_contract():
    rows = [
        {
            "seq": 1, "revision": 1, "role": "assistant", "epoch": 0,
            "method": "message", "direction": "out", "content": "好呀", "parts": [],
        },
        {
            "seq": 2, "revision": 1, "role": "user", "epoch": 0,
            "method": "message", "direction": "in", "content": "老师要求", "parts": [],
        },
        {
            "seq": 3, "revision": 1, "role": "assistant", "epoch": 0,
            "method": "message", "direction": "out", "content": "晚些时候", "parts": [],
        },
        {
            "seq": 4, "revision": 1, "role": "system", "epoch": 0,
            "method": "direct", "content": "系统语境", "parts": [],
        },
    ]

    def result(context):
        return {
            "examined": ["topic"],
            "matches": [{
                "topic": "topic", "relation": "support", "explicit": True,
                "seq": 2, "revision": 1, "part": None,
                "quote": "老师要求", "context": context,
            }],
        }

    valid = result([{
        "seq": 1, "revision": 1, "part": None,
        "quote": "好呀", "kind": "object",
    }])
    checked = validate_source_result(
        valid,
        topic_ids=["topic"],
        targets=[{"seq": 2, "revision": 1}],
        rows=rows,
    )
    assert checked["matches"][0]["context"][0]["kind"] == "object"
    for row_no, change in ((0, {"epoch": 1}), (0, {"direction": None}), (1, {"direction": None})):
        ambiguous = [dict(row) for row in rows]
        ambiguous[row_no].update(change)
        try:
            validate_source_result(valid, topic_ids=["topic"], targets=[{"seq": 2, "revision": 1}], rows=ambiguous)
        except LongTermError as exc:
            assert str(exc) == "source_context_order"
        else:
            raise AssertionError("跨 epoch 或收发不明的台词不能作为明确评价对象")

    invalid_role = result([{
        "seq": 2, "revision": 1, "part": None,
        "quote": "老师要求", "kind": "object",
    }])
    try:
        validate_source_result(
            invalid_role,
            topic_ids=["topic"],
            targets=[{"seq": 2, "revision": 1}],
            rows=rows,
        )
    except LongTermError as exc:
        assert exc.args[0] == "source_context_role"
    else:
        raise AssertionError("老师行不能作为 source context object")

    invalid_order = result([{
        "seq": 3, "revision": 1, "part": None,
        "quote": "晚些时候", "kind": "object",
    }])
    try:
        validate_source_result(
            invalid_order,
            topic_ids=["topic"],
            targets=[{"seq": 2, "revision": 1}],
            rows=rows,
        )
    except LongTermError as exc:
        assert exc.args[0] == "source_context_order"
    else:
        raise AssertionError("目标之后的阿洛娜台词不能作为 object")

    invalid_context_role = result([{
        "seq": 4, "revision": 1, "part": None,
        "quote": "系统语境", "kind": "context",
    }])
    try:
        validate_source_result(
            invalid_context_role,
            topic_ids=["topic"],
            targets=[{"seq": 2, "revision": 1}],
            rows=rows,
        )
    except LongTermError as exc:
        assert exc.args[0] == "source_context_role"
    else:
        raise AssertionError("非法说话人不能作为 source context")


async def skipped_history(root, *, stop_pending=False):
    at = datetime(2027, 1, 1, 12)
    calls = {}

    async def complete(*, task, user, **kwargs):
        p = json.loads(user)
        calls[task] = ([row["seq"] for row in p["targets"]], [row["seq"] for row in p["messages"]])
        if task == "explicit_feedback":
            value = {"base_version": p["base_version"], "examined": p["targets"], "changes": [], "candidates": []}
        else:
            assert task == "style_observe"
            value = {"examined": p["targets"], "observations": [],
                     "scenes": [{"segment": item["segment"], "scene": None} for item in p["segments"]]}
        return StyleCallResult(StyleCallStatus.OK, call_id="history-scope", value=value)

    settings = SETTINGS.model_copy(update={"backfill_enabled": False})
    client = SimpleNamespace(complete=complete)
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(StyleStore(root / "style.db", history.persist_path, create=True)) as store):
        prior = history.append("s", "assistant", "本轮排除的旧台词。", at=at - timedelta(hours=1))
        store.initialize_learning_scope(prior, history.changes, backfill_enabled=stop_pending, now=at.timestamp())
        live = history.append("s", "user", "这里才是新消息。", at=at + timedelta(seconds=1))
        # 先启动实时消费者：不能等另一消费者先登记关闭边界。
        assert await StyleLearner(store, history, settings, client=client).run_once()
        assert calls == {"explicit_feedback": ([live], [live])}

    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(StyleStore(root / "style.db", history.persist_path)) as store):
        assert store.learning_scope()["backfill_state"] == ("stopped_by_user" if stop_pending else "skipped_by_user")
        worker = StyleLongTermWorker(store, history, SETTINGS, client=client, clock=lambda: at + timedelta(days=2))
        assert await worker.run_once()
        assert calls["style_observe"] == ([live], [live]), "重启打开开关也不能重新读入已排除的历史"


def main():
    source_context_contract()
    root = directory() / "style_learning_scope"
    asyncio.run(accepted(root / "accepted"))
    asyncio.run(skipped_history(root / "skipped"))
    asyncio.run(skipped_history(root / "stopped", stop_pending=True))
    rejected_quote(root / "rejected")
    print("长期观察材料、空周期和来源引用校验通过")


if __name__ == "__main__":
    main()

