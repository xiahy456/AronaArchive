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

"""离线验证旧语言偏好迁移模块的契约、回归、冲突与安全性。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from style_fixtures import directory, seed
from app.style.schema import Change, ChangeSet
from app.style.store import StyleStore
from app.conversation import ConversationManager
from app.style.client import STYLE_EXTRACT_MAX_TOKENS, StyleCallResult, StyleCallStatus
from app.style.feedback import (
    ProposalError,
    validate_match,
    validate_reuse,
    validate_split,
    validate_verify,
)
from app.style.migration import (
    MigrationConflict,
    MigrationError,
    RemoteError,
    apply_import,
    build_preview,
    cleanup_batch,
    load_preview_for_import,
    preview_store_path,
    remove_ranges,
    restore_backup,
    save_preview_record,
    verify_batch,
)
from app.style.prompts import (
    MATCH_SYSTEM,
    MIGRATION_REUSE_SYSTEM,
    MIGRATION_VERIFY_SUFFIX,
    SPLIT_SYSTEM,
    VERIFY_SYSTEM,
    feedback_system,
    verify_system,
)

SENSEI_FRAGMENT = "喜欢阿洛娜叫自己 Sensei"
CAPTAIN_FRAGMENT = "喜欢被叫船长"
SENSEI_CONTENT = "在 QQ 上，阿洛娜称呼老师为「Sensei」。"
CAPTAIN_CONTENT = "在 QQ 上，阿洛娜称呼老师为「船长」。"
HABITS_8 = (
    "已有习惯一：讨论模型船涂装时，阿洛娜会省略称呼。",
    "已有习惯二：老师分享进展时，阿洛娜会先一起高兴。",
    "已有习惯三：严肃复盘时，阿洛娜会先听老师讲完。",
    "已有习惯四：老师提到「拿下」时，阿洛娜会自然接住这个说法。",
    "已有习惯五：老师累了的时候，阿洛娜会放慢语气。",
    "已有习惯六：老师想问办法时，阿洛娜会直接商量下一步。",
    SENSEI_CONTENT,
    "已有习惯八：老师认真说话时，阿洛娜会先回应重点。",
)


def fresh_root(name: str) -> Path:
    root = directory() / name
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    return root


def write_memory(path: Path, rows: list[tuple[str, str, int, float, float]]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE states(key TEXT PRIMARY KEY,value TEXT NOT NULL,created_at REAL NOT NULL,"
            "updated_at REAL NOT NULL,active INTEGER NOT NULL)"
        )
        db.executemany(
            "INSERT INTO states(key,value,created_at,updated_at,active) VALUES(?,?,?,?,?)",
            [(key, value, created, updated, active) for key, value, active, created, updated in rows],
        )
        db.commit()


def create_dialogue(path: Path, messages=None, *, total: int | None = None) -> ConversationManager:
    history = ConversationManager(persist_path=path)
    if total is not None:
        rows = []
        for seq in range(1, total + 1):
            if seq == 1:
                role, content = "user", "以后叫我 Sensei"
            elif seq == 2:
                role, content = "assistant", "好的，Sensei！"
            elif seq == 3:
                role, content = "user", "以后叫我船长"
            elif seq == 4:
                role, content = "assistant", "好的，船长！"
            else:
                role = "user" if seq % 2 else "assistant"
                content = f"第 {seq} 条日常闲聊。"
            rows.append(
                (
                    seq, role, "speech", content, "", "2026-12-31T12:00:00", "s", "direct",
                    1_700_000_000.0 + seq, 0, None, "in" if role == "user" else "out", None, None,
                )
            )
        with history._store.transaction(write=True) as db:
            db.executemany(
                """INSERT INTO dialogue_entries
                   (seq,role,kind,content,action,time,session_id,method,occurred_at,epoch,
                    turn_id,direction,part_no,group_seq)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )
            db.execute("UPDATE dialogue_meta SET used=1 WHERE used=0")
    else:
        for role, content in messages or ():
            history.append("s", role, content, method="direct")
    return history


def make_case(name: str, *, value: str, messages, habits=()):
    root = fresh_root(name)
    memory = root / "memory.db"
    write_memory(memory, [("preference", value, 1, 100.0, 200.0)])
    history = create_dialogue(root / "dialogue.db", messages)
    try:
        store = seed(history, habits)
        head = store.status()["head"]
        habit_ids = {row["content"]: int(habit_id) for habit_id, row in store.list(head).items()}
        store.close()
    finally:
        history.close()
    cfg = SimpleNamespace(
        style_abs_path=root / "style.db",
        dialogue_abs_path=root / "dialogue.db",
        memory_db_abs_path=memory,
        napcat=SimpleNamespace(user_qq_id=""),
    )
    return SimpleNamespace(
        root=root, memory=memory, style=root / "style.db",
        dialogue=root / "dialogue.db", cfg=cfg, habit_ids=habit_ids,
    )


def file_hashes(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class ScriptedClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        payload = json.loads(user)
        self.calls.append(
            {
                "task": task, "system": system, "payload": payload,
                "max_tokens": max_tokens, "batch": batch,
            }
        )
        value = self.handler(task, payload, system)
        try:
            if validate is not None:
                validate(value)
        except Exception as exc:
            return StyleCallResult(
                StyleCallStatus.VALIDATION_FAILED, call_id="fake",
                reason=getattr(exc, "code", None) or type(exc).__name__,
            )
        return StyleCallResult(
            StyleCallStatus.OK, call_id="fake", value=value,
            content=json.dumps(value, ensure_ascii=False),
        )


def minimal_material():
    return {
        "base_version": 0,
        "targets": [{"seq": 1, "revision": 1}],
        "messages": [],
        "raw_by_key": {
            (1, 1): {"seq": 1, "revision": 1, "role": "user", "content": "以后叫我 Sensei", "parts": []},
            (2, 1): {"seq": 2, "revision": 1, "role": "assistant", "content": "好的，Sensei！", "parts": []},
        },
        "habit_map": {},
    }


def test_validation_and_prompt_contracts():
    value = "老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡"
    fragments = validate_split(
        {"fragments": [
            {"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"},
            {"quote": "老师喜欢蓝色", "meaning": "喜欢蓝色"},
        ]},
        value,
    )
    assert [f["quote"] for f in fragments] == ["老师喜欢蓝色", SENSEI_FRAGMENT]
    for parsed, raw in (
        ({"fragments": [{"quote": "不存在", "meaning": "x"}]}, value),
        ({"fragments": [{"quote": SENSEI_FRAGMENT, "meaning": "  "}]}, value),
        ({"fragments": [{"quote": "喜欢 Sensei", "meaning": "x"}]}, "喜欢 Sensei，喜欢 Sensei"),
        ({"fragments": [
            {"quote": SENSEI_FRAGMENT, "meaning": "x"},
            {"quote": "喜欢阿洛娜叫自己", "meaning": "y"},
        ]}, value),
        ({"fragments": "not-list"}, value),
    ):
        try:
            validate_split(parsed, raw)
        except ProposalError:
            pass
        else:
            raise AssertionError(f"validate_split 应拒绝：{parsed}")

    material = minimal_material()
    valid_match = {
        "matches": [{
            "fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
            "part": None, "quote": "以后叫我 Sensei", "context": [],
        }]
    }
    matched = validate_match(valid_match, material, fragment_count=1)
    assert matched[0]["fragment_index"] == 0 and matched[0]["seq"] == 1
    for bad in (
        {"matches": [dict(valid_match["matches"][0], fragment_index=1)]},
        {"matches": [dict(valid_match["matches"][0], fragment_index=-1)]},
        {"matches": [dict(valid_match["matches"][0], fragment_index=True)]},
        {"matches": [{k: v for k, v in valid_match["matches"][0].items() if k != "fragment_index"}]},
        {"matches": [dict(valid_match["matches"][0], relation="bad")]},
        {"matches": [dict(valid_match["matches"][0], seq=2)]},
        {"matches": [dict(valid_match["matches"][0], quote="不存在的引文")]},
    ):
        try:
            validate_match(bad, material, fragment_count=1)
        except ProposalError:
            pass
        else:
            raise AssertionError(f"validate_match 应拒绝：{bad}")

    habits = [
        {"id": 3, "status": "active", "content": SENSEI_CONTENT},
        {"id": 4, "status": "disabled", "content": "已停用"},
        {"id": 5, "status": "active", "content": ""},
    ]
    assert validate_reuse({"target_id": 3}, habits) == 3
    assert validate_reuse({"target_id": None}, habits) is None
    for bad in (4, 5, 999, True, "3"):
        try:
            validate_reuse({"target_id": bad}, habits)
        except ProposalError:
            pass
        else:
            raise AssertionError(f"validate_reuse 应拒绝：{bad!r}")

    assert validate_verify({"accepted": True, "code": "ok", "summaries": [False]}, change_count=1) == {
        "accepted": True, "code": "ok", "summaries": [False],
    }
    assert validate_verify({"accepted": False, "code": "wording", "summaries": []}, change_count=1) == {
        "accepted": False, "code": "wording", "summaries": [],
    }
    for bad in (
        {"accepted": True, "code": "ok", "summaries": []},
        {"accepted": False, "code": "ok", "summaries": []},
        {"accepted": False, "code": "wording", "summaries": [False]},
        {"accepted": False, "code": "bad", "summaries": []},
        {"accepted": 1, "code": "ok", "summaries": [False]},
    ):
        try:
            validate_verify(bad, change_count=1)
        except ProposalError:
            pass
        else:
            raise AssertionError(f"validate_verify 应拒绝：{bad}")

    sample = "老师喜欢蓝色，，喜欢阿洛娜叫自己 Sensei；；不喜欢喝咖啡"
    start = sample.index(SENSEI_FRAGMENT)
    assert remove_ranges(sample, [(start, start + len(SENSEI_FRAGMENT))]) == (
        "老师喜欢蓝色，，不喜欢喝咖啡"
    ), "只能合并删除边界处产生的分隔符，不能改写其他原有标点"
    assert remove_ranges("老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei", [(0, 6)]) == SENSEI_FRAGMENT
    tail = "老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei"
    tail_start = tail.index(SENSEI_FRAGMENT) - 1
    assert remove_ranges(tail, [(tail_start, len(tail))]) == "老师喜欢蓝色"
    assert remove_ranges("老师喜欢蓝色，，不喜欢喝咖啡", []) == "老师喜欢蓝色，，不喜欢喝咖啡"
    for ranges in ([(0, 5), (4, 8)], [(-1, 2)], [(0, 999)]):
        try:
            remove_ranges("0123456789", ranges)
        except MigrationConflict:
            pass
        else:
            raise AssertionError(f"remove_ranges 应拒绝：{ranges}")

    assert STYLE_EXTRACT_MAX_TOKENS == 16384
    assert "阿洛娜这一侧" in feedback_system()
    assert "称呼反例" in feedback_system()
    scoped = feedback_system({"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"})
    assert "candidates 必须为空数组" in scoped and "不要输出候选" in scoped
    assert "只允许零条或恰好一条" in scoped
    assert "亲爱的" in scoped and "小朋友" in scoped
    assert "anchor" not in scoped and "unresolved" not in scoped
    assert "完整等价" in MIGRATION_REUSE_SYSTEM and "target_id" in MIGRATION_REUSE_SYSTEM
    assert "fragment_index" in MATCH_SYSTEM and "片段不得重叠" in SPLIT_SYSTEM
    assert "code 为 wording" in verify_system(
        migration={"source_key": "preference", "old_value": "v", "fragment": {"quote": "q", "meaning": "m"},
                   "remaining": ""},
        scoped=True,
    )
    assert "code 为 wording" in VERIFY_SYSTEM and "summaries 为空数组" in VERIFY_SYSTEM
    assert "从阿洛娜一侧" in MIGRATION_VERIFY_SUFFIX
    assert "parts 为空时必须为 null" in feedback_system()
    assert "parts 为空时必须为 null" in VERIFY_SYSTEM
    print("  校验器与提示词契约通过")


def test_batched_multipage_preview():
    root = fresh_root("contract_batched")
    memory = root / "memory.db"
    write_memory(memory, [(
        "preference",
        "老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，喜欢被叫船长，不喜欢喝咖啡",
        1, 100.0, 200.0,
    )])
    history = create_dialogue(root / "dialogue.db", total=300)

    def handler(task, payload, system):
        if task == "preference_split":
            assert payload["key"] == "preference"
            return {"fragments": [
                {"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"},
                {"quote": CAPTAIN_FRAGMENT, "meaning": "希望被称呼船长"},
            ]}
        if task == "preference_match":
            assert len(payload["fragments"]) == 2 and "fragment" not in payload
            teacher = {
                int(row["seq"]): row
                for row in payload["messages"]
                if row["speaker"] == "老师"
            }
            result = []
            if 1 in teacher:
                result.append({
                    "fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                    "part": None, "quote": "以后叫我 Sensei", "context": [],
                })
            if 3 in teacher:
                result.append({
                    "fragment_index": 1, "relation": "support", "seq": 3, "revision": 1,
                    "part": None, "quote": "以后叫我船长", "context": [],
                })
            return {"matches": result}
        if task == "preference_reuse":
            assert len(payload["habits"]) == 8
            if "Sensei" in payload["fragment"]["quote"]:
                return {"target_id": habit_ids[SENSEI_CONTENT]}
            return {"target_id": None}
        if task == "explicit_feedback":
            target = next(t for t in payload["targets"] if int(t["seq"]) == 3)
            return {
                "base_version": payload["base_version"],
                "examined": payload["targets"],
                "changes": [{
                    "op": "add", "target_id": None, "merged_ids": [],
                    "content": CAPTAIN_CONTENT,
                    "evidence": [{
                        "seq": target["seq"], "revision": target["revision"], "part": None,
                        "kind": "support", "for_seq": target["seq"], "quote": "以后叫我船长",
                    }],
                    "retain": [], "reason": "老师明确要求。",
                }],
                "candidates": [{
                    "kind": "unresolved", "use": "模型附带的合法候选应被忽略",
                    "evidence": [{
                        "seq": target["seq"], "revision": target["revision"], "part": None,
                        "kind": "support", "for_seq": target["seq"], "quote": "以后叫我船长",
                    }],
                }],
            }
        if task == "explicit_verify":
            assert payload["proposal"]["candidates"] == []
            return {"accepted": True, "code": "ok", "summaries": [False]}
        raise AssertionError(task)

    try:
        store = seed(history, HABITS_8)
        head = store.status()["head"]
        habit_ids = {row["content"]: int(hid) for hid, row in store.list(head).items()}
        store.close()
    finally:
        history.close()

    before = file_hashes(root)
    client = ScriptedClient(handler)
    progress: list[str] = []
    preview = asyncio.run(
        build_preview(
            style_path=root / "style.db", dialogue_path=root / "dialogue.db",
            memory_path=memory, keys=["preference"], from_seq=0,
            allow_remote=True, client=client, progress=progress.append,
        )
    )
    after = file_hashes(root)

    counts = Counter(call["task"] for call in client.calls)
    assert counts == {
        "preference_split": 1, "preference_match": 3, "preference_reuse": 2,
        "explicit_feedback": 1, "explicit_verify": 1,
    }, counts
    assert all(
        len(call["payload"]["fragments"]) == 2
        for call in client.calls if call["task"] == "preference_match"
    )
    extraction = {"preference_split", "preference_match", "explicit_feedback"}
    assert all(call["max_tokens"] == 16384 for call in client.calls if call["task"] in extraction)
    assert "从阿洛娜一侧" in next(
        call["system"] for call in client.calls if call["task"] == "explicit_feedback"
    )
    assert "code 为 wording" in next(
        call["system"] for call in client.calls if call["task"] == "explicit_verify"
    )
    assert preview["summary"] == {"import": 1, "reuse": 1, "candidate": 0}
    assert preview["scope"] == {"keys": ["preference"], "from_seq": 0, "high": 300}
    items = {item["fragment"]["quote"]: item for item in preview["items"]}
    assert items[SENSEI_FRAGMENT]["kind"] == "reuse"
    assert items[SENSEI_FRAGMENT]["target_id"] == habit_ids[SENSEI_CONTENT]
    assert items[CAPTAIN_FRAGMENT]["kind"] == "import"
    assert items[CAPTAIN_FRAGMENT]["content"] == CAPTAIN_CONTENT
    assert len(items[CAPTAIN_FRAGMENT]["evidence"]) == 1
    assert before == after, "远端预览不能改写业务库或身份文件"
    page_progress = [line for line in progress if line.startswith("正在核对对话第 ")]
    assert len(page_progress) == 3
    assert page_progress[0].startswith("正在核对对话第 1/3 页")
    assert page_progress[-1].startswith("正在核对对话第 3/3 页")
    assert any("正在拆分状态 preference" in line for line in progress)
    assert any("预计扫描 3 页对话" in line for line in progress)
    assert sum("正在核验片段" in line for line in progress) == 2
    print("  多页批量匹配、候选忽略、预算、进度与只读通过")


def test_candidate_paths():
    def base_case(name, *, value="老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡", messages=None):
        return make_case(name, value=value, messages=messages or [
            ("user", "以后叫我 Sensei"), ("assistant", "好的，Sensei！"),
        ])

    # 无证据
    case = base_case("contract_no_evidence", messages=[("user", "今天天气不错"), ("assistant", "是呀")])

    def no_evidence(task, payload, system):
        if task == "preference_split":
            return {"fragments": [{"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"}]}
        if task == "preference_match":
            return {"matches": []}
        raise AssertionError(task)

    client = ScriptedClient(no_evidence)
    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    assert preview["summary"] == {"import": 0, "reuse": 0, "candidate": 1}
    assert preview["items"][0]["reason"] == "no_evidence"
    assert [c["task"] for c in client.calls] == ["preference_split", "preference_match"]

    # 仅不确定证据
    case = base_case("contract_uncertain")

    def uncertain(task, payload, system):
        if task == "preference_split":
            return {"fragments": [{"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"}]}
        if task == "preference_match":
            return {"matches": [{
                "fragment_index": 0, "relation": "uncertain", "seq": 1, "revision": 1,
                "part": None, "quote": "以后叫我 Sensei", "context": [],
            }]}
        raise AssertionError(task)

    client = ScriptedClient(uncertain)
    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    assert preview["summary"] == {"import": 0, "reuse": 0, "candidate": 1}
    assert preview["items"][0]["reason"] == "uncertain_only"
    assert [c["task"] for c in client.calls] == ["preference_split", "preference_match"]

    def proposal(content, candidates=()):
        return {
            "base_version": 0,
            "examined": [{"seq": 1, "revision": 1}],
            "changes": [{
                "op": "add", "target_id": None, "merged_ids": [],
                "content": content,
                "evidence": [{
                    "seq": 1, "revision": 1, "part": None, "kind": "support",
                    "for_seq": 1, "quote": "以后叫我 Sensei",
                }],
                "retain": [], "reason": "老师明确要求。",
            }],
            "candidates": list(candidates),
        }

    # 核验按 wording 拒绝
    case = base_case("contract_verify_reject")

    def rejected(task, payload, system):
        if task == "preference_split":
            return {"fragments": [{"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"}]}
        if task == "preference_match":
            return {"matches": [{
                "fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                "part": None, "quote": "以后叫我 Sensei", "context": [],
            }]}
        if task == "explicit_feedback":
            assert "candidates 必须为空数组" in system
            return proposal(SENSEI_CONTENT)
        if task == "explicit_verify":
            return {"accepted": False, "code": "wording", "summaries": []}
        raise AssertionError(task)

    client = ScriptedClient(rejected)
    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    assert preview["summary"] == {"import": 0, "reuse": 0, "candidate": 1}
    assert preview["items"][0]["reason"] == "wording"
    assert "explicit_verify" in [c["task"] for c in client.calls]

    # 提议没有 changes，仅候选：迁移记录为候选且不调用核验
    case = base_case("contract_only_candidate")

    def only_candidate(task, payload, system):
        if task == "preference_split":
            return {"fragments": [{"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"}]}
        if task == "preference_match":
            return {"matches": [{
                "fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                "part": None, "quote": "以后叫我 Sensei", "context": [],
            }]}
        if task == "explicit_feedback":
            return {
                "base_version": 0,
                "examined": [{"seq": 1, "revision": 1}],
                "changes": [],
                "candidates": [{
                    "kind": "unresolved", "use": "待确认",
                    "evidence": [{
                        "seq": 1, "revision": 1, "part": None, "kind": "support",
                        "for_seq": 1, "quote": "以后叫我 Sensei",
                    }],
                }],
            }
        raise AssertionError(task)

    client = ScriptedClient(only_candidate)
    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    assert preview["summary"] == {"import": 0, "reuse": 0, "candidate": 1}
    assert preview["items"][0]["reason"] == "migration_change"
    assert "explicit_verify" not in [c["task"] for c in client.calls]

    # 非法提议只使该片段成为候选，不中止整次预览
    case = base_case("contract_invalid_proposal")

    def invalid(task, payload, system):
        if task == "preference_split":
            return {"fragments": [{"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"}]}
        if task == "preference_match":
            return {"matches": [{
                "fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                "part": None, "quote": "以后叫我 Sensei", "context": [],
            }]}
        if task == "explicit_feedback":
            return {"bad": True}
        raise AssertionError(task)

    client = ScriptedClient(invalid)
    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    assert preview["summary"] == {"import": 0, "reuse": 0, "candidate": 1}
    assert preview["items"][0]["reason"] == "validation_failed"
    assert "explicit_verify" not in [c["task"] for c in client.calls]

    # 模型按换行猜测 part=0 时校验失败，但同样只降级为候选
    case = base_case("contract_wrong_part")

    def wrong_part(task, payload, system):
        if task == "preference_split":
            return {"fragments": [{"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"}]}
        if task == "preference_match":
            return {"matches": [{
                "fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                "part": None, "quote": "以后叫我 Sensei", "context": [],
            }]}
        if task == "explicit_feedback":
            value = proposal(SENSEI_CONTENT)
            value["changes"][0]["evidence"][0]["part"] = 0
            return value
        raise AssertionError(task)

    client = ScriptedClient(wrong_part)
    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    assert preview["summary"] == {"import": 0, "reuse": 0, "candidate": 1}
    assert preview["items"][0]["reason"] == "validation_failed"

    # 接管判断结构异常时回退到提议与独立核验
    case = make_case(
        "contract_reuse_invalid",
        value="老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡",
        messages=[("user", "以后叫我 Sensei"), ("assistant", "好的，Sensei！")],
        habits=(SENSEI_CONTENT,),
    )

    def bad_reuse(task, payload, system):
        if task == "preference_split":
            return {"fragments": [{"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"}]}
        if task == "preference_match":
            return {"matches": [{
                "fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                "part": None, "quote": "以后叫我 Sensei", "context": [],
            }]}
        if task == "preference_reuse":
            return {"target_id": 999}
        if task == "explicit_feedback":
            return {
                "base_version": payload["base_version"],
                "examined": payload["targets"],
                "changes": [{
                    "op": "add", "target_id": None, "merged_ids": [],
                    "content": SENSEI_CONTENT,
                    "evidence": [{
                        "seq": 1, "revision": 1, "part": None, "kind": "support",
                        "for_seq": 1, "quote": "以后叫我 Sensei",
                    }],
                    "retain": [], "reason": "老师明确要求。",
                }],
                "candidates": [],
            }
        if task == "explicit_verify":
            return {"accepted": True, "code": "ok", "summaries": [False]}
        raise AssertionError(task)

    client = ScriptedClient(bad_reuse)
    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    assert preview["summary"] == {"import": 1, "reuse": 0, "candidate": 0}
    assert [c["task"] for c in client.calls] == [
        "preference_split", "preference_match", "preference_reuse",
        "explicit_feedback", "explicit_verify",
    ]

    # 传输/HTTP 类错误仍然中止整次预览
    case = base_case("contract_transport_error")

    class TransportErrorClient:
        async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
            return StyleCallResult(StyleCallStatus.HTTP_ERROR, call_id="fake", reason="http_500")

    try:
        asyncio.run(build_preview(
            style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
            keys=["preference"], from_seq=0, allow_remote=True,
            client=TransportErrorClient(),
        ))
    except RemoteError as exc:
        assert exc.status == "http_error"
    else:
        raise AssertionError("远端 HTTP 错误应中止预览")
    print("  无证据/不确定/拒绝/纯候选/校验降级/接管回退/传输错误路径通过")


def test_scope_keys_and_from_seq():
    root = fresh_root("contract_scope")
    memory = root / "memory.db"
    write_memory(memory, [
        ("preference", "老师喜欢被阿洛娜称呼为「亲爱的」", 1, 100.0, 200.0),
        ("tone", "老师喜欢阿洛娜说话轻松一点", 1, 100.0, 200.0),
        ("inactive", "旧的停用状态", 0, 100.0, 200.0),
    ])
    history = create_dialogue(root / "dialogue.db", [
        ("user", "以后叫我 Sensei"), ("assistant", "好的，Sensei！"),
        ("user", "随便聊聊"), ("assistant", "嗯嗯。"),
    ])
    try:
        store = seed(history, ())
        store.close()
    finally:
        history.close()

    local = asyncio.run(build_preview(
        style_path=root / "style.db", dialogue_path=root / "dialogue.db",
        memory_path=memory, keys=[], from_seq=0, allow_remote=False,
    ))
    assert [s["key"] for s in local["states"]] == ["preference", "tone"]

    def handler(task, payload, system):
        if task == "preference_split":
            assert payload["key"] == "preference"
            return {"fragments": [{"quote": "喜欢被阿洛娜称呼为「亲爱的」", "meaning": "希望被称呼亲爱的"}]}
        if task == "preference_match":
            return {"matches": []}
        raise AssertionError(task)

    client = ScriptedClient(handler)
    preview = asyncio.run(build_preview(
        style_path=root / "style.db", dialogue_path=root / "dialogue.db",
        memory_path=memory, keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    assert [c["payload"]["key"] for c in client.calls if c["task"] == "preference_split"] == ["preference"]
    assert preview["scope"] == {"keys": ["preference"], "from_seq": 0, "high": 4}
    assert [row["seq"] for row in next(
        c["payload"] for c in client.calls if c["task"] == "preference_match"
    )["messages"]] == [1, 2, 3, 4]

    client2 = ScriptedClient(handler)
    preview2 = asyncio.run(build_preview(
        style_path=root / "style.db", dialogue_path=root / "dialogue.db",
        memory_path=memory, keys=["preference"], from_seq=2, allow_remote=True, client=client2,
    ))
    assert preview2["scope"] == {"keys": ["preference"], "from_seq": 2, "high": 4}
    match_messages = next(
        c["payload"] for c in client2.calls if c["task"] == "preference_match"
    )["messages"]
    assert [row["seq"] for row in match_messages] == [2, 3, 4]
    assert preview2["summary"] == {"import": 0, "reuse": 0, "candidate": 1}
    print("  状态筛选、from_seq 边界与本地预览通过")


def test_reuse_apply_cleanup_restore():
    case = make_case(
        "contract_reuse",
        value="老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，喜欢被叫船长，不喜欢喝咖啡",
        messages=[
            ("user", "以后叫我 Sensei"), ("assistant", "好的，Sensei！"),
            ("user", "以后叫我船长"), ("assistant", "好的，船长！"),
        ],
        habits=("已有习惯一。", "已有习惯二。"),
    )

    def handler(task, payload, system):
        if task == "preference_split":
            return {"fragments": [
                {"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"},
                {"quote": CAPTAIN_FRAGMENT, "meaning": "希望被称呼船长"},
            ]}
        if task == "preference_match":
            return {"matches": [
                {"fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                 "part": None, "quote": "以后叫我 Sensei", "context": []},
                {"fragment_index": 1, "relation": "support", "seq": 3, "revision": 1,
                 "part": None, "quote": "以后叫我船长", "context": []},
            ]}
        if task == "preference_reuse":
            quote = payload["fragment"]["quote"]
            content = "已有习惯一。" if "Sensei" in quote else "已有习惯二。"
            return {"target_id": case.habit_ids[content]}
        raise AssertionError(task)

    client = ScriptedClient(handler)
    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    assert preview["summary"] == {"import": 0, "reuse": 2, "candidate": 0}
    result = apply_import(case.cfg, preview)
    assert result["counts"] == {"imported": 2}
    backup = Path(result["backup_dir"])
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf8"))
    assert set(manifest["files"]) == {"style.db", "memory.db"}
    for name, meta in manifest["files"].items():
        data = (backup / name).read_bytes()
        assert len(data) == meta["size"]
        assert hashlib.sha256(data).hexdigest() == meta["sha256"]
        with closing(sqlite3.connect(backup / name)) as db:
            assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    with closing(sqlite3.connect(case.style)) as db:
        assert db.execute("SELECT count(*) FROM habit_revisions").fetchone()[0] == 2
        rows = db.execute(
            "SELECT status,target_id FROM preference_migrations ORDER BY item_no"
        ).fetchall()
    assert [row[0] for row in rows] == ["imported", "imported"]
    assert [int(row[1]) for row in rows] == [
        case.habit_ids["已有习惯一。"], case.habit_ids["已有习惯二。"]
    ]
    assert verify_batch(case.cfg, result["batch_id"])["ok"]
    cleaned = cleanup_batch(case.cfg, result["batch_id"])
    assert cleaned["cleaned"] == 1
    with closing(sqlite3.connect(case.memory)) as db:
        row = db.execute("SELECT value,active FROM states WHERE key='preference'").fetchone()
    assert row == ("老师喜欢蓝色，不喜欢喝咖啡", 1)
    assert verify_batch(case.cfg, result["batch_id"])["ok"]
    assert cleanup_batch(case.cfg, result["batch_id"])["cleaned"] == 0
    restored = restore_backup(case.cfg, backup)
    assert restored["restored"] == 1
    with closing(sqlite3.connect(case.memory)) as db:
        full = db.execute(
            "SELECT value,created_at,updated_at,active FROM states WHERE key='preference'"
        ).fetchone()
    assert tuple(full) == (
        "老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，喜欢被叫船长，不喜欢喝咖啡", 100.0, 200.0, 1
    )
    print("  已有习惯复用、备份清单、幂等清理与恢复通过")


def test_pure_expression_deactivation():
    quote = "老师喜欢被阿洛娜称呼为「亲爱的」"
    case = make_case(
        "contract_pure_expression",
        value=quote,
        messages=[("user", "以后叫我亲爱的"), ("assistant", "好的，亲爱的。")],
    )

    def handler(task, payload, system):
        if task == "preference_split":
            return {"fragments": [{"quote": quote, "meaning": "希望被称呼亲爱的"}]}
        if task == "preference_match":
            return {"matches": [{
                "fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                "part": None, "quote": "以后叫我亲爱的", "context": [],
            }]}
        if task == "explicit_feedback":
            return {
                "base_version": payload["base_version"],
                "examined": payload["targets"],
                "changes": [{
                    "op": "add", "target_id": None, "merged_ids": [],
                    "content": "平时对话里，阿洛娜会称呼老师为「亲爱的」。",
                    "evidence": [{
                        "seq": 1, "revision": 1, "part": None, "kind": "support",
                        "for_seq": 1, "quote": "以后叫我亲爱的",
                    }],
                    "retain": [], "reason": "老师明确要求。",
                }],
                "candidates": [],
            }
        if task == "explicit_verify":
            return {"accepted": True, "code": "ok", "summaries": [False]}
        raise AssertionError(task)

    client = ScriptedClient(handler)
    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    assert preview["summary"] == {"import": 1, "reuse": 0, "candidate": 0}
    imported = apply_import(case.cfg, preview)
    assert imported["counts"] == {"imported": 1}
    cleaned = cleanup_batch(case.cfg, imported["batch_id"])
    assert cleaned["cleaned"] == 1
    with closing(sqlite3.connect(case.memory)) as db:
        row = db.execute("SELECT value,active FROM states WHERE key='preference'").fetchone()
    assert row == (quote, 0), "纯表达旧状态应保留原文并停用"
    assert verify_batch(case.cfg, imported["batch_id"])["ok"]
    assert cleanup_batch(case.cfg, imported["batch_id"])["cleaned"] == 0
    assert restore_backup(case.cfg, Path(imported["backup_dir"]))["restored"] == 1
    with closing(sqlite3.connect(case.memory)) as db:
        row = db.execute("SELECT value,active FROM states WHERE key='preference'").fetchone()
    assert row == (quote, 1)
    print("  纯表达状态停用与恢复通过")


def test_conflicts_and_backup_tamper():
    case = make_case(
        "contract_conflicts",
        value="老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡",
        messages=[("user", "以后叫我 Sensei"), ("assistant", "好的，Sensei！")],
    )

    def handler(task, payload, system):
        if task == "preference_split":
            return {"fragments": [{"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"}]}
        if task == "preference_match":
            return {"matches": [{
                "fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                "part": None, "quote": "以后叫我 Sensei", "context": [],
            }]}
        if task == "explicit_feedback":
            return {
                "base_version": payload["base_version"],
                "examined": payload["targets"],
                "changes": [{
                    "op": "add", "target_id": None, "merged_ids": [],
                    "content": SENSEI_CONTENT,
                    "evidence": [{
                        "seq": 1, "revision": 1, "part": None, "kind": "support",
                        "for_seq": 1, "quote": "以后叫我 Sensei",
                    }],
                    "retain": [], "reason": "老师明确要求。",
                }],
                "candidates": [],
            }
        if task == "explicit_verify":
            return {"accepted": True, "code": "ok", "summaries": [False]}
        raise AssertionError(task)

    client = ScriptedClient(handler)
    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    imported = apply_import(case.cfg, preview)
    backup = Path(imported["backup_dir"])

    tampered = case.root / "tampered-backup"
    shutil.copytree(backup, tampered)
    (tampered / "memory.db").write_bytes((tampered / "memory.db").read_bytes() + b"tamper")
    try:
        restore_backup(case.cfg, tampered)
    except MigrationConflict:
        pass
    else:
        raise AssertionError("篡改备份必须被拒绝")
    with closing(sqlite3.connect(case.memory)) as db:
        assert db.execute("SELECT value FROM states WHERE key='preference'").fetchone()[0] == (
            "老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡"
        )

    with closing(sqlite3.connect(case.memory)) as db:
        db.execute(
            "UPDATE states SET value=?,updated_at=? WHERE key='preference'",
            ("老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，最近开始喝咖啡", 300.0),
        )
        db.commit()
    changed_value = "老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，最近开始喝咖啡"
    report = verify_batch(case.cfg, imported["batch_id"])
    assert not report["ok"] and report["items"][0]["reason"] == "state_changed_after_preview"
    try:
        cleanup_batch(case.cfg, imported["batch_id"])
    except MigrationConflict:
        pass
    else:
        raise AssertionError("旧状态预览后变化时清理必须拒绝")
    try:
        restore_backup(case.cfg, backup)
    except MigrationConflict:
        pass
    else:
        raise AssertionError("已有后续写入时恢复必须拒绝")
    with closing(sqlite3.connect(case.memory)) as db:
        assert db.execute("SELECT value FROM states WHERE key='preference'").fetchone()[0] == changed_value
    print("  备份篡改、预览后状态变化与后续写入保护通过")


def test_preview_record_import_flow():
    case = make_case(
        "contract_preview_record",
        value="老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡",
        messages=[("user", "以后叫我 Sensei"), ("assistant", "好的，Sensei！")],
    )

    def handler(task, payload, system):
        if task == "preference_split":
            return {"fragments": [{"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"}]}
        if task == "preference_match":
            return {"matches": [{
                "fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                "part": None, "quote": "以后叫我 Sensei", "context": [],
            }]}
        if task == "explicit_feedback":
            return {
                "base_version": payload["base_version"],
                "examined": payload["targets"],
                "changes": [{
                    "op": "add", "target_id": None, "merged_ids": [],
                    "content": SENSEI_CONTENT,
                    "evidence": [{
                        "seq": 1, "revision": 1, "part": None, "kind": "support",
                        "for_seq": 1, "quote": "以后叫我 Sensei",
                    }],
                    "retain": [], "reason": "老师明确要求。",
                }],
                "candidates": [],
            }
        if task == "explicit_verify":
            return {"accepted": True, "code": "ok", "summaries": [False]}
        raise AssertionError(task)

    client = ScriptedClient(handler)
    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=client,
    ))
    local = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=False,
    ))
    try:
        save_preview_record(case.style, local)
    except MigrationError:
        pass
    else:
        raise AssertionError("本地只读预览不应保存为导入记录")

    saved = save_preview_record(case.style, preview)
    assert saved == preview_store_path(case.style, preview["preview_id"])
    assert saved.is_file()
    loaded = asyncio.run(load_preview_for_import(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, preview_id=preview["preview_id"],
    ))
    assert loaded == preview, "导入必须消费预览时保存的同一份内容"

    tampered = json.loads(saved.read_text(encoding="utf8"))
    tampered["items"] = []
    saved.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf8")
    try:
        asyncio.run(load_preview_for_import(
            style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
            keys=["preference"], from_seq=0, preview_id=preview["preview_id"],
        ))
    except MigrationConflict:
        pass
    else:
        raise AssertionError("预览记录被篡改时必须拒绝")
    save_preview_record(case.style, preview)

    imported = apply_import(case.cfg, loaded)
    assert imported["counts"] == {"imported": 1}
    assert verify_batch(case.cfg, imported["batch_id"])["ok"]

    resumed = asyncio.run(load_preview_for_import(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, preview_id=preview["preview_id"],
    ))
    repeated = apply_import(case.cfg, resumed)
    assert repeated["counts"] == {"imported": 1}
    with closing(sqlite3.connect(case.style)) as db:
        assert db.execute("SELECT count(*) FROM habit_revisions").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM preference_migrations").fetchone()[0] == 1

    store = StyleStore(case.style, case.dialogue, account="")
    try:
        status = store.status()
        store.publish(ChangeSet(
            status["head"], status["generation"], "外部修改",
            (Change("add", content="阿洛娜会保持自然回应。"),),
        ))
    finally:
        store.close()
    try:
        asyncio.run(load_preview_for_import(
            style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
            keys=["preference"], from_seq=0, preview_id=preview["preview_id"],
        ))
    except MigrationConflict:
        pass
    else:
        raise AssertionError("预览后出现非本批次 Style 修改时必须要求重新预览")

    stale = make_case(
        "contract_preview_dialogue_stale",
        value="老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，不喜欢喝咖啡",
        messages=[("user", "以后叫我 Sensei"), ("assistant", "好的，Sensei！")],
    )
    stale_preview = asyncio.run(build_preview(
        style_path=stale.style, dialogue_path=stale.dialogue, memory_path=stale.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=ScriptedClient(handler),
    ))
    save_preview_record(stale.style, stale_preview)
    with closing(sqlite3.connect(stale.dialogue)) as db:
        db.execute("UPDATE dialogue_entries SET content=?,revision=revision+1 WHERE seq=1", ("改过的发言",))
        db.execute(
            "INSERT INTO dialogue_changes(reason,seq,old_revision,new_revision,changed_at) "
            "VALUES('recall',1,1,2,300.0)"
        )
        db.commit()
    try:
        asyncio.run(load_preview_for_import(
            style_path=stale.style, dialogue_path=stale.dialogue, memory_path=stale.memory,
            keys=["preference"], from_seq=0, preview_id=stale_preview["preview_id"],
        ))
    except MigrationConflict:
        pass
    else:
        raise AssertionError("预览后对话撤回或变更时必须拒绝旧预览")

    try:
        asyncio.run(load_preview_for_import(
            style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
            keys=["preference"], from_seq=0, preview_id="0" * 20,
        ))
    except MigrationConflict:
        pass
    else:
        raise AssertionError("缺少预览记录时必须拒绝")
    for bad in ("../escape", "xyz", ""):
        try:
            preview_store_path(case.style, bad)
        except MigrationConflict:
            pass
        else:
            raise AssertionError(f"非法预览号应拒绝：{bad!r}")
    print("  预览记录保存、同内容导入、篡改与过期校验通过")


def test_import_interruption_resume():
    case = make_case(
        "contract_import_resume",
        value="老师喜欢蓝色，喜欢阿洛娜叫自己 Sensei，喜欢被叫船长，不喜欢喝咖啡",
        messages=[
            ("user", "以后叫我 Sensei"), ("assistant", "好的，Sensei！"),
            ("user", "以后叫我船长"), ("assistant", "好的，船长！"),
        ],
    )

    def handler(task, payload, system):
        if task == "preference_split":
            return {"fragments": [
                {"quote": SENSEI_FRAGMENT, "meaning": "希望被称呼 Sensei"},
                {"quote": CAPTAIN_FRAGMENT, "meaning": "希望被称呼船长"},
            ]}
        if task == "preference_match":
            return {"matches": [
                {"fragment_index": 0, "relation": "support", "seq": 1, "revision": 1,
                 "part": None, "quote": "以后叫我 Sensei", "context": []},
                {"fragment_index": 1, "relation": "support", "seq": 3, "revision": 1,
                 "part": None, "quote": "以后叫我船长", "context": []},
            ]}
        if task == "explicit_feedback":
            seq = int(payload["targets"][0]["seq"])
            if seq == 1:
                content, quote = SENSEI_CONTENT, "以后叫我 Sensei"
            else:
                content, quote = CAPTAIN_CONTENT, "以后叫我船长"
            return {
                "base_version": payload["base_version"],
                "examined": payload["targets"],
                "changes": [{
                    "op": "add", "target_id": None, "merged_ids": [],
                    "content": content,
                    "evidence": [{
                        "seq": seq, "revision": 1, "part": None, "kind": "support",
                        "for_seq": seq, "quote": quote,
                    }],
                    "retain": [], "reason": "老师明确要求。",
                }],
                "candidates": [],
            }
        if task == "explicit_verify":
            return {"accepted": True, "code": "ok", "summaries": [False]}
        raise AssertionError(task)

    preview = asyncio.run(build_preview(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, allow_remote=True, client=ScriptedClient(handler),
    ))
    assert preview["summary"] == {"import": 2, "reuse": 0, "candidate": 0}
    save_preview_record(case.style, preview)
    original_publish = StyleStore.publish
    calls = {"count": 0}

    def interrupted_publish(self, batch, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("模拟第二个片段发布前中断")
        return original_publish(self, batch, *args, **kwargs)

    with patch.object(StyleStore, "publish", interrupted_publish):
        try:
            apply_import(case.cfg, preview)
        except RuntimeError:
            pass
        else:
            raise AssertionError("测试需要模拟中断")

    with closing(sqlite3.connect(case.style)) as db:
        assert db.execute("SELECT count(*) FROM habit_revisions").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM preference_migrations").fetchone()[0] == 1
    resumed_preview = asyncio.run(load_preview_for_import(
        style_path=case.style, dialogue_path=case.dialogue, memory_path=case.memory,
        keys=["preference"], from_seq=0, preview_id=preview["preview_id"],
    ))
    result = apply_import(case.cfg, resumed_preview)
    assert result["batch_id"] == f"mig-{preview['preview_id']}"
    assert result["counts"] == {"imported": 2}
    with closing(sqlite3.connect(case.style)) as db:
        assert db.execute("SELECT count(*) FROM habit_revisions").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM preference_migrations").fetchone()[0] == 2
    assert verify_batch(case.cfg, result["batch_id"])["ok"]
    cleaned = cleanup_batch(case.cfg, result["batch_id"])
    assert cleaned["cleaned"] == 1
    with closing(sqlite3.connect(case.memory)) as db:
        assert db.execute("SELECT value,active FROM states WHERE key='preference'").fetchone() == (
            "老师喜欢蓝色，不喜欢喝咖啡", 1,
        )
    print("  导入中断后同批次续做、不重复发布与幂等通过")


def main():
    test_validation_and_prompt_contracts()
    test_batched_multipage_preview()
    test_candidate_paths()
    test_scope_keys_and_from_seq()
    test_reuse_apply_cleanup_restore()
    test_pure_expression_deactivation()
    test_conflicts_and_backup_tamper()
    test_preview_record_import_flow()
    test_import_interruption_resume()
    print("迁移模块契约、回归与安全测试全部通过")


if __name__ == "__main__":
    main()
