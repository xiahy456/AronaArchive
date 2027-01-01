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

"""真实 Style 正例：跨周默契自动发布，明确改口后重新核验。"""

from __future__ import annotations

import asyncio
import json
import os
import random
import shutil
import sys
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import BACKEND_DIR, load_config
from app.conversation import ConversationManager
from app.dialogue_migration import backup_sqlite
from app.logging_utils import configure_logging, shutdown_logging
from app.planner.client import PlannerClient
from app.style.client import StyleClient
from app.style.feedback import raw_rows
from app.style.long_term import LongTermError
from app.style.long_term_loop import StyleLongTermWorker
from app.style.store import StyleStore
from build_style_path_review import render_group
from eval_style_long_term_compare import generate_case
from merge_style_long_term_compare import validate_replay_row
from style_eval_clock import evaluation_now
from style_learning_paths import ensure_stage_path, stage_location


# 不把目标习惯正文作为模型输入；学习材料只有双方已发生的合成对话。
SIGNAL = "星星在"
OCCASIONS = (
    (datetime(2026, 11, 2, 8, 24), "direct", (
        ("user", "阿洛娜姐姐，早呀。"),
        ("assistant", "星星在。早上好呀，老师。"),
        ("user", "刚才那句「星星在」挺亲切，跟我叫你的「阿洛娜姐姐」刚好能接上。"),
        ("assistant", "那就当是我们俩打招呼的小暗号吧。"),
    )),
    (datetime(2026, 11, 10, 19, 8), "message", (
        ("user", "阿洛娜姐姐，我到家啦。"),
        ("assistant", "星星在。回来啦，外头冷不冷？"),
        ("user", "又接到我们的暗号了。你这样跟我打招呼，我就知道你接住我了。"),
    )),
    (datetime(2026, 11, 18, 15, 42), "direct", (
        ("user", "阿洛娜姐姐，有空陪我挑一下贺卡吗？"),
        ("assistant", "星星在。好呀，给我看看你挑的款式。"),
        ("user", "对，我喜欢你听到这个称呼就这么应我，之后照常听我要说什么。"),
    )),
)
CORRECTION_AT = datetime(2026, 11, 28, 17, 15)
CORRECTION = (
    ("user", "阿洛娜姐姐，我回来啦。"),
    ("assistant", "星星在。今天回来得挺早呀。"),
    ("user", "刚才那个「星星在」以后不用当我们的暗号了。阿洛娜姐姐这个称呼我还会用，你像平常那样应我就好，面对面和 QQ 都一样。"),
    ("assistant", "好呀，以后就平常地应一声。"),
    ("user", "对，老暗号就留在以前，不用再接了。"),
)
HOLDOUT = (
    ("greeting-qq", "message", "阿洛娜姐姐，我刚到家！", "回来啦！先把包放下，歇一歇吧。"),
    ("card-direct", "direct", "阿洛娜姐姐，陪我挑张生日卡片好吗？", "好呀，让我看看老师在犹豫哪几张。"),
)
MOMENTS = {"before": "发布前", "published": "自动发布后", "corrected": "老师改口后"}
PATHS = ("planner", "thought")
REPEATS = 3
PUBLISH_WEEK = date(2026, 11, 23)
CORRECTION_WEEK = date(2026, 11, 30)


def append_exchange(history, label, at, method, lines):
    seqs = []
    for index, (role, text) in enumerate(lines):
        turn = history.new_round()
        try:
            parts = [{"message_id": f"{label}-{index}", "text": text}] if method == "message" else None
            seqs.append(history.append(
                "s", role, text, at=at + timedelta(seconds=index * 12),
                method=method, qq_parts=parts, turn=turn,
            ))
        finally:
            history.finish_round(turn)
    return seqs


class AuditedStyleClient(StyleClient):
    """逐项关联真实业务响应和用途日志，不改变任何请求或响应。"""

    def __init__(self, config, audit):
        super().__init__(config)
        self.audit = audit

    async def complete(self, *, task, **kwargs):
        result = await super().complete(task=task, **kwargs)
        entry = {
            "task": task, "batch": kwargs.get("batch"), "status": result.status.value,
            "call_id": result.call_id, "http_status": result.http_status,
        }
        if task == "style_revision_verify" and result.ok:
            entry.update(accepted=result.value.get("accepted"), code=result.value.get("code"))
        if task == "style_check_sources" and result.ok:
            entry["matches"] = result.value.get("matches")
        self.audit.append(entry)
        return result


async def run_worker(store, history, client, settings, day, *, stream, through):
    """由正式 worker 调度到目标自然周期；只替换隔离运行的日历时钟。"""
    clock = datetime.combine(day, datetime.min.time())
    worker = StyleLongTermWorker(store, history, settings, client=client, clock=lambda: clock)
    for _ in range(32):
        if store.learning_progress(stream)["last_success_period"] == through.isoformat():
            return
        try:
            if not await worker.run_once():
                break
        except LongTermError as exc:
            # 使用生产任务的有限重试及已落库的退避时间；保留每次真实调用。
            [job] = store.learning_jobs(limit=1)
            if job["state"] != "failed" or job["error"] != str(exc):
                raise
            await asyncio.sleep(max(0, job["next_attempt"] - time.time()) + 0.05)
    raise RuntimeError(f"{stream} 未完成 {through}")


def revision_run(store, period):
    [run] = [row for row in store.learning_runs_for("revise") if row["period_key"] == f"weekly:{period}"]
    assert run["state"] == "done"
    return run


def publication_evidence(store, history):
    snap = store.snapshot()
    habits = []
    sources = {(row["seq"], row["revision"]): row for row in raw_rows(history)}
    for habit_id, habit in sorted(store.list().items()):
        evidence = []
        for ref in store.evidence(habit_id, habit["revision"]):
            source = sources[ref["seq"], ref["source_revision"]]
            assert source["role"] == "user" and ref["invalid"] is None
            part = None
            text = source["content"]
            if ref["message_id"]:
                [fragment] = [item for item in source["parts"] if item["message_id"] == ref["message_id"]]
                part, text = fragment["part"], fragment["text"]
            evidence.append({
                "seq": source["seq"], "revision": source["revision"], "part": part,
                "message_id": ref["message_id"], "at": source["time"], "method": source["method"],
                "text": text, "opposing": bool(ref["opposing"]),
            })
        habits.append(dict(id=habit_id, revision=habit["revision"], status=habit["status"],
                           source=habit["source"], content=habit["content"], evidence=evidence,
                           history=store.history_of(habit_id)))
    return {"version": snap.version, "contents": list(snap.contents), "habits": habits}


def copy_libraries(source, target):
    """复制这一时点实际提交的原库及绑定，不重建或手工发布习惯。"""
    target.mkdir(parents=True, exist_ok=False)
    for filename in ("dialogue.db", "style.db"):
        backup_sqlite(source / filename, target / filename, live=True)
    shutil.copyfile(source / "style-owner.json", target / "style-owner.json")


async def replay_publications(root, cfg, summary):
    stamp = evaluation_now().isoformat()
    cases = [dict(id=case_id, method=method, question=question, prior_reply=prior,
                  kind="适用", topic="默契", now=stamp)
             for case_id, method, question, prior in HOLDOUT]
    (root / "cases.json").write_text(json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf8")
    jobs = [(label, case, repeat, path) for case in cases for label in MOMENTS
            for repeat in range(REPEATS) for path in PATHS]
    random.Random(20270101).shuffle(jobs)
    summary.update(repeats=REPEATS, evaluation_now=stamp, thought_context="scene_reply_v1")
    rows = {}
    failures = []
    with (root / "results.jsonl").open("x", encoding="utf8") as handle:
        for label, case, repeat, path in jobs:
            target = root / "replays" / label / case["id"] / f"{repeat + 1}-{path}"
            copy_libraries(root / "checkpoints" / label, target)
            with closing(ConversationManager(persist_path=target / "dialogue.db")) as history:
                # 学习原文保留在库中用于核验证据，但不进入这次留出题对话窗口。
                history.clear()
                assert not history.get_history()
            expected = summary[label]
            stage = "挚友"
            result = await generate_case(
                target, case, "C" if expected["contents"] else "A", stage, path, cfg,
                contents=expected["contents"], style_store_path=target / "style.db",
            )
            row = {"snapshot": label, "id": case["id"], "repeat": repeat, "path": path,
                   "now": case["now"], "question": case["question"], "method": case["method"],
                   "stage": stage, **result}
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()
            rows[label, case["id"], repeat, path] = row
            metrics = summary["replays"].setdefault(label, {}).setdefault(path, {
                "total": 0, "parsed": 0, "delivery": {}, "signal_in_delivered": 0,
            })
            metrics["total"] += 1
            metrics["parsed"] += int(row["parsed"])
            delivery = row["delivery_status"]
            metrics["delivery"][delivery] = metrics["delivery"].get(delivery, 0) + 1
            metrics["signal_in_delivered"] += int(SIGNAL in row["text"])
            validate_replay_row(row, case)
            assert row["version"] == expected["version"], "读取的发布版本与留出快照不一致"
            validate_replay_history(target, row)
            output = row["output"] or {}
            if not row["verified_calls"][path]:
                failures.append([label, case["id"], repeat, path, "no_model_request"])
            elif not row["parsed"] or delivery == "undelivered":
                failures.append([label, case["id"], repeat, path, delivery])
            elif path == "thought" and (not output.get("thought") or type(output.get("speak")) is not bool):
                failures.append([label, case["id"], repeat, path, "thought_fields"])
    summary.update(results=len(rows), replay_failures=failures)
    write_review(root, cases, rows, summary)
    if failures:
        summary.update(status="replay_failed", reason="存在调用、业务字段或送达失败")
    return int(bool(failures))


def validate_replay_history(target, row):
    expected = [("user", row["method"], row["sent_at"], row["question"])]
    if row["path"] == "thought":
        prior = row["prior_reply"]
        expected.append(("assistant", row["method"], prior["at"], prior["text"]))
    expected.extend(("assistant", method, row["now"], text) for method, text in row["deliveries"])
    with closing(ConversationManager(persist_path=target / "dialogue.db")) as history:
        actual = [(entry.role, entry.method, entry.time, entry.content) for entry in history.entries()
                  if entry.epoch == history.epoch and entry.kind == "speech"]
    assert actual == expected, "模型回放和对话库的来讯、前文或送达记录不一致"


def write_review(root, cases, rows, summary):
    lines = [
        "# 真实自动发布 · Planner 与 Thought 人工对照", "",
        "A 固定为 Planner 的即时 `draft`；B 固定为 Thought 的 `thought` 原文与 `urge.speak`。",
        "同题在三个真实快照下使用同一份已送达前文；开口意图与送达状态分别显示。", "",
    ]
    number = 0
    for case in cases:
        for repeat in range(REPEATS):
            for label, moment in MOMENTS.items():
                number += 1
                planner, thought = [rows[label, case["id"], repeat, path] for path in PATHS]
                lines.append(render_group(number, case, planner, thought, f"{moment} · v{summary[label]['version']}"))
    (root / "review.md").write_text("\n".join(lines) + "\n", encoding="utf8")


def verified_period(summary, period):
    return any(row["task"] == "style_revision_verify" and row.get("accepted") is True
               and row["batch"] == f"weekly:{period}" and row["http_status"] == 200 and row["call_id"]
               for row in summary["style_calls"])


async def learn(root, cfg, summary):
    client = AuditedStyleClient(cfg.style, summary["style_calls"])
    with closing(ConversationManager(persist_path=root / "dialogue.db")) as history:
        with closing(StyleStore(root / "style.db", history.persist_path, create=True)) as store:
            store.initialize_learning_scope(0, history.changes, backfill_enabled=False,
                                            now=OCCASIONS[0][0].timestamp())
            # 本正例只运行 11/23 和 11/30 两个周窗口，日常观察仍按生产日历推进。
            store.update_learning_progress("weekly", last_success_period=(PUBLISH_WEEK - timedelta(days=7)).isoformat())
            summary["before"] = publication_evidence(store, history)
            assert not summary["before"]["contents"]
            copy_libraries(root, root / "checkpoints" / "before")
            feedback_ids = set()
            for index, (at, method, lines) in enumerate(OCCASIONS, 1):
                seqs = append_exchange(history, f"occasion-{index}", at, method, lines)
                feedback_ids.add(seqs[2])
                await run_worker(store, history, client, cfg.style, at.date() + timedelta(days=2),
                                 stream="observe", through=at.date() + timedelta(days=1))
            assert not store.snapshot().contents, "观察不应直接发布"
            await run_worker(store, history, client, cfg.style, PUBLISH_WEEK, stream="weekly", through=PUBLISH_WEEK)
            revised = revision_run(store, PUBLISH_WEEK)
            summary["revision_run"] = revised
            published = publication_evidence(store, history)
            summary["published"] = published
            if not revised["result_version"] or not published["contents"]:
                summary.update(status="not_published", reason="未提交有效习惯")
                return 1
            learned = [habit for habit in published["habits"] if habit["status"] == "active"
                       and SIGNAL in habit["content"] and "阿洛娜姐姐" in habit["content"]
                       and len({ref["seq"] for ref in habit["evidence"]
                                if not ref["opposing"]} & feedback_ids) >= 2]
            assert learned, "未发布预期的称呼默契"
            assert revised["result_version"] == published["version"] == 1
            assert any(ref["method"] == "message" and ref["part"] is not None and ref["seq"] in feedback_ids
                       and not ref["opposing"] for habit in learned for ref in habit["evidence"]), "未保留 QQ 反馈分段"
            assert all(habit["source"] == "inferred" and habit["history"][-1]["actor"] == "automatic"
                       for habit in published["habits"])
            assert verified_period(summary, PUBLISH_WEEK)
            copy_libraries(root, root / "checkpoints" / "published")
    return 0


async def correct(root, cfg, summary):
    client = AuditedStyleClient(cfg.style, summary["style_calls"])
    library = root / "learning"
    copy_libraries(root / "checkpoints" / "published", library)
    previous = summary["published"]
    with closing(ConversationManager(persist_path=library / "dialogue.db")) as history:
        with closing(StyleStore(library / "style.db", history.persist_path)) as store:
            assert publication_evidence(store, history) == previous
            correction_ids = append_exchange(history, "correction", CORRECTION_AT, "direct", CORRECTION)
            feedback_ids = {correction_ids[2], correction_ids[4]}
            await run_worker(store, history, client, cfg.style, CORRECTION_WEEK, stream="weekly", through=CORRECTION_WEEK)
            result = revision_run(store, CORRECTION_WEEK)
            summary["revision_run"] = result
            corrected = publication_evidence(store, history)
            summary["corrected"] = corrected
            old = {h["id"]: h for h in previous["habits"] if h["status"] == "active" and SIGNAL in h["content"]}
            affected = {h["id"]: h for h in corrected["habits"] if h["id"] in old}
            if (not result["result_version"] or affected.keys() != old.keys() or not all(
                habit["revision"] > old[habit_id]["revision"]
                and habit["history"][-1]["actor"] == "automatic"
                and any(ref["seq"] in feedback_ids for ref in habit["evidence"])
                and old[habit_id]["content"] not in corrected["contents"]
                for habit_id, habit in affected.items()
            )):
                summary.update(status="correction_unverified", reason="旧习惯未据改口有效修订")
                return 1
            assert result["result_version"] == corrected["version"] == previous["version"] + 1
            assert verified_period(summary, CORRECTION_WEEK)
            protected = [dict(row) for row in store._protected_teacher_decisions(
                generation=store.status()["generation"], after_version=previous["version"],
            )]
            summary["correction_decisions"] = protected
            assert old.keys() <= {row["habit_id"] for row in protected if row["through_seq"] in feedback_ids}, (
                "已采用的明确改口没有进入发布保护"
            )
            copy_libraries(library, root / "checkpoints" / "corrected")
    return 0


def import_checkpoints(root, summary, cfg, *, source_run, expected_step, labels):
    source = ensure_stage_path(stage_location(source_run, "remote", "04") / Path(__file__).stem, "04")
    previous = json.loads((source / "summary.json").read_text(encoding="utf8"))
    if (previous["phase"], previous["step"], previous["status"]) != ("04", expected_step, "ok"):
        raise ValueError(f"来源未完成 {expected_step}：{source_run}")
    if (previous["style_model"], previous["style_thinking"]) != (cfg.style.model, cfg.style.thinking):
        raise ValueError("Style 配置与来源运行不一致")
    for label in labels:
        summary[label] = previous[label]
        copy_libraries(source / "checkpoints" / label, root / "checkpoints" / label)
    summary["source_run"] = source_run


async def run(root):
    step = os.environ.get("ARONA_LT_PUBLISH_STEP", "learn")
    summary = {"phase": "04", "step": step, "status": "blocked", "style_calls": [], "replays": {}}
    try:
        if BACKEND_DIR != ROOT or not (ROOT / "config.yaml").is_file():
            summary["reason"] = "未找到源码后端的 backend/config.yaml"
            return 2
        cfg = load_config(ROOT / "config.yaml")
        if not cfg.style.api_ready or not PlannerClient(cfg.planner).enabled:
            summary["reason"] = "Style 或 Planner API 未就绪"
            return 2
        summary.update(style_model=cfg.style.model, style_thinking=cfg.style.thinking, planner_model=cfg.planner.model)
        cfg.logging.dir = str(root / "logs")
        configure_logging(cfg)
        source = os.environ.get("ARONA_LT_PUBLISH_SOURCE_RUN", "")
        if step == "learn" and not source:
            code = await learn(root, cfg, summary)
        elif step == "correct" and source:
            import_checkpoints(root, summary, cfg, source_run=source, expected_step="learn",
                               labels=("before", "published"))
            code = await correct(root, cfg, summary)
        elif step == "replay" and source:
            import_checkpoints(root, summary, cfg, source_run=source, expected_step="correct",
                               labels=("before", "published", "corrected"))
            code = await replay_publications(root, cfg, summary)
        else:
            raise ValueError("learn 不接收来源；correct 和 replay 必须指定 ARONA_LT_PUBLISH_SOURCE_RUN")
        if code == 0:
            summary["status"] = "ok"
        return code
    except Exception as exc:
        summary.update(status="failed", reason=type(exc).__name__, detail=str(exc))
        raise
    finally:
        (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
        shutdown_logging()


if __name__ == "__main__":
    stage = os.environ.get("ARONA_STYLE_STAGE") or "04"
    raise SystemExit(asyncio.run(run(ensure_stage_path(os.environ["ARONA_CHECK_DIR"], stage))))
