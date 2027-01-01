"""Quick unit smoke for dual-model pieces (V2.4 draft schema)."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import AppConfig, ConversationConfig, PlannerConfig, load_config
from app.conversation import ConversationManager
from app.draft import (
    DraftItem,
    delivers,
)
from app.planner import EMOTION_WHITELIST, normalize_emotion, parse_and_gate_intent, resolve_life_action
from app.planner.client import PlannerClient
from app.planner.prompts import (
    PLANNER_PREFIX_DIRECT,
    PLANNER_PREFIX_INITIATIVE_DIRECT,
    PLANNER_PREFIX_INITIATIVE_RENDERER,
    PLANNER_PREFIX_RENDERER,
    PLANNER_SYSTEM,
    PLANNER_SYSTEM_BASE,
    PLANNER_SYSTEM_DIRECT,
    build_planner_user_message,
    build_thought_motive_block,
    select_planner_system,
)
from app.prompt import (
    LOCAL_MAX_HISTORY_TURNS,
    RENDERER_USER_TAIL,
    build_messages,
    build_renderer_messages,
    clip_inject_chunks,
)
from app.protocol import msg_chat_response


def main() -> None:
    frozen = datetime(2026, 8, 24, 10, 14)
    timed_hist = [
        {
            "role": "user",
            "content": "早上好",
            "time": "2026-08-24T10:14:05",
        },
        {
            "role": "assistant",
            "content": "老师早上好。",
            "time": "2026-08-24T10:14:07",
        },
    ]
    timed_msg = build_planner_user_message(
        user_text="还没睡",
        history=timed_hist,
        memories=[],
        knowledge=[],
        now=frozen,
    )
    assert "[2026年8月24日 10:14:05 面对面交流] 老师：早上好" in timed_msg
    assert "[2026年8月24日 10:14:07 面对面交流] 阿洛娜：老师早上好。" in timed_msg
    assert "内部时序依据" in PLANNER_SYSTEM

    untimed_msg = build_planner_user_message(
        user_text="还没睡",
        history=[
            {"role": "user", "content": "早上好"},
            {"role": "assistant", "content": "老师早上好。"},
        ],
        memories=[],
        knowledge=[],
        now=frozen,
    )
    assert "老师：早上好" in untimed_msg
    assert "[2026年8月24日" not in untimed_msg.split("【近期对话】", 1)[1].split(
        "【老师本轮消息】", 1
    )[0]

    conv = ConversationManager()
    conv.append("s1", "user", "早上好", at=datetime(2026, 8, 24, 10, 14, 5))
    conv.append("s1", "assistant", "老师早上好。", at=datetime(2026, 8, 24, 10, 14, 7))
    stored = conv.get_history("s1")
    assert stored[0]["time"] == "2026-08-24T10:14:05"
    assert stored[1]["time"] == "2026-08-24T10:14:07"
    from_store = build_planner_user_message(
        user_text="还没睡",
        history=stored,
        memories=[],
        knowledge=[],
        now=frozen,
    )
    assert "[2026年8月24日 10:14:05 面对面交流] 老师：早上好" in from_store
    assert "[2026年8月24日 10:14:07 面对面交流] 阿洛娜：老师早上好。" in from_store

    now = datetime(2026, 8, 24, 18, 0, 0)
    # 6h 内已超过 2N：返回全部 6h 内消息（可超 2N）
    over = ConversationManager(max_history_turns=2, planner_history_hours=6.0)
    for i in range(5):
        over.append(
            "s1",
            "user",
            f"近窗老师{i}",
            at=now - timedelta(hours=1, minutes=50 - i),
        )
        over.append(
            "s1",
            "assistant",
            f"近窗阿洛娜{i}",
            at=now - timedelta(hours=1, minutes=49 - i),
        )
    over_hist = over.get_planner_history("s1", now=now)
    assert len(over_hist) == 10
    assert over_hist[0]["content"] == "近窗老师0"
    assert over_hist[-1]["content"] == "近窗阿洛娜4"
    assert len(over.get_history("s1")) == 4

    # 6h 内不足：向前补足到恰好 2N，顺序正确
    pad = ConversationManager(max_history_turns=2, planner_history_hours=6.0)
    pad.append("s1", "user", "旧老师A", at=now - timedelta(hours=10))
    pad.append("s1", "assistant", "旧阿洛娜A", at=now - timedelta(hours=9, minutes=59))
    pad.append("s1", "user", "旧老师B", at=now - timedelta(hours=8))
    pad.append("s1", "assistant", "旧阿洛娜B", at=now - timedelta(hours=7, minutes=59))
    pad.append("s1", "user", "近老师", at=now - timedelta(hours=1))
    pad.append("s1", "assistant", "近阿洛娜", at=now - timedelta(minutes=50))
    pad_hist = pad.get_planner_history("s1", now=now)
    assert [m["content"] for m in pad_hist] == [
        "旧老师B",
        "旧阿洛娜B",
        "近老师",
        "近阿洛娜",
    ]

    # 总库存不足 2N：返回全部可得消息
    short = ConversationManager(max_history_turns=3, planner_history_hours=6.0)
    short.append("s1", "user", "唯一老师", at=now - timedelta(hours=1))
    short.append("s1", "assistant", "唯一阿洛娜", at=now - timedelta(minutes=50))
    short_hist = short.get_planner_history("s1", now=now)
    assert [m["content"] for m in short_hist] == ["唯一老师", "唯一阿洛娜"]

    # 无时间戳/坏时间戳：不进 6h 窗，仅作补足候选
    bad = ConversationManager(max_history_turns=2, planner_history_hours=6.0)
    bad.append("s1", "user", "坏时间老师", at=now - timedelta(hours=1))
    bad.append("s1", "assistant", "坏时间阿洛娜", at=now - timedelta(minutes=50))
    assert bad._store is not None
    with bad._store.transaction(write=True) as db:
        db.executemany("UPDATE dialogue_entries SET time=?,occurred_at=NULL WHERE seq=?", [("not-a-time", 1), ("", 2)])
    bad.append("s1", "user", "近老师2", at=now - timedelta(minutes=30))
    bad.append("s1", "assistant", "近阿洛娜2", at=now - timedelta(minutes=20))
    bad_hist = bad.get_planner_history("s1", now=now)
    assert [m["content"] for m in bad_hist] == [
        "坏时间老师",
        "坏时间阿洛娜",
        "近老师2",
        "近阿洛娜2",
    ]
    assert ConversationConfig().planner_history_hours == 6.0
    assert AppConfig().conversation.planner_history_hours == 6.0

    assert normalize_emotion("SMILE") == "smile"
    assert normalize_emotion("nope") == "normal"

    legacy = parse_and_gate_intent(
        '{"user_emotion":"沮丧","topic":"考试","stance":"共情",'
        '"must_say":["安慰"],"must_not":[],"facts_to_use":[],'
        '"tone":"温柔","length":"1-2句","arona_emotion":"smile"}'
    )
    assert legacy is None

    raw = (
        '{"draft":[{"emotion":"smile"},{"text":"考试让老师很沮丧，我陪在老师身边。"}],'
        '"user_act":"affection"}'
    )
    card = parse_and_gate_intent(raw)
    assert card is not None
    assert card.text.startswith("考试")
    assert card.emotion == "smile"
    assert card.speaks is True
    assert not hasattr(card, "followup_ok")
    assert not hasattr(card, "user_act")
    assert card.items[0].kind == "emotion"
    assert card.items[1].value == "考试让老师很沮丧，我陪在老师身边"

    cfg = load_config()
    assert cfg.planner.vision_model == "deepseek-flash"
    hist = [
        {"role": "user", "content": "上一轮老师"},
        {"role": "assistant", "content": "上一轮阿洛娜"},
    ]
    msgs = build_renderer_messages(
        cfg,
        draft=card.items[1].value,
        history=hist,
        max_history_turns=2,
    )
    assert len(msgs) == 2
    assert msgs[0]["role"] == "system"
    assert msgs[1]["role"] == "user"
    assert "上一轮老师" not in msgs[1]["content"]
    assert "【意图草稿】" in msgs[-1]["content"]
    assert "【老师原话】" not in msgs[-1]["content"]
    assert "【系统事件】" not in msgs[-1]["content"]
    assert "【回复意图卡】" not in msgs[-1]["content"]
    assert card.items[1].value in msgs[-1]["content"]
    assert "意图草稿" in msgs[0]["content"] or "【意图草稿】" in msgs[-1]["content"]

    hist_local = []
    for i in range(6):
        hist_local.append({"role": "user", "content": f"老师第{i + 1}轮"})
        hist_local.append({"role": "assistant", "content": f"阿洛娜第{i + 1}轮"})
    local_msgs = build_messages(
        cfg,
        user_text="本轮",
        history=hist_local,
        memories=[],
        knowledge=[],
    )
    hist_in_prompt = local_msgs[1:-1]
    assert len(hist_in_prompt) == LOCAL_MAX_HISTORY_TURNS * 2
    assert hist_in_prompt[0]["content"] == "[面对面交流] 老师第3轮"
    assert hist_in_prompt[-1]["content"] == "[面对面交流] 阿洛娜第6轮"
    assert local_msgs[-1]["content"] == "本轮"

    follow = parse_and_gate_intent(
        '{"draft":[{"text":"光环是阿洛娜身份的一部分，我可以慢慢讲给老师听。"}],'
        '"followup_ok":true}'
    )
    assert follow is not None and follow.speaks is True
    assert not hasattr(follow, "followup_ok")

    silent_face = parse_and_gate_intent(
        '{"draft":[{"emotion":"smile"}],"followup_ok":true}'
    )
    assert silent_face is not None
    assert silent_face.speaks is False
    assert not hasattr(silent_face, "user_act")
    assert not hasattr(silent_face, "followup_ok")
    assert silent_face.emotion == "smile"
    assert resolve_life_action(silent_face) == "emotion_only"
    assert resolve_life_action(silent_face, suggested_silence=True) == "continue_activity"
    silent_empty = parse_and_gate_intent('{"draft":[],"followup_ok":true}')
    assert silent_empty is not None
    assert silent_empty.emotion == "normal"
    assert resolve_life_action(silent_empty) == "continue_activity"
    assert resolve_life_action(None) == "speak"

    # 缺 draft 键：硬失败，走本地回落
    assert parse_and_gate_intent('{"followup_ok":false}') is None

    extra_field = parse_and_gate_intent(
        '{"draft":[{"text":"好的老师。"}],"followup_ok":false,'
        '"user_act":"affection","method":"direct"}'
    )
    assert extra_field is not None
    assert not hasattr(extra_field, "user_act")
    assert extra_field.method == "direct"
    assert extra_field.text == "好的老师"  # 句尾标点被去除

    m = msg_chat_response("ok", emotion="shy")
    assert m["emotion"] == "shy"
    assert m["content"] == [{"text": "ok"}]
    assert msg_chat_response("", emotion="shy")["content"] == []
    assert msg_chat_response([], emotion="shy")["content"] == []
    items_wire = msg_chat_response(
        [DraftItem("emotion", "smile"), DraftItem("text", "老师好")]
    )["content"]
    assert items_wire == [{"emotion": "smile"}, {"text": "老师好"}]

    # 通道化可投递判定：message 能只发一个表情包，direct 必须有台词
    assert not delivers([], method="message")
    assert not delivers([], method="direct")
    assert not delivers([DraftItem("emotion", "smile")], method="direct")
    assert delivers(
        [DraftItem("emotion", "94c8ffa6977fd17e8b180b312cdddc28")],
        method="message",
    )
    assert delivers([DraftItem("text", "老师好")], method="direct")
    assert not delivers([DraftItem("text", "")], method="direct")

    assert "什亭之匣" in PLANNER_SYSTEM
    assert "温柔活泼" in PLANNER_SYSTEM
    assert "规划参谋" in PLANNER_SYSTEM
    assert "draft 是一个 Json 对象数组" in PLANNER_SYSTEM
    assert "按照语义进行分句" in PLANNER_SYSTEM
    assert "去除每个句子的末尾句号" in PLANNER_SYSTEM
    assert "reply_ok" not in PLANNER_SYSTEM
    assert "arona_emotion" not in PLANNER_SYSTEM
    assert "life_action" not in PLANNER_SYSTEM
    for prompt in (
        PLANNER_SYSTEM,
        PLANNER_SYSTEM_DIRECT,
        select_planner_system(renderer_enabled=True, initiative=True),
        select_planner_system(renderer_enabled=False, initiative=True),
    ):
        assert "followup_ok" not in prompt
        assert "user_act" not in prompt
    assert 'JSON：{"draft": [{"text": "..."}, ...], "method": "direct" | "message"}' in PLANNER_SYSTEM
    assert "打电话" in PLANNER_SYSTEM
    assert "屏幕互动" in PLANNER_SYSTEM
    assert "【当前时间】" in PLANNER_SYSTEM
    assert "非必要时不把完整公历年月日念出来" in PLANNER_SYSTEM
    assert PLANNER_SYSTEM == PLANNER_PREFIX_RENDERER + PLANNER_SYSTEM_BASE
    assert PLANNER_SYSTEM_DIRECT == PLANNER_PREFIX_DIRECT + PLANNER_SYSTEM_BASE
    assert PLANNER_SYSTEM_BASE in PLANNER_SYSTEM
    assert PLANNER_SYSTEM_BASE in PLANNER_SYSTEM_DIRECT
    assert select_planner_system(renderer_enabled=True) == PLANNER_SYSTEM
    assert select_planner_system(renderer_enabled=False) == PLANNER_SYSTEM_DIRECT
    assert "亲密语境下害羞、撒娇" in select_planner_system(renderer_enabled=True)
    for prompt in (PLANNER_SYSTEM, PLANNER_SYSTEM_DIRECT):
        assert "## 个性化补丁" not in prompt
        assert "个性化补丁" not in prompt
        assert "没有额外称呼或说话习惯" not in prompt
        assert "不要自造昵称" not in prompt
    assert "不说教、不长篇、不列点、不做分析报告" in select_planner_system(renderer_enabled=True)
    friend = select_planner_system(renderer_enabled=True, stage="朋友")
    lover = select_planner_system(renderer_enabled=True, stage="恋人")
    assert "助手与朋友" in friend
    assert "助手与恋人" in lover
    assert "## 边界" in friend and "## 边界" in lover
    assert "明确或隐晦的自伤" in PLANNER_SYSTEM
    assert "明确或隐晦的自伤" in PLANNER_SYSTEM_DIRECT
    assert "draft 不得为空" in PLANNER_SYSTEM
    assert "第三人" in PLANNER_SYSTEM
    assert "不要当成老师本人处于危机" in PLANNER_SYSTEM
    assert "记忆/知识只取与本轮直接相关的" in PLANNER_SYSTEM
    assert "记忆/知识只取与本轮直接相关的" in PLANNER_SYSTEM_DIRECT
    assert "先认错再纠正" in PLANNER_SYSTEM_BASE
    assert "硬撑" in PLANNER_SYSTEM_BASE
    assert "禁止编造更正" in PLANNER_SYSTEM_BASE
    assert "先认错再纠正" in PLANNER_SYSTEM
    assert "先认错再纠正" in PLANNER_SYSTEM_DIRECT
    frozen = datetime(2026, 8, 24, 10, 14)
    user_msg = build_planner_user_message(
        user_text="谢谢你，阿洛娜。",
        history=[],
        memories=[],
        knowledge=[],
        now=frozen,
    )
    assert "【当前时间】2026年8月24日 星期一 10:14" in user_msg
    assert user_msg.index("【当前时间】") < user_msg.index("【长期记忆】")
    assert "【老师本轮消息】" in user_msg

    import inspect
    from types import SimpleNamespace

    from app.orchestrator import Orchestrator

    assert "patch" not in inspect.signature(PlannerClient.plan).parameters
    assert "patch" not in inspect.signature(select_planner_system).parameters
    legacy_marker = "LEGACY_STANCE_PATCH_MARKER_4C2A"
    preference = "老师希望被叫Sensei。"
    state_msg = build_planner_user_message(
        user_text="在吗",
        history=[],
        memories=[],
        knowledge=[],
        now=frozen,
        state_block=f"【老师当前情况】\n- {preference}",
    )
    assert f"【老师当前情况】\n- {preference}" in state_msg
    for banned in (legacy_marker, "个性化补丁", "没有额外称呼或说话习惯"):
        assert banned not in state_msg
    state_args = Orchestrator._stance_args(
        SimpleNamespace(
            stance=SimpleNamespace(
                committed_stage="挚友", personal_patch=legacy_marker
            )
        )
    )
    assert state_args == {"stage": "挚友"} and "patch" not in state_args
    for banned in ("个性化补丁", "没有额外称呼或说话习惯"):
        assert banned not in user_msg
        assert banned not in PLANNER_SYSTEM_BASE
    assert "【阿洛娜主要人设】" not in user_msg
    assert "must_say" not in user_msg
    assert "先决定本轮要不要开口" in user_msg
    assert "电脑屏幕截图" not in user_msg
    assert "life_action" not in PLANNER_SYSTEM
    assert "禁止把【阿洛娜此刻】或【未出口的心事】写进 draft" in PLANNER_SYSTEM
    life_msg = build_planner_user_message(
        user_text="老师回来了",
        history=[],
        memories=[],
        knowledge=[],
        now=frozen,
        life_block="【阿洛娜此刻】正在教室发呆",
    )
    assert "【阿洛娜此刻】正在教室发呆" in life_msg
    assert life_msg.index("【阿洛娜此刻】") < life_msg.index("【老师本轮消息】")
    assert "突然加入的事件" in life_msg
    assert "禁止把【阿洛娜此刻】或【未出口的心事】写进 draft" in life_msg
    motive = build_thought_motive_block("老师还在吗")
    motive_msg = build_planner_user_message(
        user_text="这段不该出现",
        history=[],
        memories=[],
        knowledge=[],
        now=frozen,
        life_block="【阿洛娜此刻】正在想事情",
        motive_block=motive,
    )
    assert "【老师本轮消息】" not in motive_msg
    assert "这段不该出现" not in motive_msg
    assert "突然加入的事件" not in motive_msg
    assert "若老师问起自己在做什么" not in motive_msg
    assert "【输入性质】" in motive_msg
    assert "【输出前自检】" in motive_msg
    assert "【阿洛娜想到的事情】\n老师还在吗" in motive_msg
    assert "不是一条等着回应的老师消息" in motive_msg
    assert "没有被实际提供的图片、截图或物件细节" in motive_msg
    assert "【对话状态】" in motive_msg
    assert "老师最近没有新消息" in motive_msg
    assert "【阿洛娜此刻】是你开口前的活动，不是旁白" in motive_msg
    assert "禁止把【阿洛娜此刻】或【未出口的心事】写进 draft" in motive_msg
    assert motive_msg.index("【阿洛娜此刻】") < motive_msg.index("【输入性质】")
    assert motive_msg.index("【对话状态】") < motive_msg.index("【阿洛娜想到的事情】")
    assert "【阿洛娜想到的事情】\n（无）" in build_thought_motive_block("")

    answered_msg = build_planner_user_message(
        user_text="",
        history=[
            {"role": "user", "content": "老师还在吗", "time": "2026-08-24T10:13:05"},
            {"role": "assistant", "content": "在的呀", "time": "2026-08-24T10:13:09"},
        ],
        memories=[],
        knowledge=[],
        now=frozen,
        motive_block=motive,
    )
    assert (
        "老师的最后一条消息已由阿洛娜回复（2026年8月24日 10:13:09）" in answered_msg
    )
    assert "还没有得到回复" not in answered_msg
    assert "【老师本轮消息】" not in answered_msg

    pending_msg = build_planner_user_message(
        user_text="",
        history=[
            {"role": "user", "content": "老师还在吗", "time": "2026-08-24T10:13:05"},
        ],
        memories=[],
        knowledge=[],
        now=frozen,
        motive_block=motive,
    )
    assert "老师的最后一条消息（2026年8月24日 10:13:05）还没有得到回复" in pending_msg

    marker_only_msg = build_planner_user_message(
        user_text="",
        history=[
            {"role": "user", "content": "她想提起：老师还在吗", "time": "2026-08-24T10:13:05"},
            {"role": "assistant", "content": "在的呀", "time": "2026-08-24T10:13:09"},
            {"role": "user", "content": "她想提起：别的事", "time": "2026-08-24T10:14:00"},
        ],
        memories=[],
        knowledge=[],
        now=frozen,
        motive_block=motive,
    )
    assert "老师最近没有新消息" in marker_only_msg

    initiative = select_planner_system(renderer_enabled=True, initiative=True)
    assert "本轮没有新的老师消息" in initiative
    assert "已经得到回复" in initiative
    assert initiative == PLANNER_PREFIX_INITIATIVE_RENDERER + PLANNER_SYSTEM_BASE
    initiative_direct = select_planner_system(renderer_enabled=False, initiative=True)
    assert "本轮没有新的老师消息" in initiative_direct
    assert initiative_direct == PLANNER_PREFIX_INITIATIVE_DIRECT + PLANNER_SYSTEM_BASE
    assert "规划参谋" not in initiative_direct
    assert "本轮没有新的老师消息" not in PLANNER_SYSTEM
    assert "本轮没有新的老师消息" not in PLANNER_SYSTEM_DIRECT

    vision_msg = build_planner_user_message(
        user_text="屏幕上是什么？",
        history=[],
        memories=[],
        knowledge=[],
        now=frozen,
        has_screenshot=True,
    )
    assert "电脑屏幕截图" in vision_msg
    assert "仅在回答需要截图上的信息时" in vision_msg
    assert "先决定本轮要不要开口" in vision_msg
    assert "请输出唯一 JSON 对象。" in vision_msg

    from app.proactive.care import build_care_instruction

    lunch_ins = build_care_instruction("lunch")
    assert "已吃午饭" in lunch_ins
    assert "draft 必须是空数组" in lunch_ins
    assert "正在聊" in lunch_ins
    assert "还在想" in lunch_ins
    breakfast_ins = build_care_instruction("breakfast")
    assert "已吃早饭" in breakfast_ins
    assert "draft 必须是空数组" in breakfast_ins
    assert "正在聊" in breakfast_ins
    assert "还在想" in breakfast_ins
    dinner_ins = build_care_instruction("dinner")
    assert "已吃晚饭" in dinner_ins
    assert "draft 必须是空数组" in dinner_ins
    assert "正在聊" in dinner_ins
    assert "还在想" in dinner_ins
    sleep_ins = build_care_instruction("sleep")
    assert "待会再睡" in sleep_ins
    assert "晚安收束" in sleep_ins
    assert "正在聊" in sleep_ins
    assert "还在想" in sleep_ins

    long_a = "设定甲" * 10
    long_b = "设定乙" * 10
    first_line = f"- {long_a}"
    clipped = clip_inject_chunks([long_a, long_b], len(first_line) + 5)
    assert clipped == [long_a]
    clipped_msg = build_planner_user_message(
        user_text="光环是什么颜色？",
        history=[],
        memories=[],
        knowledge=clipped,
    )
    assert "设定甲" in clipped_msg
    assert "设定乙" not in clipped_msg

    from typing import get_args

    from app.orchestrator import should_record_history_marker
    from app.prompt import format_memory_inject
    from app.taxonomy import MemoryCategory

    assert "arona" not in get_args(MemoryCategory)
    injected = format_memory_inject(
        [{"key": "k1", "content": "老师喜欢蓝色", "category": "preference"}],
        arona_lines=["在教室休息过"],
        max_chars=400,
    )
    assert "【长期记忆】" in injected.block
    assert "【阿洛娜的记忆】" in injected.block
    assert injected.block.index("【长期记忆】") < injected.block.index("【阿洛娜的记忆】")
    assert "在教室休息过" not in injected.contents
    assert not should_record_history_marker("【提醒】")
    assert should_record_history_marker("【摸头】")
    thought_marker = "她想提起：轻轻问一句老师在不在忙"
    assert not should_record_history_marker(thought_marker)
    hidden = build_planner_user_message(
        user_text="帮我打开记事本",
        history=[
            {"role": "user", "content": thought_marker},
            {"role": "assistant", "content": "老师，您现在忙吗？"},
        ],
        memories=[],
        knowledge=[],
    )
    assert thought_marker not in hidden
    assert "阿洛娜：老师，您现在忙吗？" in hidden
    day_msg = build_planner_user_message(
        user_text="你刚才在做什么",
        history=[{"role": "assistant", "content": "该休息了"}],
        memories=[],
        knowledge=[],
        memory_block=injected.block,
        day_block="【阿洛娜的记忆】\n- 从在教室发呆换成在休息",
        now=frozen,
    )
    assert "【提醒】" not in day_msg
    assert "【阿洛娜的一天】" not in day_msg
    head, _, note = day_msg.partition("【阿洛娜的记忆】是她自己的近期摘要")
    assert head.count("【阿洛娜的记忆】") == 1
    assert note.startswith("，可以提起")
    assert "在教室休息过" in day_msg
    assert "从在教室发呆换成在休息" in day_msg
    assert day_msg.index("【近期对话】") < day_msg.index("【阿洛娜的记忆】")

    from app.model_loader import ModelLoader

    warmup_messages = build_renderer_messages(cfg, draft="老师好。")
    assert warmup_messages[0]["role"] == "system"
    assert "意图草稿" in warmup_messages[1]["content"]
    assert RENDERER_USER_TAIL in warmup_messages[1]["content"]

    class _FakeChatLLM:
        def create_chat_completion(self, messages, cache_prompt=False, **kwargs):
            return {"choices": [{"message": {"content": ""}}]}

    loader = ModelLoader()
    loader._llm = _FakeChatLLM()
    loader._configure_prompt_cache()
    assert loader._extra_completion_kwargs.get("cache_prompt") is True

    _ = EMOTION_WHITELIST
    print("ok")


def test_planner_thinking_config() -> None:
    default_cfg = PlannerConfig()
    assert default_cfg.thinking is False
    off = PlannerClient(PlannerConfig(thinking=False, max_tokens=512))
    assert off._thinking_body() == {"type": "disabled"}
    assert off._plan_max_tokens() == 512
    on = PlannerClient(PlannerConfig(thinking=True, max_tokens=512))
    assert on._thinking_body() == {"type": "enabled"}
    assert on._plan_max_tokens() == 8192
    high = PlannerClient(PlannerConfig(thinking=True, max_tokens=16384))
    assert high._plan_max_tokens() == 16384


if __name__ == "__main__":
    main()
    test_planner_thinking_config()
