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

"""检查 F 的逐字差异、样本复用、匿名输入和四版差值的方向。"""

from __future__ import annotations

from collections import Counter

import analyze_planner_f as analysis
import eval_planner_f as f


def main() -> None:
    frozen = f.archived()['manifest']
    spec = f.build_spec()
    lines = frozen['system']['E'].splitlines(keepends=True)
    assert lines[131].startswith('3. 在最终的 content') and lines[132].startswith('4. 在输出 JSON')
    lines[131], lines[132] = '3. ' + lines[132][3:], '4. ' + lines[131][3:]
    assert spec['system'] == {'F': ''.join(lines)}
    assert spec['cases'] == [dict(c, order='F') for c in frozen['cases']]
    assert spec['generation'] == frozen['generation'] and len(spec['cases']) == 660
    keys = f.blind_keys()
    assert len(keys) == 100 and len(set(f.ORDERS)) == 6
    assert not {v[0] for v in keys.values()} & {v[0] for v in f.previous.blind_keys().values()}
    for n in range(0, 100, 10):
        group = list(keys.values())[n:n+10]
        assert Counter(cid[5] for cid, _ in group) == {'d': 5, 'm': 5}
        assert Counter(order for _, order in group) == {'EF': 5, 'FE': 5}
    row = {v: {'empty': False} for v in analysis.VERSIONS}
    row['replies'] = {v: '答案' + v for v in analysis.VERSIONS}
    case = spec['cases'][0]
    for earlier, later in f.MATCHES:
        text = f.judge_input({**case, 'replies': row['replies']}, earlier + later)
        assert text.index('答案' + earlier) < text.index('答案' + later)
        assert sum(answer in text for answer in row['replies'].values()) == 2
        votes = {earlier + later: dict(quality='R', natural='T'), later + earlier: dict(quality='L', natural='R')}
        verdict = analysis.rule.compare(row, votes, earlier, later)
        assert verdict['quality'] == 'F' and verdict['natural'] == 'U'
    demo = [{'scene': 'N001', **{v: dict.fromkeys(analysis.ENDPOINTS, v in 'CF') for v in analysis.VERSIONS}}]
    assert analysis.interaction(demo)['same_literal'] == {'mean': 2.0, 'ci': [2.0, 2.0]}
    print('F 原文、归档、抽评平衡、候选隔离与统计方向检查通过')


if __name__ == '__main__':
    main()
