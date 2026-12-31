"""Extract planner draft and renderer text from interactive and LLM logs.

优先读取 backend/logs/llm-planner.log 与 llm-renderer.log（按 trace_id 配对），
同时兼容旧版 `arona-backend.log` 里的 interactive information 块。

Usage (from repo root or backend/):
  python backend/scripts/extract_interactive_drafts.py
  python scripts/extract_interactive_drafts.py --skip-missing
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = BACKEND_DIR / "logs" / "arona-backend.log"
DEFAULT_OUTPUT = BACKEND_DIR / "logs" / "interactive_draft_renderer.txt"
LLM_DETAIL_FILES = (
    ("llm.planner", "llm-planner.log", "planner"),
    ("llm.renderer", "llm-renderer.log", "renderer"),
)

RECORD_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) "
    r"\[(?P<level>\w+)\] (?P<logger>[\w.]+): (?P<msg>.*)$"
)
INTERACTIVE_PREFIX = "interactive information:"
SECTION_HEADERS = (
    "request",
    "planner_prompt",
    "planner_reasoning",
    "planner_json",
    "renderer_prompt",
    "renderer_text",
    "response",
)
SECTION_RE = re.compile(
    r"^(?P<name>" + "|".join(SECTION_HEADERS) + r"):\s*$",
    re.MULTILINE,
)
NONE = "(none)"
RESPONSE_HEADER_RE = re.compile(r"^response:\s*$", re.MULTILINE)
TRACE_ID_RE = re.compile(r"^trace_id:\s*([^\n]+)$", re.MULTILINE)
CALL_ID_BOUNDARY = "\n\ncall_id: "


@dataclass
class InteractiveRecord:
    timestamp: str
    draft: str
    renderer_text: str

    @property
    def has_payload(self) -> bool:
        return self.draft != NONE or self.renderer_text != NONE


def _normalize_field(text: str | None) -> str:
    value = (text or "").strip()
    return value if value else NONE


def _extract_draft(planner_json_text: str) -> str:
    raw = _normalize_field(planner_json_text)
    if raw == NONE:
        return NONE
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return NONE
    if not isinstance(parsed, dict):
        return NONE
    draft = parsed.get("draft")
    if draft is None:
        return NONE
    if isinstance(draft, str):
        return draft.strip() if draft.strip() else NONE
    if isinstance(draft, list):
        lines: list[str] = []
        for element in draft:
            if not isinstance(element, dict):
                continue
            text = str(element.get("text") or "").strip()
            if text:
                lines.append(text)
        return "\n".join(lines) if lines else NONE
    return _normalize_field(str(draft))


def parse_sections(message: str) -> dict[str, str]:
    """Split an interactive-information message into labeled sections."""
    body = message.strip()
    if body.startswith(INTERACTIVE_PREFIX):
        body = body[len(INTERACTIVE_PREFIX) :].lstrip()
    matches = list(SECTION_RE.finditer(body))
    if not matches:
        return {}
    sections: dict[str, str] = {}
    for i, match in enumerate(matches):
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        sections[match.group("name")] = body[start:end].strip()
    return sections


def parse_interactive_message(timestamp: str, message: str) -> InteractiveRecord:
    sections = parse_sections(message)
    return InteractiveRecord(
        timestamp=timestamp,
        draft=_extract_draft(sections.get("planner_json", "")),
        renderer_text=_normalize_field(sections.get("renderer_text", "")),
    )


def iter_log_records(text: str):
    current_ts = ""
    current_logger = ""
    current_msg_lines: list[str] = []

    def flush():
        if current_ts:
            yield current_ts, current_logger, "\n".join(current_msg_lines)

    for raw_line in text.splitlines():
        match = RECORD_RE.match(raw_line)
        if match:
            yield from flush()
            current_ts = match.group("ts")
            current_logger = match.group("logger")
            current_msg_lines = [match.group("msg")]
        elif current_ts:
            current_msg_lines.append(raw_line)
    yield from flush()


def extract_records(text: str) -> list[InteractiveRecord]:
    records: list[InteractiveRecord] = []
    for timestamp, logger, message in iter_log_records(text):
        if logger != "app.ws_handler":
            continue
        if not message.startswith(INTERACTIVE_PREFIX):
            continue
        records.append(parse_interactive_message(timestamp, message))
    return records


def _detail_response(message: str) -> str:
    """取 LLM 详细日志里的 response 段。"""
    match = RESPONSE_HEADER_RE.search(message)
    if match is None:
        return NONE
    body = message[match.end() :]
    if body.startswith("\n"):
        body = body[1:]
    boundary = body.find(CALL_ID_BOUNDARY)
    if boundary >= 0:
        body = body[:boundary]
    return NONE if body.strip() == "(empty)" else _normalize_field(body)


def _detail_trace_id(message: str) -> str:
    match = TRACE_ID_RE.search(message)
    return match.group(1).strip() if match else ""


def extract_llm_records(log_dir: Path) -> list[InteractiveRecord]:
    """从按用途拆分的 LLM 日志按 trace_id 还原 planner draft 与 renderer 文本。"""
    planners: dict[str, list[tuple[str, str]]] = {}
    renderers: dict[str, list[tuple[str, str]]] = {}
    for logger_name, filename, kind in LLM_DETAIL_FILES:
        path = log_dir / filename
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for timestamp, logger, message in iter_log_records(text):
            if logger != logger_name:
                continue
            trace_id = _detail_trace_id(message)
            if not trace_id:
                continue
            response = _detail_response(message)
            target = planners if kind == "planner" else renderers
            target.setdefault(trace_id, []).append((timestamp, response))

    records: list[InteractiveRecord] = []
    for trace_id in set(planners) | set(renderers):
        planner_rows = sorted(planners.get(trace_id, []))
        renderer_rows = sorted(renderers.get(trace_id, []))
        draft = (
            _extract_draft(planner_rows[-1][1]) if planner_rows else NONE
        )
        texts = [text for _, text in renderer_rows if text != NONE]
        renderer_text = "\n".join(texts) if texts else NONE
        if draft == NONE and renderer_text == NONE:
            continue
        timestamps = [timestamp for timestamp, _ in planner_rows + renderer_rows]
        records.append(
            InteractiveRecord(
                timestamp=max(timestamps),
                draft=draft,
                renderer_text=renderer_text,
            )
        )
    records.sort(key=lambda record: record.timestamp)
    return records


def merge_records(
    legacy: list[InteractiveRecord],
    details: list[InteractiveRecord],
) -> list[InteractiveRecord]:
    """合并新旧日志记录；存在新详细日志时丢弃新版主日志里的空占位记录。"""
    if not details:
        return legacy
    merged = [record for record in legacy if record.has_payload] + details
    merged.sort(key=lambda record: record.timestamp)
    return merged


def render_output(records: list[InteractiveRecord], *, source: Path) -> str:
    lines = [
        f"# source: {source}",
        f"# generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"# interactive information: {len(records)}",
        f"# with draft or renderer_text: {sum(1 for r in records if r.has_payload)}",
        "",
    ]
    for index, record in enumerate(records, start=1):
        lines.extend(
            [
                "=" * 72,
                f"[{index}] {record.timestamp}",
                "",
                "planner draft:",
                record.draft,
                "",
                "renderer text:",
                record.renderer_text,
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract planner draft and renderer text from interactive logs."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_INPUT,
        help=f"legacy main log file (default: {DEFAULT_INPUT})",
    )
    parser.add_argument(
        "--llm-log-dir",
        type=Path,
        default=None,
        help="directory containing llm-planner.log / llm-renderer.log "
        "(default: directory of --input)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"output file (default: {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "--skip-missing",
        action="store_true",
        help="omit blocks that have neither planner draft nor renderer text",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    log_path = args.input if args.input.is_absolute() else (Path.cwd() / args.input)
    out_path = args.output if args.output.is_absolute() else (Path.cwd() / args.output)
    llm_dir_arg = args.llm_log_dir if args.llm_log_dir is not None else log_path.parent
    llm_dir = llm_dir_arg if llm_dir_arg.is_absolute() else (Path.cwd() / llm_dir_arg)

    detail_records = extract_llm_records(llm_dir) if llm_dir.is_dir() else []
    if not log_path.is_file() and not detail_records:
        print(f"log file not found: {log_path}", file=sys.stderr)
        return 1

    legacy_records = (
        extract_records(log_path.read_text(encoding="utf-8"))
        if log_path.is_file()
        else []
    )
    records = merge_records(legacy_records, detail_records)
    if args.skip_missing:
        records = [r for r in records if r.has_payload]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    source = log_path if log_path.is_file() else llm_dir
    out_path.write_text(render_output(records, source=source), encoding="utf-8")
    print(
        f"wrote {len(records)} records to {out_path} "
        f"(from {source})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
