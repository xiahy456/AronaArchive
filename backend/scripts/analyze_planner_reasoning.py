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

"""仅使用已保存的 API 结果和输入快照，离线复算 Planner 配对指标。"""

from __future__ import annotations

import argparse
import json
import statistics as stats
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.draft import strip_tail_stop


def unique_object(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("重复的 JSON 键")
    return obj


def reject_constant(name: str) -> None:
    raise ValueError(name)


DECODER = json.JSONDecoder(object_pairs_hook=unique_object, parse_constant=reject_constant)


def is_item(item: object) -> bool:
    return (isinstance(item, dict) and set(item) in ({"text"}, {"emotion"})
            and all(isinstance(v, str) and v.strip() for v in item.values()))


def is_planner_json(obj: object) -> bool:
    return (isinstance(obj, dict) and set(obj) == {"draft", "method"}
            and obj["method"] in ("direct", "message")
            and isinstance(obj["draft"], list) and all(map(is_item, obj["draft"])))


def reasoning_candidates(reasoning: str) -> tuple[list, list]:
    """用 JSON 解码器找完整候选；数组和单个元素不能冒充最终 JSON。"""
    objects, arrays = [], []
    i = 0
    while i < len(reasoning):
        if reasoning[i] not in "[{":
            i += 1
            continue
        try:
            obj, end = DECODER.raw_decode(reasoning, i)
        except ValueError:
            i += 1
            continue
        if is_planner_json(obj):
            objects.append((obj, reasoning[i:end], end))
        elif isinstance(obj, list) and obj and all(map(is_item, obj)):
            arrays.append(obj)
        i = end
    return objects, arrays


def inspect_reasoning(reasoning: str, content: str, final: object) -> dict:
    objects, arrays = reasoning_candidates(reasoning)
    # A 要求恰在末尾，B 允许后续自检。两版按同一套指标分别报告。
    candidate, literal, end = objects[-1] if objects else (None, None, 0)
    present = candidate is not None
    at_end = present and not reasoning[end:].strip()
    return {
        "mentions_check": "检查" in reasoning or "自检" in reasoning,
        "mentions_split": "分句" in reasoning,
        "full_json": present,
        "json_at_end": at_end,
        "same_values": present and candidate == final,
        "same_literal": present and literal == content,
        "exact_at_end": at_end and literal == content,
        "array_only": bool(arrays) and not present,
        "array_only_match": (bool(arrays) and not present and isinstance(final, dict)
                             and arrays[-1] == final.get("draft")),
    }


def text_parts(obj: object) -> list[str]:
    if not isinstance(obj, dict) or not isinstance(obj.get("draft"), list):
        return []
    return [e["text"] for e in obj["draft"] if isinstance(e, dict)
            and isinstance(e.get("text"), str) and e["text"].strip()]


def check_draft(obj: object, case: dict, emotions: dict) -> list[str]:
    """检查原始字段，避免被后端的丢弃、规范化或默认值掩盖。"""
    issues = []
    if not is_planner_json(obj):
        issues.append("schema")
    if not isinstance(obj, dict) or not isinstance(obj.get("draft"), list):
        return issues
    method, draft = obj.get("method"), obj["draft"]
    if method != case["method"]:
        issues.append("method")
    if method == "direct" and draft and (not isinstance(draft[0], dict) or "emotion" not in draft[0]):
        issues.append("direct_first_emotion")
    items = [item for item in draft if isinstance(item, dict)]
    allowed = emotions[method] if method in ("message", "direct") else ()
    if any("emotion" in i and (not isinstance(i["emotion"], str) or i["emotion"] not in allowed)
           for i in items):
        issues.append("emotion")
    texts = text_parts(obj)
    if any(strip_tail_stop(s) != s.strip() for s in texts):
        issues.append("punctuation")
    if case.get("silence"):
        if texts or len(draft) > 1 or (method == "message" and draft):
            issues.append("silence")
    elif not texts and not (case.get("allow_sticker") and draft):
        issues.append("missing_reply")
    return issues


def inspect_record(record: dict, case: dict, emotions: dict) -> dict:
    reasoning = record.get("reasoning_content") or ""
    content = record.get("content") or ""
    try:
        obj = DECODER.decode(content)
    except ValueError:
        obj = None
    usage = record.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    issues = check_draft(obj, case, emotions)
    texts = text_parts(obj)
    # 查可见字符证据，不推断模型内部是否执行了某一步。
    rest = reasoning
    all_texts = bool(texts)
    for text in texts:
        _, found, rest = rest.partition(text)
        if not found:
            all_texts = False
            break
    return {
        "id": record["id"], "variant": record["variant"], "method": case["method"],
        "stop": record.get("finish_reason") == "stop",
        "has_reasoning": bool(reasoning.strip()), "has_content": bool(content.strip()),
        "json_object": isinstance(obj, dict), "schema_ok": is_planner_json(obj),
        "method_ok": isinstance(obj, dict) and obj.get("method") == case["method"],
        "emotion_ok": "emotion" not in issues and "direct_first_emotion" not in issues
                      and isinstance(obj, dict) and isinstance(obj.get("draft"), list),
        "checks_ok": not issues, "issues": issues,
        **inspect_reasoning(reasoning, content, obj),
        "has_text": bool(texts), "all_texts_in_order": all_texts,
        "text_chars": sum(map(len, texts)), "text_items": len(texts),
        "reasoning_chars": len(reasoning), "latency_sec": record["latency_sec"],
        "reasoning_tokens": details.get("reasoning_tokens"),
        **{k: usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")},
    }


def summarize(rows: list[dict]) -> dict:
    result = {"n": len(rows)}
    for key in rows[0]:
        values = [row[key] for row in rows if row[key] is not None]
        if values and isinstance(values[0], bool):
            result[key] = sum(values)
        elif values and isinstance(values[0], (int, float)):
            result[key] = {
                "n": len(values), "sum": round(sum(values), 5),
                "mean": round(stats.mean(values), 5), "median": round(stats.median(values), 5),
                "min": min(values), "max": max(values),
            }
    return result


def analyze(path: Path) -> dict:
    run = json.loads(path.read_text(encoding="utf-8"))
    spec = run["manifest"]
    rows = {"A": [], "B": []}
    for c in spec["cases"]:
        for variant in rows:
            key = f"{c['id']}-{variant}"
            record = run["records"][key]
            if (record["id"], record["variant"]) != (c["id"], variant):
                raise ValueError(f"样例与记录不匹配：{key}")
            rows[variant].append(inspect_record(record, c, spec["emotions"]))
    paired = {}
    for key in ("reasoning_tokens", "total_tokens", "latency_sec", "text_chars"):
        delta = [round(b[key] - a[key], 5) for a, b in zip(rows["A"], rows["B"])
                 if a[key] is not None and b[key] is not None]
        if delta:
            paired[key] = {"n": len(delta), "B_greater": sum(x > 0 for x in delta),
                           "A_greater": sum(x < 0 for x in delta), "ties": delta.count(0),
                           "mean_delta": stats.mean(delta), "median_delta": stats.median(delta)}
    return {"summary": {v: summarize(group) for v, group in rows.items()},
            "paired_B_minus_A": paired, "rows": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path, help="采集脚本生成的 run.json")
    args = parser.parse_args()
    metrics = analyze(args.run)
    path = args.run.with_name("metrics.json")
    path.write_text(json.dumps(metrics, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(metrics["summary"], ensure_ascii=False, indent=2))
    print(path)


if __name__ == "__main__":
    main()
