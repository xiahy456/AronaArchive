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

"""离线验证旧语言偏好预览、备份导入、单独清理、校验和恢复。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from style_fixtures import directory, seed
from app.conversation import ConversationManager
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.migration import (
    apply_import,
    build_preview,
    cleanup_batch,
    restore_backup,
    verify_batch,
)


class FakeClient:
    def __init__(self):
        self.calls = []

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        self.calls.append((task, system, json.loads(user)))
        if task == "preference_split":
            value = {"fragments": [{"quote": "喜欢阿洛娜叫自己 Sensei", "meaning": "希望被称呼 Sensei"}]}
        elif task == "preference_match":
            value = {"matches": [{"fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                                  "part": None, "quote": "以后叫我 Sensei", "context": []}]}
        elif task == "explicit_feedback":
            value = {
                "base_version": 0, "examined": [{"seq": 1, "revision": 1}],
                "changes": [{
                    "op": "add", "target_id": None, "merged_ids": [],
                    "content": "在 QQ 上，阿洛娜称呼老师为「Sensei」。",
                    "evidence": [{"seq": 1, "revision": 1, "part": None, "kind": "support",
                                  "for_seq": 1, "quote": "以后叫我 Sensei"}],
                    "retain": [], "reason": "老师明确要求。",
                }],
                "candidates": [{
                    "kind": "unresolved", "use": "待确认",
                    "evidence": [{"seq": 1, "revision": 1, "part": None, "kind": "support",
                                  "for_seq": 1, "quote": "以后叫我 Sensei"}],
                }],
            }
        elif task == "explicit_verify":
            value = {"accepted": True, "code": "ok", "summaries": [False]}
        else:
            raise AssertionError(task)
        try:
            if validate is not None:
                validate(value)
        except Exception as exc:
            return StyleCallResult(StyleCallStatus.VALIDATION_FAILED, call_id="fake", reason=type(exc).__name__)
        return StyleCallResult(StyleCallStatus.OK, call_id="fake", value=value, content=json.dumps(value, ensure_ascii=False))


def memory_db(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE states(key TEXT PRIMARY KEY,value TEXT NOT NULL,created_at REAL NOT NULL,"
            "updated_at REAL NOT NULL,active INTEGER NOT NULL)"
        )
        db.execute(
            "INSERT INTO states VALUES(?,?,?,?,?)",
            ("preference", "老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡", 100.0, 200.0, 1),
        )
        db.commit()


class BatchingClient:
    def __init__(self):
        self.calls = []

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        payload = json.loads(user)
        self.calls.append((task, system, payload))
        if task == "preference_split":
            value = {
                "fragments": [
                    {"quote": "喜欢阿洛娜叫自己 Sensei", "meaning": "希望被称呼 Sensei"},
                    {"quote": "喜欢被叫船长", "meaning": "希望被称呼船长"},
                ]
            }
        elif task == "preference_match":
            assert len(payload["fragments"]) == 2
            teacher = {
                int(row["seq"]): row
                for row in payload["messages"]
                if row["speaker"] == "老师"
            }
            sensei = next(seq for seq, row in teacher.items() if "Sensei" in row["text"])
            captain = next(seq for seq, row in teacher.items() if "船长" in row["text"])
            value = {
                "matches": [
                    {"fragment_index": 0, "relation": "support", "seq": sensei, "revision": 1,
                     "part": None, "quote": "以后叫我 Sensei", "context": []},
                    {"fragment_index": 1, "relation": "support", "seq": captain, "revision": 1,
                     "part": None, "quote": "以后叫我船长", "context": []},
                ]
            }
        elif task == "preference_reuse":
            assert len(payload["habits"]) == 2
            habits = {row["content"]: int(row["id"]) for row in payload["habits"]}
            quote = payload["fragment"]["quote"]
            value = {"target_id": habits["已有习惯一。"] if "Sensei" in quote else habits["已有习惯二。"]}
        else:
            raise AssertionError(task)
        try:
            if validate is not None:
                validate(value)
        except Exception as exc:
            return StyleCallResult(StyleCallStatus.VALIDATION_FAILED, call_id="fake", reason=type(exc).__name__)
        return StyleCallResult(StyleCallStatus.OK, call_id="fake", value=value, content=json.dumps(value, ensure_ascii=False))


def test_batched_preview():
    root = directory() / "migration_batch"
    memory = root / "memory.db"
    memory.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(memory)) as db:
        db.execute(
            "CREATE TABLE states(key TEXT PRIMARY KEY,value TEXT NOT NULL,created_at REAL NOT NULL,"
            "updated_at REAL NOT NULL,active INTEGER NOT NULL)"
        )
        db.execute(
            "INSERT INTO states VALUES(?,?,?,?,?)",
            ("preference", "老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，喜欢被叫船长，不喜欢喝咖啡", 100.0, 200.0, 1),
        )
        db.commit()
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        history.append("s", "user", "以后叫我 Sensei", method="direct")
        history.append("s", "assistant", "好的，Sensei！", method="direct")
        history.append("s", "user", "以后叫我船长", method="direct")
        history.append("s", "assistant", "好的，船长！", method="direct")
        store = seed(history, ("已有习惯一。", "已有习惯二。"))
        store.close()
        client = BatchingClient()
        preview = asyncio.run(
            build_preview(
                style_path=root / "style.db", dialogue_path=root / "dialogue.db",
                memory_path=memory, keys=["preference"], from_seq=0, allow_remote=True, client=client,
            )
        )
        tasks = [call[0] for call in client.calls]
        assert tasks.count("preference_split") == 1
        assert tasks.count("preference_match") == 1, "同一页的多个片段应合并为一次匹配请求"
        assert tasks.count("preference_reuse") == 2, "每个片段只做一次已有习惯接管判断"
        assert preview["summary"] == {"import": 0, "reuse": 2, "candidate": 0}
        assert "explicit_feedback" not in tasks and "explicit_verify" not in tasks
        assert [item["fragment"]["quote"] for item in preview["items"]] == [
            "喜欢阿洛娜叫自己 Sensei", "喜欢被叫船长"
        ]
    finally:
        history.close()


def main():
    test_batched_preview()
    root = directory() / "migration"
    memory = root / "memory.db"
    memory_db(memory)
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        history.append("s", "user", "以后叫我 Sensei", method="direct")
        history.append("s", "assistant", "好的，Sensei！", method="direct")
        store = seed(history, ())
        store.close()
        cfg = SimpleNamespace(
            style_abs_path=root / "style.db",
            dialogue_abs_path=root / "dialogue.db",
            memory_db_abs_path=memory,
            napcat=SimpleNamespace(user_qq_id=""),
        )
        before = {p.name: p.read_bytes() for p in (memory, root / "style.db", root / "style-owner.json")}
        local = asyncio.run(
            build_preview(
                style_path=cfg.style_abs_path, dialogue_path=cfg.dialogue_abs_path,
                memory_path=memory, keys=["preference"], from_seq=0, allow_remote=False,
            )
        )
        assert local["remote"] is False and local["items"] == [] and len(local["states"]) == 1
        after = {p.name: p.read_bytes() for p in (memory, root / "style.db", root / "style-owner.json")}
        assert before == after, "本地预览不能改写任何业务文件"

        client = FakeClient()
        preview = asyncio.run(
            build_preview(
                style_path=cfg.style_abs_path, dialogue_path=cfg.dialogue_abs_path,
                memory_path=memory, keys=["preference"], from_seq=0, allow_remote=True, client=client,
            )
        )
        assert preview["preview_id"] and preview["summary"] == {"import": 1, "reuse": 0, "candidate": 0}
        assert [c[0] for c in client.calls] == [
            "preference_split", "preference_match", "explicit_feedback", "explicit_verify"
        ]
        assert preview["items"][0]["fragment"]["quote"] == "喜欢阿洛娜叫自己 Sensei"
        assert all(row.get("speaker") in {"老师", "阿洛娜"} for c in client.calls if c[0] == "preference_match"
                   for row in c[2]["messages"])

        result = apply_import(cfg, preview)
        assert result["counts"] == {"imported": 1} and Path(result["backup_dir"], "manifest.json").is_file()
        assert verify_batch(cfg, result["batch_id"])["ok"]
        with closing(sqlite3.connect(cfg.style_abs_path)) as db:
            content = db.execute(
                "SELECT content FROM habit_revisions WHERE status='active' ORDER BY 1"
            ).fetchone()[0]
            assert "Sensei" in content
            assert db.execute("SELECT count(*) FROM preference_migrations").fetchone()[0] == 1

        cleaned = cleanup_batch(cfg, result["batch_id"])
        assert cleaned["cleaned"] == 1
        with closing(sqlite3.connect(memory)) as db:
            row = db.execute("SELECT value,created_at,updated_at,active FROM states WHERE key='preference'").fetchone()
        assert row[0] == "老师喜欢蓝色，不喜欢喝咖啡" and row[1] == 100.0 and row[3] == 1
        assert verify_batch(cfg, result["batch_id"])["ok"]
        # 重复清理幂等，不再删除任何字符。
        again = cleanup_batch(cfg, result["batch_id"])
        assert again["cleaned"] == 0
        with closing(sqlite3.connect(memory)) as db:
            assert db.execute("SELECT value FROM states WHERE key='preference'").fetchone()[0] == row[0]

        restored = restore_backup(cfg, Path(result["backup_dir"]))
        assert restored["restored"] == 1
        with closing(sqlite3.connect(memory)) as db:
            full = db.execute("SELECT value,created_at,updated_at,active FROM states WHERE key='preference'").fetchone()
        assert tuple(full) == ("老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡", 100.0, 200.0, 1)
    finally:
        history.close()
    print("旧偏好只读预览、备份导入、单独清理、核验与恢复通过")


if __name__ == "__main__":
    main()
