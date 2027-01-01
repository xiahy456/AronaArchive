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
from typing import Any, Callable

from .client import STYLE_EXTRACT_MAX_TOKENS, StyleClient
from .feedback import (
    ProposalError,
    locate_quote,
    proposal_for_verify,
    raw_rows,
    validate_match,
    validate_proposal,
    validate_reuse,
    validate_split,
    validate_verify,
)
from .inject import validate_content
from .prompts import (
    MATCH_SYSTEM,
    MIGRATION_REUSE_SYSTEM,
    SPLIT_SYSTEM,
    feedback_system,
    feedback_user,
    match_user,
    reuse_user,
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
    def __init__(self, message: str, *, status: str = "", reason: str = ""):
        super().__init__(message)
        self.status = status
        self.reason = reason


SOFT_REMOTE_RESULT_STATUSES = {
    "validation_failed",
    "invalid_business_json",
    "invalid_business_object",
    "truncated",
    "empty_response",
    "filtered",
}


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


def _read_dialogue(db: sqlite3.Connection, *, high: int, cursor: int, limit: int):
    entries = [
        dict(row)
        for row in db.execute(
            """SELECT * FROM dialogue_entries WHERE seq>? AND seq<=? AND kind='speech'
               AND role IN ('user','assistant') ORDER BY seq LIMIT ?""",
            (cursor, high, int(limit)),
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
        raise RemoteError(
            f"Style 调用未得到可用结果：{result.status.value}",
            status=result.status.value, reason=result.reason or "",
        )
    return result.value


def _is_soft_remote_failure(exc: RemoteError) -> bool:
    return exc.status in SOFT_REMOTE_RESULT_STATUSES


def remove_ranges(value: str, ranges: list[tuple[int, int]]) -> str:
    """删除已核验区间，只合并删除边界处产生的相邻分隔符，不改写其他原文。"""
    ordered = sorted((int(a), int(b)) for a, b in ranges)
    last = 0
    for start, end in ordered:
        if start < last or start < 0 or end > len(value) or end <= start:
            raise MigrationConflict("清理片段范围重叠或越界")
        last = end
    if not ordered:
        return value
    sep = "，,、；; "

    def append_after_delete(out: list[str], chunk: str) -> None:
        if not out:
            while chunk and chunk[0] in sep:
                chunk = chunk[1:]
        while out and chunk and out[-1] in sep and chunk[0] in sep:
            previous, current = out[-1], chunk[0]
            if previous == current:
                chunk = chunk[1:]
            elif current == "，" and previous in ",、；; ":
                out[-1] = "，"
                chunk = chunk[1:]
            elif previous == "，" and current in ",、；; ":
                chunk = chunk[1:]
            else:
                break
        out.extend(chunk)

    out: list[str] = []
    previous = 0
    for index, (start, end) in enumerate(ordered):
        chunk = value[previous:start]
        if index == 0:
            out.extend(chunk)
        else:
            append_after_delete(out, chunk)
        previous = end
    append_after_delete(out, value[previous:])
    if ordered[-1][1] == len(value):
        while out and out[-1] in sep:
            out.pop()
    if ordered[0][0] == 0:
        while out and out[0] in sep:
            out.pop(0)
    return "".join(out)


def _item_digest(item: dict[str, Any]) -> dict[str, Any]:
    return {
        k: item.get(k)
        for k in (
            "state_key", "source_fingerprint", "fragment", "kind", "target_id",
            "target_revision", "content", "evidence", "verify_summary", "reason",
        )
    }


def _source_digest(
    *, snapshot: dict[str, Any], states: list[dict[str, Any]], keys: list[str], from_seq: int, high: int,
    dialogue_state: dict[str, Any],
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
            "keys": keys,
            "from_seq": int(from_seq),
            "high": int(high),
            "dialogue": dialogue_state,
            "states": chosen,
        },
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _data_digest(*, snapshot: dict[str, Any], source_digest: str) -> str:
    raw = json.dumps(
        {
            "source_digest": source_digest,
            "head": snapshot["head"],
            "generation": snapshot["generation"],
        },
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _preview_id(source_digest: str, data_digest: str, items: list[dict[str, Any]]) -> str:
    raw = json.dumps(
        [source_digest, data_digest, [_item_digest(x) for x in items]],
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
    progress: Callable[[str], None] | None = None,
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
        dialogue_state = {
            "entries": int(db.execute("SELECT count(*) FROM dialogue_entries").fetchone()[0]),
            "changes": int(db.execute("SELECT coalesce(max(change_id),0) FROM dialogue_changes").fetchone()[0]),
        }
        source_digest = _source_digest(
            snapshot=snapshot, states=selected, keys=list(keys or []), from_seq=from_seq, high=high,
            dialogue_state=dialogue_state,
        )
        data_digest = _data_digest(snapshot=snapshot, source_digest=source_digest)
        style_version = {"head": int(snapshot["head"]), "generation": int(snapshot["generation"])}
        if not allow_remote:
            return {
                "preview_id": "",
                "source_digest": source_digest,
                "data_digest": data_digest,
                "style_version": style_version,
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
            keys=list(keys or []), source_digest=source_digest, data_digest=data_digest,
            style_version=style_version, client=client,
            paths={"style": str(style_path), "dialogue": str(dialogue_path), "memory": str(memory_path)},
            progress=progress,
        )


def _read_style_db_id(style_path: Path) -> str:
    with _open_readonly(style_path, category="Style") as db:
        row = db.execute("SELECT db_id FROM style_meta WHERE singleton=1").fetchone()
        return str(row[0]) if row else ""


def _valid_preview_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 20
        and all(ch in "0123456789abcdef" for ch in value)
    )


def preview_store_dir(style_path: Path) -> Path:
    return style_path.parent / "style-migration-previews"


def preview_store_path(style_path: Path, preview_id: str) -> Path:
    if not _valid_preview_id(preview_id):
        raise MigrationConflict("预览号格式无效")
    return preview_store_dir(style_path) / f"{preview_id}.json"


def save_preview_record(style_path: Path, preview: dict[str, Any]) -> Path:
    """保存已核验的远端预览，导入时消费同一份内容，避免重新调用随机模型。"""
    preview_id = preview.get("preview_id")
    source_digest = preview.get("source_digest")
    data_digest = preview.get("data_digest")
    items = preview.get("items")
    style_version = preview.get("style_version")
    if (
        preview.get("remote") is not True
        or not _valid_preview_id(preview_id)
        or not isinstance(source_digest, str)
        or not isinstance(data_digest, str)
        or not isinstance(items, list)
        or not isinstance(style_version, dict)
    ):
        raise MigrationError("只能保存完整的远端预览结果")
    if _preview_id(source_digest, data_digest, items) != preview_id:
        raise MigrationError("预览结果校验失败")
    directory = preview_store_dir(style_path)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        directory.chmod(0o700)
    except OSError:
        pass
    target = preview_store_path(style_path, preview_id)
    temporary = directory / f".{preview_id}.{uuid.uuid4().hex}.tmp"
    temporary.write_text(json.dumps(preview, ensure_ascii=False, indent=2), encoding="utf8")
    try:
        temporary.chmod(0o600)
        temporary.replace(target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return target


def _load_preview_record(style_path: Path, preview_id: str) -> dict[str, Any]:
    path = preview_store_path(style_path, preview_id)
    if not path.is_file():
        raise MigrationConflict(f"找不到预览记录 {preview_id}，请重新运行 preview --allow-remote")
    try:
        preview = json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError) as exc:
        raise MigrationConflict("预览记录无法读取或已损坏，请重新预览") from exc
    if (
        not isinstance(preview, dict)
        or preview.get("remote") is not True
        or preview.get("preview_id") != preview_id
        or not isinstance(preview.get("source_digest"), str)
        or not isinstance(preview.get("data_digest"), str)
        or not isinstance(preview.get("items"), list)
        or not isinstance(preview.get("scope"), dict)
        or not isinstance(preview.get("paths"), dict)
        or not isinstance(preview.get("style_version"), dict)
        or _preview_id(preview["source_digest"], preview["data_digest"], preview["items"]) != preview_id
    ):
        raise MigrationConflict("预览记录校验失败，请重新运行 preview --allow-remote")
    return preview


def _resumable_import_batch(
    *, style_path: Path, preview_id: str, original_version: dict[str, Any], current_version: dict[str, Any],
) -> bool:
    batch_id = f"mig-{preview_id}"
    backup_dir = style_path.parent / "style-migration-backups" / batch_id
    if not _backup_matches(backup_dir, batch_id, preview_id):
        return False
    if int(current_version.get("generation", -1)) != int(original_version.get("generation", -2)):
        return False
    original_head = int(original_version.get("head", 0))
    current_head = int(current_version.get("head", 0))
    if current_head <= original_head:
        return False
    with _open_readonly(style_path, category="Style") as db:
        rows = db.execute(
            "SELECT version,operation_id FROM publications WHERE version>? AND version<=? ORDER BY version",
            (original_head, current_head),
        ).fetchall()
    if len(rows) != current_head - original_head:
        return False
    prefix = f"mig:{batch_id}:"
    return all(str(row["operation_id"] or "").startswith(prefix) for row in rows)


async def load_preview_for_import(
    *,
    style_path: Path,
    dialogue_path: Path,
    memory_path: Path,
    keys: list[str] | None,
    from_seq: int,
    preview_id: str,
) -> dict[str, Any]:
    preview = _load_preview_record(style_path, preview_id)
    local = await build_preview(
        style_path=style_path,
        dialogue_path=dialogue_path,
        memory_path=memory_path,
        keys=list(keys or []),
        from_seq=max(0, int(from_seq)),
        allow_remote=False,
    )
    if local["scope"] != preview.get("scope") or local["paths"] != preview.get("paths"):
        raise MigrationConflict("范围或路径与预览时不一致，请按预览选项重新执行或重新预览")
    if local["source_digest"] != preview["source_digest"]:
        raise MigrationConflict("对话、旧状态或范围在预览后已变化，请重新运行 preview --allow-remote")
    if local["data_digest"] == preview["data_digest"]:
        return preview
    if _resumable_import_batch(
        style_path=style_path,
        preview_id=preview_id,
        original_version=preview["style_version"],
        current_version=local["style_version"],
    ):
        return preview
    raise MigrationConflict("Style 版本在预览后已变化，请重新运行 preview --allow-remote")


async def _remote_preview(
    *, db: sqlite3.Connection, snapshot: dict[str, Any], selected: list[dict[str, Any]], high: int,
    from_seq: int, keys: list[str], source_digest: str, data_digest: str,
    style_version: dict[str, int], client: StyleClient, paths: dict[str, str],
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    def report(message: str) -> None:
        if progress is not None:
            progress(message)

    items: list[dict[str, Any]] = []
    batch_tag = f"mig{int(time.time())}"
    # 拆分所有选中状态，然后共用一次逐页扫描，避免片段数放大对话请求。
    fragments: list[dict[str, Any]] = []
    for state in selected:
        key, value = state["key"], state["value"]
        fingerprint = state_fingerprint(key, value, state["created_at"], state["updated_at"], state["active"])
        report(f"正在拆分状态 {key} ...")
        split = await _call(
            client, task="preference_split", system=SPLIT_SYSTEM, user=split_user(key, value),
            max_tokens=STYLE_EXTRACT_MAX_TOKENS,
            validate=lambda parsed: validate_split(parsed, value), batch=batch_tag,
        )
        for fragment in validate_split(split, value):
            quote = fragment["quote"]
            start = value.index(quote)
            fragments.append(
                {
                    "state": state,
                    "fingerprint": fingerprint,
                    "fragment": fragment,
                    "start": start,
                    "end": start + len(quote),
                    "matches": [],
                }
            )
    if fragments:
        match_fragments = [
            {"quote": item["fragment"]["quote"], "meaning": item["fragment"]["meaning"]}
            for item in fragments
        ]
        start_seq = max(0, int(from_seq))
        total_rows = int(
            db.execute(
                "SELECT count(*) FROM dialogue_entries WHERE seq>? AND seq<=? AND kind='speech' "
                "AND role IN ('user','assistant')",
                (start_seq - 1, high),
            ).fetchone()[0]
        )
        total_pages = max(1, (total_rows + 119) // 120)
        report(f"准备核对 {len(fragments)} 个片段，预计扫描 {total_pages} 页对话。")
        cursor = start_seq - 1
        page_no = 0
        while cursor < high:
            page = _read_dialogue(db, high=high, cursor=cursor, limit=120)
            if not page:
                break
            page_no += 1
            cursor = int(page[-1]["seq"])
            teacher = [
                {"seq": int(r["seq"]), "revision": int(r["revision"])}
                for r in page if r["role"] == "user"
            ]
            if not teacher:
                continue
            report(f"正在核对对话第 {page_no}/{total_pages} 页（seq 至 {cursor}）...")
            material = _material_from_rows(rows=page, targets=teacher, snapshot=snapshot)
            parsed = await _call(
                client, task="preference_match", system=MATCH_SYSTEM,
                user=match_user(
                    fragments=match_fragments, page_targets=teacher, messages=material["messages"]
                ),
                max_tokens=STYLE_EXTRACT_MAX_TOKENS,
                validate=lambda raw, mat=material, count=len(fragments): validate_match(
                    raw, mat, fragment_count=count
                ),
                batch=batch_tag,
            )
            for match in validate_match(parsed, material, fragment_count=len(fragments)):
                fragments[int(match["fragment_index"])]["matches"].append(match)

    active_habits = [
        habit for habit in snapshot["items"]
        if habit["status"] == "active" and habit["content"]
    ]
    for fragment_index, entry in enumerate(fragments):
        state = entry["state"]
        key, value = state["key"], state["value"]
        fragment = entry["fragment"]
        quote = fragment["quote"]
        start, end = entry["start"], entry["end"]
        matches = entry["matches"]
        authorized_evidence = [
            {
                "seq": int(match["seq"]), "revision": int(match["revision"]),
                "part": match["part"], "quote": match["quote"],
                "message_id": match.get("message_id", ""),
                "kind": match["relation"], "for_seq": None,
            }
            for match in matches
            if match.get("fragment_index") == fragment_index
            and match.get("relation") in {"support", "narrow"}
        ]
        # 把命中的老师来源与必要上下文带进最终校验。
        target_seqs = sorted({
            int(m["seq"]) for m in matches
            if m["relation"] in {"support", "narrow", "correct", "cancel"}
        })
        base_item = {
            "state_key": key,
            "source_fingerprint": entry["fingerprint"],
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
        report(f"正在核验片段：{quote}")
        # 每次只判断已有生效习惯中是否有唯一等价条目，不再逐个条目重复请求。
        existing = None
        if active_habits:
            try:
                parsed = await _call(
                    client, task="preference_reuse", system=MIGRATION_REUSE_SYSTEM,
                    user=reuse_user(
                        fragment={"quote": quote, "meaning": fragment["meaning"]},
                        habits=active_habits, decisions=snapshot["decisions"],
                    ),
                    max_tokens=1024,
                    validate=lambda raw: validate_reuse(raw, active_habits),
                    batch=batch_tag,
                )
                target_id = validate_reuse(parsed, active_habits)
            except RemoteError as exc:
                if not _is_soft_remote_failure(exc):
                    raise
                # 接管判断的模型结果不可用时仍走提议与独立核验，避免整次预览中止。
                target_id = None
            if target_id is not None:
                existing = next(habit for habit in active_habits if int(habit["id"]) == target_id)
        if existing is not None:
            if not authorized_evidence:
                items.append({
                    **base_item, "kind": "candidate", "reason": "no_authorized_evidence",
                    "content": "", "evidence": [], "verify_summary": False,
                })
                continue
            items.append({
                **base_item,
                "kind": "reuse",
                "target_id": existing["id"],
                "target_revision": existing["revision"],
                "content": existing["content"],
                "evidence": authorized_evidence,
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
                max_tokens=STYLE_EXTRACT_MAX_TOKENS,
                validate=lambda raw, mat=material: validate_proposal(
                    raw, mat, allow_change=True, allow_candidates=True
                ),
                batch=batch_tag,
            )
            # 迁移不保存 anchor/unresolved 候选；模型偶尔附带合法候选时忽略，不因此中止整次预览。
            resolved = validate_proposal(proposed, material, allow_candidates=True)
            if len(resolved["changes"]) != 1 or resolved["changes"][0]["op"] != "add":
                raise ProposalError("migration_change")
            change = resolved["changes"][0]
            content = validate_content(change["content"])
            proposal_payload = {**proposal_for_verify(resolved), "candidates": []}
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
        except RemoteError as exc:
            if not _is_soft_remote_failure(exc):
                raise
            items.append({
                **base_item, "kind": "candidate", "reason": exc.status or "unverified",
                "content": "", "evidence": [], "verify_summary": False,
            })
    preview_id = _preview_id(source_digest, data_digest, items)
    return {
        "preview_id": preview_id,
        "source_digest": source_digest,
        "data_digest": data_digest,
        "style_version": style_version,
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


def _backup_matches(backup_dir: Path, batch_id: str, preview_id: str) -> bool:
    manifest_path = backup_dir / "manifest.json"
    batch_path = backup_dir / "batch.json"
    if not manifest_path.is_file() or not batch_path.is_file():
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf8"))
        batch = json.loads(batch_path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return False
    if not isinstance(manifest, dict) or not isinstance(batch, dict):
        return False
    if batch.get("batch_id") != batch_id or batch.get("preview_id") != preview_id:
        return False
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != {"style.db", "memory.db"}:
        return False
    for name, meta in files.items():
        path = backup_dir / name
        if not isinstance(meta, dict) or not path.is_file():
            return False
        data = path.read_bytes()
        if meta.get("size") != len(data) or meta.get("sha256") != hashlib.sha256(data).hexdigest():
            return False
    return True


def _ensure_import_backup(*, style_path: Path, memory_path: Path, batch_id: str, preview_id: str) -> Path:
    root = style_path.parent / "style-migration-backups"
    backup_dir = root / batch_id
    if backup_dir.exists():
        if not _backup_matches(backup_dir, batch_id, preview_id):
            raise MigrationConflict("该预览对应的迁移备份目录不完整或已损坏，请检查后再导入")
        return backup_dir
    root.mkdir(parents=True, exist_ok=True)
    temporary = root / f".{batch_id}.{uuid.uuid4().hex}.tmp"
    try:
        _backup_databases(style_path=style_path, memory_path=memory_path, backup_dir=temporary)
        (temporary / "batch.json").write_text(
            json.dumps(
                {"batch_id": batch_id, "preview_id": preview_id, "created": time.time()},
                ensure_ascii=False, indent=2,
            ),
            encoding="utf8",
        )
        temporary.replace(backup_dir)
    except BaseException:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
        raise
    return backup_dir


def _migration_evidence_ok(cfg: Any, row: dict[str, Any]) -> tuple[bool, str]:
    """重新核对迁移引用仍存在且来源变更号未推进。"""
    try:
        meta = json.loads(row.get("source_before") or "{}")
    except (TypeError, ValueError):
        return False, "migration_metadata_invalid"
    evidence = meta.get("migration_evidence") if isinstance(meta, dict) else None
    if not isinstance(evidence, list) or not evidence:
        return False, "missing_authorized_evidence"
    expected_change = meta.get("dialogue_change_id")
    if type(expected_change) is not int:
        return False, "missing_source_change"
    dialogue_path = cfg.dialogue_abs_path
    with _open_readonly(dialogue_path, category="对话") as db:
        current = int(db.execute(
            "SELECT coalesce(max(change_id),0) FROM dialogue_changes"
        ).fetchone()[0])
        if expected_change != current:
            return False, "source_change_moved"
        for ref in evidence:
            if not isinstance(ref, dict):
                return False, "evidence_invalid"
            seq, revision, part = ref.get("seq"), ref.get("revision"), ref.get("part")
            if type(seq) is not int or type(revision) is not int or not (
                part is None or type(part) is int
            ):
                return False, "evidence_invalid"
            found = db.execute(
                """SELECT role,kind FROM dialogue_entries
                   WHERE seq=? AND revision=? AND role='user' AND kind='speech'""",
                (seq, revision),
            ).fetchone()
            if found is None:
                return False, "evidence_missing"
            if part is not None:
                piece = db.execute(
                    "SELECT message_id FROM dialogue_qq_parts WHERE entry_seq=? AND part_index=?",
                    (seq, part),
                ).fetchone()
                if piece is None or (
                    ref.get("message_id") and piece["message_id"] != ref["message_id"]
                ):
                    return False, "evidence_segment_missing"
    return True, ""


def apply_import(cfg: Any, preview: dict[str, Any]) -> dict[str, Any]:
    preview_id = preview.get("preview_id")
    if not preview.get("remote", False) or not _valid_preview_id(preview_id):
        raise MigrationError("导入需要先完成 --allow-remote 完整预览")
    style_path, memory_path = cfg.style_abs_path, cfg.memory_db_abs_path
    if not style_path.is_file():
        raise MigrationError("Style 库不存在")
    batch_id = f"mig-{preview_id}"
    backup_dir = _ensure_import_backup(
        style_path=style_path, memory_path=memory_path, batch_id=batch_id, preview_id=preview_id,
    )
    from .store import Conflict, StyleStore
    from .schema import Change, ChangeSet, EvidenceRef

    results = []
    with closing(StyleStore(style_path, cfg.dialogue_abs_path, account=cfg.napcat.user_qq_id)) as store:
        store.reconcile()
        scope_from_seq = max(0, int((preview.get("scope") or {}).get("from_seq", 0)))
        existing_rows = {
            int(row["item_no"]): dict(row)
            for row in store.db.execute(
                "SELECT * FROM preference_migrations WHERE batch_id=? ORDER BY item_no", (batch_id,)
            )
        }
        items = preview.get("items") or []
        for no, item in enumerate(items):
            previous = existing_rows.get(no)
            if previous is not None:
                results.append({
                    "item_no": no, "status": previous["status"],
                    "target_id": previous["target_id"], "error": previous["error"],
                })
                continue
            kind = item["kind"]
            frag = item["fragment"]
            ranges = json.dumps([{"start": int(frag["start"]), "end": int(frag["end"])}])
            target_id = item.get("target_id")
            target_revision = item.get("target_revision")
            version = None
            status = "candidate"
            error = None
            saved_evidence: list[dict[str, Any]] = []
            source_change_id = None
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
                        saved_evidence = list(item.get("evidence", []))
                        source_change_id = int(m["change_id"])
                        through = max(e.seq for e in refs)
                        change = Change(
                            "add", content=item["content"], source="explicit", status="active",
                            evidence=refs, summary=False, explicit_seq=through,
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
                        saved_evidence = list(item.get("evidence") or [])
                        source_change_id = int(m["change_id"])
                        if not saved_evidence:
                            raise Conflict("复用缺少授权来源")
                        if any(int(e["seq"]) < scope_from_seq for e in saved_evidence):
                            raise Conflict("复用来源超出授权范围")
                        for e in saved_evidence:
                            part = -1 if e.get("part") is None else int(e["part"])
                            store._check_source_position(m, int(e["seq"]), int(e["revision"]), part)
                            source = store.history.execute(
                                """SELECT role,kind FROM dialogue_entries
                                   WHERE seq=? AND revision=?""",
                                (int(e["seq"]), int(e["revision"])),
                            ).fetchone()
                            if source is None or source["role"] != "user" or source["kind"] != "speech":
                                raise Conflict("复用来源不是有效老师发言")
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
                    saved_evidence, source_change_id = [], None
            metadata = {
                "state": item.get("state_before", {}),
                "migration_evidence": saved_evidence,
                "dialogue_change_id": source_change_id,
                "scope_from_seq": scope_from_seq,
            }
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
                        json.dumps(metadata, ensure_ascii=False), None,
                        str(backup_dir), time.time(), time.time(), error,
                    ),
                )
            results.append({"item_no": no, "status": status, "target_id": target_id, "error": error})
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
            if item["ok"] and status in {
                "imported", "verified", "reused", "cleanup_pending", "cleaned", "restored"
            }:
                try:
                    metadata = json.loads(row.get("source_before") or "{}")
                except (TypeError, ValueError):
                    metadata = {}
                if status == "reused" or (
                    isinstance(metadata, dict) and "migration_evidence" in metadata
                ):
                    valid, reason = _migration_evidence_ok(cfg, row)
                    if not valid:
                        item["ok"], item["reason"] = False, reason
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
        try:
            metadata = json.loads(row.get("source_before") or "{}")
        except (TypeError, ValueError):
            metadata = {}
        if status == "reused" or (
            isinstance(metadata, dict) and "migration_evidence" in metadata
        ):
            valid, reason = _migration_evidence_ok(cfg, row)
            if not valid:
                raise MigrationConflict(
                    f"条目 {row['item_no']} 的授权来源已失效或变更（{reason}），保留旧状态"
                )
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
    restore_plan: dict[str, dict[str, Any]] = {}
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
            restore_plan[row["source_key"]] = backup_state
        elif current_fp == backup_fp:
            continue
        else:
            raise MigrationConflict(f"状态 {row['source_key']} 有后续写入，拒绝整库覆盖")
    restored = 0
    with closing(sqlite3.connect(cfg.memory_db_abs_path, timeout=5)) as mem:
        mem.execute("BEGIN IMMEDIATE")
        try:
            for key, backup_state in restore_plan.items():
                state = states_now[key]
                cur = mem.execute(
                    """UPDATE states SET value=?,created_at=?,updated_at=?,active=?
                       WHERE key=? AND value=? AND active=?""",
                    (
                        backup_state["value"], backup_state["created_at"], backup_state["updated_at"],
                        backup_state["active"], key, state["value"], state["active"],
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
