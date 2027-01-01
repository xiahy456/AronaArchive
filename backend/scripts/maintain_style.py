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

"""在本机维护习惯。写命令默认仅预览，初始化和重置需要停服。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import ExitStack, closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if os.name == "nt" and (ROOT / "python/Library/bin").is_dir():
    _dll = os.add_dll_directory(str(ROOT / "python/Library/bin"))

import sqlite3
from app.config import load_config
from app.dialogue_lifecycle import exclusive, require_stopped
from app.logging_utils import configure_logging
from app.style.inject import validate_content
from app.style.schema import Change, ChangeSet, EvidenceRef
from app.style.store import StyleStore


def display(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    jobs = sub.add_parser("jobs")
    jobs.add_argument("--failed", action="store_true")
    retry = sub.add_parser("retry")
    retry.add_argument("id", type=int)
    retry.add_argument("--apply", action="store_true")
    sub.add_parser("list").add_argument("--all", action="store_true")
    show = sub.add_parser("show")
    show.add_argument("id", type=int)
    show.add_argument("--evidence", action="store_true")
    diff = sub.add_parser("diff")
    diff.add_argument("versions", type=int, nargs=2)
    anchors = sub.add_parser("anchors").add_subparsers(dest="anchor_command", required=True)
    anchors.add_parser("list", help="首次读取空列表也会记录为已使用").add_argument("--all", action="store_true")
    show_anchor = anchors.add_parser("show")
    show_anchor.add_argument("id", type=int)
    show_anchor.add_argument("--evidence", action="store_true")
    anchors.add_parser("diff").add_argument("versions", type=int, nargs=2)
    anchors.add_parser("jobs").add_argument("--failed", action="store_true")
    for op in ("add", "edit", "disable", "delete", "clear", "restore", "retry"):
        cmd = anchors.add_parser(op)
        cmd.add_argument("--apply", action="store_true")
        if op not in {"add", "clear"}:
            cmd.add_argument("id", type=int)
        if op != "retry":
            cmd.add_argument("--base-version", required=True, type=int)
        if op in {"edit", "disable", "delete"}:
            cmd.add_argument("--revision", required=True, type=int)
        if op in {"add", "edit"}:
            cmd.add_argument("--file", required=True)
        elif op != "retry":
            cmd.add_argument("--reason", required=True)
    for op in ("init", "add", "edit", "merge", "disable", "restore", "pause", "resume", "reset"):
        cmd = sub.add_parser(op)
        cmd.add_argument("--apply", action="store_true")
        if op in {"add", "edit", "merge", "disable", "restore"}:
            if op != "add":
                cmd.add_argument("id", type=int, help="恢复时为发布号，其他命令为习惯 ID")
            cmd.add_argument("--base-version", required=True, type=int)
            if op in {"add", "edit", "merge"}:
                cmd.add_argument("--file", required=True, help="UTF-8 JSON 文件，- 表示标准输入")
            else:
                cmd.add_argument("--reason")
    return parser.parse_args(argv)


def diff(store, before, after):
    a, b = store.list(before), store.list(after)
    display({k: [a.get(k), b.get(k)] for k in sorted(a.keys() | b.keys()) if a.get(k) != b.get(k)})


def maintain_anchors(store, args, m):
    from app.style.anchor_store import maintenance_reason, stage_list
    from app.style.inject import anchor_line

    anchors = store.anchors
    op = args.anchor_command
    if op == "list":
        if anchors.status()["usage"] == "unused":
            print("此读取将资料记为已使用，之后不会自动导入静态例句。")
        rows = anchors.listing()
        display(list(rows.values()) if not args.all else anchors.all_revisions())
        return 0
    if op == "show":
        display(anchors.show(args.id, args.evidence))
        return 0
    if op == "diff":
        before, after = args.versions
        left, right = anchors.listing(before), anchors.listing(after)
        display({key: [left.get(key), right.get(key)] for key in sorted(left.keys() | right.keys())
                 if left.get(key) != right.get(key)})
        return 0
    if op == "jobs":
        display(anchors.jobs(args.failed))
        return 0
    if op == "retry":
        if args.apply:
            anchors.retry(args.id)
        print("已重新排队" if args.apply else "仅预览，未重新排队")
        return 0
    status = anchors.status()
    if status["head"] != args.base_version:
        raise ValueError("锚定版本已变化，请重新预览")
    draft = None
    reason = getattr(args, "reason", None)
    if op in {"add", "edit"}:
        raw = json.loads(sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict) or raw.keys() != {"scene", "utterance", "stages", "reason"}:
            raise ValueError("锚定文件须含 scene、utterance、stages、reason")
        reason = raw.pop("reason")
        anchor_line(raw["scene"], raw["utterance"])
        if not stage_list(raw["stages"]):
            raise ValueError("至少指定一个适用关系")
        draft = raw
    reason = maintenance_reason(reason)
    display(dict(operation=op, base=args.base_version, target=getattr(args, "id", None),
                 revision=getattr(args, "revision", None), reason=reason, high=m["high"], draft=draft))
    if op == "restore":
        target = anchors.listing(args.id)
        display(dict(target_version=args.id, entries=list(target.values())))
    if not args.apply:
        print("仅预览，未应用操作")
        return 0
    if op in {"clear", "delete", "restore"}:
        confirmation = f"{op.upper()} ANCHORS {m['high']} {args.base_version}"
        if input(f"输入 {confirmation} 确认：").strip() != confirmation:
            return 1
    version = anchors.maintain(op, high=m["high"], base=args.base_version, target=getattr(args, "id", None),
                               revision=getattr(args, "revision", None), draft=draft,
                               expected_generation=m["generation"], expected_serial=status["serial"],
                               expected_habit_version=m["head"], reason=reason)
    print("锚定版本", version)
    if op in {"add", "edit"}:
        print("已保存待核，独立 Style API 核验通过后才注入。")
    return 0


def main(argv=None):
    args = arguments(argv)
    op = args.command
    try:
        cfg = load_config()
    except Exception:
        sys.exit("请检查后端配置")
    path, dialogue = cfg.style_abs_path, cfg.dialogue_abs_path
    print(
        f"Style：{path}，enabled={cfg.style.enabled}，backfill_enabled={cfg.style.backfill_enabled}，"
        f"thinking={cfg.style.thinking}，"
        f"api_ready={cfg.style.api_ready}，未就绪字段={cfg.style.missing}"
    )
    apply = getattr(args, "apply", False)
    if not path.exists() and op == "status":
        print("未找到 Style 库；首次使用请停服后运行 init --apply")
        return 0
    if op == "init" and not apply:
        if path.exists():
            print("Style 库已存在；init --apply 只核对绑定和结构，不覆盖资料")
        else:
            print(f"将为当前老师绑定对话库 {dialogue}，不导入任何习惯")
        return 0
    with ExitStack() as stack:
        if op in {"init", "reset"}:
            stack.enter_context(exclusive(dialogue))
            require_stopped(cfg)
        stack.enter_context(exclusive(path))
        if apply:
            configure_logging()
        if op == "init" and apply and path.exists():
            print("Style 库已存在，核对通过，不覆盖已有资料")
        store = stack.enter_context(
            closing(
                StyleStore(
                    path, dialogue, account=cfg.napcat.user_qq_id,
                    create=op == "init" and not path.exists(),
                )
            )
        )
        # 读取前处理撤回和删除，即使暂停发布也不允许查到已撤回的原文。
        store.reconcile()
        m = store.status()
        head = m["head"]
        print(f"库号={m['db_id']}，版本={head}，代次={m['generation']}，最高提交号={m['high']}")
        if op in {"status", "init"}:
            from app.style.anchor_store import AnchorConflict

            try:
                anchor_status = store.anchors.status()
            except AnchorConflict:
                anchor_status = {"error": "锚定恢复标记或资料无法核对"}
            display(dict(m, feedback=store.feedback_status(), learning=store.learning_status(), anchors=anchor_status))
        elif op == "anchors":
            return maintain_anchors(store, args, m)
        elif op == "jobs":
            display(store.learning_jobs(failed_only=args.failed))
        elif op == "retry":
            job = next((row for row in store.learning_jobs() if int(row["id"]) == args.id), None)
            if job is None:
                raise ValueError("找不到长期任务")
            display(job)
            if apply:
                display(store.retry_learning_job(args.id))
            else:
                print("仅预览，未重新排队")
        elif op == "list":
            display([r for r in store.list(head).values() if args.all or r["status"] == "active"])
        elif op == "show":
            row = store.list(head).get(args.id)
            if not row:
                raise ValueError("找不到该习惯")
            if args.evidence:
                row["evidence"] = store.evidence(args.id, row["revision"])
                row["feedback_links"] = store.feedback_links_for(args.id, row["revision"])
                row["learning_refs"] = store.learning_refs_for_habit(args.id, row["revision"])
                row["history"] = store.history_of(args.id)
            display(row)
        elif op == "diff":
            diff(store, *args.versions)
        elif op == "reset":
            anchor_status = store.anchors.status()
            print(
                f"将移除 {len(store.list())} 条习惯及 {anchor_status['count']} 条锚定的全部修订、依据和候选；"
                "保留首次使用标记、原始对话和 Memory V2。外部备份请另行处理。"
            )
            if apply:
                confirmation = f"RESET {m['db_id']} {m['high']}"
                if input(f"不可逆。输入 {confirmation} 确认：").strip() != confirmation:
                    return 1
                require_stopped(cfg)
                store.reset(m, anchor_serial=anchor_status["serial"])
                print("已重置")
        elif op in {"pause", "resume"}:
            print("暂停自动发布" if op == "pause" else "恢复自动发布")
            if apply:
                store.pause(op == "pause")
            if op == "resume":
                store.requeue_feedback_jobs()
                store.requeue_learning_jobs()
        elif op == "restore":
            diff(store, head, args.id)
            if apply:
                if (
                    input(f"确认已核对后续原文及明确纠正，输入 REVIEWED {m['high']}：").strip()
                    != f"REVIEWED {m['high']}"
                ):
                    return 1
                print(
                    "版本",
                    store.restore(
                        args.id,
                        base_version=args.base_version,
                        generation=m["generation"],
                        reviewed_high=m["high"],
                        reason=args.reason or input("恢复原因："),
                    ),
                )
        else:
            if op == "disable":
                change = Change(op, args.id)
                reason = args.reason or input("停用原因：")
            else:
                raw = json.loads(
                    sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8-sig")
                )
                if not isinstance(raw, dict) or raw.keys() - {
                    "content",
                    "reason",
                    "evidence",
                    "status",
                    "merged_ids",
                    "summary",
                }:
                    raise ValueError("请核对习惯文件字段")
                change = Change(
                    op,
                    getattr(args, "id", None),
                    validate_content(raw["content"]),
                    status=raw.get("status", "active"),
                    merged_ids=tuple(raw.get("merged_ids", [])),
                    summary=raw.get("summary", False),
                    evidence=tuple(EvidenceRef(**item) for item in raw.get("evidence", [])),
                )
                reason = raw["reason"]
            print("操作：", op, "目标：", change.target_id, "正文：", change.content, "原因：", reason)
            if apply:
                print("版本", store.publish(ChangeSet(args.base_version, m["generation"], reason, (change,))))
        if hasattr(args, "apply") and not apply:
            print("仅预览，未应用操作")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, sqlite3.Error, EOFError, KeyError, TypeError, AttributeError) as exc:
        sys.exit(f"操作停止：{exc}")
