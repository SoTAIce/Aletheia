"""A team that wrote code nobody ran says so, before and after the task (D-144, docs/team_unrun_code_plan.md)."""

import argparse
import json
import re
from contextlib import AsyncExitStack
from pathlib import Path

import pytest

from app.agent import __main__ as cli
from app.agent.delegation import _code_not_run, _Seen, _UnseenWrite
from app.agent.notices import NOTICES
from app.services.rag_agent_service import RagAgentService, _history_usage
from tests.test_answer_flags import DELEGATE, READ, RUN, WRITE, Run, call, team
from tests.test_live_findings import APP_JS, _function, _node
from tests.test_output_limit import codes, reply

NOTICES_TS = Path(__file__).resolve().parents[1] / 'client' / 'frontend' / 'src' / 'lib' / 'notices.ts'
DONE, LEAD = reply('checked by reading'), reply('all good')


def written(path):
    return call('write_file', path=path, content='x')


# The scripted provider numbers calls by their arguments, so a second one needs others.
AGAIN, SECOND = written('module.py'), call('delegate', task='run the tests and fix what fails')


# ---- under the answer ----

@pytest.mark.parametrize('steps, noted', [
    ([WRITE], True),
    ([written('src\\App.TS')], True),
    ([RUN, WRITE], True),
    ([WRITE, RUN, AGAIN], True),
    ([WRITE, RUN], False),                          # it did run
    ([WRITE, RUN, written('README.md')], False),    # the code did not change after the run
    ([WRITE, written('README.md')], True),
    ([written('notes.md'), written('data.json')], False),
    ([READ], False)])
async def test_the_leads_answer_says_when_nobody_ran_the_code(steps, noted):
    result = await Run(team(), DELEGATE, *steps, DONE, LEAD).result()
    assert result.content == 'all good'
    assert codes(result) == (['code_not_run'] if noted else [])
    # A session opened later shows the same note.
    kept = (_history_usage(result.usage) or {}).get('notices', [])
    assert [n['text'] for n in kept if n['code'] != 'provider'] == ([NOTICES['code_not_run']] if noted else [])


async def test_a_run_by_another_member_counts_and_a_later_write_undoes_it():
    ran = await Run(team(), DELEGATE, WRITE, DONE, SECOND, RUN, DONE, LEAD).result()
    assert codes(ran) == []
    changed = await Run(team(), DELEGATE, WRITE, RUN, DONE, SECOND, AGAIN, DONE, LEAD).result()
    assert codes(changed) == ['code_not_run']


async def test_with_the_sandbox_a_finished_team_never_shows_the_note():
    result = await Run(team(require_passing_run=True), DELEGATE, WRITE, RUN, DONE).result()
    assert result.content == 'checked by reading' and codes(result) == []


def test_only_what_the_host_saw_counts():
    passed, failed = _Seen('run_tests', True, 'exit code 0; ok'), _Seen('run_tests', True, 'exit code 1; no')
    code = _Seen('edit_file', True, '', 'a.py')
    assert _code_not_run([_UnseenWrite(path='a.py')])            # interrupted: it may have been written
    assert _code_not_run([passed, _UnseenWrite(path='a.py')])
    assert not _code_not_run([_Seen('write_file', False, '', 'a.py')])
    assert _code_not_run([code, failed]) and not _code_not_run([code, passed])
    assert not _code_not_run([_UnseenWrite(path=None)]) and not _code_not_run([])


# ---- before the task ----

def test_the_service_says_whether_it_has_the_sandbox(tmp_path):
    for available in (False, True):
        service = RagAgentService(model=object(), sandbox_enabled=available)
        assert service.run_options()['sandbox_available'] is available


@pytest.mark.parametrize('mode, write, sandbox, said', [
    ('team', True, False, True), ('team', True, True, False), ('team', False, False, False),
    ('single', True, False, False), ('auto', True, False, False)])
async def test_the_command_line_says_it_on_stderr_only(tmp_path, monkeypatch, capsys, mode, write, sandbox, said):
    monkeypatch.setattr(cli, 'sandbox_problem', lambda *_: None)
    monkeypatch.setattr(cli.config, 'mcp_filesystem_write_root', '')
    # A folder that does not exist stops the start-up right after the note, before any model or service.
    missing = str(tmp_path / 'missing')
    args = argparse.Namespace(execution_mode=mode, write_root=missing if write else None, sandbox=sandbox,
                              filesystem_root=missing, question='q', max_executions=1)
    async with AsyncExitStack() as stack:
        assert await cli.open_cli_service(args, stack) == 2
    out, err = capsys.readouterr()
    assert 'WorkspaceError' in out and cli.TEAM_WITHOUT_SANDBOX not in out
    assert (cli.TEAM_WITHOUT_SANDBOX in err) is said


def test_the_page_and_the_client_show_the_same_hint():
    ts = re.search(r'^export function modeHint\(.*?^}', NOTICES_TS.read_text(encoding='utf-8'), re.M | re.S)[0]
    ts = re.sub(r'^export function modeHint\(.*\{$', 'function modeHint(caps, opts) {', ts, count=1, flags=re.M)
    cases = [[{'sandbox_available': False}, {'mode': 'team', 'write': True}],
             [{'sandbox_available': True}, {'mode': 'team', 'write': True}],
             [{}, {'mode': 'team', 'write': True}],                        # an older server does not say
             [{'sandbox_available': False}, {'mode': 'team', 'write': False}],
             [{'sandbox_available': False}, {'mode': 'single', 'write': True}],
             [{'sandbox_available': False}, {'mode': 'auto', 'write': True}]]
    js = _function(APP_JS.read_text(encoding='utf-8'), 'modeHint')
    web, client = (_node(f'{source}\nconsole.log(JSON.stringify({json.dumps(cases)}.map((c) => modeHint(...c))))')
                   for source in (js, ts))
    assert web == client == ['没有开沙箱，团队写的代码不会被运行', '', '', '', '', '']


def test_the_page_shows_the_hint_only_while_it_applies():
    js = APP_JS.read_text(encoding='utf-8')
    shown = _node('''
const nodes = {};
const node = () => ({value: '', textContent: '', title: '', hidden: true, setAttribute() {}, parentElement: {}});
const $ = (id) => nodes[id] ||= node();
const MAX_ATTACHMENTS = 5, renderPlace = () => {};
const state = {caps: {runners: ['loop'], write_available: true, sandbox_available: false},
               options: {mode: 'single', runner: 'loop', write: true}, attachments: [], waiting: null};
''' + _function(js, 'modeHint') + _function(js, 'renderOptions') + '''
const seen = [];
const look = (change) => { change(); renderOptions(); seen.push($('mode-hint').hidden ? null : $('mode-hint').textContent); };
look(() => {});
look(() => { state.options.mode = 'team'; });
look(() => { state.waiting = {}; });            // answering a question keeps the task's own mode
look(() => { state.waiting = null; });
look(() => { state.options.write = false; });
console.log(JSON.stringify(seen));
''')
    hint = '没有开沙箱，团队写的代码不会被运行'
    assert shown == [None, hint, None, hint, None]
