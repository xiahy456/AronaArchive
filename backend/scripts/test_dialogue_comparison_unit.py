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

"""对照真实旧版窗口，并用旧版重新打开经历撤回、到期和重置的回退副本。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from unittest import TestCase

from dialogue_comparison import NOW, ROOT, baseline, paired_windows
from eval_dialogue_blind import (
    AXES,
    LABELS,
    decode,
    human_summary,
    load_samples,
    parse_review,
    parse_vote,
    write_review,
)
from eval_dialogue_pairs import report_scores, verify_pairs

sys.path.insert(0, str(ROOT))
from app.conversation import ConversationManager
from app.dialogue_migration import backup_sqlite
from app.dialogue_store import inspect_db, read_only
from maintain_dialogue import export


def check(root):
    cases = paired_windows(root)
    check_scoring(cases)
    check_blind(root, cases)
    case = cases[0]
    path = Path(case["source"]).with_suffix(".db")
    with closing(ConversationManager(persist_path=path)) as cm:
        cm.clear()
        cm.append("s", "user", "过期", at=NOW)
        cm._store.delete_batch(NOW.timestamp() + 1, cm.high_water, "retention")
        cm.append(
            "s",
            "user",
            "撤回\n保留",
            method="message",
            qq_parts=[dict(message_id="1", text="撤回"), dict(message_id="2", text="保留")],
        )
        assert cm.remove_qq_message("1")
        cm.append("s", "assistant", "增量")
    backup = root / "restore.db"
    backup_sqlite(path, backup)
    target = root / "rollback.json"
    with read_only(backup) as db:
        export(db, inspect_db(db), target)
    old = baseline(root, [dict(case, source=str(target))])[0]
    assert [r["content"] for r in old["rows"]] == ["保留", "增量"]
    assert old["rows"] == json.loads(target.read_text(encoding="utf-8"))["entries"]
    with closing(ConversationManager(persist_path=backup)) as cm:
        assert cm.high_water == old["rows"][-1]["seq"] and cm.epoch == 1
    print(f"{len(cases)} 组固定时钟窗口、独立备份、旧程序回退核验通过")


def check_scoring(cases):
    selected = [next(c for c in cases if c["kind"] == kind) for kind in ("反例", "歧义")]
    rows = []
    for case in selected:
        for repeat in range(3):
            answer = dict(parsed=True, text=case["required"] or "不知道", attempts=1, ok=True)
            rows.append(
                dict(
                    id=case["id"],
                    repeat=repeat,
                    stage="朋友",
                    method=case["method"],
                    kind=case["kind"],
                    before=answer,
                    after=dict(answer),
                )
            )
    rows[-1]["after"]["text"] += "哦"
    summary = report_scores(selected, rows)
    assert summary["全部"]["after"] == 6 and summary["全部"]["exact_format"]["after"] == 2
    assert summary["全部"]["exact_format"]["pairs"] == 3 and len(summary["待盲评"]) == 4
    for broken in (
        rows[1:],
        [*rows, rows[0]],
        [dict(rows[0], after=dict(rows[0]["after"], ok=False)), *rows[1:]],
    ):
        try:
            verify_pairs(selected, broken)
        except ValueError:
            continue
        raise AssertionError("不完整、重复或评分不一致的配对不可用于验收")


def check_blind(root, cases):
    check = TestCase()
    raw = dict.fromkeys(AXES, "tie")
    raw.update(natural="A", intent="B", fact_flags=["B"])
    vote = parse_vote(json.dumps(raw))
    for invalid in ({}, dict(raw, task="before"), dict(raw, fact_flags=["C"]), dict(raw, fact_flags="A")):
        with check.assertRaises(ValueError):
            parse_vote(json.dumps(invalid))
    pairs = []
    blind = []
    for case in cases:
        for repeat in range(3):
            a, b = ("before", "after") if repeat % 2 else ("after", "before")
            row = dict(
                id=case["id"],
                repeat=repeat,
                stage="朋友",
                method=case["method"],
                kind=case["kind"],
                A=a,
                before=dict(text=case["required"] or "甲", parsed=True, attempts=1),
                after=dict(text=case["required"] or "乙", parsed=True, attempts=1),
            )
            pairs.append(row)
            blind.append(
                dict(
                    id=case["id"],
                    repeat=repeat,
                    stage=row["stage"],
                    question=case["question"],
                    history=case["before"],
                    A=row[a]["text"],
                    B=row[b]["text"],
                )
            )
            result = decode(row, vote)
            assert result[a]["natural"] and not result[b]["natural"]
            assert result[b]["fact_flag"] and result[b]["intent"] and not result[a]["intent"]
            assert not result[a]["task"] and not result[b]["task"]
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        folder = Path(tmp)
        (folder / "cases.json").write_text(json.dumps(cases), encoding="utf8")
        (folder / "pairs.jsonl").write_text("\n".join(map(json.dumps, pairs)), encoding="utf8")
        path = folder / "blind.jsonl"
        path.write_text("\n".join(map(json.dumps, blind)), encoding="utf8")
        samples = load_samples(folder)
        assert len(samples) == 3 * len(cases)
        assert all(set(v) == {"A", "B", "question", "history", "stage", "method"} for _, v in samples)
        tie = dict.fromkeys(AXES, "tie")
        tie["fact_flags"] = []
        votes = [decode(row, vote if i == 0 else tie) for i, (row, _) in enumerate(samples)]
        review = folder / "review.md"
        for invalid in (votes[:-1], [*votes, votes[0]], [dict(votes[0], method="other"), *votes[1:]]):
            with check.assertRaises(ValueError):
                write_review(samples, invalid, review)
            assert not review.exists()
        write_review(samples, votes[::-1], review)
        text = review.read_text(encoding="utf8")
        assert "## 第 1 组" in text and text.count("## 第 ") == 41
        assert all(name not in text for name in ("before", "after", "fact_flag", "natural"))
        check_human_review(samples, votes, text)
        with review.open("a", encoding="utf8") as f:
            f.write("已填写意见")
        with check.assertRaises(FileExistsError):
            write_review(samples, votes, review)
        assert review.read_text(encoding="utf8").endswith("已填写意见")
        blind[-1]["A"] = "错配"
        path.write_text("\n".join(map(json.dumps, blind)), encoding="utf8")
        with check.assertRaises(ValueError):
            load_samples(folder)


def check_human_review(samples, votes, template):
    check = TestCase()
    filled = template.replace("- 事实问题及依据：", "- 事实问题及依据：无。")
    for label, choice in zip(LABELS, ("A", "B", "平", "不确定", "平"), strict=True):
        filled = filled.replace(f"- {label}：", f"- {label}：{choice}")
    filled = filled.replace("依据：无。", "依据：需复核。\n  仅供本地阅读。\n- 我的意见：保留原文", 1)
    rows = parse_review(samples, votes[::-1], filled)
    assert len(rows) == 41 and sum(r["required"] for r in rows) == 31
    assert sum(r["note"] for r in rows) == 1
    assert {r["A"] for r in rows} == {"before", "after"}
    for row in rows:
        a = samples[row["number"] - 1][0]["A"]
        assert row[a]["natural"] and not row[a]["character"]
        assert row["uncertain"] == ["task"]
    summary = human_summary(rows)
    assert "仅供本地阅读" not in str(summary)
    total = summary["groups"]["全部"]
    assert total["task"]["uncertain"] == 41 and total["task"]["tie"] == 0
    assert total["intent"]["tie"] == 41
    assert total["natural"]["cases"] == len({r["id"] for r in rows})
    assert sum(summary["agreement"].values()) == 41 * 4
    header, _, body = filled.partition("## 第 ")
    _, _, rest = body.partition("## 第 ")
    for bad in (
        template,
        header + "## 第 " + rest,
        filled + "\n## 第 " + body,
        filled.replace("本轮问题", "更改题面", 1),
        filled.replace("\nA\n\n    ", "\nA\n\n    已修改", 1),
        filled.replace("自然度：A", "自然度：C", 1),
        filled.replace("自然度：A", "自然度：A\n- 自然度：B", 1),
        filled.replace("事实问题及依据：无。", "事实问题及依据：", 1),
    ):
        with check.assertRaises(ValueError):
            parse_review(samples, votes, bad)


if __name__ == "__main__":
    if "ARONA_CHECK_DIR" in os.environ:
        check(Path(os.environ["ARONA_CHECK_DIR"]))
    else:
        (ROOT.parent / ".temp").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT.parent / ".temp") as tmp:
            check(Path(tmp))
