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

"""检查第四阶段提示词不携带无关状态和内部协议角色。"""

from __future__ import annotations

import json

from app.style.prompts import (
    LONG_TERM_CHECK_SOURCES_SYSTEM,
    LONG_TERM_INDUCE_SYSTEM,
    LONG_TERM_OBSERVE_SYSTEM,
    LONG_TERM_REVISE_SYSTEM,
    long_term_induce_user,
    long_term_observe_user,
    long_term_revise_user,
)


def main():
    for system in (LONG_TERM_OBSERVE_SYSTEM, LONG_TERM_INDUCE_SYSTEM, LONG_TERM_REVISE_SYSTEM):
        assert "只输出" in system
        assert "user 是老师" not in system
        assert "assistant 是阿洛娜" not in system
        assert "步骤" in system or "待办" in system
    assert "subjects 为空时 reviews 必须是 []" in LONG_TERM_REVISE_SYSTEM
    assert "findings 中的字符串 id" in LONG_TERM_REVISE_SYSTEM
    assert "subjects 为空时 retain 必须始终为 []" in LONG_TERM_REVISE_SYSTEM
    assert '{"retain":[{"id":1,"revision":2,"refs":["r3"]}]}' in LONG_TERM_REVISE_SYSTEM
    assert 'disable 的 content 必须为 ""，retain 必须为 []' in LONG_TERM_REVISE_SYSTEM
    assert "写的是两种情境下的相处分寸" in LONG_TERM_REVISE_SYSTEM
    assert "具体内容须由本批原文支持" in LONG_TERM_REVISE_SYSTEM
    assert "examined 必须是字符串数组" in LONG_TERM_INDUCE_SYSTEM
    assert "不得返回对象、status、note" in LONG_TERM_INDUCE_SYSTEM
    assert '{"examined":[],"scenes":[],"observations":[]}' in LONG_TERM_OBSERVE_SYSTEM
    assert "kind=object 只能指向同一 epoch 内、反馈之前、order_known=true 的 speaker=阿洛娜台词" in LONG_TERM_CHECK_SOURCES_SYSTEM
    assert "speaker=老师 的行只能标为 kind=context" in LONG_TERM_CHECK_SOURCES_SYSTEM
    assert "parts=[] 时必须填 null" in LONG_TERM_OBSERVE_SYSTEM
    assert "part_no 是轮内收发序号，不能作为引用的 part" in LONG_TERM_OBSERVE_SYSTEM
    assert "有多段时分别看 parts 中各段的 ref" in LONG_TERM_CHECK_SOURCES_SYSTEM
    assert "引用中不输出 seq、revision 或 part" in LONG_TERM_CHECK_SOURCES_SYSTEM
    observed = json.loads(long_term_observe_user(
        targets=[{"seq": 1, "revision": 1}],
        messages=[{"seq": 1, "speaker": "老师", "text": "称呼"}],
    ))
    assert set(observed) == {"targets", "segments", "messages"}
    induced = json.loads(long_term_induce_user(window={"start": 1}, items=[], refs=[]))
    assert set(induced) == {"window", "items", "refs"}
    revised = json.loads(long_term_revise_user(
        mode="monthly", window={}, base_version=2, subjects=[], findings=[], refs=[],
        messages=[], habits=[], history=[], decisions=[],
    ))
    assert revised["mode"] == "monthly" and revised["base_version"] == 2
    print("第四阶段观察、归纳和修订提示词契约通过")


if __name__ == "__main__":
    main()

