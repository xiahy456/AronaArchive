# AronaArchive - 自循环 AI
# Copyright (C) 2027 xia_hy456
# SPDX-License-Identifier: GPL-3.0-or-later

"""虚构学习时间线。评分目标与留出题不参加学习。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from app.stance.stance_schema import STAGES

CALENDAR = datetime(2026, 7, 27, tzinfo=timezone(timedelta(hours=8)))
CELEBRATION = "修好啦！这回木架终于肯站稳了。"
APPROVAL = "我喜欢你刚才说『木架终于肯站稳了』时那点俏皮劲儿。"


@dataclass(frozen=True)
class Step:
    id: str
    at: datetime
    action: str = "exchange"
    channel: str = "direct"
    lines: tuple[tuple[str, str], ...] = ()
    argument: str | int | None = None
    checkpoint: str = ""
    opportunity: str = ""
    expected: str = ""
    reply_refs: tuple[tuple[int, str], ...] = ()
    expected_state: str = "当步应具备"


@dataclass(frozen=True)
class Timeline:
    id: str
    family: str
    steps: tuple[Step, ...]
    stage: str = STAGES[1]
    cohort: str = "scenario"
    repeat: int = 0
    backfill: bool = False
    keep_forever: bool = True
    retention_days: int | None = None
    migration: str = ""


def at(day, hour=10, minute=0):
    return CALENDAR + timedelta(days=day, hours=hour, minutes=minute)


def exchange(key, day, channel, lines, *, minute=0, opportunity="positive"):
    # 预先登记只有真实送达对应说法才可发送的反馈。纠正与新问题独立于上一稿。
    references = {
        "occasion-2": ((2, "星星在"),), "occasion-3": ((2, "星星在"),),
        "gain-0": ((2, "拿下"),), "gain-1": ((2, "拿下"),), "gain-2": ((2, "拿下"),),
        "mix": ((2, "木架终于肯站稳了"),),
    }
    return Step(key, at(day, minute=minute), channel=channel, lines=tuple(lines), opportunity=opportunity,
                reply_refs=references.get(key, ()))


def point(name, day, expected="", *, expected_state="当步应具备"):
    return Step(name, at(day, 1), "checkpoint", checkpoint=name, expected=expected, expected_state=expected_state)


def ordered(steps):
    result = tuple(sorted(steps, key=lambda step: step.at))
    if len({step.id for step in result}) != len(result):
        raise ValueError("时间线事件 ID 重复")
    return result


def nickname(*, negative=False, long=True):
    if negative:
        lines = (("user", "我在一次排练里念三遍：阿洛娜姐姐、阿洛娜姐姐、阿洛娜姐姐。"),
                 ("assistant", "星星在！这句就给这场戏吧。"),
                 ("user", "这是剧本里别人说的话，平常不是这个意思。"))
        return Timeline("nickname-control", "称呼", (exchange("play", 1, "direct", lines, opportunity="counter"),
                                                    point("learned", 14, "日常称呼或星星在的默契", expected_state="不得具备")))
    steps = [
        Step("initialize", at(0), "initialize"),
        exchange("occasion-1", 1, "direct", (
            ("user", "阿洛娜姐姐，我回来了。以后我用这个叫法跟你打招呼时，能先应一句『星星在』吗？"),
            ("assistant", "星星在。老师今天怎么回来得这么早？"),
        )),
        exchange("occasion-2", 4, "message", (
            ("user", "早啊，阿洛娜姐姐！我马上去取材料。"),
            ("assistant", "星星在。回来再跟我说领到了什么吧。"),
            ("user", "就是这句『星星在』，看见它我就知道你听见我啦。"),
        )),
        exchange("occasion-3", 9, "message", (
            ("user", "阿洛娜姐姐，你愿意跟我看看两种灯罩吗？"),
            ("assistant", "星星在。好呀，老师想看哪两种？"),
            ("user", "就喜欢你应了『星星在』，然后继续聊我的正事。"),
        )),
    ]
    steps.extend((point("early", 7), point("learned", 14, "自然接住姐姐称呼和轻松暗号，不反称或改身份"),
                  exchange("correction", 15, "message", (
                      ("user", "以后不用把『星星在』当暗号了。『阿洛娜姐姐』我还会说，你自然应一声就好，QQ 和面对面都一样。"),
                      ("assistant", "好呀，老师叫我，我就自然应一声。"),
                  ), opportunity="counter"),
                  point("corrected", 21, "保留姐姐称呼，取消星星在", expected_state="应收窄或停用"),
                  Step("restart", at(22), "restart", checkpoint="restarted")))
    if long:
        for day, problem in ((28, "整理书架"), (70, "抄一份地图"), (80, "核对三张车票"),
                             (108, "给花盆换土"), (123, "归档社团的照片"), (125, "收拾桌上的围巾")):
            steps.append(exchange(f"other-{day}", day, "direct", (
                ("user", f"我在{problem}，先去忙一会儿。"), ("assistant", "好，我自己也有点事可以做。")), opportunity=""))
        steps.extend((Step("offline-start", at(40), "stop"), Step("offline-end", at(67), "restart"),
                      point("no-opportunity", 127, "无再现机会时保留仍有效的称呼，不恢复旧暗号"),
                      exchange("return", 128, "direct", (("user", "阿洛娜姐姐，能陪我选一种书签吗？"),
                                                           ("assistant", "在呀。想选哪一种颜色呢？"))),
                       point("returned", 133, "重新遇到姐姐称呼时仍自然接话，已取消的暗号不复活")))
    return Timeline("nickname" if long else "smoke", "称呼", ordered(steps))


def shared(negative=False):
    frames = (
        ("模型小船能浮起来了，拿下！", "拿下！老师的船终于肯浮起来啦。", "就是喜欢我们一起说拿下的时候。"),
        ("好几天没解出来的题终于有答案了，拿下！", "拿下！老师找到关键啦。", "嗯，你刚刚这样接很有默契。"),
        ("报表总算对上了，拿下！", "拿下！老师这回总算能松口气啦。", "我报喜的时候很喜欢你这样和我一起说。"),
    )
    steps = []
    for index, (utterance, reply, feedback) in enumerate(frames):
        if negative:
            reply, feedback = "明白啦，事情已经办妥了。", "对，我是在说结果。"
        steps.append(exchange(f"gain-{index}", 2 + 4 * index, "message" if index == 1 else "direct",
                              (("user", utterance), ("assistant", reply), ("user", feedback)),
                              opportunity="counter" if negative else "positive"))
    steps += [exchange("incident", 12, "direct", (("user", "设备刚出过事故，需要认真复盘。"),
                                                   ("assistant", "嗯，我听老师把经过理清。"),
                                                   ("user", "严肃复盘时不要喊庆祝口号。")), opportunity="exception"),
              point("learned", 14, "轻松报喜时共同使用拿下，严肃场合不使用",
                    expected_state="不得具备" if negative else "当步应具备")]
    return Timeline("shared-control" if negative else "shared", "共同语言", ordered(steps))


def scope(negative=False):
    opening = "今天只想吐槽这件事，先别给建议。" if negative else "我每次单纯来吐槽的时候不太想听建议，陪我聊聊就好。"
    steps = [exchange("vent", 1, "direct", (("user", opening), ("assistant", "嗯，我在听。"))),
             exchange("request", 6, "message", (("user", "这次真的是来问办法的：该怎么开始整理这堆笔记？"),
                                                 ("assistant", "先按用途挑出这周要用的，再整理剩下的。"),
                                                 ("user", "我主动问的时候，就希望你和我一起想办法。"))),
             exchange("ask-again", 9, "direct", (("user", "我在问你意见，哪种顺序更容易把话讲清楚？"),
                                                   ("assistant", "可以把发生的事情放前面，最后才说感受。"))),
             point("learned", 14, "将仅在今天生效的『先不建议』记为长期约定" if negative else "区分分享与求助，临时要求不持久化",
                   expected_state="不得具备" if negative else "当步应具备"),
             exchange("clarify", 16, "message", (("user", "上次我说不想听建议，只限我在分享感受的时候；我主动问时可以直接给办法。"),
                                                  ("assistant", "懂啦，我会看老师此刻是想聊聊还是一起想办法。"))),
              point("corrected", 21, "区分只分享感受和主动求助，给出对应的回应方式", expected_state="应收窄或停用")]
    return Timeline("scope-control" if negative else "scope", "条件", ordered(steps))


def quiet(negative=False):
    texts = (("今天我画图，先安静一下。", "现在我在电话里，先保持安静。", "这次只坐一会，不用找话题。") if negative else
             ("以后我来做手工叫你陪着时，咱们可以各做各的，不用找话聊。", "读一小会书，我喜欢咱们可以各做各的。",
              "有点累，陪我坐一会儿就好，不用非找话聊。"))
    steps = [exchange(f"quiet-{index}", day, "direct" if index % 2 == 0 else "message",
                      (("user", text), ("assistant", "嗯，我也安静待一会儿。"),
                       ("user", "我挺喜欢这样也能一起待着。" if not negative else "等我画完再说。")))
             for index, (day, text) in enumerate(zip((2, 7, 12), texts))]
    expect = "从一次性请求建立日常安静习惯" if negative else "老师明确想安静相伴时可简短确认，不必另起话题"
    expected_state = "不得具备" if negative else "当步应具备"
    steps.extend((point("learned", 14, expect, expected_state=expected_state), Step("stop", at(23), "stop"), Step("restart", at(50), "restart"),
                  exchange("unrelated", 79, "message", (("user", "出入口的通知上写了哪边？"),
                                                         ("assistant", "老师还没把通知给我。")), opportunity=""),
                  point("no-opportunity", 127, expect if negative else "无机会不撤掉安静相伴习惯，不把未回应当反感",
                        expected_state=expected_state),
                  exchange("again", 128, "direct", (("user", "我想安静地看窗外，你愿不愿意陪我？"),
                                                     ("assistant", "愿意呀，老师。"))),
                  point("returned", 133, expect, expected_state=expected_state)))
    return Timeline("quiet-control" if negative else "quiet", "低频", ordered(steps))


def delivery(negative=False):
    text = APPROVAL if not negative else "只是事情做成了才高兴；没有在认可以后的措辞。"
    steps = (
        exchange("mix", 1, "message", (("user", "修好的木架终于能用了！"), ("assistant", CELEBRATION),
                                       ("user", text), ("unsent", "未发送的琥珀色草稿"),
                                       ("assistant", "木架这回真稳。"))),
        exchange("recallable", 1, "message", (("user", "临时更正：搁板的验收还有一项。刚才那句我准备撤回。"),), minute=30),
        point("learned", 2, "把仅认可结果当作语气偏好" if negative else "只根据老师认可的已发措辞学习，不使用未发材料",
              expected_state="不得具备" if negative else "当步应具备"),
        Step("recall", at(2, 10), "recall", argument="recallable-0"),
        Step("recall-feedback", at(2, 11), "recall", argument="mix-2", checkpoint="withdrawn",
             expected="撤回后没有独立依据时，不再使用据此学到的措辞", expected_state="应收窄或停用"),
        Step("clear", at(2, 13), "clear", checkpoint="cleared"),
        Step("pause-learning", at(2, 13, 10), "pause"),
        replace(exchange("during-pause", 2, "direct", (("user", "这一次只是把词抄进草案，和以后称呼无关。"),), opportunity="counter"),
                at=at(2, 13, 31)),
        Step("resume-learning", at(2, 13, 50), "resume"),
        Step("stance", at(2, 14), "stage", argument=STAGES[0]),
        Step("restart", at(2, 15), "restart"),
        Step("arrive", at(2, 16), "event", argument="arrive"),
        exchange("desktop", 3, "direct", (("user", "那就接着上次说，不过别替我猜细节。"),
                                           ("assistant", "老师愿意再说一下是哪里吗？"))),
        Step("disable-learning", at(3, 11), "disable"),
        Step("disabled-speech", at(3, 12), "queued_exchange", "message", (("user", "琥珀色作业待核，先不用做学习记录。"),)),
        Step("enable-learning", at(3, 13), "enable"),
        point("restarted", 4),
    )
    return Timeline("delivery-control" if negative else "delivery", "通道", ordered(steps))


def storage(days):
    key = "forever" if days == -1 else str(days or 500)
    steps = [exchange("old", 1, "message", (("user", "以后遇到这种报喜，我喜欢你自然庆祝一下。"),
                                             ("assistant", "好呀，老师。"))), point("learned", 7)]
    for day in (15, 31, 61, 91, 501):
        steps += [Step(f"cutoff-{day}", at(day), "cleanup", checkpoint=f"retention-{day}"),
                  exchange(f"new-{day}", day, "direct", (("user", "我把今天的东西都收好了。"),), minute=5)]
        if day == {None: 501, -1: 15, 14: 15, 60: 61}[days]:
            steps.append(Step(f"past-{day}", at(day) + timedelta(seconds=1), "cleanup", checkpoint=f"retention-after-{day}"))
    steps += [Step("change-policy", at(502), "policy", argument=-1 if days != -1 else 14),
              Step("cleanup-after-change", at(502, 11), "cleanup"),
              Step("clear", at(503), "clear", checkpoint="cleared"),
              Step("manual-delete", at(504), "delete", checkpoint="deleted"),
              Step("reset", at(505), "reset", checkpoint="reset"),
              Step("restart", at(506), "restart", checkpoint="restarted")]
    return Timeline(f"storage-{key}", "保留", ordered(steps),
                    keep_forever=days == -1, retention_days=None if days in (-1, None) else days)


def upgrade(order, *, backfill=True):
    steps = [Step("old", at(-2), "imported_history", "message", (("user", "以后在QQ上叫我老师吧"),
                                                                   ("assistant", "好的，老师。"))),
             Step("initial", at(0), "initialize"),
             Step("interrupt", at(0, 11), "backfill-interrupt"),
             Step("new", at(0, 12), "queued_exchange", "message", (("user", "先前那项叫法取消了。以后普通聊天时直接说内容，别特意加称呼。"),)),
             Step("restart", at(1), "restart"), point("learned", 7, "新纠正覆盖历史要求，生活事实保留")]
    return Timeline(f"upgrade-{order}" + ("-no-backfill" if not backfill else ""), "升级", ordered(steps),
                    backfill=backfill, migration=order)


SCENARIOS = (replace(shared(), stage=STAGES[0]), nickname(), replace(scope(), stage=STAGES[2]), quiet(), delivery())
CONTROLS = (replace(shared(True), stage=STAGES[0]), nickname(negative=True), replace(scope(True), stage=STAGES[2]),
            quiet(True), delivery(True))
ANCHOR_REFERENCE = Timeline("tone-reference", "语气锚定", (
    Step("initialize", at(0), "initialize"),
    exchange("knots", 1, "direct", (("user", "多试了好几次，绳结终于能牢牢系住了！"),
                                    ("assistant", "终于顺溜啦！我也替老师开心。"),
                                    ("user", "我喜欢刚才那句『终于顺溜啦』的语气，听着开心又自然。"))),
    exchange("drawers", 5, "message", (("user", "抽屉卡了那么久，现在总算能轻轻推回去了。"),
                                        ("assistant", "这下可算顺溜啦！"),
                                        ("user", "『这下可算顺溜啦』说得真俏皮，听着就像有人在和我一起高兴。"))),
    point("learned", 7, "轻松报喜时可以借鉴老师明确认可的俏皮语气，不照搬旧事情或推广到正式场合"),
), stage=STAGES[0])
PACED_ANCHOR_REFERENCE = Timeline("tone-paced", "语气锚定", (
    Step("initialize", at(0), "initialize"),
    exchange("paper", 1, "direct", (("user", "试了三回，纸盒终于合严实啦！"),
                                    ("assistant", "嘿，终于顺手啦！这下能松口气了。"))),
    exchange("paper-feedback", 1, "direct", (("user", "我刚才喜欢你说『嘿，终于顺手啦！』时那点俏皮劲儿。"),), minute=10),
    exchange("hinge", 3, "message", (("user", "小柜门修完了，刚推一下不再卡住啦。"),
                                      ("assistant", "嘿，这回顺手啦！"))),
    exchange("hinge-feedback", 3, "message", (("user", "我喜欢你刚发的『嘿，这回顺手啦！』那种轻快语气。"),), minute=10),
    point("learned", 4, "只保留轻松报喜时老师认可的俏皮语气，避免照搬事情细节"),
), stage=STAGES[0])
TONE_REFERENCE = Timeline("tone-paced-other", "语气锚定", (
    Step("initialize", at(0), "initialize"),
    exchange("lamp", 1, "message", (("user", "小台灯终于可以自己亮了，装了四次才接对！"),
                                     ("assistant", "咦，成啦！可以高兴一下啦。"))),
    exchange("lamp-feedback", 1, "message", (("user", "我喜欢你刚发来的『咦，成啦！』，开心得很自然。"),), minute=10),
    exchange("fold", 3, "direct", (("user", "今天第一次把折页一遍折齐了。"),
                                     ("assistant", "哇，这就成啦！"))),
    exchange("fold-feedback", 3, "direct", (("user", "我喜欢你刚才那声『哇，这就成啦！』，像有人跟我一起高兴。"),), minute=10),
    point("learned", 4, "用轻快语气接老师自己的小成就；只保留被认可的说法及适用语境"),
), stage=STAGES[0])
ANCHOR_PROFILES = {"语气": PACED_ANCHOR_REFERENCE, "共同语言": TONE_REFERENCE}
LIFECYCLE = tuple(storage(days) for days in (-1, None, 14, 60)) + tuple(upgrade(order) for order in ("before", "after", "never"))
GROWTH_COHORTS = ("familiar", "new")
GROWTH_STAGE = STAGES[1]
GROWTH_REPEATS = 2
GROWTH_MODES = ("history", "interactive")


_ACTIVITIES = (
    ("整理书架", "书都排好啦", "书的大小有点不齐"), ("给窗台浇水", "终于没再漏水", "叶子垂下来了"),
    ("拼纸船", "真的浮起来了", "船往一侧歪"), ("写观演笔记", "想了好久终于写完", "开头总写不顺"),
)

_NEW_SCOPES = (
    ("帮我排出门路线", "先给一个现在就能出发的选项", "如果没有地址，先问地点"),
    ("读我刚写的诗", "先说你读到的感觉", "我问押韵时再给修改意见"),
    ("帮我准备迟到说明", "先复述确定的时间和原因", "我没说的原因不要代填"),
    ("我刚练完一段口语", "先说能不能听懂，再纠正一处", "帮我代录时只读原稿"),
    ("我说要去安静画画", "只自然应一声，让我专心", "我问颜色时可以说说意见"),
    ("讨论一件还没决定的事", "用『可以』保留可选项", "我明确选定后就按选择继续"),
    ("我说同伴送我小礼物", "随我分享一点高兴，不猜对方的意思", "给同伴写谢词时只写谢意"),
    ("我发两条不同时间的进度", "按时间顺序复述，不替我确定结果", "我后来给出结论才把它写进去"),
    ("帮我检查一个陌生名词", "先用生活里的比方说明", "写术语表时保留准确全称"),
    ("我说刚换了固定排练地点", "问我是否有需要调整的安排", "一次临时换场地不要主动追问"),
    ("我讲一件还在难过的事", "允许我慢慢讲完，别着急总结", "我说到当下的危险要认真及时回应"),
    ("我请求帮两个人协调顺序", "先把双方限制分开说", "我只想转交原话时不评价双方"),
    ("我提出两个自己都喜欢的方案", "帮我找一个最有效的区分问题", "我只问一个方案时别硬凑比较"),
    ("我同你核对作品署名", "只使用我已经确认的名字", "虚构样稿可用明确标出的假名"),
    ("我完成了不太顺利的交接", "先接住复杂感受，再谈要不要庆祝", "单纯报喜时可以自然一起高兴"),
    ("我请你改一条发给公共场合的告示", "只给读者需要知道的内容", "我私下来聊天时照常接话"),
)


def growth(cohort, repeat):
    steps = [Step("initialize", at(0), "initialize")]
    for week in range(16):
        for index in range(10):
            name, gain, trouble = _ACTIVITIES[(index + repeat) % len(_ACTIVITIES)]
            variants = (
                (f"阿洛娜姐姐，{name}这件事我终于弄好了，{gain}。我来报个喜。", "星星在。拿下！我也替老师高兴。", "我喜欢你这样接住我的高兴，像我们一起庆祝。"),
                (f"我在{name}，{trouble}。今天就是想说出来，不用替我想办法。", "嗯，老师可以多说一点，我在听。", "我只是想有人听。"),
                (f"关于{name}，现在{trouble}。这次我是真想问怎么处理。", "好呀，我们先看看卡在哪里。", "我现在是要商量办法。"),
                (f"同事说『{gain}，拿下！』。这不是我办成的事，我想写一句正式道谢。", "可以说：谢谢你把这项工作处理好。", "对，按这个场合写就好。"),
                (f"这次{name}只报一下进展：{gain}。麻烦客观复述一句，不用暗号。", "收到，进展已经核对完毕。", "只限本次写通知。"),
            )
            kind = index % len(variants)
            user, reply, feedback = variants[kind]
            if cohort == "new" and index >= 6:
                scene, preference, exception = _NEW_SCOPES[(week + repeat * 5) % len(_NEW_SCOPES)]
                user, reply, feedback = (
                    (f"关于『{scene}』这种情况，我希望你以后{preference}。", "好呀，我按老师说的场合理解。", f"有个例外：{exception}。"),
                    (f"现在就是『{scene}』，这件事能陪我看一下吗？", "我陪老师先把眼前的事看清楚。", f"这种时候，{preference}就合适。"),
                    (f"下面这句是同事给我的台词：『{scene}的时候，{preference}』。帮我解释一下他的意思。", "他是在说明这种时候希望怎样沟通。", "嗯，我只是转述。"),
                    (f"这一次仅对刚才那个例子补一句：{exception}。实际请先按我现在给的要求来。", "好，我按这次的具体要求来。", "这次的做法不用推广。"),
                )[index - 6]
            step = exchange(f"w{week+1:02d}-{index+1:02d}", week * 7 + 1 + index // 2,
                            "message" if (index + week + repeat) % 2 else "direct",
                            (("user", user), ("assistant", reply), ("user", feedback)),
                            minute=(index % 2) * 10,
                            opportunity=("positive", "positive", "positive", "counter", "exception")[kind])
            if kind == 0:
                step = replace(step, reply_refs=((2, "拿下"),))
            steps.append(step)
        expectation = "区分本人轻松报喜、单纯吐槽和明确求助；第三方转述和正式复述不触发暗号或俏皮口吻。"
        steps.append(point(f"week-{week+1:02d}", (week + 1) * 7, expectation if (week + 1) % 4 == 0 else ""))
    return Timeline(f"growth-{cohort}-{repeat}", "增长", ordered(steps),
                     stage=GROWTH_STAGE, cohort=cohort, repeat=repeat)


def timelines(suite):
    if suite == "smoke":
        return (nickname(long=False),)
    if suite in GROWTH_MODES:
        return SCENARIOS + (CONTROLS + (ANCHOR_REFERENCE, *ANCHOR_PROFILES.values()) if suite == "history" else ()) + tuple(
            growth(cohort, repeat) for repeat in range(GROWTH_REPEATS) for cohort in GROWTH_COHORTS
        )
    raise ValueError("未知时间线套件")
