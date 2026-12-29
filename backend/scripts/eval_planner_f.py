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

"""复用 C/D/E 的输入、台词和参数。只采 F，再匿名换位评审和单条诊断。"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import hashlib
import json
import random
from pathlib import Path
from zipfile import ZipFile

import eval_planner_de as de
import judge_planner_de as previous
from eval_planner_dialogue import base, read
from eval_planner_rule23 import collect_variants
from judge_planner_dialogue import ORAL, RUBRIC, judge_input, oral_jobs, render, run_judge_tasks
from judge_planner_rule23 import blind_sheet

SOURCE = de.DEST / 'evidence.zip'
DEST = de.DEST.parent / 'planner_f'
MATCHES = ('EF', 'DF', 'CF')
ORDERS = tuple(o for m in MATCHES for o in (m, m[::-1]))
CHECK = '3. 在输出 JSON 文本之前，先检查草稿是否满足上述全部要求。重点确保草稿不会重复最近已经说过的内容、不会捏造事实、会使用自然语言、会避免奉承，并能以自然的方式回应情绪。'
COPY = '4. 在最终的 content 中，**直接输出你在推理末尾生成的完全相同的 JSON 对象**。不要改写或重新生成它，也不要用 Markdown 代码围栏把它包起来。不要在 content 中的 JSON 前后添加任何解释性文字。'


def archived(name: str = 'run.json') -> dict:
    with ZipFile(SOURCE) as z:
        return json.loads(z.read(name))


def prompt(e: str) -> str:
    old = '3. ' + COPY[3:] + '\n4. ' + CHECK[3:]
    if e.count(old) != 1:
        raise ValueError('归档的 E 版思考模式指令不匹配')
    return e.replace(old, CHECK + '\n' + COPY)


def build_spec(concurrency: int = 14) -> dict:
    run = archived()
    spec = run['manifest']
    if spec != de.build_spec(spec['concurrency']) or len(run['records']) != 1320:
        raise ValueError('D/E 清单、C 归档或参数已改变')
    return {**spec, 'system': {'F': prompt(spec['system']['E'])}, 'concurrency': concurrency,
            'cases': [{**c, 'order': 'F'} for c in spec['cases']],
            'de_sha256': hashlib.sha256(SOURCE.read_bytes()).hexdigest()}


def blind_keys() -> dict:
    # 各类左右位置与通道平衡，避开上一轮独立抽评读过的同一条 E。
    prior = previous.blind_keys()
    rng = random.Random(202612296)
    keys = {}
    for g in range(10):
        methods = list('dddddmmmmm')
        orders = ['EF', 'FE'] * 5
        rng.shuffle(methods)
        rng.shuffle(orders)
        for i, (method, order) in enumerate(zip(methods, orders), 1):
            scene = f'N{g*10+i:03}'
            ids = [f'{scene}-{method}{n}' for n in (1, 2, 3)]
            keys[scene] = [rng.choice([cid for cid in ids if cid != prior[scene][0]]), order]
    return keys


def prepare(run: dict) -> dict:
    spec = run['manifest']
    if spec != build_spec(spec['concurrency']) or len(run['records']) != len(spec['cases']):
        raise ValueError('F 样本或清单与归档不符')
    pairs = previous.prepare(archived())
    if pairs != archived('judge.json')['pairs']:
        raise ValueError('历史台词的解析方式已改变')
    for case in spec['cases']:
        cid = case['id']
        record = run['records'][cid + '-F']
        if (record['id'], record['variant']) != (cid, 'F'):
            raise ValueError('F 回复编号不符：' + cid)
        pairs[cid]['replies']['F'] = render(record, case['method'])
    return pairs


async def judge(out: Path, concurrency: int) -> None:
    run = read(out / 'run.json')
    pairs = prepare(run)
    keys = blind_keys()
    base.save(out / 'key.json', keys)
    (out / 'blind.txt').write_text(blind_sheet(pairs, keys), encoding='utf-8')
    for name, rubric in [('judge', RUBRIC), ('oral', ORAL)]:
        prior = archived(name + '.json')
        if rubric != prior['rubric']:
            raise ValueError('量表发生变化，请核对评审版本')
        oral = name == 'oral'
        tasks = (oral_jobs(run, 'F') if oral else
                 {f'{cid}-{o}': judge_input(pair, o) for cid, pair in pairs.items() for o in ORDERS})
        snap = dict(rubric=rubric, params=prior['params'])
        snap['tasks' if oral else 'pairs'] = tasks if oral else pairs
        await run_judge_tasks(out, name, tasks, snap, concurrency, oral=oral)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('out', type=Path)
    parser.add_argument('--concurrency', type=int, default=14, choices=range(1, 25))
    parser.add_argument('--judge-concurrency', type=int, default=20, choices=range(1, 25))
    parser.add_argument('--stage', choices=['check', 'collect', 'judge', 'all'], default='all')
    args = parser.parse_args()
    spec = build_spec(args.concurrency)
    if args.stage == 'check':
        e = archived()['manifest']['system']['E']
        f = spec['system']['F']
        print('E/F 字符数', len(e), len(f), '输入', len(spec['cases']), spec['generation'])
        print(''.join(difflib.unified_diff(e.splitlines(True), f.splitlines(True), 'E', 'F', n=1)))
    if args.stage in ('collect', 'all'):
        await collect_variants(args.out, spec)
    if args.stage in ('judge', 'all'):
        await judge(args.out, args.judge_concurrency)


if __name__ == '__main__':
    asyncio.run(main())
