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

"""人工复核抽样必须限为 40 个去重题目，并拒绝未完成的评分表。"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import eval_style_blind as blind
from build_style_review import KINDS, METHODS, STAGES, _choose
from eval_style_blind import reveal
from style_learning_paths import stage_base


class StyleReview(unittest.TestCase):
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
