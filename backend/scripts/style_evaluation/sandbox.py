# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""合成资料、运行清单和 SQLite 检查点的隔离边界。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from style_learning_paths import ROOT, ensure_stage_path, stage_location

sys.path.insert(0, str(ROOT))
from app.config import BACKEND_DIR, AppConfig, load_config
from app.dialogue_migration import backup_sqlite
from app.dialogue_store import dialogue_boundary

SEED = 20270102
SCHEMA = 2
CONFIG_PATH = ROOT / "config.yaml"
LIBRARY_FILES = ("dialogue.db", "style.db", "style-owner.json")
OPTIONAL_LIBRARY_FILES = ("memory.db", "stance.json", "life.json", "thought.json", "journal.json", "arona-memory.json")
RUNNER_FILES = {"run_dialogue_checks.py", "run_style_checks.py", "style_eval_clock.py", "style_learning_paths.py",
                "eval_style_evaluation.py", "eval_style_checkpoint_compare.py", "eval_style_evaluation_blind.py"}
LEARNING_FILES = {"run_dialogue_checks.py", "style_eval_clock.py", "style_learning_paths.py", "eval_style_evaluation.py",
                  "style_evaluation/replay.py", "style_evaluation/compare.py", "style_evaluation/observe.py"}


class Blocked(ValueError):
    """前置条件不足；结果不能纳入已完成的验收。"""


def run_directory() -> Path:
    value = os.environ.get("ARONA_CHECK_DIR")
    if not value:
        raise Blocked("请通过 run_style_checks.py --stage 06 运行")
    return ensure_stage_path(value, "06")


def read_json(path: Path):
    return json.loads(ensure_stage_path(path, "06").read_text(encoding="utf8"))


def read_rows(path: Path) -> list[dict]:
    with ensure_stage_path(path, "06").open(encoding="utf8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def write_json(path: Path, value) -> None:
    with ensure_stage_path(path, "06").open("x", encoding="utf8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def append_row(path: Path, value: dict) -> None:
    with ensure_stage_path(path, "06").open("a", encoding="utf8") as handle:
        print(json.dumps(value, ensure_ascii=False, allow_nan=False), file=handle)


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def file_digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def source_manifest() -> dict:
    """记录受测源码及其实际输入资源，含未跟踪实现。"""
    result = {}
    workspace = ROOT.parent
    for folder in (ROOT / "app", ROOT / "scripts", ROOT / "data" / "knowledge" / "emoji"):
        for path in sorted(folder.rglob("*")):
            key = path.relative_to(workspace).as_posix()
            if path.is_file() and path.suffix in {".py", ".md", ".json"} and measured_file(key):
                result[key] = file_digest(path)
    return {
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=workspace, text=True).strip(),
        "source_digest": digest(result), "files": result, "seed": SEED,
        "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
        "timezone": list(time.tzname), "schema": SCHEMA,
    }


def measured_file(path: str) -> bool:
    if path.startswith("backend/scripts/"):
        relative = path.removeprefix("backend/scripts/")
        return relative in RUNNER_FILES or relative.startswith("style_evaluation/") and relative.endswith(".py")
    return True


def measured_files(record, source_set):
    scripts = {"learning": LEARNING_FILES, "production": set()}.get(source_set)
    return {path: value for path, value in record["files"].items() if measured_file(path) and (
        scripts is None or not path.startswith("backend/scripts/") or path.removeprefix("backend/scripts/") in scripts
    )}


def production_paths(config: AppConfig) -> dict[str, Path]:
    source, dialogue = config.dialogue_paths()
    storage = config.memory_v2.storage
    return {
        "dialogue_source": source, "dialogue": dialogue, "style": config.style_abs_path,
        "owner": config.style_abs_path.with_name("style-owner.json"),
        "memory": config.resolve_path(storage.db_path),
        "events_fts": config.resolve_path(storage.events_fts),
        "chroma": config.resolve_path(storage.chroma_path),
        "stance": config.stance_abs_path, "life": config.life_abs_path,
        "thought": config.thought_abs_path, "journal": config.journal_abs_path,
        "arona_memory": config.arona_memory_abs_path, "log_dir": config.logging_dir_abs_path,
        "log_file": config.logging_file_abs_path,
    }


def fingerprint_paths(paths: dict[str, Path]) -> dict[str, str]:
    result = {}
    for key, path in paths.items():
        files = sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else [path]
        if path.suffix == ".db":
            files.extend(Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal"))
        result[key] = digest([(str(file), file.stat().st_mtime_ns, file_digest(file)) for file in files if file.is_file()])
    return result


def settings_record(config: AppConfig) -> dict:
    def connection(item, extra):
        return {"service": urlsplit(item.base_url).hostname, "model": item.model,
                "endpoint_digest": digest(item.base_url), **extra}

    planner, style, memory = config.planner, config.style, config.memory_v2.extractor
    return {
        "planner": connection(planner, {"enabled": planner.enabled, "thinking": planner.thinking,
                                        "temperature": planner.temperature, "max_tokens": planner.max_tokens,
                                        "timeout": planner.timeout_sec, "vision_model": planner.vision_model}),
        "thought": config.life.thought.model_dump(exclude={"persist_path"}),
        "style": connection(style, {"enabled": style.enabled, "thinking": style.thinking,
                                    "backfill_enabled": style.backfill_enabled}),
        "memory_v2": connection(memory, {"enabled": memory.enabled, "state_model": memory.state_model,
                                        "commitment_model": memory.commitment_model}),
        "conversation": {"max_history_turns": config.conversation.max_history_turns,
                         "planner_history_hours": config.conversation.planner_history_hours},
    }


class FixedConfig:
    def __init__(self, *, style=False, planner=True):
        if BACKEND_DIR != ROOT or not CONFIG_PATH.is_file():
            raise Blocked("找不到源码 backend/config.yaml")
        try:
            self.config = load_config(CONFIG_PATH)
        except (ValueError, OSError):
            raise Blocked("无法读取后端配置") from None
        if style and not self.config.style.api_ready:
            raise Blocked("Style 未就绪：" + (", ".join(self.config.style.missing) or "style.enabled"))
        if planner:
            from app.planner.client import PlannerClient

            cfg = self.config.planner
            if not PlannerClient(cfg).enabled or not all((cfg.base_url, cfg.model)):
                raise Blocked("Planner 未就绪，请核对 planner.enabled/base_url/api_key/model")
        self.settings = settings_record(self.config)
        self.files = {
            "config": file_digest(CONFIG_PATH), "template": file_digest(ROOT / "config.example.yaml"),
        }
        self.paths = production_paths(self.config)

    def check(self) -> None:
        if (not CONFIG_PATH.is_file() or file_digest(CONFIG_PATH) != self.files["config"]
                or file_digest(ROOT / "config.example.yaml") != self.files["template"]):
            raise Blocked("运行期间配置变化，须另建基线")


class SandboxConfig(AppConfig):
    """生产连接配置只在内存使用；所有相对资料路径改到隔离根。"""

    def resolve_path(self, relative: str) -> Path:
        path = Path(relative)
        root = ensure_stage_path(self.logging.dir, "06").parent
        return ensure_stage_path(path if path.is_absolute() else root / path, "06")

    @property
    def style_abs_path(self) -> Path:
        return self.resolve_path("style.db")

    @property
    def memory_db_abs_path(self) -> Path:
        # 迁移命令的兼容属性；评测只使用当前的 Memory V2。
        return self.resolve_path(self.memory_v2.storage.db_path)


def config_for(root: Path, source: AppConfig) -> SandboxConfig:
    root = ensure_stage_path(root, "06")
    data = source.model_dump()
    data["style"]["api_key"] = source.style.api_key
    cfg = SandboxConfig.model_validate(data)
    cfg.logging.dir = str(root / "logs")
    cfg.logging.filename = "arona-backend.log"
    cfg.logging.max_bytes = 32 * 1024 * 1024
    cfg.logging.backup_count = 16
    cfg.conversation.persist_path = "dialogue.db"
    cfg.memory_v2.storage.db_path = str(root / "memory.db")
    cfg.memory_v2.storage.events_fts = str(root / "fts")
    cfg.memory_v2.storage.chroma_path = str(root / "chroma")
    cfg.stance.persist_path = "stance.json"
    cfg.life.persist_path = "life.json"
    cfg.life.thought.persist_path = "thought.json"
    cfg.life.journal_path = "journal.json"
    cfg.life.arona_memory_path = "arona-memory.json"
    cfg.model.enabled = cfg.knowledge.enabled = cfg.computer_use.enabled = False
    cfg.memory_v2.events.vector_enabled = cfg.memory_v2.events.rerank_enabled = False
    cfg.server.host, cfg.server.public = "127.0.0.1", False
    cfg.server.token = cfg.napcat.user_qq_id = cfg.napcat.napcat_token = ""
    production_paths(cfg)
    return cfg


def library_boundary(root: Path) -> dict:
    root = ensure_stage_path(root, "06")
    for name in LIBRARY_FILES:
        ensure_stage_path(root / name, "06")
    with (
        closing(sqlite3.connect((root / "dialogue.db").as_uri() + "?mode=ro", uri=True)) as dialogue,
        closing(sqlite3.connect((root / "style.db").as_uri() + "?mode=ro", uri=True)) as style,
    ):
        db_id, high, change = dialogue_boundary(dialogue)
        owner = read_json(root / "style-owner.json")
        generation, habit_head, cursor = style.execute("SELECT generation,head,change_id FROM style_meta").fetchone()
        anchor_head, serial, usage, seed, floor, pending = style.execute(
            "SELECT head,serial,usage,seed_version,clear_after_seq,owner_from FROM anchor_meta"
        ).fetchone()
        stored_id, teacher_id = style.execute("SELECT db_id,teacher_id FROM style_meta").fetchone()
    if stored_id != db_id or owner["teacher_id"] != teacher_id or owner["generation"] != generation:
        raise ValueError("双库与 owner 文件的绑定或代次不一致")
    return dict(db_id=db_id, high=high, change_id=change, cursor=cursor, generation=generation,
                habit_head=habit_head, anchor_head=anchor_head, serial=serial, usage=usage,
                seed_version=seed, anchor_clear_after=floor, owner_pending=bool(pending), owner_digest=digest(owner))


def library_files(root: Path) -> dict:
    files = {name: file_digest(ensure_stage_path(root / name, "06")) for name in LIBRARY_FILES}
    for name in OPTIONAL_LIBRARY_FILES:
        path = ensure_stage_path(root / name, "06")
        if path.is_file():
            files[name] = file_digest(path)
    return files


def copy_library(source: Path, target: Path) -> dict:
    """调用方暂停写入；比较首尾边界，校验通过后一次公布目录。"""
    source = ensure_stage_path(source, "06")
    target = ensure_stage_path(target, "06")
    for name in LIBRARY_FILES:
        ensure_stage_path(source / name, "06")
    if target.exists():
        raise FileExistsError(target)
    boundary = library_boundary(source)
    pending = ensure_stage_path(target.with_name(f".{target.name}.pending"), "06")
    pending.mkdir(parents=True)
    for name in ("dialogue.db", "style.db", "memory.db"):
        file = ensure_stage_path(source / name, "06")
        if name in LIBRARY_FILES or file.is_file():
            backup_sqlite(file, pending / name, live=True)
    for name in ("style-owner.json", *(item for item in OPTIONAL_LIBRARY_FILES if item != "memory.db")):
        file = ensure_stage_path(source / name, "06")
        if file.is_file():
            shutil.copyfile(file, pending / name)
    if library_boundary(source) != boundary or library_boundary(pending) != boundary:
        raise ValueError("备份期间双库边界变化")
    pending.rename(target)
    return boundary


def validate_checkpoint(path: Path) -> dict:
    snapshot = read_json(path / "checkpoint.json")
    for name in ("dialogue.db", "style.db", "memory.db"):
        for suffix in ("-wal", "-shm", "-journal"):
            if ensure_stage_path(path / (name + suffix), "06").exists():
                raise ValueError("冻结检查点不应有未归档的 SQLite 旁文件")
    if snapshot["files"] != library_files(path) or snapshot["library"] != library_boundary(path):
        raise ValueError("学习检查点的文件摘要或双库边界已改变")
    return snapshot


def shard_range(spec: str, size: int) -> range:
    if not spec:
        return range(size)
    first, separator, total = spec.partition("/")
    if not separator or not first.isdecimal() or not total.isdecimal() or not 1 <= int(first) <= int(total) <= size:
        raise ValueError("--shard 须为 1 起算的 i/n，且不能有空分片")
    return range(int(first) - 1, size, int(total))


def source_directory(run_id: str, script: str) -> Path:
    return ensure_stage_path(stage_location(run_id, "remote", "06") / script, "06")


def manifest(fixed: FixedConfig, **details) -> dict:
    source = source_manifest()
    source["timezone"] = list(source["timezone"])
    return {**source, "settings": fixed.settings, "config_digests": fixed.files,
            "production_before": fingerprint_paths(fixed.paths), **details}


def check_compatible(source: dict, current: dict, *, source_set="full") -> None:
    fields = ("schema", "seed", "settings", "config_digests")
    if source_set != "data":
        fields += ("head", "python", "sqlite", "timezone")
    if any(source.get(name) != current.get(name) for name in fields):
        raise Blocked("来源与当前配置或评测版本不一致，请使用同一基线")
    if source_set != "data":
        historical, running = (measured_files(record, source_set) for record in (source, current))
        changed = sorted(path for path in historical.keys() | running.keys() if historical.get(path) != running.get(path))
        if changed:
            raise Blocked("受测源码与冻结来源不同：" + "、".join(changed[:5]))


def finish(root: Path, fixed: FixedConfig, run: dict, state: dict) -> None:
    after = fingerprint_paths(fixed.paths)
    unchanged = after == run["production_before"]
    write_json(root / "isolation.json", {"before": run["production_before"], "after": after, "unchanged": unchanged})
    if not unchanged:
        state["outcome"] = "failed"
        state["reason"] = "运行期间已配置的生产路径指纹变化"
    write_json(root / "summary.json", state)
    fixed.check()
    if not unchanged:
        raise ValueError(state["reason"])
