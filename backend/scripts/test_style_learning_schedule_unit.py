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

"""第四阶段固定高水位分页、任务领取和自然日补跑契约。"""

from __future__ import annotations

import asyncio
import json
from contextlib import closing
from datetime import date, datetime, timedelta, tzinfo

from style_fixtures import directory
from app.config import StyleConfig
from app.conversation import ConversationManager
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.long_term import LongTermError, period_window
from app.style.long_term_loop import StyleLongTermWorker
from app.style.store import StyleStore
from test_style_learning_cycle_unit import CycleClient
from test_style_learning_sampling_unit import SamplingClient
from test_style_learning_scope_unit import SETTINGS


def make_store(root, *, count=205, scope_now=None, backfill_enabled=False):
    history = ConversationManager(persist_path=root / "dialogue.db")
    at = datetime(2026, 12, 1, 12, 0)
    for index in range(count):
        role = "user" if index % 2 else "assistant"
        history.append("s", role, f"第 {index + 1} 条", at=at + timedelta(seconds=index))
    store = StyleStore(root / "style.db", history.persist_path, create=True)
    store.initialize_learning_scope(
        history.high_water,
        history.changes,
        backfill_enabled=backfill_enabled,
        now=(scope_now or at).timestamp(),
    )
    return history, store


def test_fixed_pages(root):
    history, store = make_store(root / "pages")
    try:
        run = store.ensure_learning_run(
            kind="daily", period_key="2026-12-01", high=history.high_water,
            change_id=history.changes, window_start=0, window_end=4102444800,
            prompt_version="test",
        )
        first = store.discover_learning_page(
            run["id"], stream="observe", after_seq=0, high=history.high_water,
            start=0, end=4102444800, limit=100,
        )
        assert first["next_seq"] == 100 and first["more"] is True
        second = store.discover_learning_page(
            run["id"], stream="observe", after_seq=first["next_seq"],
            high=history.high_water, start=0, end=4102444800, limit=100,
        )
        assert second["next_seq"] == 200 and second["more"] is True
        third = store.discover_learning_page(
            run["id"], stream="observe", after_seq=second["next_seq"],
            high=history.high_water, start=0, end=4102444800, limit=100,
        )
        assert third["next_seq"] == history.high_water and third["more"] is False
        assert store.db.execute(
            "SELECT count(*) FROM learning_inputs WHERE stream='observe'"
        ).fetchone()[0] == history.high_water

        # 周期的高水位冻结后，新提交的行不进入已建立的运行。
        history.append("s", "user", "高水位之后", at=datetime(2026, 12, 2, 12, 0))
        frozen = store.discover_learning_page(
            run["id"], stream="observe", after_seq=history.high_water - 1,
            high=history.high_water, start=0, end=4102444800, limit=100,
        )
        assert frozen["next_seq"] == run["high"]
    finally:
        store.close()
        history.close()


def test_claim_recovery_and_backfill_stop(root):
    history, store = make_store(root / "jobs", count=2, backfill_enabled=True)
    try:
        run = store.ensure_learning_run(
            kind="backfill", period_key="initial", high=history.high_water,
            change_id=history.changes, prompt_version="test",
        )
        job = store.create_learning_job(run["id"], kind="observe", dedupe="claim-once")
        claimed = store.start_learning_job(job["id"], now=10)
        assert claimed["attempts"] == 1
        assert store.start_learning_job(job["id"], now=11) is None
        store.recover_learning_jobs()
        recovered = store.start_learning_job(job["id"], now=12)
        assert recovered["attempts"] == 2

        scope = store.stop_learning_backfill(reason="test")
        assert scope["backfill_state"] == "stopped_by_user"
        same = store.initialize_learning_scope(
            history.high_water + 5, history.changes,
            backfill_enabled=True,
        )
        assert same["backfill_state"] == "stopped_by_user"
    finally:
        store.close()
        history.close()


def test_calendar_keys(root):
    history, store = make_store(
        root / "calendar", count=0, scope_now=datetime(2026, 12, 29, 12, 0)
    )
    try:
        worker = StyleLongTermWorker(
            store, history, StyleConfig(enabled=True),
            clock=lambda: datetime(2027, 1, 4, 1, 0),
        )
        scope = store.learning_scope()
        assert worker._period_keys("daily", datetime(2027, 1, 4), scope) == [
            "2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02", "2027-01-03", "2027-01-04"
        ]
        assert worker._period_keys("weekly", datetime(2027, 1, 4), scope) == ["2027-01-04"]
        assert worker._period_keys("monthly", datetime(2027, 1, 4), scope) == ["2027-01-01"]
        store.update_learning_progress("monthly", last_success_period="2027-01-01")
        assert worker._period_keys("monthly", datetime(2027, 2, 28, 23, 59), scope) == ["2027-02-01"]
        assert worker._period_keys("monthly", datetime(2027, 3, 1), scope) == ["2027-02-01", "2027-03-01"]
    finally:
        store.close()
        history.close()


async def test_daily_catchup(root):
    history, store = make_store(root / "catchup", count=0)
    try:
        seq = history.append("s", "user", "跨天补看的一条新消息", at=datetime(2026, 12, 4, 12))
        client = SamplingClient()
        worker = StyleLongTermWorker(
            store, history, StyleConfig(base_url="https://example.test", api_key="fixture", model="fixture"),
            client=client, clock=lambda: datetime(2026, 12, 7, 12),
        )
        for day in range(2, 8):
            assert await worker.run_once()
            assert store.learning_progress("observe")["last_success_period"] == f"2026-12-{day:02d}"
        assert client.targets == [("style_observe", [seq])]
        runs = store.learning_runs_for("daily")
        assert len(runs) == 6 and all(run["state"] == "done" for run in runs)
        assert store.db.execute("SELECT count(*) FROM learning_segments WHERE state='done'").fetchone()[0] == 6
    finally:
        store.close()
        history.close()


async def test_latest_day_before_weekly_and_monthly(root):
    """周一零点后应先补完刚结束的周日，再做周归纳与月度复核。"""
    scope_at = datetime(2027, 1, 3, 12, 0)
    history, store = make_store(root / "fresh-day", count=0, scope_now=scope_at,
                                backfill_enabled=False)
    try:
        reply = history.append("s", "assistant", "好呀，老师。", at=datetime(2027, 1, 3, 23, 58))
        feedback = history.append("s", "user", "昨晚那句听着很好。", at=datetime(2027, 1, 3, 23, 59))
        client = SamplingClient()
        worker = StyleLongTermWorker(
            store, history, StyleConfig(base_url="https://example.test", api_key="fixture",
                                        model="fixture", backfill_enabled=False),
            client=client, clock=lambda: datetime(2027, 1, 4, 0, 5),
        )
        assert await worker.run_once()
        [daily] = store.learning_runs_for("daily")
        assert daily["period_key"] == "2027-01-04"
        assert daily["window_start"] == datetime(2027, 1, 3).timestamp()
        assert daily["window_end"] == datetime(2027, 1, 4).timestamp()
        assert client.targets == [("style_observe", [reply, feedback])]
        assert store.learning_progress("observe")["last_success_period"] == "2027-01-04"
        assert not store.learning_runs_for("weekly")
        assert not store.learning_runs_for("monthly")
    finally:
        store.close()
        history.close()


def test_observation_context_stays_in_window(root):
    history, store = make_store(root / "context", count=0, scope_now=datetime(2026, 12, 31))
    try:
        old = history.append("s", "user", "窗口之前的普通对话。", at=datetime(2026, 12, 31, 12))
        target = history.append("s", "user", "一月一日被观察的对话。", at=datetime(2027, 1, 1, 12))
        future = history.append("s", "user", "窗口之后的未来消息。", at=datetime(2027, 1, 2, 12))
        from app.style.long_term import observation_material
        material = observation_material(
            history, start=datetime(2027, 1, 1).timestamp(),
            end=datetime(2027, 1, 2).timestamp(), high=history.high_water,
            targets=[{"seq": target, "revision": 1}],
        )
        assert material["targets"] == [{"seq": target, "revision": 1}]
        assert [row["seq"] for row in material["raw_rows"]] == [target]
        assert old not in {row["seq"] for row in material["raw_rows"]}
        assert future not in {row["seq"] for row in material["raw_rows"]}
    finally:
        store.close()
        history.close()


class CalendarZone(tzinfo):
    """可移植的冬夏时钟夹具；只在转换日的午夜和白天取材。"""

    def dst(self, value):
        return timedelta(hours=int(value is not None and
                                   datetime(2027, 3, 14, 3) <= value.replace(tzinfo=None) < datetime(2027, 11, 7, 2)))

    def utcoffset(self, value):
        return timedelta(hours=-5) + self.dst(value)


async def test_transition_window(root, day, hours):
    zone = CalendarZone()
    start_day = datetime.combine(day, datetime.min.time(), tzinfo=zone)
    end_day = start_day + timedelta(days=1)
    start, end = period_window("daily", end_day.date(), tz=zone)
    assert end - start == hours * 3600
    assert period_window("weekly", end_day.date(), tz=zone)[1] == end
    history, store = make_store(root, count=0, scope_now=start_day)
    with closing(history), closing(store):
        previous = history.append("s", "assistant", "昨天已发出的台词。", at=start_day - timedelta(seconds=1))
        feedback = history.append("s", "user", "昨晚那句听着很好。", at=start_day)
        boundary = history.append("s", "user", "这个自然日的下一天。", at=end_day)

        class DelayedFeedback:
            async def complete(self, *, task, user, **kwargs):
                assert task == "style_observe"
                p = json.loads(user)
                assert p["targets"] == [{"seq": feedback, "revision": 1}]
                rows = {row["seq"]: row for row in p["messages"]}
                assert rows[previous]["epoch"] == rows[feedback]["epoch"]
                assert rows[previous]["order_known"]
                assert boundary not in rows, "补跑日窗不能读到下一自然日的消息"
                assert boundary not in {target["seq"] for target in p["targets"]}
                segment = p["segments"][0]["segment"]
                return StyleCallResult(StyleCallStatus.OK, call_id="delayed", value={
                    "examined": p["targets"], "scenes": [{"segment": segment, "scene": None}],
                    "observations": [{"segment": segment, "fact": "反馈晚于台词", "teacher": None,
                        "arona": None, "possible": None, "alternative": None, "refs": [
                            {"seq": previous, "revision": 1, "part": None, "kind": "object",
                             "for_seq": feedback, "quote": rows[previous]["text"]},
                            {"seq": feedback, "revision": 1, "part": None, "kind": "support",
                             "for_seq": None, "quote": rows[feedback]["text"]},
                        ]}],
                })

        worker = StyleLongTermWorker(store, history, SETTINGS, client=DelayedFeedback(),
                                     clock=lambda: end_day + timedelta(days=1))
        assert await worker.run_once()
        [run] = store.learning_runs_for("daily")
        assert (run["window_start"], run["window_end"]) == (start, end)
        assert [(ref["seq"], ref["purpose"]) for ref in store.learning_refs_for("observation")] == [
            (previous, "object"), (feedback, "support"),
        ]


async def test_distinct_sources_with_restart(root):
    at, now = datetime(2027, 1, 25, 12), datetime(2027, 2, 1, 12)
    key = now.date().isoformat()

    class PeriodClient(CycleClient):
        def __init__(self):
            super().__init__()
            self.source_calls = []
            self.lose_month = True

        async def complete(self, *, task, user, batch=None, **kwargs):
            p = json.loads(user)
            if task == "style_revise":
                assert p["findings"] and not p["subjects"]
                return StyleCallResult(StyleCallStatus.OK, call_id="period", value={
                    "base_version": 0, "reviews": [], "changes": [], "links": [], "explicit_refs": [],
                })
            if task == "style_check_sources":
                self.source_calls.append((batch, p["topics"]))
                if batch == f"monthly:{key}" and self.lose_month:
                    return StyleCallResult(StyleCallStatus.TRUNCATED, call_id="truncated")
            return await super().complete(task=task, user=user, batch=batch, **kwargs)

    history, store = make_store(root, count=0, scope_now=at)
    with closing(history), closing(store):
        store.update_learning_progress("observe", last_success_period="2027-02-01")
        store.update_learning_progress("weekly", last_success_period="2027-01-25")
        store.update_learning_progress("monthly", last_success_period="2027-01-01")
        history.append("s", "assistant", "好呀，老师。", at=at)
        history.append("s", "user", "", at=at + timedelta(seconds=1), method="message", qq_parts=[
            {"message_id": "day-1", "text": "想起来一件事。"},
            {"message_id": "day-2", "text": "以后叫我老师吧"},
        ])
        # 裸日期的旧完成记录不能替代任一未结束的新周期。
        old = store.ensure_learning_run(kind="check_sources", period_key=key, high=2, change_id=0)
        job = store.create_learning_job(old["id"], kind="check_sources", dedupe=f"{old['id']}:sources:0")
        store.finish_learning_job(job["id"], result={"matches": 1})
        store.update_learning_run(old["id"], state="done")
        client = PeriodClient()
        worker = StyleLongTermWorker(store, history, SETTINGS, client=client, clock=lambda: now)
        assert await worker.run_once()
        try:
            await worker.run_once()
        except LongTermError as exc:
            assert str(exc) == "sources_call_truncated"
        else:
            raise AssertionError("月查源截断不可结案")
        assert store.learning_progress("weekly")["last_success_period"] == key
        assert store.learning_progress("monthly")["last_success_period"] == "2027-01-01"
        [failed] = store.learning_jobs(failed_only=True)

    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(StyleStore(root / "style.db", history.persist_path)) as store):
        store.recover_learning_jobs()
        store.retry_learning_job(failed["id"])
        client.lose_month = False
        worker = StyleLongTermWorker(store, history, SETTINGS, client=client, clock=lambda: now)
        assert await worker.run_once()
        assert not await worker.run_once()
        assert store.learning_progress("monthly")["last_success_period"] == key
        assert {row["period_key"] for row in store.learning_runs_for("check_sources") if row["state"] == "done"} == {
            key, f"weekly:{key}", f"monthly:{key}",
        }
        assert [batch for batch, _ in client.source_calls] == [f"weekly:{key}", f"monthly:{key}", f"monthly:{key}"]
        assert client.source_calls[0][1] != client.source_calls[1][1] == client.source_calls[2][1]


async def test_api_recovery_and_unknown_history(root):
    now = datetime(2027, 1, 1, 12)
    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(StyleStore(root / "style.db", history.persist_path, create=True)) as store):
        assert StyleConfig().enabled and StyleConfig().backfill_enabled
        history.append("s", "assistant", "好呀，老师。", at=now)
        history.append("s", "user", "", at=now + timedelta(seconds=1), method="message", qq_parts=[
            {"message_id": "unknown-1", "text": "想起来一件事。"},
            {"message_id": "unknown-2", "text": "以后叫我老师吧"},
        ])
        # 模拟旧库中可读取但无可靠日期的行；日历复核不冒充知道这一天。
        with history._store.transaction(write=True) as db:
            db.execute("UPDATE dialogue_entries SET time='',occurred_at=NULL")
        store.initialize_learning_scope(2, 0, backfill_enabled=True, now=now.timestamp())
        client = CycleClient()
        missing = StyleLongTermWorker(store, history, StyleConfig(), client=client, clock=lambda: now)
        assert not await missing.run_once() and not client.calls
        assert store.learning_scope()["backfill_state"] == "pending" and store.snapshot().version == 0

    with (closing(ConversationManager(persist_path=root / "dialogue.db")) as history,
          closing(StyleStore(root / "style.db", history.persist_path)) as store):
        worker = StyleLongTermWorker(store, history, SETTINGS, client=client, clock=lambda: now)
        assert await worker.run_once() and not await worker.run_once()
        assert store.learning_scope()["backfill_state"] == "done"
        assert store.learning_progress("backfill")["completed_seq"] == 2 and store.snapshot().version == 1
        window = dict(client.calls)["style_induce"]["window"]
        assert not window["available_days"] and window["unknown_time"] == 2


def main():
    root = directory() / "style_learning_schedule"
    test_fixed_pages(root)
    test_claim_recovery_and_backfill_stop(root)
    test_calendar_keys(root)
    asyncio.run(test_daily_catchup(root))
    asyncio.run(test_latest_day_before_weekly_and_monthly(root))
    test_observation_context_stays_in_window(root)
    asyncio.run(test_transition_window(root / "spring", date(2027, 3, 14), 23))
    asyncio.run(test_transition_window(root / "fall", date(2027, 11, 7), 25))
    asyncio.run(test_distinct_sources_with_restart(root / "same-day"))
    asyncio.run(test_api_recovery_and_unknown_history(root / "api-recovery"))
    print("长期学习固定高水位分页、任务恢复和自然日补跑通过")


if __name__ == "__main__":
    main()

