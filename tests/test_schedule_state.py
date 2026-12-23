"""Offline tests for how scheduled tasks ended, and the pause after failures (D-139, docs/schedule_status_plan.md)."""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from loop_fakes import loop_reply
from test_schedules import AUTH, TOKEN, _FakeClock, _make_schedule, _MeteredModel

from app.api.app import create_app
from app.api.runs import ApiError, RunManager
from app.api.schedule_state import ScheduleStates, reason_text
from app.api.schedules import Scheduler, format_schedule_table
from app.services.rag_agent_service import RagAgentService

DAY = datetime(2026, 11, 27, 9, 0)
GOAL = 'SECRET_GOAL_TEXT'
STATIC = Path(__file__).resolve().parents[1] / 'app' / 'api' / 'static'


def _ok(text='SECRET_ANSWER'):
    return loop_reply(text), 20, 5


def _over():
    return loop_reply('SECRET_ANSWER'), 9000, 9000        # past the task's own token limit


def _task(**overrides):
    return _make_schedule(**{'name': 'daily', 'goal': GOAL, 'max_tokens': 5000, **overrides})


async def _process(tmp_path, model, task, now, *, days=0, close_wait=5.0, started=None):
    """One backend process with the real run manager and archive: up at now, closed days later."""
    clock, end, gate = _FakeClock(now), now + timedelta(days=days), asyncio.Event()

    async def sleep(_seconds):
        while scheduler._bg_tasks and started is None:
            await asyncio.sleep(0.001)
        if clock.now < end:
            clock.advance(hours=6)
        else:
            gate.set()
            await asyncio.Event().wait()

    async with RagAgentService(
        model=model, mcp_servers=(), include_knowledge=False, memory_directory=tmp_path / 'archive',
    ) as service:
        runs = RunManager(service, user_id='local', max_concurrent=2, retention_seconds=60.0)
        scheduler = Scheduler(runs, (task,), clock=clock, sleep=sleep, state_path=tmp_path / 'state.json')
        scheduler.start()
        await asyncio.wait_for((started or gate).wait(), timeout=20)
        await scheduler.stop()
        await runs.aclose(close_wait)
        await scheduler.aclose()
        return scheduler.status()[0]


# ---- The table of section 1 ----------------------------------------------------------------


@pytest.mark.parametrize('restart_hour', [10, 22])
async def test_a_failure_is_still_known_after_a_restart(tmp_path, restart_hour):
    first = await _process(tmp_path, _MeteredModel([_over()]), _task(), DAY)
    model = _MeteredModel([_ok()])
    again = await _process(tmp_path, model, _task(), DAY.replace(hour=restart_hour))
    for status in (first, again):
        assert status['last_status'] == 'failed'
        assert status['last_planned_at'] == DAY.isoformat()
        assert status['last_reason'] == reason_text('budget')
        assert status['failures'] == 1                       # the restart does not count it twice
    assert model.calls == 0


async def test_three_failures_in_a_row_pause_the_task_also_after_a_restart(tmp_path):
    model = _MeteredModel([_over() for _ in range(12)])
    status = await _process(tmp_path, model, _task(), DAY, days=10)
    assert model.calls == 3
    assert (status['last_status'], status['failures'], status['next_run']) == ('failed', 3, None)
    assert status['paused_at'].startswith('2026-11-29')

    model = _MeteredModel([_ok()])
    status = await _process(tmp_path, model, _task(), DAY + timedelta(days=11), days=3)
    assert model.calls == 0
    assert status['paused_at'] is not None


async def test_an_edited_goal_is_no_failure_and_runs_next_time(tmp_path):
    await _process(tmp_path, _MeteredModel([_ok()]), _task(), DAY)
    model = _MeteredModel([_ok()])
    status = await _process(tmp_path, model, _task(goal='other'), DAY.replace(hour=10))
    assert (status['last_status'], status['failures'], model.calls) == ('completed', 0, 0)
    status = await _process(tmp_path, model, _task(goal='other'), DAY.replace(hour=11), days=1)
    assert (status['last_planned_at'], model.calls) == ((DAY + timedelta(days=1)).isoformat(), 1)


async def test_an_earlier_time_does_not_run_twice_on_one_day(tmp_path):
    await _process(tmp_path, _MeteredModel([_ok()]), _task(), DAY)
    model = _MeteredModel([_ok()])
    await _process(tmp_path, model, _task(at=time(8, 0)), DAY.replace(hour=10))
    assert model.calls == 0


async def test_a_run_that_ends_while_the_backend_closes_is_recorded(tmp_path):
    started = asyncio.Event()

    async def slow(_messages, _tools):
        started.set()
        await asyncio.sleep(0.1)
        return loop_reply('late')

    status = await _process(tmp_path, _MeteredModel([slow]), _task(), DAY, started=started)
    assert status['last_status'] == 'completed'


async def test_a_run_cut_off_by_closing_is_interrupted_not_failed(tmp_path):
    started = asyncio.Event()

    async def hang(_messages, _tools):
        started.set()
        await asyncio.sleep(60)

    status = await _process(tmp_path, _MeteredModel([hang]), _task(), DAY, started=started, close_wait=0.05)
    assert (status['last_status'], status['failures']) == ('interrupted', 0)
    model = _MeteredModel([_ok()])
    status = await _process(tmp_path, model, _task(), DAY.replace(hour=10))
    assert (status['last_status'], status['failures'], model.calls) == ('interrupted', 0, 0)


@pytest.mark.parametrize('restart_hour', [10, 22])
async def test_a_killed_backend_leaves_an_interrupted_run(tmp_path, restart_hour):
    # The input was archived but no result, as after a power cut: state 'running', archive unfinished.
    await test_a_run_cut_off_by_closing_is_interrupted_not_failed(tmp_path)
    path = tmp_path / 'state.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    data['daily'].update(status='running', finished_at=None, reason=None)
    path.write_text(json.dumps(data), encoding='utf-8')
    model = _MeteredModel([_ok()])
    status = await _process(tmp_path, model, _task(), DAY.replace(hour=restart_hour))
    assert (status['last_status'], status['failures'], model.calls) == ('interrupted', 0, 0)
    assert status['last_reason'] == reason_text('request_unfinished')


async def test_a_killed_backend_finds_the_archived_result(tmp_path):
    await _process(tmp_path, _MeteredModel([_over()]), _task(), DAY)
    path = tmp_path / 'state.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    data['daily'].update(status='running', failures=0)
    path.write_text(json.dumps(data), encoding='utf-8')
    model = _MeteredModel([_ok()])
    status = await _process(tmp_path, model, _task(), DAY.replace(hour=10))
    assert (status['last_status'], status['failures'], model.calls) == ('failed', 1, 0)


# ---- Counting and pausing ------------------------------------------------------------------


class _Runs:
    """A run manager whose runs have already ended as told."""

    def __init__(self, *endings):
        self.endings, self.planned = list(endings), []

    def start_scheduled(self, _schedule, planned_at):
        self.planned.append(planned_at)
        status, event = self.endings.pop(0)
        if status == 'refused':
            raise ApiError(400, event, 'no')
        return SimpleNamespace(status=status, events=[event], finished_at=1.0, _changed=asyncio.Event()), True


async def _days(scheduler, clock, count):
    """Let the scheduler's own loop pass count daily times, each seen at 10:00."""
    for _ in range(count):
        clock.now = clock.now.replace(hour=10) if clock.now.hour < 10 else clock.now + timedelta(days=1)
        scheduler._test_tick.set()
        await asyncio.sleep(0)
        for _ in range(20):
            await asyncio.sleep(0)


def _scheduler(runs, path=None, *, now=DAY - timedelta(hours=1), task=None):
    clock, tick = _FakeClock(now), asyncio.Event()

    async def sleep(seconds):
        if seconds == 7.0:                   # the pause between attempts
            return
        await tick.wait()
        tick.clear()

    scheduler = Scheduler(runs, (task or _task(),), clock=clock, sleep=sleep, retry_seconds=7.0, max_attempts=2,
                          state_path=path)
    scheduler._test_tick = tick
    return scheduler, clock


FAILED = ('failed', {'type': 'failed', 'code': 'task_failed', 'failure_kind': 'model'})
DONE = ('completed', {'type': 'completed', 'usage': {}})


@pytest.mark.parametrize('ending, status, failures', [
    (FAILED, 'failed', 3),
    (('failed', {'type': 'failed', 'code': 'workspace_invalid'}), 'failed', 3),
    (('refused', 'invalid_input'), 'failed', 3),
    (('blocked', {'type': 'blocked'}), 'failed', 3),
    (DONE, 'completed', 0),
    (('cancelled', {'type': 'cancelled'}), 'cancelled', 2),
    (('failed', {'type': 'failed', 'code': 'request_unfinished'}), 'interrupted', 2),
    (('failed', {'type': 'failed', 'code': 'request_conflict'}), 'interrupted', 2),
])
async def test_what_counts_as_a_failure(ending, status, failures):
    scheduler, clock = _scheduler(_Runs(FAILED, FAILED, ending))
    scheduler.start()
    await _days(scheduler, clock, 3)
    item = scheduler.status()[0]
    await scheduler.aclose()
    assert (item['last_status'], item['failures']) == (status, failures)
    assert (item['paused_at'] is not None) == (failures == 3)


async def test_a_busy_backend_is_skipped_and_leaves_the_count_alone():
    class Busy(_Runs):
        def start_scheduled(self, schedule, planned_at):
            if len(self.planned) >= 2:
                raise ApiError(429, 'too_many_runs', 'busy')
            return super().start_scheduled(schedule, planned_at)

    scheduler, clock = _scheduler(Busy(FAILED, FAILED))
    scheduler.start()
    await _days(scheduler, clock, 3)
    item = scheduler.status()[0]
    await scheduler.aclose()
    assert (item['last_status'], item['failures'], item['paused_at']) == ('skipped', 2, None)
    assert item['last_reason'] == reason_text('too_many_runs')


async def test_an_answer_with_notices_is_completed_and_says_so():
    usage = {'notices': [{'code': 'cut_short.calls', 'text': 'x'}, {'code': 'provider', 'text': 'PROVIDER_TEXT'}]}
    scheduler, clock = _scheduler(_Runs(('completed', {'type': 'completed', 'usage': usage})))
    scheduler.start()
    await _days(scheduler, clock, 1)
    item = scheduler.status()[0]
    await scheduler.aclose()
    assert (item['last_status'], item['failures']) == ('completed', 0)
    assert '工具调用额度' in item['last_notices'][0]
    assert len(item['last_notices']) == 2 and 'PROVIDER_TEXT' not in str(item)


async def test_resume_waits_for_the_next_time(tmp_path):
    runs = _Runs(FAILED, FAILED, FAILED, DONE)
    scheduler, clock = _scheduler(runs, tmp_path / 'state.json')
    scheduler.start()
    await _days(scheduler, clock, 5)
    assert len(runs.planned) == 3
    item = scheduler.resume('daily')
    assert (item['paused_at'], item['failures'], item['last_status']) == (None, 0, 'failed')
    assert item['next_run'] == '2026-12-02T09:00:00'
    scheduler._test_tick.set()                 # the loop looks at the clock again on the same day
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(runs.planned) == 3
    await _days(scheduler, clock, 1)
    await scheduler.aclose()
    assert runs.planned[3:] == [datetime(2026, 12, 2, 9, 0)]
    assert scheduler.status()[0]['last_status'] == 'completed'
    assert json.loads((tmp_path / 'state.json').read_text(encoding='utf-8'))['daily']['paused_at'] is None


async def test_editing_the_task_ends_the_pause(tmp_path):
    path = tmp_path / 'state.json'
    states = ScheduleStates((_task(),), path)
    for day in range(3):
        pausing = states.finish('daily', DAY + timedelta(days=day), 'failed', DAY, reason='budget')
    assert pausing and ScheduleStates((_task(),), path).paused('daily')
    edited = ScheduleStates((_task(max_tokens=9000),), path)
    assert not edited.paused('daily')
    assert (edited.get('daily')['failures'], edited.get('daily')['status']) == (0, 'failed')
    # Switching a task off and on again keeps its record.
    ScheduleStates((_task(name='other'),), path).begin('other', DAY)
    assert ScheduleStates((_task(max_tokens=9000),), path).get('daily')['status'] == 'failed'


# ---- The file ------------------------------------------------------------------------------


@pytest.mark.parametrize('content', [
    b'', b'{', b'[]', b'\xff\xfe', b'{"daily": 3}', b'{"daily": {"fingerprint": 1}}',
    b'{"daily": {"fingerprint": "x", "status": "completed", "planned_at": "soon", "failures": -4}}',
    b'{"daily": {"fingerprint": "x", "status": "running", "planned_at": "2026-11-26T09:00:00+08:00"}}',
])
async def test_a_damaged_file_does_not_stop_the_task(tmp_path, content):
    path = tmp_path / 'state.json'
    path.write_bytes(content)
    runs = _Runs(DONE)
    scheduler, clock = _scheduler(runs, path)
    assert (scheduler.status()[0]['last_status'], scheduler.status()[0]['failures']) == ('never', 0)
    scheduler.start()
    await _days(scheduler, clock, 1)
    await scheduler.aclose()
    assert len(runs.planned) == 1
    assert json.loads(path.read_text(encoding='utf-8'))['daily']['status'] == 'completed'


async def test_a_file_that_cannot_be_written_does_not_stop_the_task(tmp_path, caplog):
    path = tmp_path / 'folder'
    path.mkdir()                                # a folder in the file's place
    runs = _Runs(DONE)
    with caplog.at_level(logging.WARNING):
        scheduler, clock = _scheduler(runs, path)
        scheduler.start()
        await _days(scheduler, clock, 1)
        await scheduler.aclose()
    assert scheduler.status()[0]['last_status'] == 'completed'
    assert 'Schedule state not saved' in caplog.text
    assert str(tmp_path) not in caplog.text


async def test_the_file_and_the_logs_hold_no_goal_answer_or_error_text(tmp_path, caplog):
    with caplog.at_level(logging.INFO):
        await _process(tmp_path, _MeteredModel([_ok()] + [_over() for _ in range(3)]), _task(), DAY, days=4)
    text = (tmp_path / 'state.json').read_text(encoding='utf-8')
    assert 'paused after 3 failures' in caplog.text
    for secret in (GOAL, 'SECRET_ANSWER'):
        assert secret not in text and secret not in caplog.text
    assert set(json.loads(text)['daily']) == {
        'fingerprint', 'planned_at', 'finished_at', 'status', 'reason', 'notices', 'failures', 'paused_at'}


# ---- Web -----------------------------------------------------------------------------------


async def test_resume_over_the_api(tmp_path):
    path = tmp_path / 'state.json'
    states = ScheduleStates((_task(),), path)
    for day in range(3):
        states.finish('daily', DAY - timedelta(days=3 - day), 'failed', DAY, reason='budget')
    async with RagAgentService(
        model=_MeteredModel([]), mcp_servers=(), include_knowledge=False, memory_directory=tmp_path / 'archive',
    ) as service:
        app = create_app(service, user_id='local', access_token=TOKEN, schedules=(_task(),),
                         schedule_clock=_FakeClock(DAY + timedelta(hours=1)), schedule_state_path=path)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                assert (await client.post('/api/schedules/daily/resume')).status_code == 401
                assert (await client.post('/api/schedules/nobody/resume', headers=AUTH)).status_code == 404
                item = (await client.get('/api/health', headers=AUTH)).json()['schedules'][0]
                assert item['paused_at'] and item['next_run'] is None and GOAL not in str(item)
                resumed = await client.post('/api/schedules/daily/resume', headers=AUTH)
                assert resumed.status_code == 200
                assert resumed.json()['next_run'] == (DAY + timedelta(days=1)).isoformat()
                assert (await client.get('/api/health', headers=AUTH)).json()['schedules'] == [resumed.json()]

        plain = create_app(service, user_id='local', access_token=TOKEN)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=plain), base_url='http://test',
                                     headers=AUTH) as client:
            assert (await client.post('/api/schedules/daily/resume')).status_code == 404


def test_the_start_table_marks_a_paused_task():
    table = format_schedule_table((_task(), _task(name='fine')), now=DAY, paused={'daily'})
    daily, fine = table.splitlines()[1:]
    assert '已暂停' in daily and '已暂停' not in fine and GOAL not in table


def test_the_page_has_the_panel_and_a_label_for_every_status():
    html = (STATIC / 'index.html').read_text(encoding='utf-8')
    js = (STATIC / 'app.js').read_text(encoding='utf-8')
    for name in ('toggle-schedules', 'schedules', 'schedules-list', 'schedules-error', 'close-schedules'):
        assert f'id="{name}"' in html
        assert f"$('{name}')" in js
    labels = js.split('const SCHEDULE_STATUS = {')[1].split('};')[0]
    from app.api.schedule_state import _STATUSES
    for status in _STATUSES | {'never'}:
        assert f'{status}: [' in labels


async def test_closing_the_app_records_the_run_it_waited_for(tmp_path, monkeypatch):
    # The run outlasts the scheduler's own short wait, so only closing the runs first gets its ending.
    monkeypatch.setattr('app.api.schedules.CLOSE_WAIT_SECONDS', 0.1)
    started = asyncio.Event()

    async def slow(_messages, _tools):
        started.set()
        await asyncio.sleep(0.5)
        return loop_reply('late')

    path = tmp_path / 'state.json'
    async with RagAgentService(
        model=_MeteredModel([slow]), mcp_servers=(), include_knowledge=False, memory_directory=tmp_path / 'archive',
    ) as service:
        app = create_app(service, user_id='local', access_token=TOKEN, schedules=(_task(),),
                         schedule_clock=_FakeClock(DAY), schedule_state_path=path)
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(started.wait(), timeout=10)
    assert json.loads(path.read_text(encoding='utf-8'))['daily']['status'] == 'completed'


async def test_the_launcher_keeps_the_state_file_and_prints_the_pause(tmp_path, monkeypatch, capsys):
    import uvicorn
    from app.api import __main__ as cli
    from app.config import Settings

    class Service:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

    class Server:
        def __init__(self, _config):
            pass

        async def serve(self):
            pass

    path = tmp_path / 'state.json'
    states = ScheduleStates((_task(),), path)
    for day in range(3):
        states.finish('daily', DAY + timedelta(days=day), 'failed', DAY)
    monkeypatch.setattr('app.api.schedule_state.DEFAULT_STATE_PATH', path)
    monkeypatch.setattr('app.api.schedules.DEFAULT_CONFIRM_PATH', tmp_path / 'confirm.json')
    monkeypatch.setattr(cli, 'RagAgentService', Service)
    monkeypatch.setattr(uvicorn, 'Server', Server)
    monkeypatch.setattr(uvicorn, 'Config', lambda *a, **kw: None)
    for name, value in (('web_host', '127.0.0.1'), ('web_access_token', 'tok'), ('longterm_memory_dsn', ''),
                        ('conversation_storage_dir', str(tmp_path / 'archive'))):
        monkeypatch.setattr(cli.config, name, value)
    monkeypatch.setattr(Settings, 'permission_rules', lambda self: None)
    monkeypatch.setattr(Settings, 'user_mcp_config', lambda self: None)
    monkeypatch.setattr(Settings, 'schedules', lambda self: (_task(),))
    args = cli.build_parser().parse_args(['--no-knowledge', '--confirm-schedules'])
    assert await cli.serve(args) == 0
    assert '已暂停' in capsys.readouterr().out
