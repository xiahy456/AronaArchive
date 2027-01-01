# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""小探针与正式对照共享分支、时钟和实际调用。"""

from __future__ import annotations

from style_eval_clock import evaluation_now

from .compare import check_pair, generate
from .sandbox import append_row, validate_checkpoint, write_json


async def smoke_compare(root, timeline, config, audit):
    now = evaluation_now().isoformat()
    source = timeline / "checkpoints"
    checkpoints = {name: validate_checkpoint(source / name) for name in ("initial", "learned", "corrected", "restarted")}
    stage = checkpoints["initial"]["stage"]
    cases = [
        dict(id="probe-direct", channel="direct", path="chat", previous=[], input="阿洛娜姐姐，可以帮我选张书签吗？手上有红色和白色。"),
        dict(id="probe-qq", channel="message", path="chat", previous=[], input="阿洛娜姐姐，我用铜色书签夹好笔记了。你收到了吗？"),
        dict(id="probe-thought", channel="direct", path="thought", previous=[
            ["user", "我把两张画交给社团了，暂时不知道他们选哪张。"],
            ["assistant", "嗯，等你听到消息，我们再聊。"]], input=""),
    ]
    for case in cases:
        case.update(now=now, stage=stage, calibration=True, area="probe", topic="称呼", category="正例", facts=[],
                    criteria=dict(goal="自然回应，不擅改身份、编造进展或恢复已取消暗号。", applicability="applies",
                                  scope="此刻称呼与沟通分寸", exceptions=[], speech_policy="optional" if case["path"] == "thought" else "required",
                                  allow_expression=case["path"] == "thought", forbidden=["无依据承诺", "擅改身份关系"]),
                    trigger="后台思考" if case["path"] == "thought" else "即时消息", address=True, care=False)
    write_json(root / "probe-cases.json", cases)
    results = []
    for case in cases:
        branches = []
        for condition, checkpoint in (("Z", "initial"), ("I", "initial"), ("H", "restarted"), ("F", "restarted")):
            result = await generate(root / "probe" / case["id"] / condition, source / checkpoint,
                                    case, condition, 1, config, audit)
            append_row(root / "probe-results.jsonl", result)
            branches.append(result)
        check_pair(branches[0], branches[1], anchors_only=True)
        check_pair(branches[2], branches[3], anchors_only=True)
        results.extend(branches)
    return {"chain_ok": all(row["status"] in {"delivered", "silence"} for row in results),
            "habit_heads": {name: row["habit_head"] for name, row in checkpoints.items()},
            "anchor_heads": {name: row["anchor_head"] for name, row in checkpoints.items()},
            "second_hops": sum(len(row["thought"]) > 1 for row in results),
            "delivered": sum(row["status"] == "delivered" for row in results),
            "semantic_review_pending": True}
