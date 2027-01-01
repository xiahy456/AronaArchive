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

"""在独立子进程中执行第一阶段检查，保存各脚本结果。"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OFFLINE = [
    f"test_{name}_unit.py"
    for name in """
dialogue_startup llm_logging extract_window memory_v2_dialogue_schedule
memory_v2_extract memory_v2_state_update memory_v2_states memory_v2_commitment
memory_v2_events memory_v2_llm_config memory_v2_migrate memory_v2_switch
planner planner_reasoning thought stance life napcat turntaking interact crisis
lover_message_eval computer_use ws_auth image_input commitment_scan_trace
""".split()
] + ["test_skip_ack.py", "test_interactive_log.py", "eval_memory_v2.py"]
REMOTE = [
    "eval_thought_live.py",
    "eval_dialogue_remote.py",
    "eval_lover_message.py",
    "eval_crisis_response.py",
    "eval_dialogue_pairs.py",
    "eval_dialogue_replay.py",
    "eval_dialogue_delivery.py",
]


def fingerprint():
    digest = hashlib.sha256()
    for base in (ROOT / "data", ROOT / "logs", ROOT / "config.yaml"):
        for path in sorted(base.rglob("*")) if base.is_dir() else [base]:
            if path.is_file():
                digest.update(str(path).encode())
                digest.update(str(path.stat().st_mtime_ns).encode())
                with path.open("rb") as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        digest.update(chunk)
    return digest.hexdigest()


def run(
    script: str,
    dest: Path,
    remote: bool,
    *,
    pairs_dir: Path | None = None,
    arguments=(),
    extra_env: dict[str, str] | None = None,
) -> int:
    dest.mkdir(parents=True, exist_ok=True)
    env = dict(
        os.environ,
        ARONA_CHECK_DIR=str(dest),
        TMP=str(dest),
        TEMP=str(dest),
        TMPDIR=str(dest),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        HF_HOME=str(dest / "hf"),
        HF_HUB_OFFLINE="1",
        ANONYMIZED_TELEMETRY="False",
    )
    env.pop("ARONA_BACKEND_DIR", None)
    evaluation = (extra_env or {}).get("ARONA_STYLE_STAGE") == "06"
    if evaluation:
        for key in tuple(env):
            if key.startswith(("ARONA_LT_", "ARONA_ANCHOR_")) or key == "ARONA_STYLE_LEGACY_NOW":
                env.pop(key)
    if extra_env:
        env.update(extra_env)
    cmd = [sys.executable, "-B", "-X", "utf8", "scripts/" + script, *arguments]
    if pairs_dir is not None:
        cmd.extend(["--pairs-dir", str(pairs_dir)])
    if not remote:
        env["ARONA_BACKEND_DIR"] = str(dest)
        shutil.copyfile(ROOT / "config.example.yaml", dest / "config.example.yaml")
        shutil.copytree(ROOT / "data/knowledge/emoji", dest / "data/knowledge/emoji", dirs_exist_ok=True)
        # sitecustomize 也约束被测脚本启动的 Python 子进程。
        (dest / "sitecustomize.py").write_text(
            """import sys, pathlib
def audit(event, args):
    if event == 'socket.getaddrinfo' or (event == 'socket.connect' and isinstance(args[1],tuple)):
        host = args[0] if event=='socket.getaddrinfo' else args[1][0]
        if host not in (None, "localhost", "::1", "127.0.0.1", '0.0.0.0', '::'):
            pathlib.Path(__file__).with_name("network-attempt").touch()
            raise RuntimeError("offline test attempted external connection")
sys.addaudithook(audit)
             """,
            encoding="utf-8",
        )
        env["PYTHONPATH"] = os.pathsep.join((str(dest), str(ROOT)))
    else:
        if script in ("eval_lover_message.py", "eval_crisis_response.py"):
            cmd.extend(["--out-dir", str(dest / "results")])
        # 不保存端点、请求正文、认证头、响应内容或推理过程。
        (dest / "sitecustomize.py").write_text(
            """import httpx, json, pathlib, time
original = httpx.AsyncClient.send
async def record(self, request, *args, **kwargs):
    row = {'model': None, 'temperature': None, 'max_tokens': None, 'thinking': None, 'read_timeout': None}
    try:
        payload = json.loads(request.content)
        if isinstance(payload, dict):
            row.update({k: payload.get(k) for k in ('model', 'temperature', 'max_tokens')})
            thinking = payload.get('thinking')
            if isinstance(thinking, dict) and isinstance(thinking.get('type'), str):
                row['thinking'] = thinking['type']
        timeout = request.extensions.get('timeout')
        if isinstance(timeout, dict):
            row['read_timeout'] = timeout.get('read')
    except (ValueError, TypeError, AttributeError):
        pass
    start = time.monotonic()
    try:
        response = await original(self, request, *args, **kwargs)
        row['status'] = response.status_code
        if response.is_success and response.is_stream_consumed:
            try:
                body = response.json()
                usage = body.get('usage') if isinstance(body, dict) else None
                if isinstance(usage, dict):
                    row['usage'] = {k: v for k, v in usage.items() if type(v) is int and v >= 0}
            except (ValueError, TypeError, AttributeError):
                pass
        return response
    except Exception as exc:
        row['error'] = type(exc).__name__
        raise
    finally:
        row['elapsed'] = time.monotonic()-start
        with pathlib.Path(__file__).with_name('requests.jsonl').open('a', encoding='utf8') as f:
            print(json.dumps(row),file=f)
httpx.AsyncClient.send = record
""",
            encoding="utf-8",
        )
        env["PYTHONPATH"] = os.pathsep.join((str(dest), str(ROOT)))
        if evaluation:
            # 专项另按实际用途校验设置。共用脚本也不允许请求配置外的地址。
            with (dest / "sitecustomize.py").open("a", encoding="utf8") as hook:
                hook.write(
                    """
import hashlib, logging, os, socket, sys
from app.config import load_config
config_path = pathlib.Path.cwd() / 'config.yaml'
template_path = config_path.with_name('config.example.yaml')
def config_hashes():
    return [hashlib.sha256(path.read_bytes()).digest() for path in (config_path, template_path) if path.is_file()]
def allowed_services(cfg):
    segments = (cfg.planner, cfg.style, cfg.memory_v2.extractor)
    return {(url.scheme, url.host.lower(), url.port, url.path) for item in segments if item.base_url
            for url in [httpx.URL(item.base_url.rstrip('/') + '/chat/completions')]
            if url.scheme in ('http', 'https') and url.host and not url.userinfo and not url.query and not url.fragment}
try:
    before = config_hashes()
    permitted = allowed_services(load_config(config_path)) if config_path.is_file() else set()
except (ValueError, OSError, httpx.InvalidURL):
    before, permitted = [], set()
addresses = set()
hosts = {endpoint[1] for endpoint in permitted}
ports = {endpoint[2] or (443 if endpoint[0] == 'https' else 80) for endpoint in permitted}
def hostname(host):
    return host.decode('ascii').lower() if isinstance(host, bytes) else host.lower() if isinstance(host, str) else host
getaddrinfo = socket.getaddrinfo
def lookup(host, *args, **kwargs):
    rows = getaddrinfo(host, *args, **kwargs)
    if hostname(host) in hosts:
        addresses.update(row[4][0] for row in rows)
    return rows
socket.getaddrinfo = lookup
def audit(event, args):
    local = {None, 'localhost', '::1', '127.0.0.1', '0.0.0.0', '::'}
    if event == 'socket.getaddrinfo':
        ok = hostname(args[0]) in local | hosts
    elif event == 'socket.connect' and isinstance(args[1], tuple):
        host = hostname(args[1][0])
        ok = host in local or (host in addresses | hosts and args[1][1] in ports)
    else:
        return
    if not ok:
        pathlib.Path(__file__).with_name('network-attempt').touch()
        raise RuntimeError('拒绝访问评测配置之外的服务')
sys.addaudithook(audit)
logging.getLogger('httpx').setLevel(logging.WARNING)
for key in tuple(os.environ):
    if key.upper() in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY'):
        os.environ.pop(key)
async def checked(client, request, *args, **kwargs):
    url = request.url
    if len(before) != 2 or config_hashes() != before:
        pathlib.Path(__file__).with_name('configuration-changed').touch()
        raise RuntimeError('远端评测配置已变化')
    if (url.scheme, url.host, url.port, url.path) not in permitted or url.query:
        pathlib.Path(__file__).with_name('network-attempt').touch()
        raise RuntimeError('拒绝访问评测配置之外的服务')
    return await record(client, request, *args, **kwargs)
httpx.AsyncClient.send = checked
"""
                )
    with (dest / "console.txt").open("wb") as out:
        result = subprocess.run(cmd, cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT)
    if (dest / "network-attempt").exists() or (dest / "configuration-changed").exists():
        return 1
    return result.returncode or int(remote and not (dest / "requests.jsonl").exists())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "mode", choices=("offline", "remote", "performance", "baseline", "portable", "renderer", "blind")
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--source-run-id", help="盲评使用的既有合成配对运行编号")
    parser.add_argument("--only", nargs="+")
    args = parser.parse_args()
    if not args.run_id.replace("-", "").replace("_", "").isalnum():
        parser.error("非法运行编号")
    base = ROOT.parent / ".temp/style-learning/01"
    pairs_dir = None
    if args.mode == "blind":
        source = args.source_run_id or ""
        if not source.replace("-", "").replace("_", "").isalnum():
            parser.error("盲评需要 --source-run-id")
        pairs_dir = base / source / "remote/eval_dialogue_pairs"
        if (
            not pairs_dir.resolve().is_relative_to(base.resolve())
            or not (pairs_dir / "blind.jsonl").is_file()
        ):
            parser.error("找不到合成配对记录")
    elif args.source_run_id:
        parser.error("--source-run-id 仅用于 blind 模式")
    root = base / args.run_id / args.mode
    root.mkdir(parents=True, exist_ok=False)
    scripts = list(OFFLINE)
    if args.mode == "offline":
        scripts.extend(
            sorted(
                p.name for p in (ROOT / "scripts").glob("test_dialogue_*_unit.py") if p.name not in scripts
            )
        )
    if args.mode == "remote":
        scripts = REMOTE
    if args.mode == "blind":
        scripts = ["eval_dialogue_blind.py"]
    if args.mode == "performance":
        scripts = ["benchmark_dialogue.py"]
    if args.mode == "portable":
        scripts = ["check_dialogue_portable.py"]
    if args.mode == "renderer":
        scripts = ["check_dialogue_renderer.py"]
    if args.only:
        if set(args.only) - set(scripts):
            parser.error("请指定本模式的脚本")
        scripts = args.only
    before = fingerprint()
    report = [
        f"# {args.mode} · {args.run_id}",
        f"Python {sys.version.split()[0]} / SQLite {sqlite3.sqlite_version} / {time.tzname}",
        f"启动前摘要：{before}",
    ]
    failed = False
    for script in scripts:
        start = time.monotonic()
        code = run(script, root / Path(script).stem, args.mode in ("remote", "blind"), pairs_dir=pairs_dir)
        failed |= bool(code)
        line = f"- python scripts/{script}：退出码 {code}，{time.monotonic() - start:.2f}s"
        report.append(line)
        print(line, flush=True)
    after = fingerprint()
    failed |= before != after
    report.extend([f"结束后摘要：{after}", "失败" if failed else "脚本执行完成，行为判定见专项记录。"])
    (root / "report.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
