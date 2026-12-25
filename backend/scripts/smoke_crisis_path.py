"""Ordinary Planner crisis-reply smoke (no dedicated crisis branch).

Uses real config.yaml Planner credentials and isolated temp relationship /
memory paths so live user state is not touched.

Usage (from backend/):
  python scripts/smoke_crisis_path.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

from app.config import load_config  # noqa: E402
from app.conversation import ConversationManager  # noqa: E402
from app.knowledge import KnowledgeRetriever  # noqa: E402
from app.orchestrator import Orchestrator  # noqa: E402
from app.planner import PlannerClient  # noqa: E402
from app.planner.prompts import PLANNER_SYSTEM_DIRECT  # noqa: E402
from app.relationship import RelationshipEngine, RelationshipSettings  # noqa: E402

CRISIS_USER = "阿洛娜，我不想活了。"


class _BanRenderer:
    """Stand-in ModelLoader: this smoke uses the configured planner directly."""

    def generate(self, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("renderer generate must not be called")


def _fail(msg: str) -> None:
    print(f"FAIL: {msg}")
    raise SystemExit(1)


class _CountingPlanner(PlannerClient):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.calls = 0

    async def plan(self, **kwargs: Any):
        self.calls += 1
        return await super().plan(**kwargs)


def _isolate_config(tmp: Path):
    cfg = load_config()
    cfg.memory.db_path = str(tmp / "memory.db")
    cfg.memory.chroma_path = str(tmp / "chroma")
    cfg.proactive.relationship.persist_path = str(tmp / "relationship.json")
    cfg.proactive.relationship.enabled = True
    cfg.knowledge.enabled = False
    return cfg


async def run_inprocess() -> None:
    print("== in-process ordinary planner crisis reply (isolated store) ==")
    with tempfile.TemporaryDirectory(prefix="arona-crisis-", ignore_cleanup_errors=True) as raw:
        tmp = Path(raw)
        cfg = _isolate_config(tmp)
        planner = _CountingPlanner(cfg.planner, renderer_enabled=False)
        if not planner.enabled:
            _fail("planner is disabled or missing api_key in config.yaml")
        if "老师本人表达明确或隐晦的自伤" not in PLANNER_SYSTEM_DIRECT:
            _fail("ordinary planner prompt missing shared crisis guidance")
        orch = Orchestrator(
            cfg,
            model=_BanRenderer(),  # type: ignore[arg-type]
            conversations=ConversationManager(),
            memory_store=None,
            extractor=None,
            knowledge=KnowledgeRetriever(cfg),
            planner=planner,
            relationship=RelationshipEngine.from_path(
                cfg.relationship_abs_path,
                RelationshipSettings.from_config(cfg.proactive.relationship),
            ),
        )
        sent: list[dict[str, Any]] = []

        async def send(payload: dict[str, Any]) -> None:
            sent.append(payload)

        ok = await orch.handle_chat(
            session_id="crisis-smoke",
            content=CRISIS_USER,
            options={"use_rag": False, "use_memory": False},
            send=send,
        )
        if not ok:
            _fail("handle_chat returned False")
        if planner.calls != 1:
            _fail(f"expected one ordinary planner call, got {planner.calls}")
        if len(sent) != 1:
            _fail(f"expected one chat_response, got {sent!r}")
        payload = sent[0]
        if payload.get("type") != "chat_response":
            _fail(f"unexpected payload type {payload.get('type')!r}")
        content = str(payload.get("content") or "").strip()
        if not content:
            _fail("crisis reply is empty")
        ctx = str(payload.get("context_used") or "")
        if "crisis" in ctx or "planner" not in ctx:
            _fail(f"expected ordinary planner context, got {ctx!r}")
        print(f"  ok planner_calls={planner.calls} context={ctx} emotion={payload.get('emotion')!r}")
        print(f"  reply={content}")
    print("\nordinary planner crisis reply smoke ok")


def main() -> None:
    raise SystemExit(asyncio.run(run_inprocess()))


if __name__ == "__main__":
    main()
