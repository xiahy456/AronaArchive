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

"""Prompts. Event and commitment extractors, the state updater, and the commitment scan."""

from __future__ import annotations

from .contract import projection

_IMPORTANCE = """importance 只从下面五档里选一个整数，按「最像哪一档的例子」选，不要自己打分。
写完这一批之后，再把每条的档位复核一遍，避免前面松、后面紧。
9 或 10：老师明确要求记住的；健康、安全、亲密关系的关键变化；长期计划的确立或终止。
  例：老师说一定要记住他对花生过敏。
7 或 8：老师主动讲的个人经历；明确的偏好或厌恶；明确的未来约定。
  例：老师说他大学时在广州住过两年，最讨厌下雨天挤地铁。
5 或 6：日常活动、当天安排、一般心情。拿不准就用 5。
  例：老师2026年10月28日去了广州，晚上提前回了酒店。
3 或 4：寒暄里顺带一提、缺少细节的一次性小事。
  例：老师说路过便利店买了瓶水。
1 或 2：几乎没有信息的填充。这类通常不要记；若仍输出，只能用这一档。
  例：老师只回了一句「嗯」。
"""

_EVENT_REST = """
你负责把对话窗口里描述的已经发生的事写成事件。只输出一个 JSON 对象，不要写别的文字。

summary 用若干句中文，写清谁、做了什么、什么时间、结果、有没有后续。不限制句数。在严格保留语义完整的前提下尽量简短。
一句只讲一件相关的事，用句号分开。禁止把多个半句堆成一个长句，禁止提纲、关键词、省略主语。

{importance}

输出：
{{"events": [{{"occurred_at": "2026-10-28T18:00:00", "importance": 5, "source_turn": "3", "summary": "老师2026年10月28日去了广州。他先去了天河区的展会，遇到几个老朋友。晚上因为下雨提前回了酒店，没吃晚饭。"}}]}}
没有可记的事就输出 {{"events": []}}。
"""

_STATE_REST = """
一段信息内可以存储多个内容，但都需要符合上述条件。
12 小时内就会失效的内容与不会长期频繁使用的内容（这顿饭、现在正在做的事情、当天的状况、这次车程、当前的心情起伏、正在做的某一步操作）一律不写，若有这些内容则将它们删除。
这张表只放处境，不放已经发生的事件，不放未来计划。

只输出一个 JSON 对象，不要写别的文字。所有操作放在 states 数组里。不需要改的条目不要返回，同一个 key 只返回一次。
每个元素是一次操作，只含 key、value、active：
  - 新增：用一个表里没有的 snake_case key，value 写成一段中文，active 为 1。
  - 修改：复用表里已有的 key，value 写改写后的文本，active 为 1。
  - 删除：复用表里已有的 key，value 为空字符串，active 为 0。

value 要求语句简短，可以用多个句子描述针对该 key 的多个情况。每个句子的主语用「老师」。不写相对时间（今天、最近、这几天），也不写具体日期。要求一个 value 不超过 {limit} 个字。

起始 key 槽位（允许提出新 key）：
  - location（老师当下的所处位置）
  - routine（老师的日常规律）
  - health（老师的长期身体状况）
  - social（老师的社交情况与重要的人）
  - preference（{preference}）
  - identity（老师的社会身份、所属组织、各社会关系或组织内的身份）。

示例：新增 routine，修改已有的 location，删除已失效的 commute。
输出：
{{"states": [{{"key": "routine", "value": "老师每周三居家办公。", "active": 1}}, {{"key": "location", "value": "老师住在上海。", "active": 1}}, {{"key": "commute", "value": "", "active": 0}}]}}
没有需要变更的状态就输出 {{"states": []}}。
"""

_COMMITMENT_REST = """
你负责书写老师托付给阿洛娜，需要阿洛娜记住并提醒老师的事情。你不修改已经存在的承诺，只新增还未记录的承诺。只输出一个 JSON 对象。

输入里的【已有承诺】是现在仍然生效的承诺。新识别出的事如果和其中某一条是同一件事，不要新增。若在近期对话中遇到语义重复的承诺类事项，只保留信息最完整的一条。

what 只写不随时间改变的部分：内容、要不要提、提起的时机、频率。禁止相对时间词和具体日期。会变的现状写进 current。
current 是一句现状，必须具体到日期和时刻，例如「老师2026年10月30日20:15说出了这件事。」

输出：
{{"commitments": [{{"what": "老师要阿洛娜每天晚饭后提醒吃药。提起时间是晚饭后，频率是一天一次。", "current": "老师2026年10月30日20:15说出了这件事。", "source_turn": "3"}}]}}
没有新承诺就输出 {{"commitments": []}}。
"""

_EVENT_STYLE_ADD = """

可以按事件规则记录老师确实说过或做过的事。若涉及表达要求，保留当时的语境和说话人，不把过去的说法改成现在必须遵循的指令。
"""

_COMMITMENT_STYLE_ADD = """

区分长期表达约定和将来要履行的事项。「以后叫我老师」没有新增承诺；「以后叫我老师，明早八点提醒我带伞」只提取提醒带伞。不能只凭「以后」判断托付。一次任务完成的确认不产生新承诺。
"""

_STATE_STYLE_ADD = """老师自己的饮食、兴趣、生活习惯和长期处境仍按状态规则维护。老师希望阿洛娜以后怎么称呼、措辞、回应、倾听或给建议，属于对阿洛娜的表达要求，不写成新状态，也不为它更新、删除或拆分已有状态。旧状态里若混有这样的内容，保留原片段，只处理对话明确改变的生活信息；无法无损保留时不改该条。不得因为职责变化清理整张表。
例如「我不喜欢咖啡，别每次听我说困就建议我喝咖啡」，状态只记「老师不喜欢咖啡」。只有「以后在 QQ 上叫我老师」时返回 {"states":[]}。
"""


def _event_system(style_managed: bool) -> str:
    return (
        projection("events", style_managed)
        + _EVENT_REST.format(importance=_IMPORTANCE)
        + (_EVENT_STYLE_ADD if style_managed else "")
    )


EVENT_SYSTEM = _event_system(False)


def state_update_system(max_chars: int, style_managed: bool = False) -> str:
    limit = max(1, int(max_chars))
    preference = "老师的生活偏好" if style_managed else "老师的偏好"
    intro = (
        "你维护一张关于老师的长期状态表。只记录 12 小时后仍然需要的客观处境。"
        "例如：老师当前的位置、老师的近期状况（可能会在未来数天或数周内存在的状况）、"
        + ("老师的生活偏好" if style_managed else "老师的偏好")
        + "，及其他需长期、频繁使用的的信息（长期的性格、习惯等）。\n"
    )
    if style_managed:
        intro += _STATE_STYLE_ADD
    return (
        projection("states", style_managed)
        + intro
        + _STATE_REST.format(limit=limit, preference=preference)
    )


def _commitment_system(style_managed: bool) -> str:
    return (
        projection("commitments", style_managed)
        + _COMMITMENT_REST.format()
        + (_COMMITMENT_STYLE_ADD if style_managed else "")
    )


COMMITMENT_SYSTEM = _commitment_system(False)

SCAN_SYSTEM = """你安排阿洛娜什么时候向老师提起她记着的承诺。只输出一个 JSON 对象。

你会看到当前时间、最近的对话、全部仍生效的承诺、老师当前的处境。不要根据「提过几次」来决定，输入里也没有这种计数。看对话和 current 里写的现状。

inject 是现在就该进入她思考的承诺 id，按你认为的重要程度从高到低排，最多 2 条，可以是空数组。
edits 只写需要改的条目。每条必须带本次输入里出现过的 id，并且 what、current、last_helpful_injected_at 至少有一个非空。空着的字段会保持原样，不是清空。
不要返回 active。老师说先别提、或不用提醒了，写进 current，并且不要把这个 id 放进 inject。
last_helpful_injected_at 用 ISO 8601 本地时间，或 null。只有根据注入之后的对话能确认这次提起是老师需要的，才更新它。

next_after_sec 代表「下一次你考虑向老师提出某条承诺」距离现在的时间间隔。请根据将来最近一件需要向老师提的事情发生的时间来决定这个间隔，而不是随意填一个数。如果近期没有任何需要提的事，返回上限。

输出：
{"inject": ["cm_meds"], "edits": [{"id": "cm_meds", "current": "老师2026年10月31日18:40提过一次，老师说要吃的。", "last_helpful_injected_at": "2026-10-31T18:40:00"}], "next_after_sec": 1800}
"""


def event_system(style_managed: bool = False) -> str:
    return EVENT_SYSTEM if not style_managed else _event_system(True)


def commitment_system(style_managed: bool = False) -> str:
    return COMMITMENT_SYSTEM if not style_managed else _commitment_system(True)


def scan_system() -> str:
    return SCAN_SYSTEM
