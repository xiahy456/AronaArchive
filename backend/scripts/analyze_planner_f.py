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

"""离线复算 F 版：中文步骤互换、同顺序中英文尾段和跨语言的顺序差。"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from zipfile import ZipFile

import numpy as np

import analyze_planner_de as de
import analyze_planner_dialogue as ab
import analyze_planner_rule23 as rule
import eval_planner_f as f
from eval_planner_dialogue import base, read

VERSIONS = 'CDEF'
CONTRASTS = (*f.MATCHES, 'CD', 'CE')
ENDPOINTS = ('reasoning_tokens', 'mentions_check', 'full_json', 'same_literal', 'copy_after_check_marker',
             'checked_copy_and_pass', 'exact_at_end', 'strict_copy_and_pass', 'checks_ok', 'chars')


def rows_for(out: Path) -> list[dict]:
    current = read(out / 'run.json')
    prior, old = f.archived(), f.de.archived()
    pairs = f.prepare(current)
    key = f.blind_keys()
    if read(out / 'key.json') != key or (out / 'blind.txt').read_text(encoding='utf-8') != f.blind_sheet(pairs, key):
        raise ValueError('原始抽评卷与台词不一致')
    judge, oral = read(out / 'judge.json'), read(out / 'oral.json')
    for name, results in [('judge.json', judge), ('oral.json', oral)]:
        frozen = f.archived(name)
        if any(results[k] != frozen[k] for k in ('params', 'rubric')):
            raise ValueError('评分量表或参数已改变：' + name)
    if pairs != judge['pairs'] or set(judge['results']) != {f'{cid}-{o}' for cid in pairs for o in f.ORDERS}:
        raise ValueError('评审台词或范围变化')
    tags = rule.diagnostic_tags(old, f.de.archived('oral.json'), 'C')
    tags.update(rule.diagnostic_tags(prior, f.archived('oral.json'), 'DE'))
    tags.update(rule.diagnostic_tags(current, oral, 'F'))
    records = {**old['records'], **prior['records'], **current['records']}
    batches = de.batch_ids(prior['records'])
    failed = {entry[1] for entry in de.errors(out / 'errors.jsonl')}
    with ZipFile(f.SOURCE) as z:
        if 'errors.jsonl' in z.namelist():
            failed.update(json.loads(line)[1] for line in z.read('errors.jsonl').splitlines() if line.strip())
    rows = []
    for case in sorted(current['manifest']['cases'], key=lambda c: c['id']):
        cid = case['id']
        row = {**case, 'replies': pairs[cid]['replies'], 'oral': {}}
        row['clean'] = (batches[cid+'-D'] == batches[cid+'-E'] and
                        all(cid+'-'+v not in failed for v in 'DEF'))
        for v in VERSIONS:
            k = cid + '-' + v
            row[v] = de.measure(records[k], case, current['manifest']['emotions'])
            row['oral'][v] = tags.get(k)
        votes = {o: json.loads(judge['results'][cid+'-'+o]['content']) for o in f.ORDERS}
        for match in f.MATCHES:
            row[match] = rule.compare(row, votes, *match)
        rows.append(row)
    return rows


def interaction(rows: list[dict]) -> dict:
    """对同一场景内四个版本配对，保留两个差值之间的协方差。"""
    groups = list(ab.by(rows, 'scene').values())
    sample = np.random.default_rng(ab.SEED).integers(len(groups), size=(10000, len(groups)))
    answer = {}
    for k in ENDPOINTS:
        def change(row: dict) -> float:
            return (row['F'][k] - row['E'][k]) - (row['D'][k] - row['C'][k])
        means = [sum(change(r) for r in group) / len(group) for group in groups]
        answer[k] = dict(mean=round(float(np.mean(means)), 6), ci=ab.interval(means, sample))
    return answer


def summarize(rows: list[dict], detail: bool = False) -> dict:
    return de.summarize(rows, detail, variants=VERSIONS, matches=f.MATCHES, contrasts=CONTRASTS)


def report(out: Path, source: Path) -> None:
    rows = rows_for(out)
    main = [r for r in rows if r['scene'].startswith('N')]
    old = [r for r in rows if r['scene'].startswith('R')]
    if len(main) != 600 or len(old) != 60:
        raise ValueError('需要 600 条主样本、60 条旧题')
    result = dict(main=summarize(main, True), previous=summarize(old, True), interaction=interaction(main),
                  oral=rule.oral_stats(main, VERSIONS, f.MATCHES), review={}, usage={})
    for key in ('group', 'method', 'repeat'):
        result[key] = {k: summarize(group) for k, group in ab.by(main, key).items()}
    clean = [r for r in main if r['clean']]
    result['clean'] = {'n': len(clean), 'scenes': len({r['scene'] for r in clean}),
                       **{k: {v: sum(r[v][k] for r in clean) for v in VERSIONS} for k in ENDPOINTS},
                       **{m: {axis: dict(Counter(r[m][axis] for r in clean)) for axis in ab.AXES} for m in f.MATCHES}}
    # 换位两票均未报错的子集。重启后单份返回里的 attempts 会从 1 重新计数，需读完整日志。
    retried = {entry[0] for entry in de.errors(out / 'judge' / 'errors.jsonl')}
    result['no_judge_retry'] = {}
    for match in f.MATCHES:
        subset = [r for r in main if all(r['id'] + '-' + o not in retried for o in (match, match[::-1]))]
        result['no_judge_retry'][match] = {
            'n': len(subset), **{axis: dict(Counter(r[match][axis] for r in subset)) for axis in ab.AXES}}
    contexts = ab.by([{**r, 'context': r['id'][:-1]} for r in main], 'context')
    result['repeat_wins'] = {axis: {v: [k for k, g in contexts.items() if sum(r['EF'][axis] == v for r in g) >= 2]
                                    for v in 'EF'} for axis in ab.AXES}
    reviewed = de.review_rows(main, source, keys=f.blind_keys(), match='EF')
    sample = np.random.default_rng(ab.SEED).integers(len(reviewed), size=(10000, len(reviewed)))
    for axis in ab.AXES:
        counts = Counter(r[axis] for r in reviewed.values())
        votes = [{'E': -1, 'F': 1, 'T': 0}[r[axis]] for r in reviewed.values()]
        result['review'][axis] = {**counts, 'ci': ab.interval(votes, sample)}
    for name in ('run', 'judge', 'oral'):
        data = read(out / (name+'.json'))
        items = list(data['records' if name == 'run' else 'results'].values())
        errors = de.errors((out if name == 'run' else out / name) / 'errors.jsonl')
        result['usage'][name] = dict(records=len(items), tokens=sum(r['usage']['total_tokens'] for r in items),
                                     stops=sum(r['finish_reason'] == 'stop' for r in items),
                                     models=dict(Counter(r['model'] for r in items)),
                                     retried_tasks=len({entry[1 if name == 'run' else 0] for entry in errors}),
                                     errors=dict(Counter(entry[2] for entry in errors)))
    base.save(out / 'summary.json', result)
    base.save(out / 'review.json', reviewed)
    base.save(out / 'details.json', {r['id']: r for r in rows})
    comparison = de.comparisons(rows, reviewed, variants=VERSIONS, matches=f.MATCHES, historical='CDE')
    (out / 'comparisons.md').write_text(comparison, encoding='utf-8')
    print(result['usage'], result['review'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('out', type=Path)
    parser.add_argument('--review', type=Path, default=f.DEST / 'blind_review.json')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--restore', type=Path)
    group.add_argument('--export', type=Path)
    args = parser.parse_args()
    if args.restore:
        ab.restore(args.restore, args.out)
    report(args.out, args.review)
    if args.export:
        ab.export(args.out, args.export)
