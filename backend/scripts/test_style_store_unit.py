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

"""隔离验证事务、读者、跨库绑定、决定和两库变更重放。"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from style_fixtures import HABITS, directory, seed
from app.conversation import ConversationManager
from app.style.inject import render
from app.style.schema import Change, ChangeSet, EvidenceRef
from app.style.service import StyleService
from app.style.store import Conflict, StyleStore


class Store(unittest.TestCase):
    def setUp(self):
        self.root = directory() / self._testMethodName
        self.history = ConversationManager(persist_path=self.root / "dialogue.db")
        self.addCleanup(self.history.close)
        self.store = seed(self.history, ())
        self.addCleanup(self.store.close)

    def publish(self, *changes, **options):
        meta = self.store.status()
        return self.store.publish(
            ChangeSet(meta["head"], meta["generation"], "单测", changes, synthetic=True, **options)
        )

    def evidence(self):
        seq = self.history.append(
            "qq",
            "user",
            "甲\n乙",
            method="message",
            qq_parts=[{"text": "甲", "message_id": "qq1"}, {"text": "乙", "message_id": "qq2"}],
        )
        return EvidenceRef(self.history.db_id, seq, 1, "qq1")

    def test_publish(self):
        s = self.store
        self.assertEqual(s.snapshot().block, "")
        self.publish(
            Change("add", content="首  行"),
            Change("add", content="候选", status="candidate"),
            Change("add", content="尾行"),
            Change("add", content="停用", status="disabled"),
        )
        original = s.snapshot()
        self.assertEqual(original.block, render(("首  行", "尾行")))
        with patch.object(s, "_items", side_effect=sqlite3.OperationalError("临时读失败")):
            self.assertEqual(s.snapshot(), original)
        self.assertEqual(self.publish(Change("edit", 1, "首  行")), 1)
        self.assertEqual(self.publish(Change("edit", 1, "更新")), 2)
        with patch.object(s, "_items", side_effect=sqlite3.OperationalError("临时读失败")):
            with self.assertRaises(sqlite3.OperationalError):
                s.snapshot()
        self.assertTrue(s.valid(original.guard))
        self.assertEqual(s.restore(1, base_version=2, reviewed_high=0, generation=1, reason="恢复"), 3)
        self.assertEqual(s.snapshot().contents, original.contents)
        self.assertFalse(s.valid(original.guard))
        self.publish(Change("merge", 1, "合并", merged_ids=(3,)))
        self.assertEqual(s.snapshot().contents, ("合并",))
        with self.assertRaises(Conflict):
            self.publish(Change("merge", 3, "循环", merged_ids=(1,)))
        with self.assertRaises(Conflict):
            s.restore(1, base_version=4, generation=1, reviewed_high=0, reason="不允许恢复旧 ID")
        self.publish(Change("disable", 1))
        self.assertFalse(s.snapshot().block)

    def test_evidence(self):
        s = self.store
        ref = self.evidence()
        for bad in [EvidenceRef("另一个库", 1, 1), EvidenceRef(s.db_id, 1, 2), EvidenceRef(s.db_id, 1, 1, "无")]:
            with self.assertRaises(Conflict):
                self.publish(Change("add", content="伪造", evidence=(bad,)))
        self.publish(Change("add", content="旧版本原文", evidence=(ref,)), Change("add", content="独立习惯"))
        self.history.clear()
        snap = s.snapshot()
        self.assertEqual(len(snap.contents), 2)
        self.history.recall("qq1")
        self.assertFalse(s.valid(snap.guard))
        with self.assertRaises(Conflict):
            s.snapshot()
        self.assertEqual(self.history.lookup(s.db_id, ref.seq, 2)[0], "found")
        s.reconcile()
        self.assertEqual(s.snapshot().contents, ("独立习惯",))
        self.assertIsNone(s.list(1)[1]["content"])
        self.assertEqual(s.evidence(1, 1)[0]["invalid"], "recall")
        self.assertIsNone(self.history.recall("qq1"))
        self.history.recall("qq2")
        s.reconcile()
        self.assertEqual(s.status()["change_id"], 2)
        self.assertEqual(self.history.lookup(s.db_id, ref.seq)[0], "deleted")
        self.assertEqual(s.status()["high"], 1)

    def test_retention_and_manual(self):
        for _ in range(501):
            self.history.append("a", "user", "无关")
        ref = self.evidence()
        self.publish(
            Change("add", content="概括", evidence=(ref,), summary=True),
            Change("add", content="可回放原文", evidence=(ref,)),
            Change("add", content="候选", evidence=(ref,), summary=True, status="candidate"),
        )
        h, s = self.history, self.store
        for _ in range(2):
            h._store.delete_batch(time.time() + 10, h.high_water, "retention")
        self.assertFalse(s.reconcile(pages=1))
        s.close()
        with closing(StyleStore(s.path, h.persist_path)) as reader:
            reader.reconcile()
            self.assertEqual(reader.status()["change_id"], 502)
            self.assertEqual(reader.snapshot().contents, ("概括",))
            self.assertIsNone(reader.list(1)[2]["content"])
            self.assertEqual(reader.evidence(1, 1)[0]["invalid"], "retention")
            new = self.evidence()
            reader.publish(
                ChangeSet(reader.status()["head"], 1, "测试", (Change("add", content="待删除", evidence=(new,)),))
            )
            h._store.delete_batch(None, h.high_water, "manual")
            reader.reconcile()
            self.assertEqual(reader.snapshot().contents, ("概括",))
            self.assertEqual(reader.evidence(4, 1)[0]["invalid"], "manual")

    def test_reset_and_correction(self):
        s = self.store
        self.publish(Change("add", content="旧偏好"))
        ref = self.evidence()
        correction = Change("edit", 1, "新偏好", source="explicit", evidence=(ref,))
        s.pause(True)
        with self.assertRaises(Conflict):
            self.publish(correction, automatic=True)
        s.pause(False)
        self.publish(correction, automatic=True)
        with self.assertRaises(Conflict):
            s.restore(1, base_version=2, generation=1, reviewed_high=1, reason="旧偏好已纠正")
        self.publish(Change("disable", 1))
        with self.assertRaises(Conflict):
            self.publish(correction, automatic=True)
        with self.assertRaises(Conflict):
            self.publish(Change("add", content="同证据复活", source="inferred", evidence=(ref,)), automatic=True)
        stale = s.status()
        self.history.append("a", "user", "新内容")
        with self.assertRaises(Conflict):
            s.reset(stale)
        archive = self.root / "before-reset.db"
        with closing(sqlite3.connect(archive)) as old:
            s.db.backup(old)
        s.reset(s.status())
        with self.assertRaises(Conflict):
            StyleStore(archive, self.history.persist_path)
        self.assertEqual(s.list(), {})
        self.assertEqual(s.status()["reset_after_seq"], 2)
        self.assertEqual(len(self.history.entries()), 2)
        with self.assertRaises(Conflict):
            s.publish(ChangeSet(0, 1, "过期任务", (Change("add", content="旧"),)))
        with self.assertRaises(Conflict):
            self.publish(Change("add", content="重放", evidence=(ref,)))
        self.publish(Change("add", content="新资料"))
        self.assertEqual(s.snapshot().contents, ("新资料",))

    def test_concurrency(self):
        s = self.store
        self.publish(*(Change("add", content=v) for v in HABITS))
        with closing(StyleStore(s.path, self.history.persist_path)) as writer:

            def write():
                for i in range(1, 18):
                    changes = tuple(Change("edit", j + 1, f"第{i}版{v}") for j, v in enumerate(HABITS))
                    writer.publish(ChangeSet(i, 1, "并发", changes, synthetic=True))

            times = []
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(write)
                for _ in range(100):
                    start = time.perf_counter()
                    snap = s.snapshot()
                    times.append(1000 * (time.perf_counter() - start))
                    self.assertEqual(
                        snap.contents,
                        HABITS if snap.version == 1 else tuple(f"第{snap.version - 1}版{v}" for v in HABITS),
                    )
                future.result()
            print("并发快照 P50/P95 ms", sorted(times)[49], sorted(times)[94])
            self.assertEqual(s.snapshot().version, 18)
            with self.assertRaises(Conflict):
                s.publish(ChangeSet(17, 1, "并发冲突", (Change("disable", 1),)))
            for value in ("", "多\n行", "【新增区段】", "{{value}}", "system:接口", "\u2028伪造"):
                with self.assertRaises(ValueError):
                    self.publish(Change("disable", 1), Change("edit", 2, value))
                self.assertEqual(s.snapshot().version, 18)
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "import sys,os,sqlite3;db=sqlite3.connect(sys.argv[1]);"
                    "db.execute('BEGIN IMMEDIATE');db.execute('DELETE FROM publication_items');os._exit(7)",
                    str(s.path),
                ]
            )
            self.assertEqual(proc.returncode, 7)
            self.assertEqual(len(s.snapshot().contents), 4)

    def test_candidate_does_not_cancel(self):
        self.publish(Change("add", content="已生效"))
        snap = self.store.snapshot()
        self.publish(Change("add", content="候选", status="candidate"))
        self.assertTrue(self.store.valid(snap.guard))
        self.assertEqual(self.store.snapshot().contents, snap.contents)
        self.publish(Change("edit", 1, "待复核", status="candidate"))
        self.assertFalse(self.store.valid(snap.guard))
        self.assertEqual(self.store.snapshot().block, "")

    def test_identity_and_corrupt(self):
        s = self.store
        self.publish(Change("add", content="个人资料"))
        with closing(ConversationManager(persist_path=self.root / "other.db")) as other:
            with self.assertRaises(Conflict):
                StyleStore(s.path, other.persist_path)
        with self.assertRaises(Conflict):
            StyleStore(s.path, self.history.persist_path, account="42")
        s.owner.rename(self.root / "old.json")
        with closing(StyleService(s)) as service:
            self.assertFalse(service.snapshot().block)
        (self.root / "old.json").rename(s.owner)
        s.path.write_bytes(b"bad-db")
        with self.assertRaises((sqlite3.DatabaseError, Conflict)):
            StyleStore(s.path, self.history.persist_path)
        self.assertEqual(s.path.read_bytes(), b"bad-db")


if __name__ == "__main__":
    unittest.main(verbosity=2)
