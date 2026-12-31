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

"""验证提交唤醒、后台远端阻塞不挡聊天、关闭清理与自动建库起点。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from style_fixtures import directory, seed
from app.config import StyleConfig
from app.conversation import ConversationManager
from app.style.client import StyleCallResult, StyleCallStatus
from app.style.loop import StyleLearner
from app.style.service import StyleService


class BlockingClient:
    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, *, task, system, user, max_tokens, batch=None, validate=None):
        self.entered.set()
        await self.release.wait()
        if task == "explicit_feedback":
            payload = json.loads(user)
            target = payload["targets"][0]
            value = {
                "base_version": payload["base_version"],
                "examined": [target],
                "changes": [{
                    "op": "add", "target_id": None, "merged_ids": [],
                    "content": "老师希望阿洛娜在聊天中保持简短。",
                    "evidence": [{"seq": target["seq"], "revision": target["revision"], "part": None,
                                  "kind": "support", "for_seq": target["seq"], "quote": "以后说话简短点"}],
                    "retain": [], "reason": "老师明确要求。",
                }],
                "candidates": [],
            }
        else:
            payload = json.loads(user)
            value = {"accepted": True, "code": "ok",
                     "summaries": [False] * len(payload["proposal"]["changes"])}
        if validate is not None:
            validate(value)
        return StyleCallResult(StyleCallStatus.OK, call_id="fake", value=value,
                               content=json.dumps(value, ensure_ascii=False))


async def blocked_background(root):
    settings = StyleConfig(enabled=True, backfill_enabled=True, thinking=False,
                           base_url="http://style.test", api_key="key", model="model")
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        store = seed(history, ())
        service = StyleService(store, enabled=True, settings=settings)
        service.history = history
        client = BlockingClient()
        learner = StyleLearner(store, history, settings, client=client)
        service.learner = learner
        history.on_dialogue_commit = service.notify_learning
        await learner.start()
        turn = history.new_round()
        await history.record(turn, "s", "assistant", "好的", method="direct")
        await history.record(turn, "s", "user", "以后说话简短点", method="direct")
        history.finish_round(turn)
        await asyncio.wait_for(client.entered.wait(), 3)
        # 后台网络被卡住时前台仍能读取/发布快照并继续提交消息。
        assert service.snapshot().block == ""
        turn2 = history.new_round()
        await history.record(turn2, "s", "user", "下一句", method="direct")
        history.finish_round(turn2)
        client.release.set()
        for _ in range(50):
            if "保持简短" in service.snapshot().block:
                break
            await asyncio.sleep(0.05)
        assert "保持简短" in service.snapshot().block
        assert store.feedback_status()["completed_seq"] >= 2
        await learner.stop()
        history.on_dialogue_commit = None
        store.close()
    finally:
        history.close()


async def missing_config_auto_create(root):
    settings = StyleConfig(enabled=True, backfill_enabled=True, thinking=True)
    history = ConversationManager(persist_path=root / "dialogue.db")
    try:
        cfg = SimpleNamespace(
            style=settings,
            style_abs_path=root / "style.db",
            dialogue_abs_path=root / "dialogue.db",
            napcat=SimpleNamespace(user_qq_id=""),
        )
        service = StyleService.open(cfg, history, auto_create=True)
        assert service.store is not None and cfg.style_abs_path.is_file()
        await service.start()
        history.append("s", "user", "以后叫我老师", method="direct")
        service.notify_learning()
        await asyncio.sleep(0.2)
        status = service.store.feedback_status()
        assert status["live_after_seq"] == 0
        assert status["pending"] == 1 and status["failed"] == 0
        assert service.store.db.execute("SELECT count(*) FROM publications").fetchone()[0] == 0
        await service.stop()
        service.close()
    finally:
        history.close()


def main():
    root = directory() / "feedback_loop"
    asyncio.run(blocked_background(root / "blocked"))
    asyncio.run(missing_config_auto_create(root / "missing"))
    print("提交通知、后台阻塞不挡前台、启动建库与停止清理通过")


if __name__ == "__main__":
    main()
