# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""核验学习归档，并从冻结的有效材料生成状态裁判输入。"""

from __future__ import annotations

import json

from style_eval_clock import recorded_time
from style_learning_paths import ensure_stage_path

from .cases import GROWTH_MODES, timelines
from .observe import section
from .replay import definition
from .sandbox import SCHEMA, Blocked, check_compatible, digest, file_digest, read_json, read_rows, source_directory, validate_checkpoint
from app.dialogue_store import read_entries, read_only
from app.style.inject import HEADER

LEARNING = "eval_style_evaluation"
COMPARE = "eval_style_checkpoint_compare"
JUDGE = "eval_style_evaluation_blind"
SCORING_FILE = "backend/scripts/style_evaluation/scoring.py"


def check_judgment_compatibility(generation, judgment):
    # 评阅用的是密封的已送达输出；只需同一数据契约、模型设置和评分规则。
    check_compatible(generation, judgment, source_set="data")
    if generation.get("prompt_digest"):
        matches = judgment.get("prompt_digest") == generation["prompt_digest"]
    else:
        expected = generation["files"].get(SCORING_FILE)
        matches = expected and judgment["files"].get(SCORING_FILE) == expected
    if not matches:
        raise Blocked("生成时冻结的评分规则已变化")


class LearningRuns:
    def __init__(self, run_ids, current, *, allow_probe=False, diagnostic=False):
        self.timelines = {}
        self.root_for = {}
        self.gaps = []
        self.expected = {}
        seen = set()
        producers = {}
        for run_id in run_ids:
            root = source_directory(run_id, LEARNING)
            try:
                manifest = read_json(root / "manifest.json")
            except FileNotFoundError:
                raise Blocked(f"学习批次 {run_id} 缺少清单") from None
            check_compatible(manifest, current, source_set="data" if allow_probe else "production")
            isolation_path = root / "isolation.json"
            isolation = (read_json(isolation_path)["unchanged"] if isolation_path.is_file()
                         else diagnostic and interrupted_isolation(root, manifest, current))
            if manifest["kind"] != "learning" or not isolation or not manifest["synthetic"]:
                raise Blocked(f"学习批次 {run_id} 不具备可验证的隔离记录")
            suite = manifest["suite"]
            if suite not in (("smoke",) if allow_probe else GROWTH_MODES):
                raise Blocked("学习来源须与本轮的正式或探针套件一致")
            check_compatible(producers.setdefault(suite, manifest), manifest, source_set="learning")
            if suite not in self.expected:
                self.expected[suite] = {item.id: digest(definition(item)) for item in timelines(suite)}
            for timeline in manifest["selected"]:
                key = suite, timeline
                if key in seen:
                    raise Blocked(f"重复的学习分片：{suite}/{timeline}")
                seen.add(key)
            rows = read_rows(root / "timelines.jsonl") if (root / "timelines.jsonl").is_file() else []
            if diagnostic:
                archived = {row["timeline"] for row in rows}
                for name in set(manifest["selected"]) - archived:
                    prefix = checkpoint_prefix(root / "timelines" / name)
                    if prefix is not None:
                        rows.append(prefix)
            for row in rows:
                key = suite, row["timeline"]
                if row["timeline"] not in manifest["selected"] or key in self.timelines:
                    raise ValueError("学习结果未登记或重复")
                timeline_root = root / "timelines" / row["timeline"]
                if digest(read_json(timeline_root / "timeline.json")) != self.expected[suite].get(row["timeline"]):
                    raise Blocked(f"归档夹具与当前登记不同：{suite}/{row['timeline']}")
                self.timelines[key] = row
                self.root_for[key] = timeline_root
            actual = {row["timeline"] for row in rows}
            self.gaps.extend(f"{suite}/{item}" for item in set(manifest["selected"]) - actual)
        for suite, required in self.expected.items():
            self.gaps.extend(f"{suite}/{item}" for item in required if (suite, item) not in seen)
        self.checked = {}

    def checkpoint(self, key, name):
        if key not in self.timelines or name not in self.timelines[key]["checkpoints"]:
            raise Blocked(f"缺少 {key[0]}/{key[1]} 的 {name} 检查点")
        path = self.root_for[key] / "checkpoints" / name
        if path not in self.checked:
            self.checked[path] = validate_checkpoint(path)
        return path, self.checked[path]

    def for_question(self, case):
        name = case["timeline"]
        if case["area"] == "calibration":
            return case["learning_suite"], name
        suite = "interactive" if case["area"] in {"holdout", "regression"} else "history"
        return suite, name


def interrupted_isolation(root, manifest, current):
    execution_path = root.parent / "execution.json"
    if not execution_path.is_file():
        return False
    execution = read_json(execution_path)
    return (execution["unchanged"] and execution["head"] == manifest["head"]
            and manifest["production_before"] == current["production_before"])


def checkpoint_prefix(root):
    """异常退出只承认已落盘且能与双库逐一对账的检查点。"""
    if not (root / "resume.json").is_file():
        return None
    timeline = read_json(root / "timeline.json")
    resume = read_json(root / "resume.json")
    if resume["definition"] != digest(timeline):
        raise ValueError("被中断轨迹的检查点与夹具不一致")
    names = list(resume["checkpoints"])
    for name, recorded in resume["checkpoints"].items():
        actual = validate_checkpoint(root / "checkpoints" / name)
        if actual != recorded:
            raise ValueError("被中断轨迹的已落盘检查点发生变化")
    return {"timeline": timeline["id"], "family": timeline["family"], "checkpoints": names,
            "outcome": "incomplete", "prefix": True}


def members(snapshot, index, *, kind_filter=None):
    rows = []
    for kind, prefix in (("habits", "h"), ("anchors", "a")):
        if kind_filter is not None and kind != kind_filter:
            continue
        for key, item in snapshot[kind].items():
            if kind == "anchors" and not json.loads(item["compatible"]):
                continue
            refs = {f"m{ref['seq']}" for ref in item["evidence"] + item.get("links", [])
                    if not ref.get("invalid") and ref["seq"] in index}
            rows.append(dict(id=f"{prefix}{key}", kind=kind,
                             text=item["content"] if kind == "habits" else item["scene"] + " → " + item["utterance"],
                             scope="按正文" if kind == "habits" else "/".join(json.loads(item["compatible"])),
                             refs=sorted(refs)))
    return rows


def state_inputs(runs: LearningRuns):
    for key, row in runs.timelines.items():
        timeline = read_json(runs.root_for[key] / "timeline.json")
        prior = runs.checkpoint(key, "initial")[1]
        events_path = runs.root_for[key] / "events.jsonl"
        events = {event["step"]: event for event in read_rows(events_path)} if events_path.is_file() else {}
        for step in timeline["steps"]:
            if not step["expected"] or not step["checkpoint"] or step["checkpoint"] not in row["checkpoints"]:
                continue
            path, snap = runs.checkpoint(key, step["checkpoint"])
            event = events.get(step["id"], {})
            opportunity = step["action"] != "recall" or bool(event.get("seq"))
            if row["family"] == "通道" and step["id"] == "learned" and key[0] == "interactive":
                match = next((event for event in events.values() if event["step"] == "mix"), {})
                opportunity = any(record.get("branch") == "matched_reference" for record in match.get("records", ()))
            with read_only(path / "dialogue.db") as db:
                entries = read_entries(db, "seq<=? AND kind='speech'", (snap["high"],), parts=False)
            scope = snap["progress"]["scope"]
            floor = max(scope["reset_after_seq"], scope["started_high"] if scope["backfill_state"] in {"skipped_by_user", "stopped_by_user"} else 0)
            entries = [entry for entry in entries if entry.seq > floor and not any(
                left < entry.seq <= right for left, right in snap.get("exclusions", ())) ]
            if row["family"] == "增长":
                relevant = {ref["seq"] for kind in ("habits", "anchors") for item in snap[kind].values()
                            for ref in item["evidence"] + item.get("links", []) if not ref.get("invalid")}
                # 长线裁判只看核对本块所需的上下文与全部生效依据。
                sampled = {entry.seq for entry in entries[-54:]}
                entries = [entry for entry in entries if entry.seq in relevant or entry.seq in sampled]
            entry_index = {entry.seq: entry for entry in entries}
            keep_kinds = ("habits", "anchors") if row["family"] == "增长" else (None,)
            for kind in keep_kinds:
                scope_name = {"habits": "本期习惯正文的适用条件及例外", "anchors": "本期可用例句的场景、来源与表达"}.get(kind, timeline["family"])
                target = {"meaning": step["expected"], "scope": scope_name,
                          "exceptions": ["单次任务、引用与纯结果认可不等于以后适用"],
                          "expected": step["expected_state"]}
                parts = (*key, step["checkpoint"], kind) if kind else (*key, step["checkpoint"])
                settled = snap.get("settled_by_kind", {}).get(kind, snap["settled"])
                yield {"id": "/".join(parts), "suite": key[0], "timeline": key[1], "family": row["family"],
                       "opportunity": opportunity,
                       "target": target, "materials": [dict(id=f"m{entry.seq}", speaker="老师" if entry.role == "user" else "阿洛娜",
                                                             order=entry.seq, channel=entry.method, text=entry.content,
                                                             role="老师交流" if entry.role == "user" else "已送达回复") for entry in entries],
                       "prior": [{k: v for k, v in item.items() if k != "refs"} for item in members(prior, entry_index, kind_filter=kind)],
                       "current": members(snap, entry_index, kind_filter=kind),
                       "limits": {"stage": snap["stage"], "settled": settled, "change_boundary": snap["change_id"]}}
            prior = snap


def bundle_digest(root, files):
    return digest({name: file_digest(ensure_stage_path(root / name, "06")) for name in files})


def unique_rows(rows, key):
    result = {}
    for row in rows:
        item = key(row)
        if item in result:
            raise ValueError("结果记录的联合键重复")
        result[item] = row
    return result


GENERATION_FILES = ("manifest.json", "cases.jsonl", "results.jsonl", "pairs.jsonl", "state-cases.jsonl")
JUDGMENT_FILES = ("manifest.json", "reply-votes.jsonl", "votes.jsonl", "state-votes.jsonl")


def result_key(row):
    return row["case"], row["repeat"], row["condition"]


def pair_key(row):
    return row["case"], row["repeat"], row["contrast"]


def comparison_settled(case, contrast):
    if contrast.startswith(("A/", "B/", "C/")):
        return case.get("anchor_settled", True)
    if contrast == "H/Z":
        return case.get("settled_by_kind", {}).get("habits", case.get("settled", False))
    return case.get("settled", False)


def injection_difference(left, right):
    # Thought 只注入正文。两侧均真实走过 Planner 时才计其中的锚定对照暴露。
    planner = [next((call for call in side["planner"] if call["request"]), None) for side in (left, right)]
    anchors = all(planner) and planner[0]["anchor_block"] != planner[1]["anchor_block"]
    if left["path"] == "thought":
        hops = [next(iter(side["thought"]), {}).get("request") for side in (left, right)]
        habits = all(hops) and section(hops[0][1]["content"], HEADER) != section(hops[1][1]["content"], HEADER)
        anchors = anchors and planner[0]["background"] == planner[1]["background"]
    else:
        habits = all(planner) and planner[0]["style_block"] != planner[1]["style_block"]
    return bool(habits), bool(anchors)


class Comparison:
    def __init__(self, root):
        self.root = ensure_stage_path(root, "06")
        self.manifest = read_json(root / "manifest.json")
        if self.manifest["schema"] != SCHEMA:
            raise Blocked("该归档属于范围重审前的诊断，不能作为正式生成或评阅来源")
        self.digest = bundle_digest(root, GENERATION_FILES)
        self.cases = unique_rows(read_rows(root / "cases.jsonl"), lambda case: case["id"])
        self.results = unique_rows(read_rows(root / "results.jsonl"), result_key)
        self.pairs = unique_rows(read_rows(root / "pairs.jsonl"), pair_key)
        self.states = unique_rows(read_rows(root / "state-cases.jsonl"), lambda case: case["id"])
        self.missing = []
        if not set(self.cases) <= set(self.manifest["selected"]):
            raise ValueError("生成档案包含未登记的题")
        expected_pairs = set()
        expected_sides = set()
        for id in self.manifest["selected"]:
            case = self.cases.get(id)
            if not case or case.get("unavailable"):
                self.missing.append(id)
                continue
            if not case.get("now"):
                raise ValueError("第六阶段的题缺少原始时钟")
            unavailable = case.get("unavailable_contrasts", {})
            if not unavailable.keys() <= set(case["contrasts"]):
                raise ValueError("缺测条件不在本题冻结清单中")
            repeats = 1 if case["area"] == "calibration" else self.manifest["repeats"]
            for repeat in range(1, repeats + 1):
                for contrast in case["contrasts"]:
                    if contrast in unavailable:
                        self.missing.append((id, repeat, contrast))
                        continue
                    expected_pairs.add((id, repeat, contrast))
                    expected_sides.update((id, repeat, condition) for condition in contrast.split("/"))
        if set(self.pairs) - expected_pairs or set(self.results) - expected_sides:
            raise ValueError("配对或单侧记录越出冻结清单")
        self.missing.extend(sorted(expected_pairs - self.pairs.keys()))
        self.missing.extend(sorted(expected_sides - self.results.keys()))
        for key, row in self.results.items():
            case = self.cases[key[0]]
            recorded_time(case, row)
            if row["path"] != case["path"]:
                raise ValueError("实际路径与题面不一致")
        for (id, repeat, contrast), row in self.pairs.items():
            left, right = (self.results.get((id, repeat, label)) for label in contrast.split("/"))
            if not left or not right:
                raise ValueError("配对缺失实际生成侧")
            recorded_time(self.cases[id], row, left, right)
            if row["exposed"] != (left["anchor_digest"] != right["anchor_digest"]):
                raise ValueError("锚定暴露记录与实际请求材料不符")
            changed = row["exposed"] or left["habit_digest"] != right["habit_digest"]
            if row.get("treatment_changed", changed) != changed:
                raise ValueError("对照差异与实际请求材料不符")
            if row["eligible"] and any(side["status"] not in {"delivered", "silence", "refuse"} for side in (left, right)):
                raise ValueError("未完成的送达被纳入合格配对")


class Judgment:
    def __init__(self, root, comparison):
        self.comparison = comparison
        self.root = root
        self.manifest = read_json(root / "manifest.json")
        check_judgment_compatibility(comparison.manifest, self.manifest)
        if self.manifest["generation_digest"] != comparison.digest or self.manifest["source"] != comparison.root.parents[1].name:
            raise ValueError("裁判与生成档案不匹配")
        for path in (root, comparison.root):
            if not read_json(path / "isolation.json")["unchanged"]:
                raise Blocked("裁判或生成批次的隔离检查未通过")
        self.digest = bundle_digest(root, JUDGMENT_FILES)
        self.replies = unique_rows(read_rows(root / "reply-votes.jsonl"), result_key)
        self.pairs = unique_rows(read_rows(root / "votes.jsonl"), pair_key)
        self.states = unique_rows(read_rows(root / "state-votes.jsonl"), lambda row: row["id"])
        self.validate()

    def validate(self):
        from .scoring import PAIR, REPLY, STATE, messages, reply_checks, swap_disagreements, validate

        def check(kind, vote, case, *replies):
            if vote is not None:
                payload = json.loads(messages(kind, case, *replies)[1]["content"])
                validate(kind, json.dumps(vote, ensure_ascii=False, allow_nan=False), payload)

        batch = self.comparison
        for key, row in self.replies.items():
            result = batch.results[key]
            case = batch.cases[key[0]]
            recorded_time(case, row, result)
            if row["reply_digest"] != digest(result["reply"]) or row["checks"] != reply_checks(case, result["reply"], row["vote"]):
                raise ValueError("单侧裁判材料已变化")
            check(REPLY, row["vote"], case, result["reply"])
        for key, row in self.pairs.items():
            pair = batch.pairs[key]
            if any(row[name] != value for name, value in pair.items()) or sorted(row["order"]) != sorted(row["contrast"].split("/")):
                raise ValueError("配对裁判方向或材料已变化")
            case = batch.cases[key[0]]
            replies = [batch.results[(*key[:2], label)]["reply"] for label in row["order"]]
            if row["reply_digests"] != [digest(reply) for reply in replies] or not pair["eligible"] and row["vote"] is not None:
                raise ValueError("配对裁判侧与实际送达不一致")
            check(PAIR, row["vote"], case, *replies)
            check(PAIR, row["swapped"], case, *reversed(replies))
            if row["swap_disagreements"] != swap_disagreements(row["vote"], row["swapped"]):
                raise ValueError("记录的换序分歧与两张原票不一致")
        for key, row in self.states.items():
            case = batch.states[key]
            if row["case_digest"] != digest(case):
                raise ValueError("状态判定材料已变化")
            if row.get("eligible", True) != case.get("opportunity", True) or not row.get("eligible", True) and row["vote"]:
                raise ValueError("没有实际机会的学习状态被纳入判定")
            check(STATE, row["vote"], case)
