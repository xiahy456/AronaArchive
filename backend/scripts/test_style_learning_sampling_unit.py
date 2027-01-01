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

"""周/月独立原文抽样不会被每日观察游标吞掉。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

from style_fixtures import directory
from app.conversation import ConversationManager
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.long_term import SAMPLE_SEED, _sample_plan, observe_period_paged
from app.style.store import StyleStore


class SamplingClient:
    def __init__(self):
        self.targets = []

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        payload = json.loads(user)
        self.targets.append((task, [item["seq"] for item in payload["targets"]]))
        value = {
            "examined": payload["targets"],
            "scenes": [
                {"segment": item["segment"], "scene": None}
                for item in payload["segments"]
            ],
            "observations": [],
        }
        if validate is not None:
            validate(value)
        return StyleCallResult(
            StyleCallStatus.OK,
            call_id=f"sample-{len(self.targets)}",
            value=value,
            content=json.dumps(value, ensure_ascii=False),
        )


async def run(root):
    history = ConversationManager(persist_path=root / "dialogue.db")
    store = None
    try:
        base = datetime(2026, 12, 1, 12, 0)
        history.append("s", "user", "第一条", at=base)
        history.append("s", "assistant", "第一条回复", at=base + timedelta(seconds=1))
        store = StyleStore(root / "style.db", history.persist_path, create=True)
        store.initialize_learning_scope(history.high_water, history.changes, backfill_enabled=True)
        client = SamplingClient()
        common = {
            "start": base.timestamp(), "end": (base + timedelta(days=2)).timestamp(),
            "high": history.high_water, "change_id": history.changes,
        }
        daily = await observe_period_paged(
            store, history, client, kind="daily", period_key="2026-12-01",
            stream="observe", batch="daily", **common,
        )
        assert daily["observations"] == 0

        # 日观察已读取但没有引用第一行；它仍是未标记普通对话，可被周补抽。
        store.record_learning_object(
            "observations", object_id="daily-mark", run_id=daily["run"],
            status="valid", payload={"fact": "只标记第一行"},
        )
        store.record_learning_ref(
            object_type="observation", object_id="daily-mark", seq=1,
            source_revision=1, purpose="support",
        )

        late = history.append(
            "s", "user", "未被每日观察的新普通对话",
            at=base + timedelta(days=1, seconds=1),
        )
        high = history.high_water
        start, end = base.timestamp(), (base + timedelta(days=3)).timestamp()
        first = _sample_plan(store, history, high=high, start=start, end=end,
                             min_seq=store.learning_min_seq("weekly_sample"), seed=SAMPLE_SEED)
        second = _sample_plan(store, history, high=high, start=start, end=end,
                              min_seq=store.learning_min_seq("weekly_sample"), seed=SAMPLE_SEED)
        assert first == second and first["seed"] == SAMPLE_SEED
        assert first["method"] and first["unmarked"] == 2 and first["marked"] == 1
        assert [item["seq"] for item in first["selected"]] == [2, late]
        assert all(item["scene"] == "unknown" for item in first["selected"])

        weekly = await observe_period_paged(
            store, history, client, kind="weekly_sample", period_key="2026-12-02",
            stream="weekly_sample", batch="weekly-sample", exclude_streams=(),
            start=start, end=end, high=high, change_id=history.changes,
        )
        assert weekly["observations"] == 0
        assert ("style_observe", [2, late]) in client.targets
        [sample_run] = store.learning_runs_for("weekly_sample")
        coverage = json.loads(sample_run["coverage"])
        assert sample_run["random_seed"] == SAMPLE_SEED
        assert coverage["sample"] == first
        assert sample_run["state"] == "done"

        monthly = await observe_period_paged(
            store, history, client, kind="monthly_review", period_key="2026-12-02",
            stream="monthly_review", batch="monthly-review", exclude_streams=(),
            start=start, end=end, high=high, change_id=history.changes,
        )
        assert monthly["observations"] == 0
        assert any(task == "style_observe" and seqs == [1, 2, late] for task, seqs in client.targets)
    finally:
        if store is not None:
            store.close()
        history.close()


def main():
    asyncio.run(run(directory() / "style_learning_sampling"))
    print("周/月独立原文抽样和未标记普通对话补抽通过")


if __name__ == "__main__":
    main()

