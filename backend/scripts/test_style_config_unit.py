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

"""配置隔离、真实子进程维护、重启和双重确认。"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from contextlib import closing

from style_fixtures import ROOT, directory
from app.config import AppConfig, StyleConfig, load_config
from app.conversation import ConversationManager
from app.style.service import StyleService
from app.style.schema import Change, ChangeSet, EvidenceRef


def cli(*args, stdin="", ok=True):
    result = subprocess.run(
        [sys.executable, "-B", "scripts/maintain_style.py", *args],
        cwd=ROOT,
        input=stdin,
        capture_output=True,
        encoding="utf8",
        timeout=20,
    )
    assert (result.returncode == 0) == ok, (args, result.stdout, result.stderr)
    return result.stdout


def main():
    cfg = load_config()
    root = directory()
    assert (
        cfg.style == AppConfig().style
        and cfg.style.enabled
        and cfg.style.backfill_enabled
        and cfg.style.thinking
        and not cfg.style.api_ready
    )
    assert cfg.style_abs_path.is_relative_to(root) and not cfg.model.enabled
    for raw in (
        {"enabled": "false"},
        {"backfill_enabled": 1},
        {"thinking": "false"},
        {"thinking": 0},
        {"thinking": 1},
        {"thinking": None},
    ):
        try:
            StyleConfig(**raw)
        except ValueError:
            pass
        else:
            raise AssertionError(raw)
    for address in ("missing", "http://[", "https://your_endpoint", "ftp://test", "https://example.invalid"):
        assert "base_url" in StyleConfig(base_url=address).missing
    assert not StyleConfig(base_url="http://style.test", api_key="YOUR_STYLE_KEY", model="style").api_ready
    connected = dict(base_url="http://style.test", api_key="style-key", model="style-model")
    for enabled in (False, True):
        for backfill in (False, True):
            for thinking in (False, True):
                item = StyleConfig(
                    **connected, enabled=enabled, backfill_enabled=backfill, thinking=thinking
                )
                assert item.missing == ()
                assert item.api_ready is enabled
                assert item.enabled is enabled and item.backfill_enabled is backfill and item.thinking is thinking
    assert StyleConfig().thinking is True
    assert StyleConfig(**connected).thinking is True
    assert "thinking" not in StyleConfig(**connected, thinking=False).missing
    assert StyleConfig(**connected, backfill_enabled=False).api_ready
    assert not StyleConfig(**connected, enabled=False, thinking=True).api_ready
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    def connection(name):
        return dict(base_url="https://" + name + ".test", model=name, api_key=name + "-SENSITIVE")

    config = root / "config.yaml"
    config.write_text(
        json.dumps(
            dict(
                server=dict(port=port),
                planner=connection("planner"),
                memory_v2=dict(extractor=connection("memory")),
            )
        ),
        encoding="utf8",
    )
    cfg = load_config()
    assert cfg.style.missing == ("base_url", "api_key", "model")
    assert cfg.style.thinking is True
    assert cfg.planner.model == "planner" and cfg.memory_v2.extractor.model == "memory"
    explicit = json.loads(config.read_text(encoding="utf8"))
    explicit["planner"]["thinking"] = True
    explicit["style"] = dict(**connection("style"), thinking=False, backfill_enabled=False)
    config.write_text(json.dumps(explicit), encoding="utf8")
    loaded = load_config()
    assert loaded.style.thinking is False and loaded.style.backfill_enabled is False
    assert loaded.style.api_ready and loaded.planner.thinking is True
    assert loaded.memory_v2.extractor.model == "memory"
    assert "SENSITIVE" not in repr(loaded.style)
    config.write_text(json.dumps(dict(server=dict(port=port), planner=connection("planner"), memory_v2=dict(extractor=connection("memory")))), encoding="utf8")
    cfg = load_config()
    assert cfg.style.thinking is True
    cfg.style = StyleConfig(**connection("style"), backfill_enabled=False, thinking=False)
    assert cfg.style.api_ready and "SENSITIVE" not in repr(cfg.style)
    with closing(ConversationManager(persist_path=cfg.dialogue_abs_path)) as h:
        h.append("s", "user", "保留对话")
        db_id = h.db_id
    assert "未找到" in cli("status")
    cli("init")
    assert not cfg.style_abs_path.exists()
    cli("init", "--apply")
    data = json.dumps(dict(content="习惯一", reason="维护"))
    cli("add", "--file", "-", "--base-version", "0", stdin=data)
    assert "习惯一" not in cli("list")
    with (
        closing(ConversationManager(persist_path=cfg.dialogue_abs_path)) as h,
        closing(StyleService.open(cfg, h)) as service,
    ):
        cli("add", "--file", "-", "--base-version", "0", "--apply", stdin=data)
        snap = service.snapshot()
        assert snap.contents == ("习惯一",)
        assert "习惯一" in cli("show", "1", "--evidence")
        cli(
            "edit",
            "1",
            "--file",
            "-",
            "--base-version",
            "1",
            "--apply",
            stdin=json.dumps(dict(content="习惯二", reason="修正")),
        )
        assert "习惯二" in cli("diff", "1", "2") and service.snapshot().contents == ("习惯二",)
        cli("disable", "1", "--base-version", "2", "--reason", "维护", "--apply")
        assert not service.snapshot().block
        cli("restore", "1", "--base-version", "3", "--reason", "核对", "--apply", stdin="REVIEWED 1\n")
        assert service.snapshot().contents == snap.contents
        cli("pause", "--apply")
        assert service.store.status()["paused"] and service.snapshot().block
        cli("resume", "--apply")
        assert not service.store.status()["paused"]
        for enabled in (False, True):
            cfg.style = StyleConfig(enabled=enabled)
            with closing(StyleService.open(cfg, h)) as reopened:
                assert bool(reopened.snapshot().block) == enabled
    cli("reset", "--apply", stdin="CANCEL\n", ok=False)
    assert "习惯一" in cli("list")
    cli("reset", "--apply", stdin=f"RESET {db_id} 1\n")
    assert '"reset_after_seq": 1' in cli("status") and "习惯一" not in cli("list", "--all")
    with closing(ConversationManager(persist_path=cfg.dialogue_abs_path)) as h:
        assert h.entries()[0].content == "保留对话"
        seq = h.append(
            "qq", "user", "撤回样本", method="message", qq_parts=[dict(message_id="12", text="撤回样本")]
        )
        cfg.style.enabled = False
        with closing(StyleService.open(cfg, h)) as service:
            service.store.publish(
                ChangeSet(
                    0,
                    2,
                    "关闭注入仍消费删除",
                    (Change("add", content="撤回样本", evidence=(EvidenceRef(db_id, seq, 1, "12"),)),),
                )
            )
            assert not service.snapshot().block
            h.recall("12")
        cfg.style.enabled = True
        with closing(StyleService.open(cfg, h)) as service:
            assert not service.snapshot().block
            assert service.store.list()[2]["invalid"] == "recall"
    cfg.conversation.persist_path = str(cfg.style_abs_path)
    try:
        cfg.dialogue_paths()
    except ValueError:
        pass
    else:
        raise AssertionError("意外允许路径冲突")
    print("配置、在线维护、确认取消、重置成功")


if __name__ == "__main__":
    main()
