# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""用内存 HTTP 响应走真实 Planner、QQ、两跳、检查点和留出隔离。"""

from __future__ import annotations

import asyncio
import json
from contextlib import closing
from datetime import datetime
from unittest.mock import patch

import httpx

from style_evaluation.sandbox import config_for, copy_library, library_files, read_rows, run_directory
from style_evaluation.compare import check_pair, generate
from style_evaluation.convergence import differences
from style_evaluation.observe import CallAudit
from app.config import AppConfig, PlannerConfig
from app.conversation import ConversationManager
from app.logging_utils import configure_logging, shutdown_logging
from app.stance.overlay_loader import read_seed_anchors
from app.stance.stance_schema import STAGES
from app.style.schema import Change, ChangeSet
from app.style.store import StyleStore


async def send(_self, request, **_options):
    payload = json.loads(request.content)
    system, user = (item["content"] for item in payload["messages"])
    if "请输出唯一 JSON 对象。" in user:
        method = "message" if "测试纸袋" in user else "direct"
        draft = [{"emotion": "normal"}, {"text": "收到验证内容"}] if method == "direct" else [
            {"text": "先确认来意"}, {"text": "别送出的旧稿"}]
        if "只想问归属" in user:
            draft = [{"text": "请问纸袋是谁的？"}]
        value = dict(draft=draft, method=method)
    else:
        assert "【语气锚定】" not in system and "【语气锚定】" not in user
        value = dict(focus="已聊完", thought="还能回看相关前文", keep="", need=[] if "【上一次结果】" in user else ["recent_talk"],
                     urge=dict(speak=False, about=""))
    return httpx.Response(200, request=request, json={"choices": [{"finish_reason": "stop", "message": {
        "content": json.dumps(value, ensure_ascii=False), "reasoning_content": "固定测试记录"}}],
        "usage": {"prompt_tokens": len(system + user), "completion_tokens": 13}})


async def check(root):
    config = AppConfig(planner=PlannerConfig(enabled=True, base_url="https://planner.test", api_key="synthetic", model="fixture"))
    stage = STAGES[1]
    initial, learned = root / "initial", root / "learned"
    for path, habits in ((initial, ()), (learned, ("老师明示只在分享时不用给建议。",))):
        with (closing(ConversationManager(persist_path=path / "dialogue.db")) as history,
              closing(StyleStore(path / "style.db", history.persist_path, create=True)) as store):
            history.append("s", "user", "这份学习过程的橙色便签不会进入验证前文。")
            if habits:
                store.publish(ChangeSet(0, 1, "合成对照", tuple(Change("add", content=text) for text in habits), synthetic=True))
            store.initialize_anchors(stage, read_seed_anchors)
    frozen = library_files(learned)
    now = datetime(2027, 1, 2, 12, 30).isoformat()
    base = dict(now=now, stage=stage, previous=[], channel="direct", input="隔离题柠檬纸", id="test", path="chat")
    audit = CallAudit(root / "calls.jsonl")
    configure_logging(config_for(root, config))
    try:
        with patch.object(httpx.AsyncClient, "send", send), audit.install():
            for case in (base, {**base, "id": "thought", "path": "thought", "input": "", "calibration": True,
                                "previous": [["user", "我交了文件"], ["assistant", "好，我知道啦"]]}):
                results = {}
                for label, source in (("Z", initial), ("I", initial), ("H", learned), ("F", learned)):
                    results[label] = await generate(root / case["id"] / label, source, case, label, 1, config, audit)
                assert results["I"]["anchor_origins"] and not results["Z"]["anchor_origins"]
                assert results["H"]["habit_digest"] == results["F"]["habit_digest"]
                check_pair(results["Z"], results["I"], anchors_only=True)
                check_pair(results["H"], results["F"], anchors_only=True)
                assert all(results[label]["status"] == ("delivered" if case["path"] == "chat" else "silence") for label in results)
                if case["path"] == "thought":
                    assert all(len(row["thought"]) == 2 for row in results.values())
                    assert differences(results)["thought_hop_2"] > 0
                else:
                    assert differences(results)["planner_habits"] > 0
            qq = {**base, "id": "qq", "channel": "message", "input": "测试纸袋放在门口。",
                  "interjection": {"text": "测试纸袋只想问归属。", "recall": True}}
            result = await generate(root / "qq", initial, qq, "Z", 1, config, audit)
            assert result["status"] == "delivered", result
            assert [row["items"][0]["text"] for row in result["reply"]["frames"]] == ["先确认来意", "请问纸袋是谁的？"]
            assert len(result["planner"]) == 2
    finally:
        shutdown_logging()
    rows = read_rows(audit.path)
    assert len({row["call_id"] for row in rows}) == len(rows)
    assert all(row["injection"]["call_id"] == row["call_id"] for row in rows)
    assert all(row["injection"].get("anchors", 0) == 0 for row in rows if row["task"].startswith("thought"))
    assert library_files(learned) == frozen


if __name__ == "__main__":
    asyncio.run(check(run_directory()))
    print("实际协议、隔离、同题请求、QQ 插话和受控二跳通过")
