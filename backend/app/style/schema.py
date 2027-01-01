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

"""发布、证据和长期学习任务契约。

Style 库同时保存已经发布的习惯、明确反馈队列，以及第四阶段的历史范围、
观察、归纳和复核进度。原始对话仍然只保存在 dialogue.db 中；这里所有对话
引用都必须带库代次和原始行修订号。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .inject import ANCHOR_HEADER, anchor_line, render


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
    # 长期查源确认属明确要求时，记录本条变更所用的最新明确依据，而非整批上界。
    explicit_seq: int | None = None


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


@dataclass(frozen=True)
class AnchorExample:
    scene: str = field(repr=False)
    utterance: str = field(repr=False)
    origin: str
    line: str = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "line", anchor_line(self.scene, self.utterance))


@dataclass(frozen=True)
class AnchorSnapshot:
    version: int = 0
    guard: str = ""
    examples: tuple[AnchorExample, ...] = field(default=(), repr=False)
    block: str = field(init=False, repr=False)

    def __post_init__(self):
        rows = [example.line for example in self.examples]
        object.__setattr__(self, "block", "\n".join([ANCHOR_HEADER, *rows]) if rows else "")


@dataclass(frozen=True)
class PlannerSnapshot:
    habits: StyleSnapshot = EMPTY
    anchors: AnchorSnapshot = AnchorSnapshot()
    stage_epoch: int | None = None

    @property
    def guard(self) -> str:
        if self.anchors.guard and self.stage_epoch is not None:
            return f"{self.anchors.guard}:{self.stage_epoch}"
        return self.anchors.guard or self.habits.guard


APPLICATION_ID = 0x41525354
VERSION = 6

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

# 旧版 DDL 必须保持字面版本号，升级校验不能随着当前 VERSION 变化。
V2_SCHEMA = (
    V1_SCHEMA.replace("PRAGMA user_version=1;", "PRAGMA user_version=2;")
    + "".join(statement + ";\n" for statement in V2_STATEMENTS)
)

# 第四阶段的长期学习进度。原文和模型响应不落入这些表；payload 只保存
# 经校验的结构化摘要和本地引用，真正需要的文本按引用重新读取。
V3_STATEMENTS = (
    """CREATE TABLE learning_scope(
        generation INTEGER PRIMARY KEY,
        db_id TEXT NOT NULL,
        teacher_id TEXT NOT NULL,
        created REAL NOT NULL,
        started_at REAL NOT NULL,
        started_high INTEGER NOT NULL,
        started_change INTEGER NOT NULL,
        live_after_seq INTEGER NOT NULL,
        reset_after_seq INTEGER NOT NULL,
        backfill_enabled INTEGER NOT NULL,
        backfill_state TEXT NOT NULL,
        backfill_before_seq INTEGER,
        scope_version INTEGER NOT NULL DEFAULT 1,
        updated REAL NOT NULL
    )""",
    """CREATE TABLE learning_exclusions(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        generation INTEGER NOT NULL REFERENCES learning_scope(generation),
        after_seq INTEGER NOT NULL,
        through_seq INTEGER,
        reason TEXT NOT NULL,
        opened REAL NOT NULL,
        closed REAL,
        UNIQUE(generation,after_seq,through_seq,reason)
    )""",
    """CREATE TABLE learning_progress(
        generation INTEGER NOT NULL REFERENCES learning_scope(generation),
        stream TEXT NOT NULL,
        discovered_seq INTEGER NOT NULL DEFAULT 0,
        completed_seq INTEGER NOT NULL DEFAULT 0,
        target_high INTEGER NOT NULL DEFAULT 0,
        oldest_gap REAL,
        last_success_period TEXT,
        state TEXT NOT NULL DEFAULT 'ready',
        updated REAL NOT NULL,
        PRIMARY KEY(generation,stream)
    )""",
    """CREATE TABLE learning_runs(
        id TEXT PRIMARY KEY,
        generation INTEGER NOT NULL REFERENCES learning_scope(generation),
        kind TEXT NOT NULL,
        period_key TEXT NOT NULL,
        edition INTEGER NOT NULL DEFAULT 1,
        window_start REAL,
        window_end REAL,
        high INTEGER NOT NULL,
        change_id INTEGER NOT NULL,
        input_version INTEGER NOT NULL DEFAULT 1,
        prompt_version TEXT NOT NULL,
        random_seed INTEGER,
        state TEXT NOT NULL,
        cursor TEXT NOT NULL DEFAULT '',
        coverage TEXT NOT NULL DEFAULT '{}',
        result_version INTEGER,
        error TEXT,
        created REAL NOT NULL,
        updated REAL NOT NULL,
        UNIQUE(generation,kind,period_key,edition)
    )""",
    """CREATE INDEX learning_runs_due ON learning_runs(generation,state,kind,period_key)""",
    """CREATE TABLE learning_jobs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES learning_runs(id),
        generation INTEGER NOT NULL,
        kind TEXT NOT NULL,
        state TEXT NOT NULL,
        step INTEGER NOT NULL DEFAULT 0,
        payload TEXT NOT NULL DEFAULT '{}',
        dedupe TEXT NOT NULL UNIQUE,
        attempts INTEGER NOT NULL DEFAULT 0,
        claimed REAL,
        next_attempt REAL NOT NULL DEFAULT 0,
        error TEXT,
        result TEXT NOT NULL DEFAULT '{}',
        created REAL NOT NULL,
        updated REAL NOT NULL
    )""",
    """CREATE INDEX learning_jobs_ready ON learning_jobs(generation,state,next_attempt,id)""",
    """CREATE TABLE learning_segments(
        id TEXT PRIMARY KEY,
        generation INTEGER NOT NULL,
        stream TEXT NOT NULL,
        run_id TEXT REFERENCES learning_runs(id),
        epoch INTEGER NOT NULL,
        start_seq INTEGER NOT NULL,
        end_seq INTEGER NOT NULL,
        day_start TEXT,
        day_end TEXT,
        state TEXT NOT NULL,
        overlap INTEGER NOT NULL DEFAULT 0,
        payload TEXT NOT NULL DEFAULT '{}',
        created REAL NOT NULL,
        updated REAL NOT NULL,
        UNIQUE(generation,stream,epoch,start_seq,end_seq)
    )""",
    """CREATE INDEX learning_segments_range ON learning_segments(generation,stream,start_seq,end_seq)""",
    """CREATE TABLE learning_inputs(
        generation INTEGER NOT NULL,
        stream TEXT NOT NULL,
        seq INTEGER NOT NULL,
        source_revision INTEGER NOT NULL,
        epoch INTEGER NOT NULL,
        segment_id TEXT,
        job_id INTEGER REFERENCES learning_jobs(id),
        state TEXT NOT NULL,
        reason TEXT,
        discovered_at REAL NOT NULL,
        completed_at REAL,
        PRIMARY KEY(generation,stream,seq,source_revision)
    )""",
    """CREATE INDEX learning_inputs_state ON learning_inputs(generation,stream,state,seq)""",
    """CREATE TABLE observations(
        id TEXT PRIMARY KEY,
        generation INTEGER NOT NULL,
        run_id TEXT,
        segment_id TEXT REFERENCES learning_segments(id),
        status TEXT NOT NULL,
        payload TEXT NOT NULL,
        created REAL NOT NULL,
        invalid TEXT
    )""",
    """CREATE INDEX observations_segment ON observations(generation,segment_id,status)""",
    """CREATE TABLE learning_findings(
        id TEXT PRIMARY KEY,
        generation INTEGER NOT NULL,
        run_id TEXT,
        origin TEXT NOT NULL,
        status TEXT NOT NULL,
        payload TEXT NOT NULL,
        created REAL NOT NULL,
        invalid TEXT
    )""",
    """CREATE TABLE learning_refs(
        id TEXT PRIMARY KEY,
        generation INTEGER NOT NULL,
        object_type TEXT NOT NULL,
        object_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        source_revision INTEGER NOT NULL,
        part_index INTEGER NOT NULL,
        purpose TEXT NOT NULL,
        for_seq INTEGER,
        start_offset INTEGER NOT NULL DEFAULT 0,
        end_offset INTEGER NOT NULL DEFAULT 0,
        invalid TEXT,
        UNIQUE(generation,object_type,object_id,seq,source_revision,part_index,purpose,start_offset)
    )""",
    """CREATE INDEX learning_refs_source ON learning_refs(generation,seq,source_revision,part_index)""",
    """CREATE TABLE learning_decisions(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        generation INTEGER NOT NULL,
        habit_id INTEGER,
        revision INTEGER,
        run_id TEXT,
        authority TEXT NOT NULL,
        op TEXT NOT NULL,
        through_seq INTEGER NOT NULL,
        reason_code TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}',
        created REAL NOT NULL
    )""",
    """CREATE INDEX learning_decisions_habit ON learning_decisions(generation,habit_id,revision)""",
    """CREATE TABLE learning_reviews(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        generation INTEGER NOT NULL,
        run_id TEXT,
        habit_id INTEGER NOT NULL,
        revision INTEGER NOT NULL,
        result TEXT NOT NULL,
        refs TEXT NOT NULL DEFAULT '[]',
        reason TEXT NOT NULL DEFAULT '',
        created REAL NOT NULL,
        UNIQUE(generation,run_id,habit_id,revision)
    )""",
    """CREATE TABLE cleanup_pending(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        generation INTEGER NOT NULL,
        object_type TEXT NOT NULL,
        object_id TEXT NOT NULL,
        state TEXT NOT NULL,
        reason TEXT NOT NULL,
        created REAL NOT NULL,
        updated REAL NOT NULL,
        UNIQUE(generation,object_type,object_id)
    )""",
)

V3_SCHEMA = (
    V2_SCHEMA.replace("PRAGMA user_version=2;", "PRAGMA user_version=3;")
    + "".join(statement + ";\n" for statement in V3_STATEMENTS)
)

# 分段从属于一次周期运行。不同日期的空页，以及滑动窗口里的重复抽样，
# 都可能覆盖同一段 seq；它们不能共用不同运行的分段、任务和观察。
_V3_SEGMENTS = next(statement for statement in V3_STATEMENTS
                    if statement.startswith("CREATE TABLE learning_segments("))
_SEGMENTS = _V3_SEGMENTS.replace('CREATE TABLE learning_segments(', 'CREATE TABLE "learning_segments"(').replace(
    'UNIQUE(generation,stream,epoch,start_seq,end_seq)',
    'UNIQUE(generation,stream,run_id,epoch,start_seq,end_seq)',
)
V4_SCHEMA = V3_SCHEMA.replace("PRAGMA user_version=3;", "PRAGMA user_version=4;").replace(
    _V3_SEGMENTS, _SEGMENTS,
)
V4_STATEMENTS = (
    _SEGMENTS.replace('CREATE TABLE "learning_segments"(', 'CREATE TABLE learning_segments_new('),
    "INSERT INTO learning_segments_new SELECT * FROM learning_segments",
    "DROP TABLE learning_segments",
    "ALTER TABLE learning_segments_new RENAME TO learning_segments",
    "CREATE INDEX learning_segments_range ON learning_segments(generation,stream,start_seq,end_seq)",
)

# v5 的数据迁移修复旧发布的删除依赖以及已经失效的正文，不改变表结构。
V5_SCHEMA = V4_SCHEMA.replace("PRAGMA user_version=4;", "PRAGMA user_version=5;")
V6_STATEMENTS = (
    "CREATE INDEX feedback_candidates_anchor ON feedback_candidates(generation,kind,status,id)",
    """CREATE TABLE anchor_meta(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), db_id TEXT NOT NULL, teacher_id TEXT NOT NULL,
        catalog_id TEXT NOT NULL, usage TEXT NOT NULL DEFAULT 'unused' CHECK(usage IN ('unused','seeded','used')),
        first_at REAL, first_stage TEXT, seed_count INTEGER, seed_version INTEGER,
        head INTEGER NOT NULL DEFAULT 0, serial INTEGER NOT NULL DEFAULT 0,
        clear_after_seq INTEGER NOT NULL DEFAULT 0, owner_from TEXT
    )""",
    """CREATE TABLE anchors(id INTEGER PRIMARY KEY AUTOINCREMENT, generation INTEGER NOT NULL, created REAL NOT NULL)""",
    """CREATE TABLE anchor_revisions(
        anchor_id INTEGER REFERENCES anchors, revision INTEGER, scene TEXT, utterance TEXT,
        origin TEXT NOT NULL, form TEXT NOT NULL, source_stage TEXT, stages TEXT NOT NULL,
        invalid TEXT, created REAL NOT NULL, PRIMARY KEY(anchor_id,revision)
    )""",
    """CREATE TABLE anchor_publications(
        version INTEGER PRIMARY KEY AUTOINCREMENT, parent INTEGER NOT NULL, restored_from INTEGER,
        generation INTEGER NOT NULL, habit_version INTEGER NOT NULL, through_seq INTEGER NOT NULL,
        operation_id TEXT UNIQUE, actor TEXT NOT NULL, reason TEXT NOT NULL, count INTEGER NOT NULL, created REAL NOT NULL
    )""",
    """CREATE TABLE anchor_items(
        version INTEGER REFERENCES anchor_publications, anchor_id INTEGER, revision INTEGER NOT NULL,
        position INTEGER NOT NULL, stages TEXT NOT NULL, checked_habit_version INTEGER,
        PRIMARY KEY(version,anchor_id), UNIQUE(version,position),
        FOREIGN KEY(anchor_id,revision) REFERENCES anchor_revisions
    )""",
    """CREATE TABLE anchor_refs(
        anchor_id INTEGER, revision INTEGER, seq INTEGER NOT NULL, source_revision INTEGER NOT NULL,
        part_index INTEGER NOT NULL, message_id TEXT NOT NULL, start_offset INTEGER NOT NULL,
        end_offset INTEGER NOT NULL, purpose TEXT NOT NULL, for_seq INTEGER NOT NULL,
        PRIMARY KEY(anchor_id,revision,seq,source_revision,part_index,purpose,start_offset,for_seq),
        FOREIGN KEY(anchor_id,revision) REFERENCES anchor_revisions
    )""",
    "CREATE INDEX anchor_refs_source ON anchor_refs(seq,source_revision)",
    """CREATE TABLE anchor_habit_refs(
        anchor_id INTEGER, revision INTEGER, habit_id INTEGER, habit_revision INTEGER, habit_version INTEGER NOT NULL,
        PRIMARY KEY(anchor_id,revision,habit_id,habit_revision),
        FOREIGN KEY(anchor_id,revision) REFERENCES anchor_revisions
    )""",
    """CREATE TABLE anchor_parents(
        anchor_id INTEGER, revision INTEGER, parent_id INTEGER, parent_revision INTEGER,
        PRIMARY KEY(anchor_id,revision,parent_id,parent_revision),
        FOREIGN KEY(anchor_id,revision) REFERENCES anchor_revisions,
        FOREIGN KEY(parent_id,parent_revision) REFERENCES anchor_revisions
    )""",
    "CREATE INDEX anchor_parents_source ON anchor_parents(parent_id,parent_revision)",
    """CREATE TABLE anchor_decisions(
        id INTEGER PRIMARY KEY AUTOINCREMENT, generation INTEGER NOT NULL, version INTEGER NOT NULL,
        anchor_id INTEGER, revision INTEGER, through_seq INTEGER NOT NULL, authority TEXT NOT NULL, op TEXT NOT NULL,
        utterance_key TEXT
    )""",
    """CREATE TABLE anchor_jobs(
        id INTEGER PRIMARY KEY AUTOINCREMENT, generation INTEGER NOT NULL, kind TEXT NOT NULL,
        source TEXT NOT NULL, priority INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0, claim TEXT, error TEXT,
        result_version INTEGER, UNIQUE(generation,kind,source)
    )""",
    "CREATE INDEX anchor_jobs_due ON anchor_jobs(generation,state,priority,due,id)",
)
SCHEMA = V5_SCHEMA.replace("PRAGMA user_version=5;", f"PRAGMA user_version={VERSION};") + "".join(
    statement + ";\n" for statement in V6_STATEMENTS
)
