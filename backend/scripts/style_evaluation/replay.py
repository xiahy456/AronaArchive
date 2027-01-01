# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""按事件推进真实对话库和三个 Style 消费者。"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import date, datetime
from time import perf_counter, time

from style_eval_clock import replay_clock

from .compare import Interaction
from .observe import version_changes, version_state
from .sandbox import Blocked, append_row, config_for, copy_library, digest, library_files, read_json, read_rows, validate_checkpoint, write_json
from app.conversation import ConversationManager
from app.dialogue_lifecycle import cleanup
from app.stance.stance_schema import STAGES
from app.style.anchor_loop import AnchorWorker
from app.style.feedback import raw_rows
from app.style.long_term import LongTermError, period_window
from app.style.long_term_loop import StyleLongTermWorker
from app.style.loop import StyleLearner
from app.style.migration import apply_import, build_preview, cleanup_batch, read_states, verify_batch
from app.style.service import StyleService
from app.style.store import Conflict


def definition(timeline):
    value = asdict(timeline)
    for step in value["steps"]:
        step["at"] = step["at"].isoformat()
    return value


def next_due(store):
    now = time()
    with store._transaction() as meta:
        rows = store.db.execute("""
            SELECT min(next_attempt) FROM feedback_jobs WHERE generation=? AND next_attempt>? AND (state='pending' OR (state='failed' AND attempts<3))
            UNION ALL SELECT min(next_attempt) FROM learning_jobs WHERE generation=? AND next_attempt>? AND state IN ('pending','failed')
            UNION ALL SELECT min(due) FROM anchor_jobs WHERE generation=? AND due>? AND state IN ('pending','running')
        """, (meta["generation"], now) * 3).fetchall()
    future = [float(row[0]) for row in rows if row[0] is not None]
    return min(future, default=None)


def growth_snapshot(state, stage):
    visible = state["anchor_visible"][stage]
    return {"generation": state["generation"], "habits": len(state["habits"]), "habit_chars": state["habit_chars"],
             "habit_text_chars": state.get("habit_text_chars", sum(len(row["content"]) for row in state["habits"].values())),
             "anchors": visible["count"], "anchor_chars": visible["chars"], "anchor_library": len(state["anchors"]),
            "anchor_library_chars": sum(len(row["scene"]) + len(row["utterance"]) for row in state["anchors"].values()),
            "learned_habits": sum(row["source"] != "manual" for row in state["habits"].values()),
            "learned_anchors": sum(n for origin, n in visible["origins"].items() if origin not in {"stance_seed", "manual"}),
             "seed_visible": visible["origins"].get("stance_seed", 0), "anchor_origins": visible["origins"],
             "anchor_by_stage": state["anchor_visible"], "database_bytes": state["database_bytes"],
             "unfinished": not state["settled"], "settled_by_kind": state.get("settled_by_kind", {})}


def job_snapshot(store):
    with store._transaction() as meta:
        return {table: {row["id"]: dict(row) for row in store.db.execute(f"""
            SELECT id,kind,state,attempts,error,{columns} FROM {table} WHERE generation=?
        """, (meta["generation"],))} for table, columns in (
            ("feedback_jobs", "created,claimed,updated,next_attempt,result_version,outcome"),
            ("learning_jobs", "created,claimed,updated,next_attempt,run_id"),
            ("anchor_jobs", "due,result_version,priority,source"),
        )}


class Replay:
    def __init__(self, root, timeline, config, audit=None, *, interactive=False, client=None):
        self.root = root
        self.timeline = timeline
        self.config = config_for(root / "library", config)
        self.config.style.backfill_enabled = timeline.backfill
        self.config.conversation.keep_forever = timeline.keep_forever
        if timeline.retention_days is not None:
            self.config.conversation.retention_days = timeline.retention_days
        self.audit = audit
        self.interactive = interactive
        self.client = client if client is not None else audit.style_client(self.config.style)
        self.now = timeline.steps[0].at
        self.stage = timeline.stage
        self.history = self.service = None
        self.active = True
        self.accepting_input = True
        self.migrated = False
        self.aliases = {}
        self.checkpoints = {}
        self.weekly = []
        self.week_opportunities = {}
        self.last_state = {}
        self.last_jobs = {}
        self.last_runs = {}
        self.audit_rows = {}
        self.additions = {"habits": 0, "anchors": 0}
        self.ingress = 0
        self.initialized = False
        self.unknown_interactive = []

    @property
    def store(self):
        return self.service.store

    @property
    def library(self):
        return self.config.dialogue_abs_path.parent

    async def open(self):
        self.history = ConversationManager(self.config.conversation.max_history_turns,
                                           self.config.conversation.planner_history_hours, self.config.dialogue_abs_path)
        self.service = StyleService.open(self.config, self.history, auto_create=True)
        # 主回放串行对账，避免一个后台通知合并多个版本后才被采样。
        self.history.on_history_change = None
        if not self.service.store:
            self.close()
            raise ValueError("隔离 Style 资料无法打开")
        try:
            await self.service.initialize_anchors(self.stage)
            self.store.reconcile()
            meta = self.store.status()
            scope = self.store.initialize_learning_scope(meta["high"], meta["change_id"],
                                                         backfill_enabled=self.config.style.backfill_enabled, now=self.now.timestamp())
            self.store.initialize_live_start(meta["high"], backfill_enabled=self.config.style.backfill_enabled)
            self.store.ensure_learning_streams()
            self.store.recover_feedback_jobs()
            self.store.recover_learning_jobs()
            self.feedback = StyleLearner(self.store, self.history, self.config.style, client=self.client)
            self.long_term = StyleLongTermWorker(self.store, self.history, self.config.style, client=self.client, clock=lambda: self.now)
            self.anchors = AnchorWorker(self.store, self.history, self.config.style, client=self.client)
            if not self.initialized:
                history = self.history
                if (not self.service.anchors_ready or self.store.anchors.status()["usage"] != "seeded"
                        or scope["started_high"] != history.high_water):
                    raise AssertionError("首次导入或回填边界不正确")
                if self.timeline.family == "增长" or history.high_water == 0:
                    await self.settle("initial")
                await self.checkpoint("initial")
                self.initialized = True
                self.additions = dict.fromkeys(self.additions, 0)
                if self.timeline.migration == "before":
                    await self.migrate_memory()
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.service is not None:
            self.service.close()
            self.service = None
        if self.history is not None:
            self.history.close()
            self.history = None

    def record(self, name, row):
        append_row(self.root / name, row)
        self.audit_rows[name] = self.audit_rows.get(name, 0) + 1

    def observe(self, step, worker):
        state = version_state(self.store, STAGES)
        before, after = self.last_state, state
        if any(before.get(key) != after[key] for key in ("generation", "habit_head", "anchor_head", "change_id", "serial")):
            changes = version_changes(before, after)
            for kind in self.additions:
                self.additions[kind] += len(changes[kind]["added"])
            operations = {}
            for table, field in (("publications", "habit_head"), ("anchor_publications", "anchor_head")):
                rows = self.store.db.execute(f"""SELECT * FROM {table} WHERE version>? AND version<=? ORDER BY version""",
                                             (before.get(field, 0), after[field]))
                operations[field] = [dict(row) for row in rows]
            evidence = self.evidence(state, changed=changes)
            self.record("versions.jsonl", {"step": step, "worker": worker, "at": self.now.isoformat(),
                "versions": {k: v for k, v in state.items() if k not in {"habits", "anchors"}},
                "changes": changes, "operations": operations, "evidence": evidence})
        jobs = job_snapshot(self.store)
        for table, rows in jobs.items():
            for key, row in rows.items():
                old = self.last_jobs.get(table, {}).get(key, {})
                if old != row:
                    self.record("jobs.jsonl", {"step": step, "queue": table, "worker": worker,
                        "observed_at": time(), "generation": state["generation"], "previous": old.get("state"), **row})
        self.last_state, self.last_jobs = state, jobs
        for run in self.store.learning_runs_for():
            if self.last_runs.get(run["id"]) == run:
                continue
            if run["high"] > state["high"] or run["change_id"] > state["change_id"]:
                raise AssertionError("学习周期超越本步持久化边界")
            if run["kind"] in {"daily", "weekly", "monthly", "weekly_sample", "monthly_review"}:
                kind = {"weekly_sample": "weekly", "monthly_review": "monthly"}.get(run["kind"], run["kind"])
                if (run["window_start"], run["window_end"]) != period_window(
                    kind, date.fromisoformat(run["period_key"]), tz=self.now.tzinfo
                ) or run["window_end"] > self.now.timestamp():
                    raise AssertionError("长期周期窗口与合成日期不一致")
            self.record("periods.jsonl", {"step": step, "at": self.now.isoformat(), **run})
            self.last_runs[run["id"]] = run
        return state

    def evidence(self, state, *, changed=None):
        result = {}
        sources = {}
        for kind, members in (("habits", state["habits"]), ("anchors", state["anchors"])):
            keys = members if changed is None else (key for key in members if any(
                key in values for name, values in changed[kind].items() if name != "removed"
            ))
            rows = {}
            for key in keys:
                row = dict(members[key])
                revision = row["revision"]
                if kind == "habits":
                    row["evidence"] = self.store.evidence(key, revision)
                    row["links"] = self.store.learning_refs_for_habit(key, revision)
                else:
                    row["evidence"] = self.store.anchors.refs(key, revision)
                    row["dependency"] = self.store.anchors.habit_refs(key, revision)
                for ref in row["evidence"] + row.get("links", []):
                    if ref.get("invalid"):
                        continue
                    seq = ref["seq"]
                    if seq not in sources:
                        sources[seq] = next(iter(raw_rows(self.history, seqs=[seq])), None)
                    entry = sources[seq]
                    if entry is None or entry["revision"] != ref["source_revision"] or seq > state["high"]:
                        raise AssertionError("有效资料引用了不可见的原文")
                    part = ref.get("part_index", -1)
                    if part >= 0 and part not in {item["part"] for item in entry["parts"]}:
                        raise AssertionError("有效资料引用了缺失的原文分段")
                rows[key] = row
            result[kind] = rows
        return result

    async def checkpoint(self, name):
        self.store.reconcile()
        state = self.observe(name, "checkpoint")
        dest = self.root / "checkpoints" / name
        boundary = copy_library(self.library, dest)
        state = {**state, **self.evidence(state)}
        state["library"] = boundary
        state["files"] = library_files(dest)
        state["at"] = self.now.isoformat()
        state["stage"] = self.stage
        state["progress"] = self.store.learning_status()
        state["feedback"] = self.store.feedback_progress()
        state["exclusions"] = self.store.learning_exclusion_ranges()
        state["settled"] = self.completion(state)
        state["database_bytes"] = {path.name: path.stat().st_size for path in self.library.rglob("*")
                                   if path.is_file() and path.name.endswith((".db", "-wal", "-shm"))}
        self.checkpoints[name] = state
        write_json(dest / "checkpoint.json", state)
        return state

    def completion(self, state):
        progress = state["progress"]
        scope = progress["scope"]
        feedback = state["feedback"]
        overdue = {kind: self.long_term._period_keys(kind, self.now, scope) for kind in ("daily", "weekly", "monthly")}
        unfinished = ("pending", "running", "failed", "dead", "blocked")
        habits = (self.active and not state["paused"] and state["library"]["cursor"] == state["library"]["change_id"]
                  and not state["library"]["owner_pending"] and feedback["discovered_seq"] == state["high"]
                  and feedback["completed_seq"] == state["high"] and scope["backfill_state"] != "pending"
                  and not any(overdue.values()) and not progress["cleanup_pending"]
                  and not any(state["jobs"][queue].get(key) for queue in ("feedback_jobs", "learning_jobs") for key in unfinished))
        anchors = habits and not any(state["jobs"]["anchor_jobs"].get(key) for key in unfinished)
        state["settled_by_kind"] = {"habits": habits, "anchors": anchors}
        return anchors

    async def settle(self, step):
        if not self.active:
            return
        workers = (("feedback", self.feedback), ("long_term", self.long_term), ("anchors", self.anchors))
        attempts = 0
        while True:
            await asyncio.to_thread(self.store.reconcile)
            if self.audit is not None:
                ranges = self.store.learning_exclusion_ranges()
                self.audit.allowed = {item.seq: item.revision for item in self.history.entries()
                                      if item.kind == "speech" and not any(start < item.seq <= end for start, end in ranges)}
                self.audit.boundary = {"high": self.history.high_water, "started_high": self.store.learning_scope()["started_high"]}
                self.audit.step = dict(timeline=self.timeline.id, step=step, simulated_at=self.now.isoformat(),
                                       mode="interactive" if self.interactive else "history")
            work = False
            for name, worker in workers:
                start = perf_counter()
                try:
                    work |= await worker.run_once()
                except LongTermError as exc:
                    self.record("checks.jsonl", {"step": step, "worker": name,
                               "outcome": "retryable", "reason": str(exc)})
                except Conflict as exc:
                    if name != "long_term":
                        raise
                    # 生产循环保留上个发布并按队列退避；回放也登记拒绝后继续对账。
                    self.record("checks.jsonl", {"step": step, "worker": name,
                               "outcome": "commit_conflict", "reason": str(exc)})
                if self.audit is not None:
                    self.audit.check_failure()
                state = self.observe(step, name)
                self.record("worker-timing.jsonl", {"step": step, "worker": name,
                           "elapsed_ms": round((perf_counter() - start) * 1000, 3), "queues": state["jobs"]})
            attempts += 1
            if attempts >= 800:
                raise RuntimeError("本步的学习任务未在限定步数内完成")
            if work:
                continue
            if self.store.status()["paused"]:
                return
            due = next_due(self.store)
            if self.audit is not None and due is not None and due - time() <= 35:
                await asyncio.sleep(max(0, due - time()) + 0.05)
                continue
            queues = state["jobs"]
            unfinished = {queue: {key: counts[key] for key in ("pending", "running", "failed", "dead", "blocked") if counts.get(key)}
                          for queue, counts in queues.items()}
            if any(unfinished.values()):
                self.record("checks.jsonl", {"step": step, "outcome": "incomplete", "queues": unfinished})
            return

    async def migrate_memory(self):
        if self.migrated:
            return
        memory = self.library / "memory.db"
        with closing(sqlite3.connect(memory)) as db:
            db.execute("CREATE TABLE states(key TEXT PRIMARY KEY,value TEXT,created_at REAL,updated_at REAL,active INTEGER)")
            db.execute("INSERT INTO states VALUES('preference',?,1,2,1)", ("老师喜欢蓝色，喜欢阿洛娜叫老师，不喜欢喝咖啡",))
            db.commit()
        args = dict(style_path=self.config.style_abs_path, dialogue_path=self.config.dialogue_abs_path,
                    memory_path=memory, keys=["preference"], from_seq=0)
        initial = read_states(memory)
        local = await build_preview(**args, allow_remote=False)
        if read_states(memory) != initial:
            raise AssertionError("未确认迁移更改旧状态")
        if self.audit is not None:
            self.audit.step = dict(timeline=self.timeline.id, step="migration", simulated_at=self.now.isoformat(),
                                   mode="interactive" if self.interactive else "history")
            self.audit.allowed = {item.seq: item.revision for item in self.history.entries() if item.kind == "speech"}
            self.audit.boundary = None
        preview = await build_preview(**args, allow_remote=True, client=self.client)
        batch = apply_import(self.config, preview)
        verified = verify_batch(self.config, batch["batch_id"])
        if read_states(memory) != initial:
            raise AssertionError("导入旧偏好同时清理了 Memory V2")
        cleaned = cleanup_batch(self.config, batch["batch_id"]) if verified["ok"] else {}
        final = read_states(memory)
        if not final or "蓝色" not in final[0]["value"] or "咖啡" not in final[0]["value"] or not final[0]["active"]:
            raise AssertionError("迁移误删生活事实")
        self.migrated = True
        write_json(self.root / "migration.json", {"local": local.get("summary"), "remote": preview.get("summary"),
                                                  "verified": verified["ok"], "cleaned": cleaned.get("cleaned", 0)})

    def historical_exchange(self, step, *, history=None):
        if history is None:
            history = self.history
        result = []
        turn = None
        try:
            for index, (role, text) in enumerate(step.lines):
                alias = f"{step.id}-{index}"
                if role in {"unsent", "failed"}:
                    result.append({"alias": alias, "status": role})
                    continue
                if turn is None or role == "user":
                    if turn is not None:
                        history.finish_round(turn)
                    turn = history.new_round()
                parts = [{"message_id": alias, "text": text}] if step.channel == "message" else None
                seq = history.append("evaluation", role, text, at=step.at, method=step.channel, qq_parts=parts, turn=turn)
                row = next(iter(raw_rows(history, seqs=[seq])), None)
                if row is None:
                    raise AssertionError("剧本中的已出现片段未落库")
                self.aliases[alias] = seq
                result.append(dict(alias=alias, seq=seq, revision=row["revision"], epoch=row["epoch"], role=role,
                                   turn_id=row["turn_id"], part_no=row["part_no"], parts=row["parts"]))
        finally:
            if turn is not None:
                history.finish_round(turn)
        return result

    async def live_exchange(self, step):
        result = []
        receiver = None
        requires = dict(step.reply_refs)
        for index, (role, text) in enumerate(step.lines):
            if role != "user":
                continue
            previous_role = step.lines[index - 1][0] if index else ""
            feedback = previous_role == "assistant"
            branch = "input" if not feedback else "scripted_followup"
            if index in requires:
                matches = [item["text"] for frame in (receiver.frames if receiver else ()) for item in frame["items"]
                           if "text" in item and requires[index] in item["text"]]
                if len(matches) != 1:
                    result.append({"index": index, "status": "no_matching_delivered_object"})
                    continue
                branch = "matched_reference"
            alias = f"{step.id}-{index}"
            self.audit.step = dict(timeline=self.timeline.id, step=step.id, simulated_at=self.now.isoformat(), mode="interactive")
            start_high = self.history.high_water
            with replay_clock(step.at):
                async with Interaction(self.config, self.history, self.service, self.stage, self.audit, step.at) as interaction:
                    outcome = await interaction.chat(text, step.channel, case_id=alias)
                    await interaction.receiver.receipts(interaction.link, f"{alias}-reply")
                    receiver = interaction.receiver
            new = [row for row in self.history.entries() if row.seq > start_high]
            records = [(row.method, row.content) for row in new if row.role == "assistant"]
            if records != receiver.stored:
                raise AssertionError("真实互动的台词与送达证据不匹配")
            for row in new:
                if row.role == "user":
                    self.aliases[alias] = row.seq
                    break
            if not outcome or receiver.errors or (interaction.calls and not interaction.calls[-1]["parsed"]):
                self.unknown_interactive.append(alias)
            result.append(dict(alias=alias, feedback=feedback, branch=branch, outcome=outcome, rows=[row.seq for row in new],
                               frames=receiver.frames, call_ids=[call["call_id"] for call in interaction.calls],
                               latency_ms=receiver.times))
        return result

    async def advance(self, step):
        self.now = step.at
        action = step.action
        if action == "imported_history":
            if self.history is not None or self.initialized:
                raise ValueError("已迁入的合成历史只能用于初始化前")
            with closing(ConversationManager(persist_path=self.config.dialogue_abs_path)) as history:
                records = self.historical_exchange(step, history=history)
            self.record("events.jsonl", dict(step=step.id, at=step.at.isoformat(), action=action, records=records))
            return
        if self.history is None:
            await self.open()
        if action == "restart":
            before = self.store.anchors.status()
            cleanup(self.history, self.config.conversation, now=self.now.timestamp())
            self.close()
            await self.open()
            if before["seed_version"] != self.store.anchors.status()["seed_version"]:
                raise AssertionError("重启后初版被重新导入")
            self.active = True
            self.accepting_input = True
        elif action == "stop":
            self.active = False
            self.accepting_input = False
            self.close()
        elif action == "backfill-interrupt":
            # 保存真实回填已有的进度；故障客户端可以在后续调用留下待处理任务。
            if self.store.learning_scope()["backfill_state"] == "pending":
                if self.audit is not None:
                    self.audit.allowed = {entry.seq: entry.revision for entry in self.history.entries() if entry.kind == "speech"}
                    self.audit.boundary = {"high": self.history.high_water, "started_high": self.store.learning_scope()["started_high"]}
                    self.audit.step = dict(timeline=self.timeline.id, step=step.id, simulated_at=self.now.isoformat(), mode="history")
                await self.feedback.run_once()
                self.observe(step.id, "backfill-interrupt")
            self.active = False
            self.accepting_input = False
            self.close()
        elif action == "disable":
            self.store.mark_disabled_period(self.history.high_water)
            self.active = False
        elif action == "enable":
            self.store.finish_disabled_period(self.history.high_water)
            self.active = True
        elif action in {"pause", "resume"}:
            self.store.pause(action == "pause")
        elif action in {"exchange", "queued_exchange"}:
            records = (await self.live_exchange(step) if self.interactive and self.accepting_input
                       else self.historical_exchange(step) if not self.interactive or action == "queued_exchange" else [])
            self.record("events.jsonl", dict(step=step.id, at=step.at.isoformat(), channel=step.channel,
                                                        records=records, active=self.active))
            seqs = [seq for alias, seq in self.aliases.items() if alias.startswith(step.id + "-")]
            if seqs and self.active:
                self.ingress += 1
                self.week_opportunities[step.id] = (seqs, step.opportunity, step.at.date().isoformat())
        elif action == "event":
            self.history.append("evaluation", "event", "老师上线了", kind=str(step.argument), at=step.at)
        elif action == "recall":
            alias = str(step.argument)
            expected = self.aliases.get(alias)
            _, current = self.history.lookup(self.history.db_id, expected) if expected else (None, None)
            pos = self.history.recall(alias)
            if current and current.role == "user" and pos != expected or pos and pos != expected:
                raise AssertionError("撤回没有命中已登记的老师片段")
            self.record("events.jsonl", dict(step=step.id, recall=step.argument, seq=pos))
        elif action == "clear":
            high = self.history.high_water
            self.history.clear()
            if self.history.get_history() or self.history.high_water != high:
                raise AssertionError("clear_session 清理了原文或旧窗口仍可见")
        elif action == "stage":
            self.stage = str(step.argument)
            self.service.set_stage(self.stage)
        elif action == "cleanup":
            policy = self.config.conversation
            before = self.history.entries()
            cutoff = self.now.timestamp() - policy.retention_days * 86400
            expected = [row.seq for row in before if policy.keep_forever or row.occurred_at is None or row.occurred_at >= cutoff]
            cleanup(self.history, policy, now=self.now.timestamp())
            if [row.seq for row in self.history.entries()] != expected:
                raise AssertionError("保留期清理不符合严格截止边界")
        elif action == "policy":
            self.config.conversation.keep_forever = step.argument == -1
            if not self.config.conversation.keep_forever:
                self.config.conversation.retention_days = int(step.argument)
        elif action == "delete":
            high = self.history.high_water
            while self.history._store.delete_batch(None, high, "manual"):
                pass
            self.store.reconcile()
        elif action == "reset":
            high = self.history.high_water
            self.store.reset(self.store.status(), anchor_serial=self.store.anchors.status()["serial"])
            if (self.store.status()["reset_after_seq"] != high or self.store.snapshot().contents
                    or self.store.planner_snapshot(self.stage).anchors.examples):
                raise AssertionError("重置范围或发布结果异常")
            self.store.initialize_learning_scope(high, self.store.status()["change_id"], backfill_enabled=False,
                                                 now=self.now.timestamp())
        elif action not in {"checkpoint", "initialize"}:
            raise ValueError(f"未知事件：{action}")
        if action not in {"exchange", "queued_exchange", "recall"}:
            self.record("events.jsonl", dict(step=step.id, at=step.at.isoformat(), action=action,
                                                        high=self.history.high_water if self.history else None))
        if self.history is not None and action != "initialize":
            await self.settle(step.id)
        if self.history is not None and step.checkpoint:
            scope = self.store.learning_scope()
            if self.timeline.migration == "after" and scope["backfill_state"] == "done" and not self.migrated:
                await self.migrate_memory()
                await self.settle(step.id)
            snap = await self.checkpoint(step.checkpoint)
            self.record("checks.jsonl", dict(step=step.id, outcome="settled" if snap["settled"] else "incomplete",
                                             high=snap["high"], change=snap["change_id"], scope=snap["progress"]["scope"]["backfill_state"]))
            if step.expected:
                self.record("checks.jsonl", dict(step=step.id, expected=step.expected, outcome="needs_semantic_review"))
            if step.checkpoint.startswith("week-"):
                self.record_week(step, snap)

    def record_week(self, step, state):
        entries = {item.seq for item in self.history.entries() if item.role == "user" and item.kind == "speech"}
        valid = [(opportunity, day) for seqs, opportunity, day in self.week_opportunities.values()
                 if entries.intersection(seqs)]
        self.week_opportunities.clear()
        row = {"week": int(step.checkpoint.split("-")[1]), "stage": self.stage, "checkpoint": step.checkpoint,
               "interactions": len(valid), "days": len({day for _, day in valid}),
               "opportunities": sum(bool(value) for value, _ in valid),
               "negative": sum(value in {"exception", "counter"} for value, _ in valid),
               "added_habits": self.additions["habits"], "added_anchors": self.additions["anchors"],
               **growth_snapshot(state, self.stage)}
        blocked = [{key: job[key] for key in ("kind", "run_id", "attempts", "error")}
                   for job in self.last_jobs.get("learning_jobs", {}).values() if job["state"] == "dead"]
        if blocked:
            row["blocked_jobs"] = blocked
            self.record("checks.jsonl", {"step": step.id, "outcome": "retries_exhausted", "jobs": blocked})
        self.additions = dict.fromkeys(self.additions, 0)
        self.weekly.append(row)
        self.record("weekly.jsonl", row)

    def resume(self, previous):
        state = read_json(previous / "resume.json")
        if state["definition"] != digest(definition(self.timeline)):
            raise ValueError("续跑夹具发生变化")
        if state["weekly"] and state["weekly"][-1].get("blocked_jobs"):
            raise Blocked("该轨迹已耗尽生产重试；需先处理阻塞原因")
        name = state["checkpoint"]
        for checkpoint, snapshot in state["checkpoints"].items():
            if validate_checkpoint(previous / "checkpoints" / checkpoint) != snapshot:
                raise ValueError("续跑检查点已变化")
        copy_library(previous / "checkpoints" / name, self.library)
        for key in ("aliases", "stage", "migrated", "ingress", "weekly", "checkpoints", "unknown_interactive",
                    "week_opportunities", "additions", "active", "accepting_input"):
            setattr(self, key, state[key])
        for checkpoint, snapshot in self.checkpoints.items():
            target = self.root / "checkpoints" / checkpoint
            copy_library(previous / "checkpoints" / checkpoint, target)
            snapshot["files"] = library_files(target)
            write_json(target / "checkpoint.json", snapshot)
        self.last_state = self.checkpoints[name].copy()
        for kind in ("habits", "anchors"):
            self.last_state[kind] = {int(key): row for key, row in self.last_state[kind].items()}
        self.now = datetime.fromisoformat(self.checkpoints[name]["at"])
        for name, cursor in state["audit_rows"].items():
            prefix = read_rows(previous / name)[:cursor]
            if len(prefix) != cursor:
                raise ValueError("续跑日志不足以核对已完成的前缀")
            for row in prefix:
                self.record(name, row)
                if name == "periods.jsonl":
                    self.last_runs[row["id"]] = {key: value for key, value in row.items() if key not in {"step", "at"}}
                if name == "jobs.jsonl" and row["generation"] == self.last_state["generation"]:
                    self.last_jobs.setdefault(row["queue"], {})[row["id"]] = {
                        key: value for key, value in row.items() if key not in {"step", "queue", "worker", "observed_at", "generation", "previous"}
                    }
        self.initialized = True
        self.config.conversation.keep_forever, self.config.conversation.retention_days = state["policy"]
        return state["next_step"]

    async def run(self, *, previous=None):
        self.root.mkdir(parents=True)
        write_json(self.root / "timeline.json", definition(self.timeline))
        next_step = self.resume(previous) if previous is not None else 0
        try:
            blocked = []
            for index, step in enumerate(self.timeline.steps[next_step:], next_step):
                await self.advance(step)
                if step.checkpoint:
                    if self.timeline.family == "增长" and step.checkpoint.startswith("week-"):
                        blocked = self.weekly[-1].get("blocked_jobs", [])
                    state = dict(checkpoint=step.checkpoint, next_step=index + 1, stage=self.stage,
                                 definition=digest(definition(self.timeline)), migrated=self.migrated, ingress=self.ingress,
                                 aliases=self.aliases, weekly=self.weekly, checkpoints=self.checkpoints,
                                 policy=[self.config.conversation.keep_forever, self.config.conversation.retention_days],
                                 unknown_interactive=self.unknown_interactive, active=self.active, accepting_input=self.accepting_input,
                                 week_opportunities=self.week_opportunities, additions=self.additions,
                                 audit_rows=self.audit_rows)
                    pending = self.root / f"resume-{index}.json"
                    write_json(pending, state)
                    pending.replace(self.root / "resume.json")
                    if blocked:
                        break
            if self.history is None:
                await self.open()
            final = await self.checkpoint("final")
            return {"timeline": self.timeline.id, "family": self.timeline.family, "cohort": self.timeline.cohort,
                    "stage": self.timeline.stage, "repeat": self.timeline.repeat,
                    "mode": "interactive" if self.interactive else "history", "checkpoints": list(self.checkpoints),
                    "weekly": self.weekly, "interactions": self.ingress, "failures": self.unknown_interactive, "blocked_jobs": blocked,
                    "final": {k: final[k] for k in ("high", "generation", "habit_head", "anchor_head", "settled", "progress", "jobs")}}
        finally:
            if self.audit is not None:
                self.audit.step = self.audit.allowed = self.audit.boundary = None
            self.close()
