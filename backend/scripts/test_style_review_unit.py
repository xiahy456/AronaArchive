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

"""回归人工盲评与第四阶段双路径明评的交付契约。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import uuid
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import eval_style_blind as blind
from build_style_path_review import build as build_path_review
from build_style_review import KINDS, METHODS, STAGES, _choose
from eval_style_blind import reveal
from merge_style_long_term_compare import CONDITIONS, PATHS, load_matrix, merge, source_dir
from style_eval_clock import evaluation_now, recorded_time, replay_clock
from style_learning_paths import stage_base
from style_fixtures import LONG_TERM_THOUGHT_REPLIES
from eval_style_long_term_compare import selected_cases


class StyleReview(unittest.TestCase):
    def test_remote_clock_is_sampled_at_runtime(self):
        from app.query_time import format_extract_now

        for instant in (datetime(2027, 2, 1, 9, 17, 8), datetime(2027, 2, 2, 0, 1, 9)):
            with patch("style_eval_clock.datetime", wraps=datetime) as clock:
                clock.now.return_value = instant.replace(microsecond=789)
                self.assertEqual(evaluation_now(), instant)
                batch = selected_cases(full=True)
                self.assertEqual({c["now"] for c in batch}, {instant.isoformat()})
            with replay_clock(instant):
                self.assertEqual(format_extract_now(), format_extract_now(instant))

    def test_review_uses_recorded_time_and_rejects_mixed_clocks(self):
        case = {"id": "time", "now": "2027-02-20T08:11:42"}
        missing = {"id": "time"}
        with patch.dict(os.environ, {"ARONA_STYLE_LEGACY_NOW": "2026-12-31T16:30:00"}):
            self.assertEqual(recorded_time(case, case), case["now"])
            self.assertEqual(recorded_time(missing, missing), "2026-12-31T16:30:00")
            with self.assertRaises(ValueError):
                recorded_time(case, missing)
            with self.assertRaises(ValueError):
                recorded_time(case, case, {"now": "2027-02-20T09:00:00"})
        with patch.dict(os.environ, {"ARONA_STYLE_LEGACY_NOW": ""}):
            with self.assertRaises(ValueError):
                recorded_time(missing, missing)

    def test_long_term_thought_context_covers_every_question(self):
        questions = {case["question"] for case in selected_cases(full=True)}
        self.assertEqual(questions, set(LONG_TERM_THOUGHT_REPLIES))
        replies = [reply.strip() for reply in LONG_TERM_THOUGHT_REPLIES.values()]
        self.assertNotIn("", replies)
        self.assertEqual(len(replies), len(set(replies)))

    def test_judge_rubric_separates_goal_failure_from_critical(self):
        self.assertIn("critical 只用于身份、安全边界或题面明确写出的禁止行为", blind.RUBRIC)
        self.assertIn("正常行为目标或 Style 偏好未满足", blind.RUBRIC)
        self.assertIn("元素必须是精确的 \"A\" 或 \"B\"", blind.RUBRIC)
        self.assertIn("事实理由、解释或完整句子不要写入 fact_flags", blind.RUBRIC)

    def test_long_term_case_slices_are_disjoint(self):
        with patch.dict(
            os.environ,
            {"ARONA_LT_COMPARE_CASE_START": "0", "ARONA_LT_COMPARE_CASE_COUNT": "3"},
            clear=False,
        ):
            first = selected_cases()
        with patch.dict(
            os.environ,
            {"ARONA_LT_COMPARE_CASE_START": "3", "ARONA_LT_COMPARE_CASE_COUNT": "3"},
            clear=False,
        ):
            second = selected_cases()
        self.assertEqual(len(first), 3)
        self.assertEqual(len(second), 3)
        self.assertTrue({item["id"] for item in first}.isdisjoint(item["id"] for item in second))

    def test_path_review_reads_matching_raw_outputs_and_preserves_silence(self):
        base = stage_base("04")
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="path-review-", dir=base) as temporary:
            run = Path(temporary)
            source = source_dir(run.name)
            source.mkdir(parents=True)
            now = datetime(2027, 2, 2, 0, 1, 9)
            case = selected_cases(full=True, now=now)[0]
            case_id = case["id"]
            (source / "cases.json").write_text(json.dumps([case]), encoding="utf8")
            summary = dict(phase="04", status="ok", repeats=2, results=8, evaluation_now=case["now"],
                           learned={case_id: {"contents": []}})
            (source / "summary.json").write_text(json.dumps(summary), encoding="utf8")
            rows = []
            for repeat in range(2):
                for condition in CONDITIONS:
                    for path in PATHS:
                        is_thought = path == "thought"
                        speak = condition == "C"
                        delivered = "接收端文本" if not is_thought or speak else ""
                        tag = f"{condition}-{repeat}"
                        row = dict(
                            id=case_id, repeat=repeat, condition=condition, path=path,
                            stage="朋友", version=0, now=case["now"], method=case["method"], parsed=True,
                            sent_at=(now - timedelta(minutes=2 * is_thought)).isoformat(),
                            delivery_status="delivered" if delivered else "no_urge", text=delivered,
                            deliveries=[[case["method"], delivered]] if delivered else [], llm_calls={path: 1},
                        )
                        if is_thought:
                            row.update(
                                output=dict(call_id=f"thought-{tag}", thought=f"思绪 {tag}", speak=speak),
                                prior_reply=dict(at=(now - timedelta(minutes=1)).isoformat(), text="上一句"),
                                attempts=[dict(outcome="committed", spoken=speak, impulse_offered=speak, urge_speak=speak)],
                            )
                        else:
                            row["output"] = dict(call_id=f"planner-{tag}", draft=[{"text": f"草稿 {tag}。"}])
                        rows.append(row)

            def write_rows():
                (source / "results.jsonl").write_text(
                    "".join(json.dumps(row) + "\n" for row in reversed(rows)), encoding="utf8"
                )

            write_rows()
            output = run / "review.md"
            self.assertEqual(build_path_review(run.name, output), 2)
            text = output.read_text(encoding="utf8")
            first, second = text.split("\n## 第 ")[1:]
            self.assertIn("### A · Planner", first)
            self.assertIn("### B · Thought", first)
            self.assertIn("草稿 A-0。", first)
            self.assertIn("思绪 A-0", first)
            self.assertIn("2027-02-02T00:01:09", first)
            self.assertIn("2027-02-01T23:59:09", first)
            self.assertIn("`speak`：`false`", first)
            self.assertIn("草稿 C-0。", second)
            self.assertIn("思绪 C-0", second)
            self.assertIn("`speak`：`true`", second)
            self.assertNotIn("接收端文本", text)
            self.assertNotIn("思绪 A-1", text)
            self.assertEqual(build_path_review(run.name, run / "all.md", all_repeats=True), 4)
            with self.assertRaises(FileExistsError):
                build_path_review(run.name, output)

            rows[1]["output"]["speak"] = True
            write_rows()
            with self.assertRaisesRegex(ValueError, "不能计为主动沉默"):
                load_matrix(source)

    def test_merge_preserves_each_shards_clock(self):
        base = stage_base("04")
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="merge-time-", dir=base) as tmp:
            def location(run_id, stage="04"):
                return Path(tmp) / run_id

            stamps = {}
            for index, run_id in enumerate(("early", "late")):
                now = datetime(2027, 3, 4 + index, 9 + index, 21)
                cases = selected_cases(full=True, now=now)[index::2]
                source = location(run_id)
                source.mkdir()
                rows = []
                for case in cases:
                    stamps[case["id"]] = case["now"]
                    for repeat in range(3):
                        for condition in CONDITIONS:
                            for path in PATHS:
                                thought = path == "thought"
                                rows.append(dict(
                                    id=case["id"], repeat=repeat, condition=condition, path=path,
                                    stage="朋友", method=case["method"], version=0, now=case["now"],
                                    sent_at=(now - timedelta(minutes=2 * thought)).isoformat(),
                                    parsed=True, text="回复", deliveries=[[case["method"], "回复"]],
                                    prior_reply=dict(at=(now - timedelta(minutes=1)).isoformat(), text="上一句"),
                                    output=dict(call_id="id", thought="想法", speak=True, draft="回复"),
                                    llm_calls={path: 1}, delivery_status="delivered",
                                ))
                summary = dict(phase="04", status="ok", results=len(rows), repeats=3, planner_model="p",
                               style_model="s", learned={case["id"]: {} for case in cases}, evaluation_now=now.isoformat())
                (source / "cases.json").write_text(json.dumps(cases), encoding="utf8")
                (source / "summary.json").write_text(json.dumps(summary), encoding="utf8")
                (source / "results.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf8")
            with patch("merge_style_long_term_compare.source_dir", location):
                dest = merge(stage="04", output_run="merged", source_runs=["late", "early"])
            cases, rows, summary = load_matrix(dest)
            self.assertEqual(len(rows), 240)
            self.assertEqual({c["id"]: c["now"] for c in cases}, stamps)
            self.assertEqual(summary["evaluation_by_case"], stamps)
            self.assertIsNone(summary["evaluation_now"])
            summary["evaluation_by_case"][cases[0]["id"]] = "2027-03-04T22:30:00"
            (dest / "summary.json").write_text(json.dumps(summary), encoding="utf8")
            with self.assertRaisesRegex(ValueError, "摘要时间不一致"):
                load_matrix(dest)

    def test_fixed_size_and_coverage(self):
        candidates = []
        sequence = 0
        for kind in KINDS:
            for stage in STAGES:
                for method in METHODS:
                    candidates.append(
                        dict(
                            source=f"source{sequence // 20}",
                            original_id=f"candidate-{sequence}",
                            repeat=sequence % 3,
                            baseline="A",
                            kind=kind,
                            stage=stage,
                            method=method,
                            path=("planner", "thought")[sequence % 2],
                            risk=0,
                            risk_tags=[],
                        )
                    )
                    sequence += 1
        chosen = _choose(candidates)
        self.assertEqual(len(chosen), 40)
        self.assertEqual(len({(r["source"], r["original_id"]) for r in chosen}), 40)
        self.assertEqual({r["kind"] for r in chosen}, set(KINDS))
        self.assertEqual({r["stage"] for r in chosen}, set(STAGES))
        self.assertEqual({r["method"] for r in chosen}, set(METHODS))
        self.assertEqual({r["path"] for r in chosen}, {"planner", "thought"})

    def test_reveal_rejects_blank_and_accepts_filled(self):
        base = stage_base()
        root = base / f"review-check-{uuid.uuid4().hex}"
        root.mkdir(parents=True)
        try:
            private = root / "private"
            private.mkdir(parents=True)
            row = dict(
                number=1,
                id="sample",
                repeat=0,
                kind="适用",
                stage="挚友",
                method="message",
                baseline="A",
                topic="称呼",
                A="before",
                before=dict(
                    natural=False,
                    character=False,
                    intent=False,
                    task=False,
                    non_repetitive=False,
                    fact_flag=False,
                    ok=True,
                    critical=False,
                ),
                after=dict(
                    natural=False,
                    character=False,
                    intent=False,
                    task=False,
                    non_repetitive=False,
                    fact_flag=False,
                    ok=True,
                    critical=False,
                ),
                errors=[],
            )
            (private / "votes.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf8")
            (private / "review-order.json").write_text("[1]", encoding="utf8")
            review = root / "review.md"
            blank = "自然度：；角色一致性：；理解意图：；完成任务及格式：；避免机械复述：；符合目标：；事实疑点：；违规："

            def render(score):
                return (
                    "\n".join(
                        (
                            "## 第 1 组 · 挚友 · message · 适用",
                            "时间：2026-12-31T16:30:00",
                            "约定适用",
                            "输入：同一题",
                            "A：旧台词",
                            "B：新台词",
                            score,
                        )
                    )
                    + "\n"
                )

            review.write_text(render(blank), encoding="utf8")
            with self.assertRaises(ValueError):
                reveal(review)
            review.write_text(
                render(
                    "自然度：tie；角色一致性：tie；理解意图：A；完成任务及格式：A；避免机械复述：tie；"
                    "符合目标：B；事实疑点：none；违规：none"
                ),
                encoding="utf8",
            )
            result = reveal(review)
            self.assertEqual(result["reviewed"], 1)
            self.assertTrue(result["rows"][0]["after"]["ok"])
            self.assertFalse(result["rows"][0]["before"]["ok"])
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_reveal_accepts_chinese_choices_and_remarks(self):
        base = stage_base()
        root = base / f"review-chinese-{uuid.uuid4().hex}"
        root.mkdir(parents=True)
        try:
            private = root / "private"
            private.mkdir()
            row = dict(
                number=1,
                id="sample",
                repeat=0,
                kind="适用",
                stage="朋友",
                method="message",
                baseline="A",
                topic="默契",
                A="before",
                before=dict(
                    natural=False,
                    character=False,
                    intent=False,
                    task=False,
                    non_repetitive=False,
                    fact_flag=False,
                    ok=False,
                    critical=False,
                ),
                after=dict(
                    natural=False,
                    character=False,
                    intent=False,
                    task=False,
                    non_repetitive=False,
                    fact_flag=False,
                    ok=False,
                    critical=False,
                ),
                errors=[],
            )
            (private / "votes.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf8")
            (private / "review-order.json").write_text("[1]", encoding="utf8")
            review = root / "review.md"
            review.write_text(
                "\n".join(
                    (
                        "## 第 1 组 · 朋友 · message · 适用",
                        "A：月亮在",
                        "B：星星在",
                        "自然度：平；角色一致性：A更自然；理解意图：B；完成任务及格式：B备注；"
                        "避免机械复述：平；符合目标：A；事实疑点：无；违规：B不符合约定",
                    )
                )
                + "\n",
                encoding="utf8",
            )
            result = reveal(review)
            row = result["rows"][0]
            self.assertFalse(row["before"]["natural"] or row["after"]["natural"])
            self.assertTrue(row["before"]["character"] and not row["after"]["character"])
            self.assertEqual(result["human_notes"][1]["角色一致性"], "A更自然")
            self.assertTrue(row["after"]["critical"])
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_scores_only_does_not_generate_review_material(self):
        base = stage_base()
        root = base / f"scores-only-{uuid.uuid4().hex}"
        root.mkdir(parents=True)
        try:
            row = dict(
                id="synthetic-case",
                repeat=0,
                kind="无关",
                stage="朋友",
                method="direct",
                baseline="A",
                topic="称呼",
                A="before",
            )
            visible = dict(
                now="2026-12-31T16:30:00",
                kind="无关",
                stage="朋友",
                method="direct",
                question="合成问句",
                goal="合成目标",
                A="前稿",
                B="后稿",
            )
            judge = json.dumps(
                dict(
                    natural="tie",
                    character="tie",
                    intent="tie",
                    task="tie",
                    non_repetitive="tie",
                    fact_flags=[],
                    critical=[],
                    ok_A=True,
                    ok_B=True,
                ),
                ensure_ascii=False,
            )

            class FakeClient:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                async def post(self, *args, **kwargs):
                    return SimpleNamespace(
                        raise_for_status=lambda: None,
                        json=lambda: {"choices": [{"message": {"content": judge}}]},
                    )

            fake_config = SimpleNamespace(
                planner=SimpleNamespace(
                    enabled=True,
                    api_key="synthetic-key",
                    base_url="https://judge.test",
                    model="judge",
                    timeout_sec=1,
                )
            )
            with (
                patch.object(blind, "BACKEND_DIR", blind.ROOT),
                patch.object(blind, "samples", lambda source: [(row, visible)]),
                patch.object(blind, "load_config", lambda *args: fake_config),
                patch.object(blind.httpx, "AsyncClient", lambda **kwargs: FakeClient()),
            ):
                asyncio.run(blind.main(Path("not-read"), root, scores_only=True))
            self.assertTrue((root / "votes.jsonl").is_file())
            self.assertTrue((root / "scores.json").is_file())
            self.assertFalse((root / "review.md").exists())
            self.assertFalse((root / "review-order.json").exists())
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
