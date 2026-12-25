"""Compare two bench reports task by task: `python -m bench.compare A.json B.json` (D-116).

Both reports ran the same tasks, so task difficulty, the largest source of variation, cancels out
when each task is compared with itself. For every shared task the score is its pass fraction over
its runs; the difference is B minus A. Reported: the mean difference with a two-level bootstrap 95%
interval (tasks, then runs within each task), a sign-flip permutation p value, the correlation of
the two sides' scores, win/tie counts, and a rough count of tasks needed to tell a target
difference apart. Two bases: every run, and agent-only (runs that failed on the provider or the
grader left out, as D-086's agent_pass_rate). The agent-only basis leads the conclusion.

Reads two JSON files and nothing else: no network, no model. Output is built from numbers, task
ids, mode names and fixed text only; answers and any other row text are never read or printed.
See docs/bench_compare_plan.md.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import sys
from fractions import Fraction
from pathlib import Path

EXCLUDED = ('provider', 'grader')   # same as run_bench._EXCLUDED (D-086)
EXACT_MAX = 16                      # nonzero differences up to this many: exact permutation p
PERMUTATIONS = 20_000               # random sign flips beyond that
BOOTSTRAPS = 10_000
Z_ALPHA, Z_POWER = 1.96, 0.84       # two-sided 5%, 80% power
UNRECORDED = '未记录'
_NAME = re.compile(r'[A-Za-z0-9_.:/+-]{1,64}')


class CompareError(Exception):
    """A report cannot be compared; the message is one Chinese line for the user."""


def _safe(value):
    """A task id, mode or model name as printed: only plain identifiers, anything else is '?'."""
    return value if isinstance(value, str) and _NAME.fullmatch(value) else '?'


def load_report(path):
    path = Path(path)
    if not path.is_file():
        raise CompareError(f'找不到文件：{path.name}')
    try:
        report = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError):
        raise CompareError(f'不是有效的 JSON：{path.name}') from None
    if not isinstance(report, dict) or not isinstance(report.get('rows'), list):
        raise CompareError(f'不是评测报告（没有 rows）：{path.name}')
    for row in report['rows']:
        if not (isinstance(row, dict) and isinstance(row.get('task'), str) and isinstance(row.get('mode'), str)):
            raise CompareError(f'评测报告里有缺少 task 或 mode 的行：{path.name}')
    return report


def _grading(report):
    """The version of the grading rules (D-149): 1 when the report does not say, '?' when it is no number."""
    value = report.get('grading', 1)
    return value if type(value) is int else '?'


def pick_mode(report, mode, side):
    modes = sorted({row['mode'] for row in report['rows']})
    if not modes:
        raise CompareError(f'{side} 报告没有任何运行')
    listed = '、'.join(_safe(m) for m in modes)
    if mode is None:
        if len(modes) > 1:
            raise CompareError(f'{side} 报告里有多种模式：{listed}，请用 --mode-{side.lower()} 指定')
        return modes[0]
    if mode not in modes:
        raise CompareError(f'{side} 报告里没有模式 {_safe(mode)}，有的是：{listed}')
    return mode


def _side(report, mode, name):
    """Per-task runs of one mode: {task: {'all': [bool], 'agent': [bool], 'split': str}} plus totals."""
    from app.agent.provider_state import STATES
    rows = [row for row in report['rows'] if row['mode'] == mode]
    tasks, states, names = {}, {}, {}
    has_attribution = False
    for row in rows:
        cell = tasks.setdefault(row['task'], {'all': [], 'agent': [], 'splits': set()})
        passed = row.get('passed') is True
        cell['all'].append(passed)
        cell['splits'].add(row.get('split', 'tune'))
        if 'attribution' in row:
            has_attribution = True
        if row.get('attribution') not in EXCLUDED:
            cell['agent'].append(passed)
        state = row.get('provider_state')
        key = state if state in STATES else (UNRECORDED if state is None else 'unknown')
        states[key] = states.get(key, 0) + 1
        response = row.get('response_names')
        if isinstance(response, list):
            for model in dict.fromkeys(x for x in response if isinstance(x, str) and x):
                names[_safe(model)] = names.get(_safe(model), 0) + 1
    order = list(STATES) + [UNRECORDED]
    per_task = [len(c['all']) for c in tasks.values()]
    return {'file': name, 'mode': mode, 'tasks': len(tasks), 'runs': len(rows),
            'passed': sum(row.get('passed') is True for row in rows),
            'runs_per_task': [min(per_task), max(per_task)],
            'provider_state_counts': {k: states[k] for k in order if k in states},
            'response_model_counts': names,
            'model_mismatch_runs': sum(1 for row in rows if row.get('model_mismatch') is True),
            'has_attribution': has_attribution, 'by_task': tasks,
            'splits': sorted({s for c in tasks.values() for s in c['splits'] if isinstance(s, str)})}


def _score(runs):
    return Fraction(sum(runs), len(runs))


def _correlation(xs, ys):
    n = len(xs)
    if n < 2:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return float(sxy) / math.sqrt(float(sxx) * float(syy))


def permutation_p(diffs, seed=0):
    """Two-sided sign-flip p value of the mean difference.

    Up to EXACT_MAX nonzero differences every flip is counted (as integers over a common
    denominator, so ties are exact); beyond that PERMUTATIONS random flips with a fixed seed.
    """
    nonzero = [d for d in diffs if d != 0]
    if not nonzero:
        return 1.0
    scale = math.lcm(*(d.denominator for d in nonzero))
    ints = [abs(int(d * scale)) for d in nonzero]
    observed = abs(sum(int(d * scale) for d in nonzero))
    if len(ints) <= EXACT_MAX:
        sums = {0: 1}
        for value in ints:
            nxt = {}
            for total, count in sums.items():
                nxt[total + value] = nxt.get(total + value, 0) + count
                nxt[total - value] = nxt.get(total - value, 0) + count
            sums = nxt
        hits = sum(count for total, count in sums.items() if abs(total) >= observed)
        return hits / 2 ** len(ints)
    rng = random.Random(seed)
    hits = 0
    for _ in range(PERMUTATIONS):
        bits = rng.getrandbits(len(ints))
        total = sum(v if bits >> i & 1 else -v for i, v in enumerate(ints))
        hits += abs(total) >= observed
    return (hits + 1) / (PERMUTATIONS + 1)


def bootstrap_ci(pairs, seed=0):
    """Two-level bootstrap 95% interval of the mean difference: draw tasks, then runs within each.

    `pairs` is a list of (A runs, B runs) per task. With one run per task the second level changes
    nothing and this is a plain bootstrap over tasks.
    """
    rng = random.Random(seed)
    n = len(pairs)
    means = []
    for _ in range(BOOTSTRAPS):
        total = 0.0
        for _ in range(n):
            a, b = pairs[rng.randrange(n)]
            sa = sum(rng.choices(a, k=len(a))) / len(a) if len(a) > 1 else a[0]
            sb = sum(rng.choices(b, k=len(b))) / len(b) if len(b) > 1 else b[0]
            total += sb - sa
        means.append(total / n)
    means.sort()
    low = means[round(0.025 * (BOOTSTRAPS - 1))]
    high = means[round(0.975 * (BOOTSTRAPS - 1))]
    return [round(low, 4), round(high, 4)]


def tasks_needed(diffs, target):
    """Rough number of tasks for a paired comparison to tell `target` apart (5% two-sided, 80% power).

    Normal approximation with the observed standard deviation of the per-task differences; None
    when there is no spread to go on.
    """
    n = len(diffs)
    if n < 2 or target <= 0:
        return None
    values = [float(d) for d in diffs]
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    if var <= 0:
        return None
    return max(2, round(((Z_ALPHA + Z_POWER) * math.sqrt(var) / target) ** 2))


def basis_stats(pairs, target, seed):
    """Statistics over [(A runs, B runs)] for one basis."""
    if not pairs:
        return None
    sa = [_score(a) for a, _ in pairs]
    sb = [_score(b) for _, b in pairs]
    diffs = [b - a for a, b in zip(sa, sb)]
    corr = _correlation(sa, sb)
    return {'tasks': len(pairs),
            'mean_diff': round(float(sum(diffs) / len(diffs)), 4),
            'ci95': bootstrap_ci(pairs, seed),
            'p_value': round(permutation_p(diffs, seed), 4),
            'correlation': None if corr is None else round(corr, 4),
            'better_b': sum(d > 0 for d in diffs), 'better_a': sum(d < 0 for d in diffs),
            'ties': sum(d == 0 for d in diffs),
            'both_all_pass': sum(a == 1 and b == 1 for a, b in zip(sa, sb)),
            'both_all_fail': sum(a == 0 and b == 0 for a, b in zip(sa, sb)),
            'sd_diff': None if len(diffs) < 2 else round(
                math.sqrt(sum((float(d) - float(sum(diffs)) / len(diffs)) ** 2 for d in diffs)
                          / (len(diffs) - 1)), 4),
            'tasks_needed': tasks_needed(diffs, target)}


def compare(report_a, report_b, mode_a=None, mode_b=None, target=0.10, seed=0,
            name_a='A', name_b='B'):
    """The comparison as a dict (the --json structure, plus 'lines', the printed text)."""
    a = _side(report_a, pick_mode(report_a, mode_a, 'A'), name_a)
    b = _side(report_b, pick_mode(report_b, mode_b, 'B'), name_b)
    if a['splits'] != b['splits']:
        raise CompareError('两份报告的划分不同（A：{}；B：{}），不能比较'.format(
            '、'.join(map(_safe, a['splits'])), '、'.join(map(_safe, b['splits']))))
    common = sorted(set(a['by_task']) & set(b['by_task']))
    if not common:
        raise CompareError('两份报告没有共同的题')
    only_a = sorted(set(a['by_task']) - set(b['by_task']))
    only_b = sorted(set(b['by_task']) - set(a['by_task']))
    warnings, notes = [], []
    if only_a or only_b:
        warnings.append(f'两份报告的题集不同，只比共同的 {len(common)} 道题'
                        + (f'；只在 A：{"、".join(map(_safe, only_a))}' if only_a else '')
                        + (f'；只在 B：{"、".join(map(_safe, only_b))}' if only_b else '') + '。')
    if any('holdout' in a['by_task'][t]['splits'] for t in common):
        warnings.append('比较的题里有留出集：留出集只在改进定稿后看，不能据此改提示词或规则（D-035）。')
    if set(a['provider_state_counts']) != set(b['provider_state_counts']):
        warnings.append('两边的服务商状态分布不同，结果可能受中转站影响，不宜直接比较（D-079）。')
    if report_a.get('providers') != report_b.get('providers'):
        warnings.append('两份报告用的服务商不同（档案、主机、模型或回答修正开关），不能直接比较（D-128）。')
    if _grading(report_a) != _grading(report_b):
        warnings.append(f'两份报告的评分规则版本不同（A：{_grading(report_a)}；B：{_grading(report_b)}），'
                        '同样的回答分数也可能不同，不能直接比较（D-149）。')
    runs_a = {len(a['by_task'][t]['all']) for t in common}
    runs_b = {len(b['by_task'][t]['all']) for t in common}
    same_runs = runs_a == runs_b and len(runs_a) == 1
    if not same_runs:
        notes.append(f'两边每题次数不一致（A {_runs_text(runs_a)}，B {_runs_text(runs_b)}），'
                     '照样按每题通过比例比较。')
    attributed = a['has_attribution'] or b['has_attribution']
    if not attributed:
        notes.append('报告早于失败归因（D-086），两种口径相同。')

    all_pairs = [(a['by_task'][t]['all'], b['by_task'][t]['all']) for t in common]
    agent_tasks = [t for t in common if a['by_task'][t]['agent'] and b['by_task'][t]['agent']]
    dropped = [t for t in common if t not in agent_tasks]
    if dropped:
        notes.append(f'只计智能体口径去掉了 {len(dropped)} 道题（某一边没有可计的运行）：'
                     + '、'.join(map(_safe, dropped)) + '。')
    agent_pairs = [(a['by_task'][t]['agent'], b['by_task'][t]['agent']) for t in agent_tasks]
    basis = {'all': basis_stats(all_pairs, target, seed), 'agent': basis_stats(agent_pairs, target, seed)}

    per_task = []
    for t in common:
        ca, cb = a['by_task'][t], b['by_task'][t]
        entry = {'task': _safe(t), 'a': round(float(_score(ca['all'])), 4),
                 'b': round(float(_score(cb['all'])), 4),
                 'diff': round(float(_score(cb['all']) - _score(ca['all'])), 4)}
        if t in agent_tasks:
            entry['agent'] = {'a': round(float(_score(ca['agent'])), 4),
                              'b': round(float(_score(cb['agent'])), 4),
                              'diff': round(float(_score(cb['agent']) - _score(ca['agent'])), 4)}
        else:
            entry['agent'] = None
        per_task.append(entry)

    public = ('file', 'mode', 'tasks', 'runs', 'passed', 'runs_per_task', 'provider_state_counts',
              'response_model_counts', 'model_mismatch_runs')
    result = {'a': {k: a[k] for k in public}, 'b': {k: b[k] for k in public},
              'common_tasks': [_safe(t) for t in common], 'only_in_a': [_safe(t) for t in only_a],
              'only_in_b': [_safe(t) for t in only_b], 'warnings': warnings, 'notes': notes,
              'target': target, 'seed': seed, 'runs_per_task_same': same_runs,
              'basis': basis, 'per_task': per_task}
    result['a']['mode'] = _safe(a['mode'])
    result['b']['mode'] = _safe(b['mode'])
    result['lines'] = render(result, attributed, runs_a if same_runs else None)
    return result


def _runs_text(runs):
    low, high = min(runs), max(runs)
    return f'每题 {low} 次' if low == high else f'每题 {low}～{high} 次'


def _pp(value):
    """A difference in percentage points with a sign (ASCII minus: a GBK console cannot print U+2212)."""
    return f'{100 * value:+.1f}'


def _side_line(label, side):
    states = '、'.join(f'{_safe(k) if k != UNRECORDED else k} {v}'
                      for k, v in side['provider_state_counts'].items())
    text = (f'{label}：{side["file"]} {side["mode"]}，{side["tasks"]} 题，'
            f'{_runs_text(side["runs_per_task"])}，{side["runs"]} 次通过 {side["passed"]} 次；'
            f'服务商状态 {states}')
    if side['model_mismatch_runs']:
        text += f'；回答模型和请求不同 {side["model_mismatch_runs"]} 次'
    if side['response_model_counts']:
        text += '（' + '、'.join(f'{k} {v}' for k, v in side['response_model_counts'].items()) + '）'
    return text + '。'


def _stats_line(stats):
    low, high = stats['ci95']
    corr = '无' if stats['correlation'] is None else f'{stats["correlation"]:.2f}'
    return (f'平均差 {_pp(stats["mean_diff"])} 个百分点，95% 区间 {_pp(low)}～{_pp(high)}；'
            f'置换检验 p = {stats["p_value"]:.2f}；两边每题分数相关 {corr}。')


def render(result, attributed=True, runs=None):
    """The printed lines; numbers, ids and fixed text only."""
    lines = [_side_line('A', result['a']), _side_line('B', result['b'])]
    lines += ['注意：' + w for w in result['warnings']]
    lines += ['说明：' + n for n in result['notes']]
    main = result['basis']['agent']
    target = result['target']
    if main is None:
        lines.append('只计智能体口径没有可比的题（共同的题在某一边全被排除）。')
    else:
        lines.append(f'共同 {len(result["common_tasks"])} 题，只计智能体可比 {main["tasks"]} 题。'
                     f'B 更好 {main["better_b"]} 题，A 更好 {main["better_a"]} 题，打平 {main["ties"]} 题'
                     f'（两边全错 {main["both_all_fail"]} 题，两边全过 {main["both_all_pass"]} 题）。')
        lines.append(('只计智能体：' if attributed else '') + _stats_line(main))
    if attributed and result['basis']['all'] is not None:
        lines.append('全部运行：' + _stats_line(result['basis']['all']))
    if main is not None:
        low, high = main['ci95']
        size = f'{abs(100 * main["mean_diff"]):.1f}'
        if low > 0:
            lines.append(f'结论：B 比 A 高约 {size} 个百分点。')
        elif high < 0:
            lines.append(f'结论：B 比 A 低约 {size} 个百分点。')
        else:
            per = f'每题 {min(runs)} 次' if runs else '每题次数照现在'
            if main['tasks_needed'] is None:
                lines.append('结论：分不开。这次两边每题都一样，估不出要多少题。')
            else:
                lines.append(f'结论：分不开。按这次的波动，要分辨 {round(100 * target)} 个百分点，'
                             f'大约要 {main["tasks_needed"]} 道题（{per}）。（粗估）')
            lines.append('加每题次数只能压低题内的随机波动，压不低题和题之间的差别。')
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m bench.compare',
                                     description='按题配对比较两份评测报告（B 相对 A）。不调用模型。')
    parser.add_argument('a', help='基准报告（A）')
    parser.add_argument('b', help='新做法的报告（B）')
    parser.add_argument('--mode-a', help='A 报告里要比较的模式（只有一种时自动取）')
    parser.add_argument('--mode-b', help='B 报告里要比较的模式（只有一种时自动取）')
    parser.add_argument('--json', dest='json_out', help='另存机器可读的结果')
    parser.add_argument('--target', type=float, default=0.10, help='功效粗估里想分辨的差值，默认 0.10')
    parser.add_argument('--seed', type=int, default=0, help='重抽样的随机种子，默认 0')
    args = parser.parse_args(argv)
    if not 0 < args.target <= 1:
        print('--target 要在 0 和 1 之间（例如 0.10 表示 10 个百分点）', file=sys.stderr)
        return 2
    try:
        result = compare(load_report(args.a), load_report(args.b), args.mode_a, args.mode_b,
                         args.target, args.seed, Path(args.a).name, Path(args.b).name)
    except CompareError as exc:
        print(f'无法比较：{exc}', file=sys.stderr)
        return 2
    for line in result['lines']:
        print(line)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n',
                                       encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
