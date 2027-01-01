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

"""在新的 Windows 便携包中执行升级及服务生命周期检查。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import zipfile
from contextlib import closing
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SMOKE = """import asyncio, sys, socket, pathlib, uvicorn, httpx, websockets, json
from app.main import app
assert pathlib.Path(sys.executable).is_relative_to(pathlib.Path.cwd())
async def run():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            if task.done():
                await task
                raise RuntimeError('启动失败')
            await asyncio.sleep(.025)
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                assert (await client.get(f'http://127.0.0.1:{port}/health')).json()=={'status':'ok'}
            async with websockets.connect(f'ws://127.0.0.1:{port}/ws') as ws:
                assert json.loads(await ws.recv())['type']=='connected'
                await ws.send(json.dumps({'type':'clear_session'}))
                while 'session cleared' not in await ws.recv():
                    pass
        finally:
            server.should_exit = True
            await task
asyncio.run(asyncio.wait_for(run(),30))
"""


def build(dest):
    assert dest.is_relative_to(ROOT / ".temp") and os.name == "nt"
    build_dir = dest / "build"
    assert not build_dir.exists()
    subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ROOT / "pack-backend.ps1"),
            "-DistDir",
            str(build_dir),
            "-SkipZip",
        ],
        cwd=ROOT,
        check=True,
    )
    assert {p.name for p in (build_dir / "scripts").iterdir()} == {
        "maintain_dialogue.py",
        "maintain_style.py",
        "migrate_dialogue.py",
        "migrate_style_preferences.py",
    }
    assert not list((build_dir / "data/memory").iterdir()) and not list((build_dir / "logs").iterdir())
    template = yaml.safe_load((ROOT / "backend/config.example.yaml").read_text(encoding="utf8"))
    cfg = yaml.safe_load((build_dir / "config.yaml").read_text(encoding="utf-8-sig"))
    for key in ("server", "napcat", "planner", "memory_v2", "conversation", "style"):
        assert cfg[key] == template[key], key
    assert cfg["style"] == dict(
        enabled=True, backfill_enabled=True, thinking=True, base_url="", api_key="", model=""
    )
    assert "thinking" in template["style"] and template["style"]["thinking"] is True
    pkg = dest / "解压 后端"
    archive = dest / "portable.zip"
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for p in build_dir.rglob("*"):
            name = p.relative_to(build_dir)
            assert p.suffix.lower() != ".gguf" and not p.name.lower().startswith("dialogue.db")
            assert p.name not in ("dialogue.json", "dialogue_backups", "server.token")
            assert not p.name.startswith(("style.db", "style-owner.json"))
            z.write(p, name)
        (dest / "manifest.txt").write_text("\n".join(z.namelist()), encoding="utf8")
    with zipfile.ZipFile(archive) as z:
        z.extractall(pkg)
    return pkg


def exercise(pkg):
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "COMSPEC")
    }
    env.update(
        PATH=str(Path(os.environ["SystemRoot"]) / "System32"),
        PYTHONUTF8="1",
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    assert not shutil.which("python", path=env["PATH"])
    python = pkg / "python/python.exe"

    def call(*args, server=False, ok=True, stdin=""):
        variables = env.copy()
        if server:
            variables["PATH"] = os.pathsep.join(
                [str(pkg / "python" / p) for p in ("", "Scripts", "Library/bin", "DLLs")] + [env["PATH"]]
            )
            variables.update(PYTHONPATH=str(pkg), PYTHONHOME=str(pkg / "python"), ARONA_BACKEND_DIR=str(pkg))
        proc = subprocess.run(
            [str(python), *args],
            input=stdin,
            cwd=pkg,
            env=variables,
            timeout=60,
            encoding="utf8",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        print("启动" if server else args, proc.returncode, proc.stdout, flush=True)
        assert (proc.returncode == 0) == ok
        return proc.stdout

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = dict(
        server=dict(host="127.0.0.1", port=port),
        stance=dict(enabled=False),
        life=dict(enabled=False),
        planner=dict(enabled=False),
        model=dict(enabled=False),
        memory_v2=dict(extractor=dict(enabled=False)),
    )
    (pkg / "config.yaml").write_text(json.dumps(config), encoding="utf8")
    memory = pkg / "data/memory"
    target = memory / "dialogue.db"

    def remove_style_files():
        for name in ("style.db", "style-owner.json", "style.db-wal", "style.db-shm"):
            (memory / name).unlink(missing_ok=True)

    call("scripts/migrate_style_preferences.py", "--help")
    call("-c", SMOKE, server=True)
    assert (memory / "style.db").is_file() and (memory / "style-owner.json").is_file()
    if os.environ.get("ARONA_STYLE_STAGE") == "05":
        style = "scripts/maintain_style.py"
        status = call(style, "status")
        metadata = json.loads(status[status.index("{"):])
        original = metadata["anchors"]
        assert (original["usage"], original["first_stage"], original["seed_count"], original["compatible"]) == (
            "seeded", "挚友", 6, 6,
        )
        call(style, "anchors", "clear", "--base-version", str(original["head"]), "--reason", "打包测试", "--apply",
             stdin=f'CLEAR ANCHORS {metadata["high"]} {original["head"]}\n')
        call("-c", SMOKE, server=True)
        with closing(sqlite3.connect(memory / "style.db")) as db:
            assert db.execute("""SELECT m.seed_version,p.count FROM anchor_meta m
                                 JOIN anchor_publications p ON p.version=m.head""").fetchone() == (original["seed_version"], 0)
    target.rename(pkg / "fresh.db")
    remove_style_files()
    raw = json.dumps(
        {"entries": [dict(role="user", kind="speech", content="合成一号😀", seq=20)]}, ensure_ascii=False
    ).encode()
    source = memory / "dialogue.json"
    for external in (False, True):
        args = []
        if external:
            source = pkg.parent / "旧版 后端/data/memory/dialogue.json"
            source.parent.mkdir(parents=True)
            args = ["--source", os.path.relpath(source, pkg), "--target", r".\data\memory\dialogue.db"]
        source.write_bytes(raw)
        if not external:
            assert "--dry-run" in call("-m", "app.main", server=True, ok=False)
        tool = "scripts/migrate_dialogue.py"
        call(tool, "--dry-run", *args)
        assert not target.exists()
        assert "迁移成功" in call(tool, *args)
        initial = target.read_bytes()
        assert "核验通过" in call(tool, "--verify-only", *args)
        assert target.read_bytes() == initial
        assert source.read_bytes() == raw
        for _ in range(2):
            call("-c", SMOKE, server=True)
            assert not Path(str(target) + "-wal").exists()
        call("scripts/maintain_dialogue.py", "preview-retention")
        call("scripts/maintain_dialogue.py", "delete", "--all")
        call(tool, "--verify-only", *args)
        if external:
            style = "scripts/maintain_style.py"
            call(style, "init", "--apply")
            data = json.dumps({"content": "测试习惯", "reason": "打包测试"})
            call(style, "add", "--base-version", "0", "--file", "-", "--apply", stdin=data)
            call("-c", SMOKE, server=True)
            assert "测试习惯" in call(style, "list")
            status = call(style, "status")
            meta = json.loads(status[status.index("{"):])
            call(style, "reset", "--apply", stdin=f'RESET {meta["db_id"]} {meta["high"]}\n')
            assert "测试习惯" not in call(style, "list", "--all")
        target.replace(pkg / ("external.db" if external else "same.db"))
        remove_style_files()
        if not external:
            source.rename(pkg / "original.json")
    assert len(list(memory.rglob("original.json"))) == 2
    print("便携包干净 PATH、解压、三步迁移、新装、拒绝启动、重启和文件替换通过")


if __name__ == "__main__":
    exercise(build(Path(os.environ["ARONA_CHECK_DIR"]).resolve()))
