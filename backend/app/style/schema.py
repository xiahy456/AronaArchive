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

"""发布与证据契约。库中每个版本引用不可变的有序修订集合。"""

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
VERSION = 1
SCHEMA = f"""
PRAGMA application_id={APPLICATION_ID};
PRAGMA user_version={VERSION};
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
