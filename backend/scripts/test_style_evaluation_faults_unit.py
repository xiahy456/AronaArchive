# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""进程退出、在途 SQLite 写入与跨文件恢复边界。"""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from style_evaluation.sandbox import copy_library, library_boundary, run_directory, write_json
from app.conversation import ConversationManager
from app.dialogue_store import check_integrity
from app.stance.overlay_loader import read_seed_anchors
from app.stance.stance_schema import STAGES
from app.style.anchor_store import AnchorConflict
from app.style.schema import Change, ChangeSet
from app.style.store import StyleStore

STAGE = STAGES[1]


def seed(path):
    with (closing(ConversationManager(persist_path=path / "dialogue.db")) as history,
          closing(StyleStore(path / "style.db", history.persist_path, create=True)) as store):
        history.append("s", "user", "用这份合成记录核对恢复边界。")
        store.publish(ChangeSet(0, 1, "演练原版", (Change("add", content="老师只想听现有进展。"),), synthetic=True))
        store.initialize_anchors(STAGE, read_seed_anchors)


def crash(path, point):
    with (closing(ConversationManager(persist_path=path / "dialogue.db")) as history,
          closing(StyleStore(path / "style.db", history.persist_path)) as store):
        if point == "anchor_owner":
            store._sync_anchor_owner = lambda: os._exit(29)
            store.anchors.maintain("clear", high=history.high_water, base=store.anchors.status()["head"])
        else:
            batch = ChangeSet(1, 1, "演练新版", (Change("add", content="老师主动请教时可以给具体办法。"),),
                              synthetic=True, operation_id="offline-failure-probe")
            hook = (lambda *_: os._exit(29)) if point == "habit_transaction" else None
            store.publish(batch, _hook=hook)
            os._exit(29)
    raise AssertionError("未触发崩溃演练")


def drill(root, point):
    profile = root / point
    base = root / "baseline"
    before = library_boundary(base)
    copy_library(base, profile)
    child = subprocess.run([sys.executable, "-B", __file__, str(profile), point], timeout=20, check=False)
    assert child.returncode == 29, child.returncode
    with (closing(ConversationManager(persist_path=profile / "dialogue.db")) as history,
          closing(StyleStore(profile / "style.db", history.persist_path)) as store):
        assert store.reconcile()
        with history._store.transaction() as db:
            check_integrity(db)
        check_integrity(store.db)
        assert history.high_water == before["high"]
        snap = store.snapshot()
        if point == "habit_transaction":
            assert snap.version == before["habit_head"] and len(snap.contents) == 1
        if point == "habit_committed":
            assert snap.version == before["habit_head"] + 1 and len(snap.contents) == 2
        if point == "anchor_owner":
            assert not store.planner_snapshot(STAGE).anchors.examples
            assert store.initialize_anchors(STAGE, read_seed_anchors) is None
            assert snap.version == before["habit_head"] and len(snap.contents) == 1
    after = library_boundary(profile)
    assert not after["owner_pending"] and after["owner_digest"] != ""
    assert after["db_id"] == before["db_id"]
    return {"fault": point, "before": before, "reopened": after, "outcome": "passed"}


def switched_database(root):
    profile = root / "different-dialogue"
    copy_library(root / "baseline", profile)
    with closing(ConversationManager(persist_path=profile / "foreign.db")) as foreign:
        foreign.append("s", "user", "另一册独立的合成资料。")
        try:
            StyleStore(profile / "style.db", foreign.persist_path)
        except ValueError:
            return {"fault": "unmatched_dialogue", "outcome": "refused"}
        raise AssertionError("更换对话库后仍接受原 Style 绑定")


def restore_pair(root):
    original = root / "baseline"
    restored = root / "restored"
    boundary = copy_library(original, restored)
    with (closing(ConversationManager(persist_path=restored / "dialogue.db")) as history,
          closing(StyleStore(restored / "style.db", history.persist_path)) as store):
        habit = store.snapshot()
        anchors = store.anchors.status()
        item = next(iter(store.anchors.listing().values()))
        disabled = store.anchors.maintain("disable", high=history.high_water, base=anchors["head"],
                                          target=item["anchor_id"], revision=item["revision"])
        try:
            store.anchors.maintain("restore", high=history.high_water, base=disabled,
                                  target=anchors["head"], reason="合成回放的恢复保护")
        except AnchorConflict:
            pass  # 该版本含后来明确停用的示例，不能借回退恢复。
        else:
            raise AssertionError("回退恢复了后来明确停用的示例")
        assert store.anchors.status()["head"] == disabled
        assert store.snapshot().contents == habit.contents and store.snapshot().version == habit.version
        assert store.anchors.status()["seed_version"] == anchors["seed_version"]
        history.append("s", "user", "恢复后新来的消息有自己的位置。")
        assert history.high_water == boundary["high"] + 1
    assert library_boundary(original) == boundary
    return {"fault": "paired_backup_and_anchor_restore_guard", "anchor_version": disabled, "outcome": "passed"}


def main():
    root = run_directory()
    if len(sys.argv) == 3:
        target = Path(sys.argv[1]).resolve()
        if target.parent != root or target.name != sys.argv[2]:
            raise ValueError("仅允许在当前子进程的故障夹具上执行")
        crash(target, sys.argv[2])
        return
    seed(root / "baseline")
    rows = [drill(root, point) for point in ("habit_transaction", "habit_committed", "anchor_owner")]
    rows.append(switched_database(root))
    rows.append(restore_pair(root))
    write_json(root / "crash-results.json", rows)
    write_json(root / "fault-matrix.json", {"executed": [row["fault"] for row in rows],
               "reference": ["01-dialogue-sqlite-offline.md", "04-long-term-learning-offline.md", "05-tone-anchors-offline.md"],
               "gaps": ["备份换入后只验证新输入位置；自然使用中的继续自动学习另列"]})
    print("真实子进程退出后重开库，双库完整性、owner 补同步与错误绑定拒绝通过")


if __name__ == "__main__":
    main()
