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

"""Validate stage-decision outputs and apply promote / demote rules."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta

from .stance_schema import (
    CONFIDENCES,
    DEFAULT_STAGE,
    STAGE_RANK,
    DayRecord,
    StageObservation,
    StanceState,
    normalize_stage,
)

TEACHER_EVIDENCE_MARKERS = ("老师：", "老师:")


@dataclass(frozen=True)
class ApplyResult:
    state: StanceState
    changed_stage: bool
    reason: str = ""


def parse_observation(raw: object) -> tuple[StageObservation | None, str]:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, "empty_response"
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return None, "invalid_json"
    if not isinstance(raw, dict):
        return None, "not_object"
    stage = str(raw.get("target_stage") or "").strip()
    confidence = str(raw.get("confidence") or "").strip().lower()
    if stage not in STAGE_RANK:
        return None, "bad_stage"
    if confidence not in CONFIDENCES:
        return None, "bad_confidence"
    evidence = [
        str(item).strip()
        for item in (raw.get("evidence") or [])
        if str(item or "").strip()
    ]
    if not evidence:
        return None, "empty_evidence"
    rationale = str(raw.get("rationale") or "").strip()
    return (
        StageObservation(
            target_stage=stage,
            confidence=confidence,
            evidence=evidence,
            rationale=rationale,
        ),
        "",
    )


def validate_observation(
    obs: StageObservation,
    *,
    day_text: str,
    committed_stage: str,
) -> str:
    """Return empty string when valid, otherwise a short reason."""
    current = normalize_stage(committed_stage)
    if obs.target_stage == current:
        return ""
    if not _has_teacher_evidence(obs.evidence):
        return "missing_teacher_evidence"
    return ""


def apply_day(
    state: StanceState,
    *,
    day: date,
    kind: str,
    observation: StageObservation | None = None,
    reason: str = "",
    promote_days: int = 3,
    demote_days: int = 30,
    retain_days: int = 60,
) -> ApplyResult:
    """Record one calendar day and maybe update the committed stage."""
    date_key = day.isoformat()
    if any(item.date == date_key for item in state.days):
        return ApplyResult(state=state, changed_stage=False, reason="already")

    next_state = StanceState(
        committed_stage=normalize_stage(state.committed_stage),
        days=list(state.days),
    )
    changed_stage = False
    out_reason = reason

    if kind == "empty":
        next_state.days.append(
            DayRecord(date=date_key, kind="empty", reason=reason or "no_dialogue")
        )
        next_state.days = _trim_days(next_state.days, retain_days)
        return ApplyResult(state=next_state, changed_stage=False, reason="empty")

    if kind == "invalid" or observation is None:
        next_state.days.append(
            DayRecord(date=date_key, kind="invalid", reason=reason or "invalid")
        )
        next_state.days = _trim_days(next_state.days, retain_days)
        return ApplyResult(
            state=next_state,
            changed_stage=False,
            reason=reason or "invalid",
        )

    record = DayRecord(
        date=date_key,
        kind="observation",
        target_stage=observation.target_stage,
        confidence=observation.confidence,
        evidence=list(observation.evidence),
        rationale=observation.rationale,
    )
    next_state.days.append(record)

    streak = _trailing_same_stage(next_state.days, observation.target_stage)
    current_rank = STAGE_RANK[normalize_stage(next_state.committed_stage)]
    target_rank = STAGE_RANK[observation.target_stage]
    if (
        target_rank > current_rank
        and streak >= promote_days
        and observation.confidence == "high"
    ):
        next_state.committed_stage = observation.target_stage
        changed_stage = True
        out_reason = "promote"
    elif (
        target_rank < current_rank
        and streak >= demote_days
        and observation.confidence == "high"
    ):
        next_state.committed_stage = observation.target_stage
        changed_stage = True
        out_reason = "demote"

    next_state.days = _trim_days(next_state.days, retain_days)
    return ApplyResult(
        state=next_state,
        changed_stage=changed_stage,
        reason=out_reason,
    )


def history_for_prompt(state: StanceState, *, history_days: int = 14) -> list[DayRecord]:
    """Recent days for the stage-decision LLM window (observations only)."""
    items = [item for item in state.days if item.kind == "observation"]
    return items[-max(1, history_days) :]


def _trailing_same_stage(days: list[DayRecord], stage: str) -> int:
    """Count adjacent calendar observation days ending today with the same stage."""
    if not days:
        return 0
    ordered = sorted(days, key=lambda item: item.date)
    streak = 0
    expected = date.fromisoformat(ordered[-1].date)
    for item in reversed(ordered):
        if item.kind != "observation":
            break
        if item.target_stage != stage:
            break
        current = date.fromisoformat(item.date)
        if current != expected:
            break
        streak += 1
        expected = current - timedelta(days=1)
    return streak


def _has_teacher_evidence(evidence: list[str]) -> bool:
    return any(
        any(marker in snippet for marker in TEACHER_EVIDENCE_MARKERS)
        for snippet in evidence
    )


def _trim_days(days: list[DayRecord], retain_days: int) -> list[DayRecord]:
    if retain_days <= 0:
        return days
    return days[-retain_days:]


def committed_defaults() -> StanceState:
    return StanceState(committed_stage=DEFAULT_STAGE)


def stage_rank(stage: str) -> int:
    return STAGE_RANK[normalize_stage(stage)]
