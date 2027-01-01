# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""验收入口选择、别名、固定配置和无外连边界。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from run_style_checks import EVALUATION_SUITES, STAGE03_TESTS, STAGE04_DRILLS, STAGE04_TESTS, modes
from style_learning_paths import ensure_stage_path, stage_location
from style_evaluation.cases import GROWTH_STAGE, timelines
from style_evaluation.sandbox import config_for, production_paths, run_directory, shard_range
from app.config import AppConfig, StyleConfig


def rejects(operation):
    try:
        operation()
    except ValueError:
        return
    raise AssertionError("违反隔离边界的输入被接受")


def main():
    root = run_directory()
    scoped = modes("06")
    assert set(scoped) == {"offline", "remote", "blind"}
    assert scoped["offline"] and all(name.startswith("test_style_evaluation_") for name in scoped["offline"])
    assert not (STAGE03_TESTS | STAGE04_TESTS | STAGE04_DRILLS) & set(scoped["offline"])
    assert scoped["remote"] == ["eval_style_evaluation.py", "eval_style_checkpoint_compare.py"]
    assert EVALUATION_SUITES == ("smoke", "history", "interactive", "compare")
    expected = {("familiar", 0), ("familiar", 1), ("new", 0), ("new", 1)}
    for suite in ("history", "interactive"):
        growth = [line for line in timelines(suite) if line.family == "增长"]
        assert len(growth) == len(expected) and {(line.cohort, line.repeat) for line in growth} == expected
        assert {line.stage for line in growth} == {GROWTH_STAGE}
    assert sorted(index for n in range(1, 6) for index in shard_range(f"{n}/5", 108)) == list(range(108))
    for value in ("0/2", "3/2", "1/109", "1", "a/2"):
        rejects(lambda: shard_range(value, 108))
    for value in ("../02", "ab/", "..", "a b"):
        rejects(lambda: stage_location(value, "remote", "06"))
    rejects(lambda: ensure_stage_path(stage_location("foreign", "offline", "05"), "06"))
    with TemporaryDirectory(dir=root) as work:
        path = Path(work)
        old, alias = path / "one", path / "two"
        old.write_text("虚构资料", encoding="utf8")
        os.link(old, alias)
        rejects(lambda: ensure_stage_path(alias, "06"))
        # 在独立审计进程验证外连，不触碰本次外层运行器的审计标记。
        source = (root / "sitecustomize.py").read_text(encoding="utf8")
        (path / "sitecustomize.py").write_text(source, encoding="utf8")
        cmd = [sys.executable, "-B", "-c", "import socket; socket.getaddrinfo('denied.invalid', 443)"]
        child = subprocess.run(cmd, cwd=path, env={**os.environ, "PYTHONPATH": str(path)}, capture_output=True)
        assert child.returncode != 0 and (path / "network-attempt").exists()
    source = AppConfig(style=StyleConfig(base_url="https://style.test", api_key="fixture", model="local"))
    cfg = config_for(root / "isolated", source)
    assert cfg.style.api_ready and cfg.style.api_key == source.style.api_key
    assert cfg.napcat.user_qq_id == cfg.server.token == ""
    assert all(path.is_relative_to(root / "isolated") for path in production_paths(cfg).values())
    print("阶段路由、硬链接、分片、资料路径和离线外连阻断通过")


if __name__ == "__main__":
    main()
