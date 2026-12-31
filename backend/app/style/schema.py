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

"""发布、证据和明确反馈任务契约。库中每个版本引用不可变的有序修订集合。"""

from __future__ import annotations

from dataclasses import dataclass, field

from .inject import render


@dataclass(frozen=True)
class EvidenceRef:
    db_id: str
    seq: int
    revision: int
    message_id: str = ""
    opposing: bool = False
    observation_id: str = ""


@dataclass(frozen=True)
class Change:
    op: str
    target_id: int | None = None
    content: str = ""
    source: str = "manual"
    status: str = "active"
    evidence: tuple[EvidenceRef, ...] = ()
    merged_ids: tuple[int, ...] = ()
    # 有原文依据的修订默认按可还原原文处理，保留概括须由维护者明确确认。
    summary: bool = False


@dataclass(frozen=True)
class ChangeSet:
    base_version: int
    generation: int
    reason: str
    changes: tuple[Change, ...]
    automatic: bool = False
    synthetic: bool = False
    operation_id: str = ""
    # 本次决定真实覆盖到的老师来源上界；None 保留人工维护的整库检查语义。
    decision_high: int | None = None


@dataclass(frozen=True)
class StyleSnapshot:
    version: int = 0
    guard: str = ""
    contents: tuple[str, ...] = field(default=(), repr=False)
    block: str = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "block", render(self.contents))


EMPTY = StyleSnapshot()
APPLICATION_ID = 0x41525354
VERSION = 2

V1_SCHEMA = f"""
PRAGMA application_id={APPLICATION_ID};
PRAGMA user_version=1;
CREATE TABLE style_meta(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), db_id TEXT NOT NULL, teacher_id TEXT NOT NULL,
    head INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 1,
    invalidation INTEGER NOT NULL DEFAULT 0, change_id INTEGER NOT NULL,
    reset_after_seq INTEGER NOT NULL DEFAULT 0, reset_at REAL, paused INTEGER NOT NULL DEFAULT 0,
    verified_high INTEGER NOT NULL
);
CREATE TABLE publications(
    version INTEGER PRIMARY KEY AUTOINCREMENT, parent INTEGER NOT NULL, restored_from INTEGER,
    created REAL NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL, high INTEGER NOT NULL,
    operation_id TEXT UNIQUE, count INTEGER NOT NULL
);
CREATE TABLE habits(id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL NOT NULL);
CREATE TABLE habit_revisions(
    habit_id INTEGER REFERENCES habits, revision INTEGER, modified REAL NOT NULL,
    content TEXT, source TEXT NOT NULL CHECK(source IN ('manual','explicit','inferred')),
    status TEXT NOT NULL CHECK(status IN ('candidate','active','disabled')),
    synthetic INTEGER NOT NULL, summary INTEGER NOT NULL, invalid TEXT,
    PRIMARY KEY(habit_id,revision)
);
CREATE TABLE publication_items(
    version INTEGER REFERENCES publications, habit_id INTEGER, revision INTEGER NOT NULL,
    PRIMARY KEY(version,habit_id), FOREIGN KEY(habit_id,revision) REFERENCES habit_revisions
);
CREATE TABLE evidence_refs(
    habit_id INTEGER, revision INTEGER, seq INTEGER NOT NULL, source_revision INTEGER NOT NULL,
    message_id TEXT NOT NULL, opposing INTEGER NOT NULL, observation_id TEXT NOT NULL,
    invalid TEXT, PRIMARY KEY(habit_id,revision,seq,source_revision,message_id),
    FOREIGN KEY(habit_id,revision) REFERENCES habit_revisions
);
CREATE INDEX evidence_source ON evidence_refs(seq,source_revision);
CREATE TABLE habit_merges(old_id INTEGER PRIMARY KEY REFERENCES habits, target_id INTEGER REFERENCES habits,
    version INTEGER REFERENCES publications);
CREATE TABLE decisions(version INTEGER REFERENCES publications,habit_id INTEGER REFERENCES habits,
    through_seq INTEGER NOT NULL, PRIMARY KEY(version,habit_id));
"""

V2_STATEMENTS = (
    """CREATE TABLE feedback_progress(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        live_after_seq INTEGER, discovered_seq INTEGER NOT NULL DEFAULT 0,
        completed_seq INTEGER NOT NULL DEFAULT 0, backfill_before_seq INTEGER,
        disabled_from_seq INTEGER, disabled_until_seq INTEGER,
        disabled_open INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL
    )""",
    """CREATE TABLE feedback_jobs(
        id INTEGER PRIMARY KEY AUTOINCREMENT, generation INTEGER NOT NULL, kind TEXT NOT NULL,
        state TEXT NOT NULL, seqs TEXT NOT NULL, base_version INTEGER NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
        claimed REAL, created REAL NOT NULL, updated REAL NOT NULL, error TEXT,
        outcome TEXT, result_version INTEGER, review_habit INTEGER, review_revision INTEGER,
        dedupe TEXT NOT NULL UNIQUE
    )""",
    """CREATE TABLE feedback_inputs(
        generation INTEGER NOT NULL, seq INTEGER NOT NULL, source_revision INTEGER NOT NULL,
        epoch INTEGER NOT NULL, job_id INTEGER, state TEXT NOT NULL, reason TEXT,
        discovered_at REAL NOT NULL, completed_at REAL,
        PRIMARY KEY(generation,seq,source_revision)
    )""",
    "CREATE INDEX feedback_inputs_lookup ON feedback_inputs(generation,state,seq)",
    """CREATE TABLE feedback_sources(
        generation INTEGER NOT NULL, seq INTEGER NOT NULL, source_revision INTEGER NOT NULL,
        part_index INTEGER NOT NULL, role TEXT NOT NULL, message_id TEXT NOT NULL,
        PRIMARY KEY(generation,seq,source_revision,part_index)
    )""",
    """CREATE TABLE feedback_links(
        job_id INTEGER NOT NULL, habit_id INTEGER NOT NULL, revision INTEGER NOT NULL,
        generation INTEGER NOT NULL, seq INTEGER NOT NULL, source_revision INTEGER NOT NULL,
        part_index INTEGER NOT NULL, purpose TEXT NOT NULL, start_offset INTEGER NOT NULL,
        end_offset INTEGER NOT NULL, invalid TEXT,
        PRIMARY KEY(job_id,habit_id,revision,seq,source_revision,part_index,purpose,start_offset)
    )""",
    "CREATE INDEX feedback_links_source ON feedback_links(seq,source_revision)",
    """CREATE TABLE feedback_decisions(
        generation INTEGER NOT NULL, habit_id INTEGER NOT NULL, version INTEGER NOT NULL,
        through_seq INTEGER NOT NULL, op TEXT NOT NULL, source_seqs TEXT NOT NULL,
        superseded_by TEXT NOT NULL, PRIMARY KEY(generation,habit_id,version)
    )""",
    """CREATE TABLE feedback_candidates(
        id INTEGER PRIMARY KEY AUTOINCREMENT, generation INTEGER NOT NULL, job_id INTEGER NOT NULL,
        kind TEXT NOT NULL, use_summary TEXT NOT NULL, evidence TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'candidate', habit_id INTEGER, created REAL NOT NULL
    )""",
    """CREATE TABLE preference_migrations(
        batch_id TEXT NOT NULL, item_no INTEGER NOT NULL, preview_id TEXT NOT NULL,
        generation INTEGER NOT NULL, status TEXT NOT NULL, source_key TEXT NOT NULL,
        source_fingerprint TEXT NOT NULL, target_id INTEGER, target_revision INTEGER,
        version INTEGER, ranges TEXT NOT NULL DEFAULT '[]', source_before TEXT NOT NULL DEFAULT '{}',
        source_after_fingerprint TEXT, backup_dir TEXT, created REAL NOT NULL,
        updated REAL NOT NULL, restored INTEGER NOT NULL DEFAULT 0, error TEXT,
        PRIMARY KEY(batch_id,item_no)
    )""",
)

V2_SCHEMA = (
    V1_SCHEMA.replace("PRAGMA user_version=1;", f"PRAGMA user_version={VERSION};")
    + "".join(statement + ";\n" for statement in V2_STATEMENTS)
)
SCHEMA = V2_SCHEMA
