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

"""手动迁移 Memory V2 旧语言偏好：预览、备份、分步导入、确认清理和恢复。"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import tempfile
import time
import uuid
from collections import defaultdict
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import Any

from .client import StyleClient
from .feedback import (
    ProposalError,
    locate_quote,
    proposal_for_verify,
    raw_rows,
    validate_match,
    validate_proposal,
    validate_split,
    validate_verify,
)
from .inject import validate_content
from .prompts import (
    FEEDBACK_SYSTEM,
    MATCH_SYSTEM,
    SPLIT_SYSTEM,
    VERIFY_SYSTEM,
    feedback_system,
    feedback_user,
    match_user,
    split_user,
    verify_system,
    verify_user,
    build_dialogue_material,
)


class MigrationError(RuntimeError):
    pass


class MigrationConflict(MigrationError):
    pass


class RemoteError(MigrationError):
    pass


def state_fingerprint(key: str, value: str, created: float, updated: float, active: int) -> str:
    raw = json.dumps([key, value, created, updated, int(active)], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def value_fingerprint(value: str, active: int) -> str:
    raw = json.dumps([value, int(active)], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@contextmanager
def _open_readonly(path: Path, *, category: str):
    if not path.is_file():
        raise MigrationError(f"找不到 {category} 数据库：{path}")
    wal = Path(str(path) + "-wal")
    if Path(str(path) + "-journal").exists():
        raise MigrationError(f"{category} 存在未处理回滚日志，请先保留完整副本并恢复")
    with ExitStack() as stack:
        if wal.exists() and wal.stat().st_size:
            def signature():
                return [(p.stat().st_ino, p.stat().st_size, p.stat().st_mtime_ns) for p in (path, wal)]

            before = signature()
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="arona-style-mig-")))
            copy = tmp / "snapshot.db"
            shutil.copyfile(path, copy)
            shutil.copyfile(wal, tmp / "snapshot.db-wal")
            if before != signature():
                raise MigrationConflict(f"{category} 数据库正在写入，请先停止后端")
            db = stack.enter_context(closing(sqlite3.connect(copy, timeout=2)))
        else:
            db = stack.enter_context(
                closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=2))
            )
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        yield db


def read_states(memory_path: Path) -> list[dict[str, Any]]:
    with _open_readonly(memory_path, category="Memory V2") as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(states)")}
        if not {"key", "value", "created_at", "updated_at", "active"}.issubset(cols):
            raise MigrationError("Memory V2 states 结构不完整或仍是旧结构")
        return [
            {
                "key": str(row["key"]),
                "value": str(row["value"]),
                "created_at": float(row["created_at"]),
                "updated_at": float(row["updated_at"]),
                "active": int(row["active"]),
            }
            for row in db.execute("SELECT key,value,created_at,updated_at,active FROM states ORDER BY key")
        ]


def _style_snapshot_readonly(style_path: Path) -> dict[str, Any]:
    with _open_readonly(style_path, category="Style") as db:
        meta = db.execute("SELECT * FROM style_meta WHERE singleton=1").fetchone()
        if meta is None:
            raise MigrationError("Style 库缺少元数据")
        head = int(meta["head"])
        generation = int(meta["generation"])
        items = []
        by_id = {}
        rows = db.execute(
            """SELECT r.* FROM publication_items i JOIN habit_revisions r
               USING(habit_id,revision) WHERE i.version=? ORDER BY i.habit_id""",
            (head,),
        ).fetchall()
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for row in rows:
            habit_id = int(row["habit_id"])
            revision = int(row["revision"])
            through = db.execute(
                "SELECT coalesce(max(through_seq),0) FROM decisions WHERE habit_id=?", (habit_id,)
            ).fetchone()[0]
            refs = [
                {"seq": int(r["seq"]), "revision": int(r["source_revision"])}
                for r in db.execute(
                    "SELECT seq,source_revision FROM evidence_refs WHERE habit_id=? AND revision=? AND invalid IS NULL "
                    "ORDER BY seq,source_revision",
                    (habit_id, revision),
                )
            ]
            item = {
                "id": habit_id,
                "revision": revision,
                "status": row["status"],
                "source": row["source"],
                "content": row["content"] or "",
                "through_seq": int(through or 0),
                "refs": refs,
            }
            items.append(item)
            by_id[habit_id] = item
        decisions = []
        if "feedback_decisions" in names:
            for row in db.execute(
                "SELECT * FROM feedback_decisions ORDER BY version DESC,habit_id LIMIT 60"
            ):
                decisions.append(
                    {
                        "habit_id": int(row["habit_id"]),
                        "version": int(row["version"]),
                        "through_seq": int(row["through_seq"]),
                        "op": row["op"],
                        "source_seqs": json.loads(row["source_seqs"]),
                        "superseded_by": json.loads(row["superseded_by"]),
                    }
                )
        return {
            "head": head,
            "generation": generation,
            "items": items,
            "habit_map": by_id,
            "decisions": decisions,
        }


def _read_dialogue(db: sqlite3.Connection, *, start: int, high: int, cursor: int, limit: int):
    entries = [
        dict(row)
        for row in db.execute(
            """SELECT * FROM dialogue_entries WHERE seq>? AND seq<=? AND seq<=? AND kind='speech'
               AND role IN ('user','assistant') ORDER BY seq LIMIT ?""",
            (cursor, high, high, int(limit)),
        )
    ]
    if not entries:
        return entries
    ids = [int(row["seq"]) for row in entries]
    marks = ",".join("?" for _ in ids)
    parts: dict[int, list[dict[str, Any]]] = {}
    for row in db.execute(
        f"SELECT entry_seq,part_index,message_id,text FROM dialogue_qq_parts WHERE entry_seq IN ({marks}) ORDER BY entry_seq,part_index",
        ids,
    ):
        parts.setdefault(int(row["entry_seq"]), []).append(
            {"part": int(row["part_index"]), "message_id": str(row["message_id"]), "text": str(row["text"])}
        )
    for row in entries:
        row["parts"] = parts.get(int(row["seq"]), [])
    return entries


def _dialogue_context(db: sqlite3.Connection, targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not targets:
        return []
    lo = min(int(t["seq"]) for t in targets)
    hi = max(int(t["seq"]) for t in targets)
    epoch = int(targets[0]["epoch"])
    before = [
        int(r[0])
        for r in db.execute(
            "SELECT seq FROM dialogue_entries WHERE seq<? AND epoch=? AND kind='speech' "
            "AND role IN ('user','assistant') ORDER BY seq DESC LIMIT 12",
            (lo, epoch),
        )
    ]
    after = [
        int(r[0])
        for r in db.execute(
            "SELECT seq FROM dialogue_entries WHERE seq>? AND epoch=? AND kind='speech' "
            "AND role IN ('user','assistant') ORDER BY seq LIMIT 6",
            (hi, epoch),
        )
    ]
    wanted = sorted(set(before) | {int(t["seq"]) for t in targets} | set(after))
    by_id: dict[int, dict[str, Any]] = {}
    for seq in wanted:
        row = db.execute("SELECT * FROM dialogue_entries WHERE seq=?", (seq,)).fetchone()
        if row and row["kind"] == "speech" and row["role"] in ("user", "assistant"):
            item = dict(row)
            item["parts"] = [
                {"part": int(p["part_index"]), "message_id": str(p["message_id"]), "text": str(p["text"])}
                for p in db.execute(
                    "SELECT part_index,message_id,text FROM dialogue_qq_parts WHERE entry_seq=? ORDER BY part_index",
                    (seq,),
                )
            ]
            by_id[seq] = item
    return [by_id[seq] for seq in sorted(by_id)]


def _material_from_rows(
    *,
    rows: list[dict[str, Any]],
    targets: list[dict[str, Any]],
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    return {
        "base_version": snapshot["head"],
        "generation": snapshot["generation"],
        "targets": [{"seq": int(t["seq"]), "revision": int(t["revision"])} for t in targets],
        "messages": build_dialogue_material(rows),
        "raw_by_key": {(int(r["seq"]), int(r["revision"])): r for r in rows},
        "habits": snapshot["items"],
        "habit_map": snapshot["habit_map"],
        "decisions": snapshot["decisions"],
        "job_id": 0,
    }


async def _call(client: StyleClient, *, task: str, system: str, user: str, max_tokens: int,
                validate, batch: str) -> dict[str, Any]:
    result = await client.complete(
        task=task, system=system, user=user, max_tokens=max_tokens, batch=batch, validate=validate
    )
    if not result.ok:
        raise RemoteError(f"Style 调用未得到可用结果：{result.status.value}")
    return result.value


def remove_ranges(value: str, ranges: list[tuple[int, int]]) -> str:
    """删除已核验区间，并最多合并删除边界处产生的相邻分隔符。"""
    ordered = sorted((int(a), int(b)) for a, b in ranges)
    last = 0
    for start, end in ordered:
        if start < last or start < 0 or end > len(value) or end <= start:
            raise MigrationConflict("清理片段范围重叠或越界")
        last = end
    result = list(value)
    for start, end in reversed(ordered):
        del result[start:end]
    text = "".join(result)
    sep = "，,、；; "
    # 删除只影响原文中的片段；仅合并删除造成的紧邻分隔符，不改写其他内容。
    out = []
    for ch in text:
        if out and ch in sep and out[-1] in sep and ch == out[-1]:
            continue
        if out and ch in sep and out[-1] in sep and (ch == "，" or out[-1] == "，"):
            if ch == "，" and out[-1] in ",、；; ":
                out[-1] = "，"
                continue
            if out[-1] == "，" and ch in ",、；; ":
                continue
        out.append(ch)
    return "".join(out).strip(" ，,、；;")


def _item_digest(item: dict[str, Any]) -> dict[str, Any]:
    return {
        k: item.get(k)
        for k in (
            "state_key", "source_fingerprint", "fragment", "kind", "target_id",
            "target_revision", "content", "evidence", "verify_summary", "reason",
        )
    }


def _data_digest(
    *, snapshot: dict[str, Any], states: list[dict[str, Any]], keys: list[str], from_seq: int, high: int
) -> str:
    chosen = [
        {
            "key": s["key"],
            "fingerprint": state_fingerprint(s["key"], s["value"], s["created_at"], s["updated_at"], s["active"]),
        }
        for s in states
        if s["active"] == 1 and (not keys or s["key"] in keys)
    ]
    raw = json.dumps(
        {
            "db_id": snapshot.get("db_id", ""),
            "head": snapshot["head"],
            "generation": snapshot["generation"],
            "keys": keys,
            "from_seq": int(from_seq),
            "high": int(high),
            "states": chosen,
        },
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _preview_id(data_digest: str, items: list[dict[str, Any]]) -> str:
    raw = json.dumps(
        [data_digest, [_item_digest(x) for x in items]],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


async def build_preview(
    *,
    style_path: Path,
    dialogue_path: Path,
    memory_path: Path,
    keys: list[str] | None = None,
    from_seq: int = 0,
    allow_remote: bool = False,
    client: StyleClient | None = None,
) -> dict[str, Any]:
    if not dialogue_path.is_file():
        raise MigrationError(f"找不到对话库，请先完成第一阶段迁移：{dialogue_path}")
    if not style_path.is_file():
        raise MigrationError(f"找不到 Style 库，请先初始化：{style_path}")
    states = read_states(memory_path)
    selected = [s for s in states if s["active"] == 1 and (not keys or s["key"] in set(keys))]
    snapshot = _style_snapshot_readonly(style_path)
    with _open_readonly(dialogue_path, category="对话") as db:
        meta = db.execute("SELECT * FROM dialogue_meta WHERE singleton=1").fetchone()
        if meta is None:
            raise MigrationError("对话库缺少元数据")
        snapshot["db_id"] = meta["db_id"]
        bound = _read_style_db_id(style_path)
        if bound != meta["db_id"]:
            raise MigrationConflict("Style 与对话库绑定不一致")
        high = int(
            db.execute("SELECT coalesce((SELECT seq FROM sqlite_sequence WHERE name='dialogue_entries'),0)").fetchone()[0]
        )
        data_digest = _data_digest(
            snapshot=snapshot, states=selected, keys=list(keys or []), from_seq=from_seq, high=high
        )
        if not allow_remote:
            return {
                "preview_id": "",
                "data_digest": data_digest,
                "remote": False,
                "paths": {
                    "style": str(style_path), "dialogue": str(dialogue_path), "memory": str(memory_path)
                },
                "scope": {"keys": list(keys or []), "from_seq": max(0, int(from_seq)), "high": high},
                "states": [
                    {
                        "key": s["key"], "active": s["active"], "updated_at": s["updated_at"],
                        "value": s["value"],
                        "fingerprint": state_fingerprint(
                            s["key"], s["value"], s["created_at"], s["updated_at"], s["active"]
                        ),
                    }
                    for s in selected
                ],
                "items": [],
                "note": "仅本地只读清单；完整语义预览需显式 --allow-remote，导入需先完成授权预览。",
            }
        if client is None:
            raise MigrationError("缺少 Style 客户端")
        return await _remote_preview(
            db=db, snapshot=snapshot, selected=selected, high=high, from_seq=max(0, int(from_seq)),
            keys=list(keys or []), data_digest=data_digest, client=client,
            paths={"style": str(style_path), "dialogue": str(dialogue_path), "memory": str(memory_path)},
        )


def _read_style_db_id(style_path: Path) -> str:
    with _open_readonly(style_path, category="Style") as db:
        row = db.execute("SELECT db_id FROM style_meta WHERE singleton=1").fetchone()
        return str(row[0]) if row else ""


async def _remote_preview(
    *, db: sqlite3.Connection, snapshot: dict[str, Any], selected: list[dict[str, Any]], high: int,
    from_seq: int, keys: list[str], data_digest: str, client: StyleClient, paths: dict[str, str],
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    batch_tag = f"mig{int(time.time())}"
    # 先取出授权范围的只读原始行，按 seq 页逐段匹配，避免全库长期驻留。
    for state in selected:
        key, value = state["key"], state["value"]
        fingerprint = state_fingerprint(key, value, state["created_at"], state["updated_at"], state["active"])
        split = await _call(
            client, task="preference_split", system=SPLIT_SYSTEM, user=split_user(key, value),
            max_tokens=2048, validate=lambda parsed: validate_split(parsed, value), batch=batch_tag,
        )
        fragments = validate_split(split, value)
        if not fragments:
            continue
        for frag_index, fragment in enumerate(fragments):
            quote = fragment["quote"]
            start = value.index(quote)
            end = start + len(quote)
            matches: list[dict[str, Any]] = []
            cursor = max(0, int(from_seq)) - 1
            page_no = 0
            while cursor < high:
                page = _read_dialogue(db, start=from_seq, high=high, cursor=cursor, limit=120)
                if not page:
                    break
                cursor = int(page[-1]["seq"])
                page_no += 1
                teacher = [
                    {"seq": int(r["seq"]), "revision": int(r["revision"])}
                    for r in page if r["role"] == "user"
                ]
                if not teacher:
                    continue
                material = _material_from_rows(rows=page, targets=teacher, snapshot=snapshot)
                parsed = await _call(
                    client, task="preference_match", system=MATCH_SYSTEM,
                    user=match_user(fragment=fragment, page_targets=teacher, messages=material["messages"]),
                    max_tokens=4096, validate=lambda raw, mat=material: validate_match(raw, mat),
                    batch=batch_tag,
                )
                matches.extend(validate_match(parsed, material))
            # 把命中的老师来源与必要上下文带进最终校验。
            target_seqs = sorted({
                int(m["seq"]) for m in matches
                if m["relation"] in {"support", "narrow", "correct", "cancel"}
            })
            base_item = {
                "state_key": key,
                "source_fingerprint": fingerprint,
                "state_before": {
                    "key": key, "created_at": state["created_at"], "updated_at": state["updated_at"],
                    "active": state["active"], "value_hash": value_fingerprint(value, state["active"]),
                },
                "fragment": {"quote": quote, "meaning": fragment["meaning"], "start": start, "end": end},
            }
            if not target_seqs:
                reason = "uncertain_only" if matches else "no_evidence"
                items.append({**base_item, "kind": "candidate", "reason": reason, "content": "",
                              "evidence": [], "verify_summary": False})
                continue
            target_rows = []
            for seq in target_seqs:
                row = db.execute("SELECT * FROM dialogue_entries WHERE seq=?", (seq,)).fetchone()
                if not row:
                    continue
                item = dict(row)
                item["parts"] = [
                    {"part": int(p["part_index"]), "message_id": str(p["message_id"]), "text": str(p["text"])}
                    for p in db.execute(
                        "SELECT part_index,message_id,text FROM dialogue_qq_parts WHERE entry_seq=? ORDER BY part_index",
                        (seq,),
                    )
                ]
                target_rows.append(item)
            context = _dialogue_context(db, target_rows)
            material = _material_from_rows(rows=context, targets=target_rows, snapshot=snapshot)
            remaining = remove_ranges(value, [(start, end)])
            migration_check = {
                "source_key": key,
                "old_value": value,
                "fragment": {"quote": quote, "meaning": fragment["meaning"]},
                "remaining": remaining,
            }
            # 先尝试已有有效条目的语义接管核验。
            existing = None
            for habit in snapshot["items"]:
                if habit["status"] != "active" or not habit["content"]:
                    continue
                check_payload = dict(migration_check, existing_id=habit["id"],
                                     existing_revision=habit["revision"], existing_content=habit["content"])
                proposal_existing = {
                    "base_version": snapshot["head"], "changes": [], "candidates": []
                }
                try:
                    checked = await _call(
                        client, task="explicit_verify",
                        system=verify_system(migration=check_payload, existing=True),
                        user=_verify_user_existing(
                            snapshot=snapshot, material=material, proposal=proposal_existing,
                            migration=check_payload,
                        ),
                        max_tokens=1024,
                        validate=lambda raw: validate_verify(raw, change_count=0),
                        batch=batch_tag,
                    )
                    decision = validate_verify(checked, change_count=0)
                except RemoteError:
                    raise
                except ProposalError:
                    continue
                if decision["accepted"]:
                    existing = habit
                    break
            if existing is not None:
                items.append({
                    **base_item,
                    "kind": "reuse",
                    "target_id": existing["id"],
                    "target_revision": existing["revision"],
                    "content": existing["content"],
                    "evidence": [],
                    "verify_summary": False,
                    "reason": "已有有效条目完整接管",
                })
                continue
            scope = {"quote": quote, "meaning": fragment["meaning"]}
            try:
                proposed = await _call(
                    client, task="explicit_feedback", system=feedback_system(scope),
                    user=feedback_user(
                        base_version=snapshot["head"], targets=material["targets"],
                        messages=material["messages"], habits=snapshot["items"],
                        decisions=snapshot["decisions"], review=None, scope=scope,
                    ),
                    max_tokens=4096,
                    validate=lambda raw, mat=material: validate_proposal(
                        raw, mat, allow_change=True, allow_candidates=False
                    ),
                    batch=batch_tag,
                )
                resolved = validate_proposal(proposed, material, allow_candidates=False)
                if len(resolved["changes"]) != 1 or resolved["changes"][0]["op"] != "add":
                    raise ProposalError("migration_change")
                change = resolved["changes"][0]
                content = validate_content(change["content"])
                proposal_payload = proposal_for_verify(resolved)
                checked = await _call(
                    client, task="explicit_verify",
                    system=verify_system(migration=migration_check, scoped=True),
                    user=verify_user(
                        base_version=snapshot["head"], targets=material["targets"],
                        messages=material["messages"], habits=snapshot["items"],
                        decisions=snapshot["decisions"], review=None, proposal=proposal_payload,
                        migration=migration_check,
                    ),
                    max_tokens=1024,
                    validate=lambda raw: validate_verify(raw, change_count=1),
                    batch=batch_tag,
                )
                decision = validate_verify(checked, change_count=1)
                if not decision["accepted"]:
                    raise ProposalError(decision["code"])
                items.append({
                    **base_item, "kind": "import", "target_id": None, "target_revision": None,
                    "content": content,
                    "evidence": [
                        {
                            "seq": e["seq"], "revision": e["revision"], "part": e["part"],
                            "quote": e["quote"], "message_id": e["message_id"],
                            "kind": e["kind"], "for_seq": e["for_seq"],
                        }
                        for e in change["evidence"] if e["kind"] == "support"
                    ],
                    "verify_summary": bool(decision["summaries"][0]),
                    "reason": "原话已核验，可接管该片段",
                })
            except ProposalError as exc:
                items.append({
                    **base_item, "kind": "candidate", "reason": exc.code or "unverified",
                    "content": "", "evidence": [], "verify_summary": False,
                })
    preview_id = _preview_id(data_digest, items)
    return {
        "preview_id": preview_id,
        "data_digest": data_digest,
        "remote": True,
        "paths": paths,
        "scope": {"keys": keys, "from_seq": from_seq, "high": high},
        "items": items,
        "summary": {
            "import": sum(1 for x in items if x["kind"] == "import"),
            "reuse": sum(1 for x in items if x["kind"] == "reuse"),
            "candidate": sum(1 for x in items if x["kind"] == "candidate"),
        },
    }


def _verify_user_existing(*, snapshot, material, proposal, migration):
    return verify_user(
        base_version=snapshot["head"], targets=material["targets"], messages=material["messages"],
        habits=snapshot["items"], decisions=snapshot["decisions"], review=None,
        proposal=proposal, migration=migration,
    )


def _backup_databases(*, style_path: Path, memory_path: Path, backup_dir: Path) -> None:
    backup_dir.mkdir(parents=True, exist_ok=False)
    manifest_files = {}
    for name, path in (("style.db", style_path), ("memory.db", memory_path)):
        dest = backup_dir / name
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(dest)) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise MigrationError(f"备份校验失败：{name}")
        manifest_files[name] = {
            "sha256": hashlib.sha256(dest.read_bytes()).hexdigest(),
            "size": dest.stat().st_size,
        }
    owner = style_path.with_name("style-owner.json")
    if owner.exists():
        shutil.copyfile(owner, backup_dir / "style-owner.json")
    (backup_dir / "manifest.json").write_text(
        json.dumps({"created": time.time(), "files": manifest_files}, ensure_ascii=False, indent=2),
        encoding="utf8",
    )


def apply_import(cfg: Any, preview: dict[str, Any]) -> dict[str, Any]:
    if not preview.get("remote", False) or not preview.get("items"):
        # 纯候选或没有可导入项仍允许记录候选吗？没有候选项时无需批次。
        if not preview.get("remote", False):
            raise MigrationError("导入需要先完成 --allow-remote 完整预览")
    style_path, memory_path = cfg.style_abs_path, cfg.memory_db_abs_path
    if not style_path.is_file():
        raise MigrationError("Style 库不存在")
    batch_id = f"mig-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    backup_dir = style_path.parent / "style-migration-backups" / batch_id
    _backup_databases(style_path=style_path, memory_path=memory_path, backup_dir=backup_dir)
    from .store import Conflict, StyleStore
    from .schema import Change, ChangeSet, EvidenceRef

    results = []
    with closing(StyleStore(style_path, cfg.dialogue_abs_path, account=cfg.napcat.user_qq_id)) as store:
        items = preview.get("items") or []
        for no, item in enumerate(items):
            kind = item["kind"]
            frag = item["fragment"]
            ranges = json.dumps([{"start": int(frag["start"]), "end": int(frag["end"])}])
            target_id = item.get("target_id")
            target_revision = item.get("target_revision")
            version = None
            status = "candidate"
            error = None
            if kind in {"import", "reuse"}:
                try:
                    if kind == "import":
                        m = store.status()
                        refs = tuple(
                            EvidenceRef(store.db_id, int(e["seq"]), int(e["revision"]),
                                        str(e.get("message_id") or ""))
                            for e in item.get("evidence", [])
                        )
                        if not refs:
                            raise Conflict("缺少证据")
                        through = max(e.seq for e in refs)
                        change = Change(
                            "add", content=item["content"], source="explicit", status="active",
                            evidence=refs, summary=False,
                        )
                        version = store.publish(
                            ChangeSet(
                                m["head"], m["generation"], "手动迁移旧语言偏好", (change,),
                                automatic=True, operation_id=f"mig:{batch_id}:{no}",
                                decision_high=through,
                            )
                        )
                        m = store.status()
                        found = store.db.execute(
                            """SELECT i.habit_id,i.revision FROM publication_items i
                               JOIN habit_revisions r USING(habit_id,revision)
                               WHERE i.version=? AND r.content=? ORDER BY i.habit_id DESC LIMIT 1""",
                            (version, item["content"]),
                        ).fetchone()
                        if found is None:
                            raise Conflict("发布结果缺失")
                        target_id, target_revision = int(found["habit_id"]), int(found["revision"])
                    else:
                        m = store.status()
                        version = m["head"]
                        row = store.list(m["head"]).get(int(target_id))
                        if (
                            row is None or row["status"] != "active"
                            or int(row["revision"]) != int(target_revision)
                            or row["content"] != item["content"]
                        ):
                            raise Conflict("已有条目已变化")
                    status = "imported"
                except (Conflict, ValueError):
                    status, error = "candidate", "conflict_or_later_change"
                    target_id = target_revision = version = None
            with store._transaction(True) as m:
                store.db.execute(
                    """INSERT INTO preference_migrations
                       (batch_id,item_no,preview_id,generation,status,source_key,source_fingerprint,
                        target_id,target_revision,version,ranges,source_before,source_after_fingerprint,
                        backup_dir,created,updated,restored,error)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)""",
                    (
                        batch_id, no, preview["preview_id"], m["generation"], status, item["state_key"],
                        item["source_fingerprint"], target_id, target_revision, version, ranges,
                        json.dumps(item.get("state_before", {}), ensure_ascii=False), None,
                        str(backup_dir), time.time(), time.time(), error,
                    ),
                )
            results.append({"item_no": no, "status": status, "target_id": target_id, "error": error})
    (backup_dir / "batch.json").write_text(
        json.dumps({"batch_id": batch_id, "preview_id": preview["preview_id"], "created": time.time()}, ensure_ascii=False, indent=2),
        encoding="utf8",
    )
    return {
        "batch_id": batch_id,
        "backup_dir": str(backup_dir),
        "items": results,
        "counts": {k: sum(1 for r in results if r["status"] == k) for k in sorted({r["status"] for r in results})},
    }


def _load_batch(style_path: Path, batch_id: str) -> list[dict[str, Any]]:
    with _open_readonly(style_path, category="Style") as db:
        try:
            rows = db.execute(
                "SELECT * FROM preference_migrations WHERE batch_id=? ORDER BY item_no", (batch_id,)
            ).fetchall()
        except sqlite3.Error as exc:
            raise MigrationError("Style 库不支持迁移批次或记录损坏") from exc
        return [dict(row) for row in rows]


def _current_style_items(style_path: Path) -> dict[int, dict[str, Any]]:
    snap = _style_snapshot_readonly(style_path)
    return snap["habit_map"]


def verify_batch(cfg: Any, batch_id: str) -> dict[str, Any]:
    rows = _load_batch(cfg.style_abs_path, batch_id)
    if not rows:
        raise MigrationError("找不到迁移批次")
    states = {s["key"]: s for s in read_states(cfg.memory_db_abs_path)}
    items = _current_style_items(cfg.style_abs_path)
    report = []
    for row in rows:
        status = row["status"]
        item = {
            "item_no": row["item_no"], "key": row["source_key"], "status": status,
            "target_id": row["target_id"], "ok": True, "reason": "",
        }
        if status == "candidate":
            item["ok"] = True
            item["reason"] = "candidate_keep_old_state"
        elif status in {"imported", "verified", "reused", "cleanup_pending", "cleaned", "restored"}:
            habit = items.get(int(row["target_id"])) if row["target_id"] is not None else None
            if (
                habit is None or habit["status"] != "active"
                or int(habit["revision"]) != int(row["target_revision"])
            ):
                item["ok"], item["reason"] = False, "habit_missing_or_changed"
            state = states.get(row["source_key"])
            if state is None:
                item["ok"], item["reason"] = False, "state_missing"
            elif status in {"imported", "verified", "reused"}:
                fp = state_fingerprint(
                    state["key"], state["value"], state["created_at"], state["updated_at"], state["active"]
                )
                if fp != row["source_fingerprint"]:
                    item["ok"], item["reason"] = False, "state_changed_after_preview"
            elif status in {"cleanup_pending", "cleaned"} and row["source_after_fingerprint"]:
                if value_fingerprint(state["value"], state["active"]) != row["source_after_fingerprint"]:
                    item["ok"], item["reason"] = False, "state_changed_after_cleanup"
        report.append(item)
    return {"batch_id": batch_id, "ok": all(x["ok"] for x in report), "items": report}


def _expected_cleanup(row: dict[str, Any], state: dict[str, Any]) -> tuple[str, int, str]:
    ranges = [
        (int(r["start"]), int(r["end"])) for r in json.loads(row["ranges"] or "[]")
    ]
    residual = remove_ranges(state["value"], ranges)
    active = 1 if residual.strip() else 0
    value = residual if active else state["value"]
    return value, active, value_fingerprint(value, active)


def cleanup_batch(cfg: Any, batch_id: str) -> dict[str, Any]:
    rows = _load_batch(cfg.style_abs_path, batch_id)
    if not rows:
        raise MigrationError("找不到迁移批次")
    states = {s["key"]: s for s in read_states(cfg.memory_db_abs_path)}
    style_items = _current_style_items(cfg.style_abs_path)
    # 先整体核验，任一冲突不开始清理。
    eligible = []
    for row in rows:
        status = row["status"]
        if status == "candidate":
            continue
        if status == "restored":
            continue
        habit = style_items.get(int(row["target_id"])) if row["target_id"] is not None else None
        if (
            status in {"imported", "verified", "reused"}
            and (habit is None or habit["status"] != "active"
                 or int(habit["revision"]) != int(row["target_revision"]))
        ):
            raise MigrationConflict(f"条目 {row['item_no']} 的习惯已变化，保留旧状态")
        state = states.get(row["source_key"])
        if state is None:
            raise MigrationConflict(f"找不到状态 {row['source_key']}")
        if status in {"cleanup_pending", "cleaned"}:
            if row["source_after_fingerprint"] and value_fingerprint(state["value"], state["active"]) == row["source_after_fingerprint"]:
                # 已清理或上次提交后未及标记；不重复按原范围删除。
                continue
            raise MigrationConflict(f"批次 {batch_id} 的状态已被其他操作修改")
        if status not in {"imported", "verified", "reused"}:
            raise MigrationConflict(f"条目 {row['item_no']} 状态不允许清理：{status}")
        fp = state_fingerprint(
            state["key"], state["value"], state["created_at"], state["updated_at"], state["active"]
        )
        if fp != row["source_fingerprint"]:
            raise MigrationConflict(f"条目 {row['item_no']} 的旧状态在预览后已变化")
        eligible.append(row)
    if not eligible:
        # 补记已提交但未完成标记的 cleanup_pending。
        pending_done = [
            r for r in rows
            if r["status"] == "cleanup_pending"
            and states.get(r["source_key"]) is not None
            and r["source_after_fingerprint"]
            and value_fingerprint(states[r["source_key"]]["value"], states[r["source_key"]]["active"])
            == r["source_after_fingerprint"]
        ]
        if pending_done:
            from .store import StyleStore
            with closing(StyleStore(cfg.style_abs_path, cfg.dialogue_abs_path, account=cfg.napcat.user_qq_id)) as store:
                with store._transaction(True):
                    for row in pending_done:
                        store.db.execute(
                            "UPDATE preference_migrations SET status='cleaned',updated=? WHERE batch_id=? AND item_no=?",
                            (time.time(), batch_id, row["item_no"]),
                        )
        return {"batch_id": batch_id, "cleaned": 0, "items": []}
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in eligible:
        groups[row["source_key"]].append(row)
    planned = {}
    for key, group in groups.items():
        state = states[key]
        ranges = []
        for row in group:
            ranges.extend((int(r["start"]), int(r["end"])) for r in json.loads(row["ranges"] or "[]"))
        residual = remove_ranges(state["value"], ranges)
        active = 1 if residual.strip() else 0
        value_after = residual if active else state["value"]
        fp_after = value_fingerprint(value_after, active)
        planned[key] = (state, value_after, active, fp_after, group)
    from .store import StyleStore
    with closing(StyleStore(cfg.style_abs_path, cfg.dialogue_abs_path, account=cfg.napcat.user_qq_id)) as store:
        with store._transaction(True):
            for key, (_state, _value, _active, fp_after, group) in planned.items():
                for row in group:
                    store.db.execute(
                        """UPDATE preference_migrations SET status='cleanup_pending',
                           source_after_fingerprint=?,updated=?,error=NULL
                           WHERE batch_id=? AND item_no=?""",
                        (fp_after, time.time(), batch_id, row["item_no"]),
                    )
        changed = []
        try:
            with closing(sqlite3.connect(cfg.memory_db_abs_path, timeout=5)) as mem:
                mem.execute("PRAGMA foreign_keys=ON")
                mem.execute("BEGIN IMMEDIATE")
                for key, (state, value_after, active, fp_after, group) in planned.items():
                    if active == 0:
                        cur = mem.execute(
                            """UPDATE states SET active=0,updated_at=?
                               WHERE key=? AND value=? AND created_at=? AND updated_at=? AND active=1""",
                            (time.time(), key, state["value"], state["created_at"], state["updated_at"]),
                        )
                    else:
                        cur = mem.execute(
                            """UPDATE states SET value=?,updated_at=?
                               WHERE key=? AND value=? AND created_at=? AND updated_at=? AND active=1""",
                            (value_after, time.time(), key, state["value"], state["created_at"],
                             state["updated_at"]),
                        )
                    if cur.rowcount != 1:
                        raise MigrationConflict(f"状态 {key} 在写入时发生变化")
                    changed.append({"key": key, "before": state["value"], "after": value_after,
                                    "active_before": state["active"], "active_after": active})
                mem.commit()
        except BaseException:
            pass
        else:
            with store._transaction(True) as m:
                for row in eligible:
                    store.db.execute(
                        """UPDATE preference_migrations SET status='cleaned',updated=?,error=NULL
                           WHERE batch_id=? AND item_no=?""",
                        (time.time(), batch_id, row["item_no"]),
                    )
            return {"batch_id": batch_id, "cleaned": len(changed), "items": changed}
    # 写入失败：恢复可清理状态并保留旧状态。
    with store._transaction(True):
        for row in eligible:
            if row["status"] in {"imported", "verified", "reused"}:
                store.db.execute(
                    """UPDATE preference_migrations SET status=?,updated=?,error=?
                       WHERE batch_id=? AND item_no=?""",
                    (row["status"], time.time(), "cleanup_write_failed", batch_id, row["item_no"]),
                )
    raise MigrationConflict("清理写入失败，已保留原状态")


def resume_batch(cfg: Any, batch_id: str) -> dict[str, Any]:
    rows = _load_batch(cfg.style_abs_path, batch_id)
    if not rows:
        raise MigrationError("找不到迁移批次")
    states = {s["key"]: s for s in read_states(cfg.memory_db_abs_path)}
    pending = [r for r in rows if r["status"] == "cleanup_pending"]
    done = []
    if pending:
        from .store import StyleStore
        remaining = []
        for row in pending:
            state = states.get(row["source_key"])
            if state is None:
                raise MigrationConflict("状态缺失")
            if row["source_after_fingerprint"] and value_fingerprint(state["value"], state["active"]) == row["source_after_fingerprint"]:
                done.append(row)
            else:
                remaining.append(row)
        with closing(StyleStore(cfg.style_abs_path, cfg.dialogue_abs_path, account=cfg.napcat.user_qq_id)) as store:
            with store._transaction(True):
                for row in done:
                    store.db.execute(
                        "UPDATE preference_migrations SET status='cleaned',updated=? WHERE batch_id=? AND item_no=?",
                        (time.time(), batch_id, row["item_no"]),
                    )
        if remaining:
            raise MigrationConflict("存在未完成的清理尝试，请先核验或重做预览")
    report = verify_batch(cfg, batch_id)
    return {"batch_id": batch_id, "resumed": len(done), "verify": report}


def restore_backup(cfg: Any, backup_dir: Path) -> dict[str, Any]:
    manifest_path = backup_dir / "manifest.json"
    batch_path = backup_dir / "batch.json"
    if not manifest_path.is_file() or not batch_path.is_file():
        raise MigrationError("备份目录缺少清单或批次信息")
    manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    batch = json.loads(batch_path.read_text(encoding="utf8"))
    batch_id = batch["batch_id"]
    for name, meta in manifest.get("files", {}).items():
        path = backup_dir / name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != meta.get("sha256"):
            raise MigrationConflict(f"备份文件校验失败：{name}")
    rows = _load_batch(cfg.style_abs_path, batch_id)
    if not rows:
        raise MigrationError("找不到对应迁移批次")
    backup_memory = backup_dir / "memory.db"
    states_backup = {s["key"]: s for s in read_states(backup_memory)}
    states_now = {s["key"]: s for s in read_states(cfg.memory_db_abs_path)}
    restore_plan = []
    for row in rows:
        if row["status"] in {"candidate", "restored"}:
            continue
        if row["status"] not in {
            "imported", "verified", "reused", "cleanup_pending", "cleaned"
        }:
            continue
        state = states_now.get(row["source_key"])
        backup_state = states_backup.get(row["source_key"])
        if state is None or backup_state is None:
            raise MigrationConflict("当前状态或备份状态缺失")
        backup_fp = state_fingerprint(
            backup_state["key"], backup_state["value"], backup_state["created_at"],
            backup_state["updated_at"], backup_state["active"],
        )
        current_fp = state_fingerprint(
            state["key"], state["value"], state["created_at"], state["updated_at"], state["active"]
        )
        allowed = {backup_fp}
        if row["source_after_fingerprint"]:
            allowed.add(value_fingerprint(state["value"], state["active"]))
            if value_fingerprint(state["value"], state["active"]) == row["source_after_fingerprint"]:
                allowed.add(current_fp)
        if row["status"] in {"imported", "verified", "reused"} and current_fp == backup_fp:
            allowed.add(current_fp)
        # 对混合行事务只更新 value/updated_at，按清理后的值和备份值判定。
        if row["source_after_fingerprint"] and value_fingerprint(state["value"], state["active"]) == row["source_after_fingerprint"]:
            restore_plan.append((row, backup_state))
        elif current_fp == backup_fp:
            continue
        else:
            raise MigrationConflict(f"状态 {row['source_key']} 有后续写入，拒绝整库覆盖")
    restored = 0
    with closing(sqlite3.connect(cfg.memory_db_abs_path, timeout=5)) as mem:
        mem.execute("BEGIN IMMEDIATE")
        try:
            for row, backup_state in restore_plan:
                state = states_now[row["source_key"]]
                cur = mem.execute(
                    """UPDATE states SET value=?,created_at=?,updated_at=?,active=?
                       WHERE key=? AND value=? AND active=?""",
                    (
                        backup_state["value"], backup_state["created_at"], backup_state["updated_at"],
                        backup_state["active"], row["source_key"], state["value"], state["active"],
                    ),
                )
                if cur.rowcount != 1:
                    raise MigrationConflict("恢复写入时状态已变化")
                restored += 1
            mem.commit()
        except BaseException:
            mem.rollback()
            raise
    from .store import StyleStore
    with closing(StyleStore(cfg.style_abs_path, cfg.dialogue_abs_path, account=cfg.napcat.user_qq_id)) as store:
        with store._transaction(True):
            for row in rows:
                if row["status"] not in {"candidate"}:
                    store.db.execute(
                        "UPDATE preference_migrations SET status='restored',restored=1,updated=? WHERE batch_id=? AND item_no=?",
                        (time.time(), batch_id, row["item_no"]),
                    )
    return {"batch_id": batch_id, "restored": restored, "backup_dir": str(backup_dir)}
