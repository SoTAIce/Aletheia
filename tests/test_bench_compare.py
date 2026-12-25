"""D-116: bench/compare.py compares two bench reports task by task. Offline: hand-made report dicts
or JSON files in pytest's tmp_path; no model, no network."""

import json

import pytest

from bench import compare as cmp
from bench.compare import CompareError, compare, main

TASKS11 = [f't{i:02d}' for i in range(11)]


def row(task, run=1, passed=False, mode='single', split='tune', **extra):
    return {'task': task, 'split': split, 'mode': mode, 'run': run, 'passed': passed, **extra}


def report(passes, runs=1, mode='single', split='tune', **extra):
    """passes: {task: number of passing runs out of `runs`}."""
    return {'rows': [row(t, i + 1, i < p, mode, split, **extra)
                     for t, p in passes.items() for i in range(runs)]}


# docs/loop_stall_plan.md section 12: rules (B) vs control (A), 10 tasks x 3 runs.
STALL_B = {'business_days': 1, 'config_merge_qa': 0, 'failing_tests_qa': 0, 'fix_lru_cache': 1,
           'role_perms_qa': 0, 'sales_csv_qa': 0, 'log_errors_qa': 3, 'fix_split_amount': 1,
           'todo_html': 1, 'semver_compare': 1}
STALL_A = {'business_days': 0, 'config_merge_qa': 0, 'failing_tests_qa': 0, 'fix_lru_cache': 1,
           'role_perms_qa': 0, 'sales_csv_qa': 0, 'log_errors_qa': 3, 'fix_split_amount': 0,
           'todo_html': 2, 'semver_compare': 1}


def conclusion(result):
    return next(line for line in result['lines'] if line.startswith('结论：'))


# 1
def test_identical_reports_cannot_be_told_apart():
    rep = report({t: i % 2 for i, t in enumerate(TASKS11)})
    result = compare(rep, rep)
    agent = result['basis']['agent']
    assert agent['mean_diff'] == 0 and agent['p_value'] == 1.0 and agent['ci95'] == [0.0, 0.0]
    assert agent['tasks_needed'] is None
    assert conclusion(result).startswith('结论：分不开') and '估不出' in conclusion(result)


# 2
def test_b_better_on_every_task():
    result = compare(report(dict.fromkeys(TASKS11, 0)), report(dict.fromkeys(TASKS11, 1)))
    agent = result['basis']['agent']
    assert agent['p_value'] == round(2 / 2048, 4)
    assert agent['ci95'][0] > 0 and agent['mean_diff'] == 1.0
    assert agent['better_b'] == 11 and agent['correlation'] is None
    assert conclusion(result) == '结论：B 比 A 高约 100.0 个百分点。'
    lower = compare(report(dict.fromkeys(TASKS11, 1)), report(dict.fromkeys(TASKS11, 0)))
    assert conclusion(lower) == '结论：B 比 A 低约 100.0 个百分点。'


# 3
def test_stall_plan_example_matches_hand_calculation():
    a = report(STALL_A, runs=3, provider_state='plain')
    b = report(STALL_B, runs=3, provider_state='plain')
    result = compare(a, b)
    agent = result['basis']['agent']
    assert agent['mean_diff'] == pytest.approx(1 / 30, abs=1e-4)
    assert agent['p_value'] == 1.0
    assert round(agent['correlation'], 2) == 0.84
    assert (agent['better_b'], agent['better_a'], agent['ties']) == (2, 1, 7)
    assert agent['both_all_fail'] == 4 and agent['both_all_pass'] == 1
    assert round(agent['sd_diff'], 2) == 0.19 and agent['tasks_needed'] == 28
    assert agent['ci95'] == [-0.1667, 0.2333]   # seed 0, recorded in the plan's implementation notes
    assert result['a']['passed'] == 7 and result['b']['passed'] == 8
    text = '\n'.join(result['lines'])
    assert '平均差 +3.3 个百分点，95% 区间 -16.7～+23.3；置换检验 p = 1.00；两边每题分数相关 0.84。' in text
    assert '两边全错 4 题，两边全过 1 题' in text
    assert '大约要 28 道题（每题 3 次）。（粗估）' in conclusion(result)
    assert '服务商状态 plain 30' in result['lines'][0]


# 4
def test_different_task_sets_compare_the_intersection():
    a = report({'t1': 1, 't2': 0, 'only_a': 1})
    b = report({'t1': 1, 't2': 1, 'only_b': 0})
    result = compare(a, b)
    assert result['common_tasks'] == ['t1', 't2']
    assert result['only_in_a'] == ['only_a'] and result['only_in_b'] == ['only_b']
    text = '\n'.join(result['lines'])
    assert '只比共同的 2 道题' in text
    assert text.index('只比共同的 2 道题') < text.index('结论：')


# 5
def test_different_splits_refuse(tmp_path, capsys):
    a = report({'t1': 1}, split='tune')
    b = report({'t1': 1}, split='holdout')
    with pytest.raises(CompareError, match='划分不同'):
        compare(a, b)
    pa, pb = tmp_path / 'a.json', tmp_path / 'b.json'
    pa.write_text(json.dumps(a), encoding='utf-8')
    pb.write_text(json.dumps(b), encoding='utf-8')
    assert main([str(pa), str(pb)]) != 0
    out = capsys.readouterr()
    assert '结论' not in out.out and '划分不同' in out.err


# 6
def test_holdout_reminder():
    rep = report({'t1': 1, 't2': 0}, split='holdout')
    assert any('留出集' in w and 'D-035' in w for w in compare(rep, rep)['warnings'])
    assert not any('留出集' in w for w in compare(report({'t1': 1}), report({'t1': 1}))['warnings'])


# 7
def test_provider_state_warning_and_unrecorded():
    plain = report({'t1': 1, 't2': 0}, provider_state='plain')
    heavy = report({'t1': 1, 't2': 0}, provider_state='heavy')
    result = compare(plain, heavy)
    assert any('服务商状态分布不同' in w for w in result['warnings'])
    assert not any('服务商状态' in w for w in compare(plain, plain)['warnings'])
    old = report({'t1': 1, 't2': 0})
    result = compare(old, old)
    assert result['a']['provider_state_counts'] == {'未记录': 2}
    assert '服务商状态 未记录 2' in result['lines'][0]
    assert any('服务商状态分布不同' in w for w in compare(old, plain)['warnings'])


# 8
def test_attribution_bases():
    a = {'rows': [row('t1', 1, True, attribution=None), row('t1', 2, True),
                  row('t2', 1, False, attribution='agent'), row('t2', 2, True)]}
    b = {'rows': [row('t1', 1, False, attribution='provider'), row('t1', 2, True),
                  row('t2', 1, False, attribution='grader'), row('t2', 2, False, attribution='provider')]}
    result = compare(a, b)
    t1 = next(e for e in result['per_task'] if e['task'] == 't1')
    assert t1['diff'] == -0.5 and t1['agent']['diff'] == 0.0      # the provider failure is left out
    t2 = next(e for e in result['per_task'] if e['task'] == 't2')
    assert t2['agent'] is None                                     # every B run excluded
    assert result['basis']['all']['tasks'] == 2 and result['basis']['agent']['tasks'] == 1
    assert any('去掉了 1 道题' in n and 't2' in n for n in result['notes'])
    assert any(line.startswith('全部运行：') for line in result['lines'])
    assert any(line.startswith('只计智能体：') for line in result['lines'])
    old = report({'t1': 1, 't2': 0})
    result = compare(old, report({'t1': 0, 't2': 1}))
    assert result['basis']['all'] == result['basis']['agent']
    assert any('两种口径相同' in n for n in result['notes'])
    assert not any(line.startswith('全部运行：') for line in result['lines'])


# 9
def test_different_runs_per_task():
    a = report({'t1': 1, 't2': 0, 't3': 0}, runs=1)
    b = report({'t1': 3, 't2': 1, 't3': 0}, runs=3)
    result = compare(a, b)
    assert not result['runs_per_task_same']
    assert any('每题次数不一致' in n and 'A 每题 1 次' in n and 'B 每题 3 次' in n for n in result['notes'])
    assert result['basis']['agent']['mean_diff'] == pytest.approx(1 / 9, abs=1e-4)
    assert '每题次数照现在' in conclusion(result)


# 10
def test_mode_selection(tmp_path, capsys):
    both = {'rows': report({'t1': 1, 't2': 0})['rows'] + report({'t1': 0, 't2': 0}, mode='team')['rows']}
    with pytest.raises(CompareError, match='single、team'):
        compare(both, both)
    with pytest.raises(CompareError, match='没有模式 auto'):
        compare(both, both, mode_a='auto', mode_b='team')
    result = compare(both, both, mode_a='single', mode_b='team')
    assert result['a']['mode'] == 'single' and result['b']['mode'] == 'team'
    assert result['basis']['agent']['mean_diff'] == -0.5
    path = tmp_path / 'both.json'
    path.write_text(json.dumps(both), encoding='utf-8')
    assert main([str(path), str(path)]) == 2
    assert '--mode-a' in capsys.readouterr().err
    assert main([str(path), str(path), '--mode-a', 'single', '--mode-b', 'team']) == 0


# 11
def test_repeatable_with_seed(monkeypatch):
    a = report(STALL_A, runs=3)
    b = report(STALL_B, runs=3)
    assert compare(a, b) == compare(a, b)
    assert compare(a, b, seed=1)['basis']['agent']['ci95'] == compare(a, b, seed=1)['basis']['agent']['ci95']
    many = [f'm{i:02d}' for i in range(20)]
    ma = report({t: i % 3 == 0 for i, t in enumerate(many)})
    mb = report({t: i % 3 != 0 for i, t in enumerate(many)})
    calls = []
    real = cmp.random.Random
    monkeypatch.setattr(cmp.random, 'Random', lambda seed: calls.append(seed) or real(seed))
    first, second = compare(ma, mb), compare(ma, mb)
    assert first == second
    assert len(calls) == 8              # 2 bases x (bootstrap + random permutation), twice
    assert 0 < first['basis']['agent']['p_value'] < 1
    assert cmp.permutation_p([1] * 17) == cmp.permutation_p([1] * 17) == 1 / (cmp.PERMUTATIONS + 1)


# 12
def test_no_answer_text_in_output(tmp_path, capsys):
    secret = 'SECRET-ANSWER-TEXT-42'
    a = report({'t1': 1, 't2': 0}, answer=secret, failure=secret)
    b = report({'t1': 0, 't2': 1}, answer=secret, response_names=[secret + ' with spaces'])
    pa, pb, out = tmp_path / 'a.json', tmp_path / 'b.json', tmp_path / 'out.json'
    pa.write_text(json.dumps(a), encoding='utf-8')
    pb.write_text(json.dumps(b), encoding='utf-8')
    assert main([str(pa), str(pb), '--json', str(out)]) == 0
    printed = capsys.readouterr()
    assert secret not in printed.out + printed.err
    assert secret not in out.read_text(encoding='utf-8')


# 13
def test_command_line(tmp_path, capsys):
    pa, pb, out = tmp_path / 'a.json', tmp_path / 'b.json', tmp_path / 'out.json'
    pa.write_text(json.dumps(report(STALL_A, runs=3)), encoding='utf-8')
    pb.write_text(json.dumps(report(STALL_B, runs=3)), encoding='utf-8')
    assert main([str(pa), str(pb), '--json', str(out), '--target', '0.2']) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith('A：a.json single，10 题，每题 3 次，30 次通过 7 次')
    saved = json.loads(out.read_text(encoding='utf-8'))
    assert saved['lines'] == lines and saved['target'] == 0.2
    assert set(saved) >= {'a', 'b', 'common_tasks', 'only_in_a', 'only_in_b', 'warnings', 'basis', 'per_task'}
    assert set(saved['basis']['agent']) >= {'mean_diff', 'ci95', 'p_value', 'correlation', 'better_b',
                                            'better_a', 'ties', 'both_all_pass', 'both_all_fail',
                                            'tasks_needed'}
    assert '要分辨 20 个百分点' in lines[-2]

    assert main([str(tmp_path / 'missing.json'), str(pb)]) == 2
    assert capsys.readouterr().err.strip() == '无法比较：找不到文件：missing.json'
    bad = tmp_path / 'bad.json'
    bad.write_text(json.dumps({'plan': 'x'}), encoding='utf-8')
    assert main([str(bad), str(pb)]) == 2
    assert '不是评测报告' in capsys.readouterr().err
    bad.write_text('not json', encoding='utf-8')
    assert main([str(bad), str(pb)]) == 2
    assert '不是有效的 JSON' in capsys.readouterr().err
    assert main([str(pa), str(pb), '--target', '0']) == 2


# D-128: reports name the providers they ran on; different providers are not compared silently.
def test_different_providers_warn():
    relay = [{'profile': 'default', 'host': 'relay.test', 'model': 'gpt-x', 'json_mode': True,
              'answer_repairs': False}]
    direct = [{**relay[0], 'host': 'dashscope.test', 'model': 'qwen'}]
    a = {**report({'t1': 1, 't2': 0}), 'providers': relay}
    b = {**report({'t1': 1, 't2': 0}), 'providers': direct}
    assert any('服务商不同' in w and 'D-128' in w for w in compare(a, b)['warnings'])
    assert not any('服务商不同' in w for w in compare(a, a)['warnings'])
    old = report({'t1': 1, 't2': 0})
    assert not any('服务商不同' in w for w in compare(old, old)['warnings'])
    assert any('服务商不同' in w for w in compare(old, a)['warnings'])
    assert not any('relay.test' in line for line in compare(a, b)['lines'])


# D-149: other grading rules give the same answers other scores.
def test_different_grading_rules_warn():
    old = report({'t1': 1, 't2': 0})                       # before the field: version 1
    new = {**report({'t1': 1, 't2': 0}), 'grading': 2}

    def warned(a, b):
        return [w for w in compare(a, b)['warnings'] if '评分规则' in w]
    [text] = warned(old, new)
    assert 'A：1；B：2' in text and 'D-149' in text
    assert any(line == '注意：' + text for line in compare(old, new)['lines'])
    assert not warned(new, new) and not warned(old, old) and not warned(old, {**old, 'grading': 1})
    [text] = warned({**old, 'grading': '<b>SECRET</b>'}, new)
    assert 'SECRET' not in text and 'A：?；B：2' in text


def test_the_report_names_hosts_only():
    from app.config import Settings
    from bench.run_bench import providers
    s = Settings(_env_file=None, dashscope_api_key='ds-key', dashscope_base_url='https://dashscope.test/v1',
                 agent_model_base_url='https://relay.test/v1/secret-path', agent_model_api_key='relay-key',
                 agent_model='gpt-x', model_profiles_file='')
    assert providers(s) == [{'profile': 'default', 'host': 'relay.test', 'model': 'gpt-x',
                             'json_mode': s.rag_json_mode, 'answer_repairs': False}]
    assert 'secret-path' not in json.dumps(providers(s)) and 'relay-key' not in json.dumps(providers(s))
