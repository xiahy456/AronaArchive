# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""从冻结资料生成真实请求，评测接收端只接本地内存。"""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import datetime, timedelta
from time import perf_counter
from types import SimpleNamespace

from style_eval_clock import replay_clock

from .observe import audit_prompt, section
from .sandbox import config_for, copy_library, digest, library_boundary, library_files
from app.conversation import ConversationManager
from app.draft import parse_draft, stored_content
from app.emoji_catalog import lookup_emoji
from app.life.impulse import _speak_impulse
from app.life.state import InnerState
from app.life.thought import loop as thought_loop
from app.life.thought.client import ThoughtClient, thought_style_stats
from app.life.thought.context import gather_context
from app.life.thought.prompt import build_thought_system, second_hop_system
from app.life.thought.schema import parse_inner
from app.life.thought.sources import select_sources
from app.life.thought.store import PendingTrigger, ThoughtLedger
from app.napcat.link import NapcatLink
from app.napcat.pipeline import QqPipeline
from app.orchestrator import Orchestrator
from app.planner.prompts import build_planner_user_message, build_thought_motive_block, select_planner_system
from app.stance.stance_schema import StanceState
from app.style.inject import ANCHOR_HEADER, ANCHOR_RULES
from app.style.schema import EMPTY
from app.style.service import StyleService
from app.style.store import StyleStore


class Receiver:
    def __init__(self):
        self.frames = []
        self.stored = []
        self.echoes = []
        self.errors = []
        self.on_qq_frame = None
        self.started = perf_counter()
        self.times = []

    async def send(self, frame):
        if frame.get("type") == "chat_response":
            items = frame["content"]
            text = "\n".join(item["text"] for item in items if "text" in item)
            if text:
                self.stored.append(("direct", text))
            elif not items and frame.get("emotion"):
                items = [{"emotion": frame["emotion"]}]
            self.frames.append(dict(channel="direct", items=items))
        elif frame.get("action") == "send_private_msg":
            if str(frame["params"]["user_id"]) != "42":
                raise AssertionError("QQ 出站未使用合成账号")
            [part] = frame["params"]["message"]
            if part["type"] == "text":
                text = part["data"]["text"]
                item = {"text": text}
            else:
                emoji = lookup_emoji(part["data"]["emoji_id"])
                if part["type"] != "mface" or emoji is None:
                    raise AssertionError("未登记的 QQ 出站表情")
                item = {"emotion": f"表情包：{emoji.description}"}
                text = f"（{item['emotion']}）"
            self.frames.append(dict(channel="message", items=[item]))
            self.stored.append(("message", text))
            self.echoes.append(frame["echo"])
            callback, self.on_qq_frame = self.on_qq_frame, None
            if callback is not None:
                await callback()
        elif frame.get("type") == "error":
            self.errors.append(frame.get("code"))
        else:
            return
        self.times.append(round((perf_counter() - self.started) * 1000, 3))

    async def send_text(self, raw):
        await self.send(json.loads(raw))

    async def receipts(self, link, prefix):
        for index, echo in enumerate(self.echoes):
            await link.receive_echo({"echo": echo, "data": {"message_id": f"{prefix}-{index}"}})


class Interaction:
    def __init__(self, cfg, history, style, stage, audit, now):
        self.audit, self.now = audit, now
        self.history, self.style = history, style
        self.receiver = Receiver()
        self.orch = Orchestrator(cfg, model=None, conversations=history, style=style, memory_v2=None,
                                 knowledge=SimpleNamespace(enabled=False))
        self.orch.stance = StanceState(committed_stage=stage)
        self.link = self.orch.napcat = NapcatLink("42", gap_sec=0)
        self.stage = stage
        self.cfg = cfg
        self.calls = []
        self.thought = []
        self.calibration = []
        self.delivery = None
        self.request_error = None
        self.finished = asyncio.Event()
        self.plan = self.orch.planner.plan
        self.orch.planner.plan = self._plan
        self.commit = self.orch.commit_chat
        self.orch.commit_chat = self._commit
        self.initiate = self.orch.handle_initiate
        self.orch.handle_initiate = self._initiate

    async def _commit(self, plan, **kwargs):
        try:
            await self.commit(plan, **kwargs)
        except Exception as error:
            self.request_error = error
            raise
        finally:
            self.delivery = dict(action=plan.action, method=plan.method,
                                 draft=[item.wire() for item in plan.items], delivered=kwargs.get("delivered"))
            self.finished.set()

    async def _initiate(self, **kwargs):
        self.delivery = {"initiated": await self.initiate(**kwargs)}
        return self.delivery["initiated"]

    async def _plan(self, **kwargs):
        try:
            return await self._attempt_plan(**kwargs)
        except (ValueError, AssertionError, RuntimeError) as exc:
            # QQ 与主动开口会捕获生产入口的异常；评测仍必须把违规抛给运行器。
            self.request_error = exc
            raise

    async def _attempt_plan(self, **kwargs):
        content_options = {name: kwargs[name] for name in (
            "user_text", "history", "memories", "knowledge", "climate_block", "memory_block", "state_block", "style_block",
            "summary_block", "life_block", "day_block", "teacher_method", "channels_block", "motive_block", "turn_context",
        ) if name in kwargs}
        content_options["now"] = self.now
        reference = build_planner_user_message(**{**content_options, "style_block": "", "anchor_block": ""})
        system_options = dict(renderer_enabled=False, stage=kwargs.get("stage") or self.stage, style_managed=kwargs.get("style_managed"),
                              initiative=bool(kwargs.get("motive_block")))
        neutral = (select_planner_system(**system_options), reference)
        expected = (select_planner_system(**system_options, has_style=bool(kwargs["style_block"]),
                                          has_anchors=bool(kwargs["anchors"].examples)),
                    build_planner_user_message(**content_options, anchor_block=kwargs["anchors"].block))
        logical = sum(item["attempt"] == 1 for item in self.calls) + 1
        for attempt in range(1, 4):
            if attempt != 1:
                await asyncio.sleep(2 ** (attempt - 1))
            with self.audit.scope("planner", retry=attempt, planner_call=logical) as group:
                card = await self.plan(**kwargs)
                if group["logs"]:
                    group["logs"][-1]["parsed"] = card is not None
                audit_prompt(group, now=self.now, habits=kwargs["style_block"], anchors=kwargs["anchors"].block,
                             purpose="planner")
                request = group["logs"][-1]["prompt"] if group["logs"] else None
                if request and tuple(item["content"] for item in request) != expected:
                    raise ValueError("Planner 的实际请求与正式构造器不一致")
                self.calls.append({"request": request, "http": group["http"],
                                   "call_id": group["logs"][-1]["call_id"] if group["logs"] else None,
                                   "parsed": card is not None, "draft": [item.wire() for item in card.items] if card else None,
                                   "method": card.method if card else None, "attempt": attempt, "logical": logical,
                                   "background": digest(neutral), "style_block": kwargs["style_block"],
                                   "anchor_block": kwargs["anchors"].block})
                if card is not None:
                    return card
            if not group["http"] or group["http"][-1].get("http_status") in {401, 403}:
                break
        return None

    async def __aenter__(self):
        await self.link.bind(self.receiver)
        return self

    async def __aexit__(self, *_exc):
        self.link.unbind(self.receiver)

    async def chat(self, text, channel, *, case_id="input", client_online=None):
        if channel == "message":
            return await self.qq(text, case_id, bool(client_online))
        return await self.orch.handle_chat(session_id="evaluation", content=text,
                                            options={"use_memory": False}, send=self.receiver.send,
                                           inbound_method=channel, client_online=True)

    async def qq(self, text, case_id, client_online=False, *, interrupt=None):
        state = SimpleNamespace(orchestrator=self.orch, napcat=self.link, hub=self.hub(client_online))
        pipe = QqPipeline(state, generate_sec=0, deliver_sec=0)
        if interrupt is not None:
            async def interject():
                await pipe.push(interrupt["text"], message_id=f"{case_id}-interjection")
                if interrupt.get("recall"):
                    await pipe.recall(case_id)
            self.receiver.on_qq_frame = interject
        try:
            await pipe.push(text, message_id=case_id)
            timeout = 3 * (self.cfg.planner.timeout_sec + 10) * (2 if interrupt else 1)
            await asyncio.wait_for(self.finished.wait(), timeout)
        except asyncio.TimeoutError:
            return False
        finally:
            self.receiver.on_qq_frame = None
            await pipe.close()
            if self.request_error:
                raise self.request_error
        return True

    def hub(self, client_online):
        sessions = ["evaluation"] if client_online else []
        return SimpleNamespace(all_sessions=lambda: sessions, any_busy=lambda: False, is_busy=lambda *_: False,
                               idle_sessions=lambda: [("evaluation", self.receiver.send)] if sessions else [],
                               set_busy=lambda *_: None)

    async def initiative(self, motive, channel):
        return await self.orch.handle_initiate(session_id="evaluation", kind="thought", instruction="", history_marker="",
                                               motive_block=build_thought_motive_block(motive), send=self.receiver.send,
                                               client_online=channel == "direct")

    async def think(self, channel, *, calibrate=False, trigger_kind="aftertaste"):
        trigger = PendingTrigger(kind=trigger_kind, not_before=self.now)
        state = SimpleNamespace(config=self.cfg, stance=self.orch.stance, orchestrator=self.orch, napcat=self.link,
                                hub=self.hub(channel == "direct"), life=SimpleNamespace(state=InnerState()),
                                thought=ThoughtLedger(pending_triggers=[trigger]), memory_v2=self.orch.memory_v2)
        client = ThoughtClient(self.cfg.planner, self.cfg.life.thought)
        context = gather_context(state, self.now, trigger)
        snap = context.style
        first = None

        async def complete(text, *, system):
            nonlocal first
            hop = len(self.thought) + 1
            with self.audit.scope("thought", hop=hop) as group:
                raw = await client.complete(text, system=system)
                parsed = parse_inner(raw)
                if hop == 1:
                    first = parsed
                if group["logs"]:
                    group["logs"][-1]["parsed"] = parsed is not None
                audit_prompt(group, now=self.now, habits=snap.block, anchors="", purpose="thought")
                background = None
                if hop == 1:
                    neutral = select_sources(trigger, self.now, state.life.state, state.thought, replace(context, style=EMPTY))
                    background = digest((build_thought_system(stage=self.stage, style_managed=True), neutral.text))
                self.thought.append({"hop": hop, "parsed": parsed is not None, "speak": parsed.speak if parsed else None,
                                     "request": group["logs"][-1]["prompt"] if group["logs"] else None,
                                     "call_id": group["logs"][-1]["call_id"] if group["logs"] else None,
                                     "http": group["http"], "background": background})
                return raw

        decision = await thought_loop.thought_tick_once(state, self.now, complete=complete, source_context=context)
        offered = state.life.state.pending_impulse is not None
        sent = await _speak_impulse(state, now=self.now) if offered else False
        if self.request_error:
            raise self.request_error
        if calibrate and first is not None and len(self.thought) == 2:
            await self.calibrate_second(client, trigger, context, first)
        return dict(outcome=decision.outcome, offered=offered, spoken=sent)

    async def calibrate_second(self, client, trigger, context, first):
        # 同一真实一跳结果和同一补读事实；不把对照的第二跳提交成思绪。
        actual = self.thought[-1]
        if not (actual["request"] and actual["parsed"] and len(actual["http"]) == 1):
            return
        for label, snap in (("with", context.style), ("without", EMPTY)):
            scenario = replace(context, style=snap)
            sources = select_sources(trigger, self.now, InnerState(), ThoughtLedger(), scenario)
            system = second_hop_system(stage=self.stage, has_style=bool(snap.contents), style_managed=True)
            text = thought_loop._second_user(sources.text, first, scenario, self.now)
            if label == "with":
                if [system, text] != [item["content"] for item in actual["request"]]:
                    raise ValueError("二跳校准没有重建同一份补读材料")
                self.calibration.append({"profile": label, "call_id": actual["call_id"], **actual["http"][0]})
                continue
            with thought_style_stats(snap, hop=2, stage=self.stage), self.audit.scope(
                "thought_calibration", hop=2, profile=label
            ) as group:
                raw = await client.complete(text, system=system)
                audit_prompt(group, now=self.now, habits=snap.block, anchors="", purpose="thought")
                if group["logs"]:
                    log = group["logs"][-1]
                    log["parsed"] = parse_inner(raw) is not None
                    if log["parsed"] and len(group["http"]) == 1:
                        self.calibration.append({"profile": label, "call_id": log["call_id"], **group["http"][0]})


def append_prior(history, case, now, *, thought_hours):
    # 仅用于 Thought 校准：让补读窗口内确实有一段一跳看不见的相关事实。
    earlier = case.get("earlier", ())
    middle = now - timedelta(hours=1.5 * thought_hours)
    for index, (role, text) in enumerate(earlier):
        at = middle - timedelta(seconds=len(earlier) - index)
        history.append("evaluation", role, text, method=case["channel"], at=at)
    for index, (role, text) in enumerate(case["previous"]):
        history.append("evaluation", role, text, method=case["channel"],
                       at=now - timedelta(minutes=len(case["previous"]) - index))


def final_reply(receiver, channel, status):
    channels = {frame["channel"] for frame in receiver.frames}
    actual = next(iter(channels)) if len(channels) == 1 else channel
    return dict(channel=actual, frames=receiver.frames, silence=status == "silence")


async def generate(root, source, case, condition, repeat, config, audit):
    before = library_files(source)
    boundary = library_boundary(source)
    copy_library(source, root)
    cfg = config_for(root, config)
    now = datetime.fromisoformat(case["now"])
    stage = case["stage"]
    channel = case["channel"]
    previous_step = audit.step
    audit.step = dict(case=case["id"], condition=condition, repeat=repeat, now=case["now"], stage=stage)
    try:
        with replay_clock(now), ExitStack() as stack:
            history = stack.enter_context(closing(ConversationManager(cfg.conversation.max_history_turns,
                                                                       cfg.conversation.planner_history_hours, cfg.dialogue_abs_path)))
            style = stack.enter_context(closing(StyleService(StyleStore(cfg.style_abs_path, history.persist_path))))
            style.store.reconcile()
            if style.store.anchors.status()["usage"] == "unused":
                raise ValueError("验证副本不是已初始化资料")
            await style.initialize_anchors(stage)
            if condition in {"Z", "H", "A"}:
                style.store.anchors.maintain("clear", high=history.high_water, base=style.store.anchors.status()["head"])
            history.clear()
            append_prior(history, case, now, thought_hours=cfg.life.thought.recent_talk_hours)
            high_before = history.high_water
            snap = await style.read_for_planner(stage)
            if condition in {"Z", "I"} and snap.habits.contents or condition in {"Z", "H", "A"} and snap.anchors.examples:
                raise ValueError("冻结对照的初始资料与条件不符")
            async with Interaction(cfg, history, style, stage, audit, now) as interaction:
                interaction.receiver.started = perf_counter()
                started = perf_counter()
                if case["path"] == "thought":
                    outcome = await interaction.think(channel, calibrate=case.get("calibration", False) and condition == "H",
                                                      trigger_kind=case.get("thought_trigger", "aftertaste"))
                elif case["path"] == "initiative":
                    outcome = await interaction.initiative(case["input"], channel)
                elif case.get("interjection"):
                    outcome = await interaction.qq(case["input"], case["id"], case.get("client_online", False),
                                                   interrupt=case["interjection"])
                else:
                    outcome = await interaction.chat(case["input"], channel, client_online=case.get("client_online"))
                receiver = interaction.receiver
                await receiver.receipts(interaction.link, f"{case['id']}-{condition}-{repeat}")
                entries = [item for item in history.entries() if item.seq > high_before]
                if any(item.occurred_at != now.timestamp() for item in entries):
                    raise AssertionError("验证分支落库时刻与采集时间不一致")
                stored = [(item.method, item.content) for item in entries if item.role == "assistant"]
                if stored != receiver.stored:
                    raise AssertionError("验证分支的真实帧和 SQLite 落库不一致")
                for call in interaction.calls:
                    if call["style_block"] != snap.habits.block or call["anchor_block"] != snap.anchors.block:
                        raise ValueError("生产 Planner 未使用该条件的完整冻结资料")
                status = delivery_status(interaction, outcome)
                result = {
                    "case": case["id"], "now": case["now"], "condition": condition, "repeat": repeat,
                    "path": case["path"], "status": status, "reply": final_reply(receiver, channel, status),
                    "elapsed_ms": round((perf_counter() - started) * 1000, 3),
                    "frame_ms": receiver.times, "outcome": outcome, "planner": interaction.calls,
                    "thought": interaction.thought, "calibration": interaction.calibration, "delivery": interaction.delivery,
                    "habit_version": snap.habits.version,
                    "anchor_version": snap.anchors.version, "habit_digest": digest(snap.habits.contents),
                    "anchor_origins": [item.origin for item in snap.anchors.examples],
                    "anchor_digest": digest(snap.anchors.block),
                    "copied": [item.origin for item in snap.anchors.examples if any(item.utterance in text for _, text in stored)],
                    "split_replies": sum(len(frame["items"]) for frame in receiver.frames),
                }
    finally:
        audit.step = previous_step
        if library_files(source) != before or library_boundary(source) != boundary:
            raise ValueError("冻结学习检查点被验证题改写")
    return result


def delivery_status(interaction, outcome):
    delivery = interaction.delivery or {}
    receiver = interaction.receiver
    if receiver.stored:
        channel = receiver.stored[0][0]
        plan = delivery if "draft" in delivery else next((row for row in reversed(interaction.calls) if row["parsed"]), {})
        if plan.get("draft") is not None and len({frame["channel"] for frame in receiver.frames}) == 1:
            expected = stored_content(parse_draft(plan["draft"], method=channel), method=channel)
            # 改写场景允许最后一稿之前已有已送达前缀。
            actual = "\n".join(text for _, text in receiver.stored)
            if not expected or not actual.endswith(expected):
                return "partial"
        return "delivered"
    if receiver.errors or (interaction.calls and not interaction.calls[-1]["parsed"]):
        return "failed"
    if "action" in delivery:
        action = delivery["action"]
        return action if action in {"silence", "refuse"} else "undelivered"
    if delivery.get("initiated") == "declined":
        return "silence"
    if isinstance(outcome, dict):
        if outcome["outcome"] == "committed" and not outcome["offered"]:
            return "silence"
        return "failed" if outcome["outcome"] == "failed" else "undelivered" if outcome["offered"] else "not_triggered"
    return "undelivered" if outcome == "deferred" else "failed"


def without_anchors(messages):
    if not messages:
        return None
    system, user = (message["content"] for message in messages)
    block = section(user, ANCHOR_HEADER)
    if not block:
        return system, user
    if system.count(ANCHOR_RULES) != 1 or user.count(block + "\n\n") != 1:
        raise ValueError("锚定材料不在预期区段")
    return system.replace(ANCHOR_RULES + "\n\n", "", 1), user.replace(block + "\n\n", "", 1)


def check_pair(left, right, *, anchors_only=False, before_interruption=False):
    if left["now"] != right["now"] or (anchors_only and left["habit_digest"] != right["habit_digest"]):
        raise ValueError("对照时钟或完整习惯正文不一致")
    if left["path"] == "thought":
        # 两跳补读、是否开口与后续动机是输出，必须保留其分叉。
        calls = (left["thought"][:1], right["thought"][:1])
    else:
        calls = (left["planner"], right["planner"])
        if before_interruption:
            calls = tuple([call for call in rows if call["logical"] == 1] for rows in calls)
    if anchors_only:
        inputs = {without_anchors(call["request"]) for rows in calls for call in rows if call["request"]}
    else:
        inputs = {call["background"] for rows in calls for call in rows if call["request"]}
    if len(inputs) > 1:
        raise ValueError("同题对照出现未声明的请求差异")


