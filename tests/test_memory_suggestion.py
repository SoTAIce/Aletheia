"""Deterministic tests for model-proposed, user-confirmed memory suggestions (D-113)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from loop_fakes import loop_reply

from app.agent.__main__ import build_parser, interactive, report, show_limits
from app.agent.delegation import READ_TOOLS, DelegatingLoopRunner, DelegationOptions
from app.agent.run_limits import (
    MEMORY_SUGGESTION_MAX_CHARS,
    MEMORY_SUGGESTION_WHY_MAX_CHARS,
    MEMORY_SUGGESTIONS_PER_TASK,
)
from app.agent.runtime import AgentRunResult
from app.agent.step_models import ModelTurn, ToolCall
from app.api.app import STATIC, create_app
from app.api.runs import terminal_event
from app.models.longterm_memory import MemoryCategory, MemoryRecord
from app.models.run_state import RunMemory, RunState
from app.models.taskstate import TaskStatus
from app.services.conversation_archive import ConversationArchive
from app.services.rag_agent_service import MemorySuggestionError, RagAgentService
from app.tools.memory_suggestion_tool import MemorySuggestionTool
from app.tools.tool_registry import ToolRegistry


class FakeLongTermMemory:
    """In-memory stand-in for LongTermMemoryService recording every explicit write."""

    def __init__(self, *, delay_seconds: float = 0.0) -> None:
        self.delay_seconds = delay_seconds
        self.records: list[MemoryRecord] = []
        self.explicit_calls: list[dict] = []
        self.recall_calls: list[dict] = []

    async def recall(self, user_id: str, query: str, limit: int = 5, **kwargs):
        self.recall_calls.append({'user_id': user_id, 'query': query, 'limit': limit, **kwargs})
        return []

    async def remember_explicit(
        self, user_id: str, content: str,
        category: MemoryCategory = MemoryCategory.FACT,
        source: str = 'user_explicit',
        persona_id: str | None = None,
    ) -> MemoryRecord:
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        self.explicit_calls.append({
            'user_id': user_id, 'content': content, 'category': category,
            'source': source, 'persona_id': persona_id,
        })
        rec = MemoryRecord(
            user_id=user_id,
            content=content.strip(),
            category=category,
            source=source,
            persona_id=persona_id,
            memory_id=f'mem-{len(self.records) + 1}',
            created_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
        )
        self.records.append(rec)
        return rec

    async def list_memories(self, user_id: str, limit: int = 20, offset: int = 0) -> list[MemoryRecord]:
        return [r for r in self.records if r.user_id == user_id][offset:offset + limit]

    async def forget(self, user_id: str, memory_id: str) -> bool:
        for i, rec in enumerate(self.records):
            if rec.user_id == user_id and rec.memory_id == memory_id:
                del self.records[i]
                return True
        return False


def _suggest_turn(call_id: str, **args) -> ModelTurn:
    return ModelTurn(tool_calls=(ToolCall(call_id, 'suggest_memory', args),))


def _make_service(tmp_path, turns=(), *, memory=None, memory_directory=None, personas_dir=''):
    model = AsyncMock()
    model.generate.side_effect = list(turns)
    return RagAgentService(
        model=model,
        mcp_servers=(),
        include_knowledge=False,
        memory_directory=tmp_path if memory_directory is None else memory_directory,
        longterm_memory=memory,
        personas_dir=personas_dir,
    )


# ---- 1. MemorySuggestionTool -----------------------------------------------------------


async def test_tool_definition_and_normal_suggestions():
    tool = MemorySuggestionTool()
    defn = tool.definition
    assert defn.name == 'suggest_memory'
    assert defn.effect == 'read'

    out1 = await tool.invoke({'content': '  项目用\n  Python   3.13  ', 'category': 'project', 'why': '  用户明确说明  '})
    assert out1.success is True
    assert 'user will decide' in out1.content

    out2 = await tool.invoke({'content': '回答用中文', 'why': '   '})
    assert out2.success is True

    assert tool.suggestions == [
        {'index': 0, 'content': '项目用 Python 3.13', 'category': 'project', 'why': '用户明确说明'},
        {'index': 1, 'content': '回答用中文', 'category': 'fact', 'why': None},
    ]


@pytest.mark.parametrize('args,expected_error', [
    ('not-a-dict', 'content is required'),
    ({}, 'content is required'),
    ({'content': 123}, 'content is required'),
    ({'content': '   \n\t '}, 'content is required'),
    ({'content': 'a' * (MEMORY_SUGGESTION_MAX_CHARS + 1)}, f'content is longer than {MEMORY_SUGGESTION_MAX_CHARS} characters'),
    ({'content': 'ok', 'category': 'experience'}, 'category must be fact, preference or project'),
    ({'content': 'ok', 'category': 1}, 'category must be fact, preference or project'),
    ({'content': 'ok', 'why': 123}, 'why must be a string'),
    ({'content': 'ok', 'why': 'x' * (MEMORY_SUGGESTION_WHY_MAX_CHARS + 1)}, f'why is longer than {MEMORY_SUGGESTION_WHY_MAX_CHARS} characters'),
    ({'content': 'key is sk-AbCdEfGh1234567890'}, 'refused: memories must not hold secrets, keys or passwords'),
    ({'content': 'password=mysecret'}, 'refused: memories must not hold secrets, keys or passwords'),
    ({'content': 'API_KEY: xyz123'}, 'refused: memories must not hold secrets, keys or passwords'),
    ({'content': 'token: abcdef'}, 'refused: memories must not hold secrets, keys or passwords'),
    ({'content': 'hash ' + 'a1b2c3d4' * 4}, 'refused: memories must not hold secrets, keys or passwords'),
    ({'content': 'blob ' + 'Ab3Xy9' * 7}, 'refused: memories must not hold secrets, keys or passwords'),
])
async def test_tool_rejects_invalid_and_secret_inputs_without_recording(args, expected_error):
    tool = MemorySuggestionTool()
    out = await tool.invoke(args)
    assert out.success is False
    assert out.error == expected_error
    assert tool.suggestions == []


@pytest.mark.parametrize('content', [
    '项目用 Python 3.13',
    '回答用中文',
    '代码在 D:/tries/agent/app/services/rag_agent_service.py',
    'module name is conversation_search_tool_with_a_very_long_name_x',
])
async def test_ordinary_facts_and_paths_are_not_mistaken_for_secrets(content):
    # A long path or snake_case name is not an opaque token (review fix, 2026-12-01).
    tool = MemorySuggestionTool()
    assert (await tool.invoke({'content': content})).success is True


async def test_tool_rejects_duplicates_and_enforces_per_task_limit():
    tool = MemorySuggestionTool()
    assert (await tool.invoke({'content': 'Uses Python 3.13'})).success is True
    dup = await tool.invoke({'content': '  uses   python\n3.13 '})
    assert dup.success is False
    assert dup.error == 'already suggested'
    assert len(tool.suggestions) == 1

    assert (await tool.invoke({'content': 'Prefers Chinese replies', 'category': 'preference'})).success is True
    assert (await tool.invoke({'content': 'Repo is on Windows'})).success is True
    assert len(tool.suggestions) == MEMORY_SUGGESTIONS_PER_TASK

    fourth = await tool.invoke({'content': 'One too many'})
    assert fourth.success is False
    assert fourth.error == f'at most {MEMORY_SUGGESTIONS_PER_TASK} suggestions per task'
    assert len(tool.suggestions) == MEMORY_SUGGESTIONS_PER_TASK


# ---- 2. Tool availability & team exclusion ---------------------------------------------


async def test_tool_injection_conditions(tmp_path):
    seen_tools: list[list[str]] = []

    async def capture_tools(messages, tools, **kwargs):
        seen_tools.append([t.name for t in tools])
        return loop_reply('done')

    # Case 1: memory configured + memory option on + archive on -> suggest_memory present
    mem = FakeLongTermMemory()
    svc = _make_service(tmp_path / 'c1', memory=mem)
    svc.model.generate.side_effect = capture_tools
    async with svc:
        await svc.query_result('hi', 's1', user_id='u1')
    assert 'suggest_memory' in seen_tools[-1]

    # Case 2: memory configured, but use_memory=False -> absent
    svc2 = _make_service(tmp_path / 'c2', memory=mem)
    svc2.model.generate.side_effect = capture_tools
    async with svc2:
        await svc2.query_result('hi', 's1', user_id='u1', use_memory=False)
    assert 'suggest_memory' not in seen_tools[-1]

    # Case 3: longterm_memory=None -> absent
    svc3 = _make_service(tmp_path / 'c3', memory=None)
    svc3.model.generate.side_effect = capture_tools
    async with svc3:
        await svc3.query_result('hi', 's1')
    assert 'suggest_memory' not in seen_tools[-1]

    # Case 4: no archive (memory_directory='') -> absent
    svc4 = _make_service(tmp_path / 'c4', memory=mem, memory_directory='')
    svc4.model.generate.side_effect = capture_tools
    async with svc4:
        await svc4.query_result('hi', 's1', user_id='u1')
    assert 'suggest_memory' not in seen_tools[-1]


def test_team_and_explorer_exclude_suggest_memory():
    assert 'suggest_memory' not in READ_TOOLS
    registry = ToolRegistry()
    registry.register(MemorySuggestionTool())
    runner = DelegatingLoopRunner(
        AsyncMock(),
        registry,
        DelegationOptions(allowed_tools=frozenset({'suggest_memory', 'read_file'})),
    )
    assert 'suggest_memory' not in runner.worker_tools
    assert 'suggest_memory' not in runner.review_tools


# ---- 3. Task results, archiving, and no writes without confirmation --------------------


async def test_completed_task_carries_suggestions_without_writing_memory(tmp_path):
    mem = FakeLongTermMemory()
    turns = [
        _suggest_turn('c1', content='项目用 Python 3.13', category='project', why='用户提到'),
        loop_reply('好的，知道了。'),
    ]
    async with _make_service(tmp_path, turns, memory=mem) as svc:
        res = await svc.query_result('我的项目用 Python 3.13', 's1', user_id='u1', request_id='r1')
        assert res.status is TaskStatus.COMPLETED
        assert res.memory_suggestions == (
            {'index': 0, 'content': '项目用 Python 3.13', 'category': 'project', 'why': '用户提到'},
        )
        # No memory write before user confirms!
        assert mem.explicit_calls == []

        # Terminal event carries memory_suggestions
        status, ev = terminal_event(res)
        assert status == 'completed'
        assert ev['memory_suggestions'] == [
            {'index': 0, 'content': '项目用 Python 3.13', 'category': 'project', 'why': '用户提到'},
        ]

        # Reloaded turn view carries decision=None
        view_turns = await svc.session_turns('s1', user_id='u1')
        assert len(view_turns) == 1
        assert view_turns[0]['memory_suggestions'] == [
            {'index': 0, 'content': '项目用 Python 3.13', 'category': 'project', 'why': '用户提到', 'decision': None},
        ]


async def test_no_suggestions_omits_field_everywhere(tmp_path):
    mem = FakeLongTermMemory()
    async with _make_service(tmp_path, [loop_reply('plain answer')], memory=mem) as svc:
        res = await svc.query_result('hello', 's1', user_id='u1', request_id='r1')
        assert res.memory_suggestions == ()
        _, ev = terminal_event(res)
        assert 'memory_suggestions' not in ev

        view_turns = await svc.session_turns('s1', user_id='u1')
        assert 'memory_suggestions' not in view_turns[0]

        archive = ConversationArchive(svc._archive_root('u1'), svc._archive_label('u1', 's1'))
        archived = archive.read_turn_result('request:r1')
        assert 'memory_suggestions' not in archived


async def test_failed_blocked_and_cancelled_tasks_drop_suggestions(tmp_path):
    mem = FakeLongTermMemory()

    # Failed task (model fails after suggest_memory was called)
    failed_turns = [
        _suggest_turn('c1', content='喜欢简洁回答', category='preference'),
        RuntimeError('provider failed'),
    ]
    async with _make_service(tmp_path / 'f', failed_turns, memory=mem) as svc:
        res = await svc.query_result('q', 's1', user_id='u1', request_id='r1')
        assert res.status is TaskStatus.FAILED
        assert res.memory_suggestions == ()
        archive = ConversationArchive(svc._archive_root('u1'), svc._archive_label('u1', 's1'))
        assert 'memory_suggestions' not in archive.read_turn_result('request:r1')

    # Blocked task
    blocked_turns = [
        _suggest_turn('c1', content='喜欢简洁回答', category='preference'),
        loop_reply('need info', status='blocked', reason='请补充详情'),
    ]
    async with _make_service(tmp_path / 'b', blocked_turns, memory=mem) as svc:
        res = await svc.query_result('q', 's1', user_id='u1', request_id='r2')
        assert res.status is TaskStatus.BLOCKED
        assert res.memory_suggestions == ()
        archive = ConversationArchive(svc._archive_root('u1'), svc._archive_label('u1', 's1'))
        assert 'memory_suggestions' not in archive.read_turn_result('request:r2')

    # Cancelled task
    async def cancel_on_second_call(messages, tools, **kwargs):
        if len(messages) == 2:
            return _suggest_turn('c1', content='喜欢简洁回答', category='preference')
        raise asyncio.CancelledError()

    svc_c = _make_service(tmp_path / 'c', memory=mem)
    svc_c.model.generate.side_effect = cancel_on_second_call
    async with svc_c:
        with pytest.raises(asyncio.CancelledError):
            await svc_c.query_result('q', 's1', user_id='u1', request_id='r3')
        archive = ConversationArchive(svc_c._archive_root('u1'), svc_c._archive_label('u1', 's1'))
        assert archive.read_turn_result('request:r3') is None

    assert mem.explicit_calls == []


# ---- 4. Archive choice artifact --------------------------------------------------------


def test_archive_choice_artifact_isolation_and_write_once(tmp_path):
    a1 = ConversationArchive(tmp_path, 'session-a')
    a2 = ConversationArchive(tmp_path, 'session-b')

    assert a1.read_choice('turn-1', 0) is None
    ref = a1.save_choice('turn-1', 0, {'turn_id': 'turn-1', 'index': 0, 'action': 'accepted', 'memory_id': 'm1'})
    assert ':choice:' in ref

    # Second write raises FileExistsError
    with pytest.raises(FileExistsError):
        a1.save_choice('turn-1', 0, {'turn_id': 'turn-1', 'index': 0, 'action': 'dismissed', 'memory_id': None})

    # Original preserved
    assert a1.read_choice('turn-1', 0) == {'turn_id': 'turn-1', 'index': 0, 'action': 'accepted', 'memory_id': 'm1'}

    # Another session cannot read it
    assert a2.read_choice('turn-1', 0) is None

    # Generic artifact readers and writers reject choice
    with pytest.raises(ValueError):
        a1.read_text(ref)
    with pytest.raises(ValueError):
        a1.read_bytes(ref)
    with pytest.raises(ValueError):
        a1.artifact_info(ref)
    with pytest.raises(ValueError):
        a1.save_text('x', kind='choice')
    with pytest.raises(ValueError):
        a1.save_bytes(b'x', kind='choice')


# ---- 5. Service decide_memory_suggestion & concurrency ---------------------------------


async def test_decide_accept_dismiss_isolation_and_concurrency(tmp_path):
    mem = FakeLongTermMemory(delay_seconds=0.05)
    turns = [
        _suggest_turn('c1', content='项目用 Python 3.13', category='project', why='用户提到'),
        _suggest_turn('c2', content='回答用中文', category='preference'),
        loop_reply('好的'),
    ]
    async with _make_service(tmp_path, turns, memory=mem) as svc:
        await svc.query_result('hi', 's1', user_id='u1', request_id='r1')

        # Concurrent accept on index 0 -> exactly one succeeds, one raises already_decided
        r_a, r_b = await asyncio.gather(
            svc.decide_memory_suggestion('s1', 'request:r1', 0, accept=True, user_id='u1'),
            svc.decide_memory_suggestion('s1', 'request:r1', 0, accept=True, user_id='u1'),
            return_exceptions=True,
        )
        ok_results = [r for r in (r_a, r_b) if isinstance(r, dict)]
        err_results = [r for r in (r_a, r_b) if isinstance(r, MemorySuggestionError)]
        assert len(ok_results) == 1
        assert len(err_results) == 1 and err_results[0].code == 'already_decided'
        assert len(mem.explicit_calls) == 1
        assert mem.explicit_calls[0]['source'] == 'suggested'
        assert mem.explicit_calls[0]['category'] is MemoryCategory.PROJECT
        assert mem.explicit_calls[0]['content'] == '项目用 Python 3.13'

        # Dismiss index 1 -> no extra memory write
        dismissed = await svc.decide_memory_suggestion('s1', 'request:r1', 1, accept=False, user_id='u1')
        assert dismissed['decision'] == 'dismissed'
        assert dismissed['memory'] is None
        assert len(mem.explicit_calls) == 1

        # Reload reflects both decisions
        reloaded = (await svc.session_turns('s1', user_id='u1'))[0]['memory_suggestions']
        assert [item['decision'] for item in reloaded] == ['accepted', 'dismissed']

        # Other user / other session / missing turn / missing index -> not_found
        for kwargs in (
            {'session_id': 's1', 'turn_id': 'request:r1', 'index': 0, 'user_id': 'u2'},
            {'session_id': 's2', 'turn_id': 'request:r1', 'index': 0, 'user_id': 'u1'},
            {'session_id': 's1', 'turn_id': 'request:missing', 'index': 0, 'user_id': 'u1'},
            {'session_id': 's1', 'turn_id': 'request:r1', 'index': 9, 'user_id': 'u1'},
        ):
            with pytest.raises(MemorySuggestionError) as exc_info:
                await svc.decide_memory_suggestion(accept=True, **kwargs)
            assert exc_info.value.code == 'not_found'


async def test_edited_accept_saves_and_later_shows_the_edited_text(tmp_path):
    # Browser check 2026-12-01: after a reload the accepted item showed the model's text, not the saved one.
    mem = FakeLongTermMemory()
    turns = [_suggest_turn('c1', content='项目用 Python 3.13', category='project'), loop_reply('ok')]
    async with _make_service(tmp_path, turns, memory=mem) as svc:
        await svc.query_result('hi', 's1', user_id='u1', request_id='r1')
        result = await svc.decide_memory_suggestion('s1', 'request:r1', 0, accept=True,
                                                    content='  项目用 Python 3.13（Windows） ', user_id='u1')
        assert result['memory'].content == '项目用 Python 3.13（Windows）'
        assert mem.explicit_calls[0]['content'] == '项目用 Python 3.13（Windows）'
        reloaded = (await svc.session_turns('s1', user_id='u1'))[0]['memory_suggestions']
        assert reloaded[0]['content'] == '项目用 Python 3.13（Windows）'
        assert reloaded[0]['decision'] == 'accepted'


async def test_decide_choice_not_saved_keeps_memory_and_reports_error(tmp_path, monkeypatch):
    mem = FakeLongTermMemory()
    turns = [_suggest_turn('c1', content='用 pytest', category='project'), loop_reply('ok')]
    async with _make_service(tmp_path, turns, memory=mem) as svc:
        await svc.query_result('hi', 's1', user_id='u1', request_id='r1')

        def boom(self, turn_id, index, record):
            raise OSError('disk full')

        monkeypatch.setattr(ConversationArchive, 'save_choice', boom)
        with pytest.raises(MemorySuggestionError) as exc_info:
            await svc.decide_memory_suggestion('s1', 'request:r1', 0, accept=True, user_id='u1')
        assert exc_info.value.code == 'choice_not_saved'
        assert len(mem.explicit_calls) == 1


# ---- 6. Web API & shared persona ownership ---------------------------------------------


class _ApiClient:
    def __init__(self, service, *, memory=None):
        self.service = service
        self.app = create_app(service, user_id='local', access_token='tok', memory=memory)

    async def __aenter__(self):
        await self.service.__aenter__()
        self._lifespan = self.app.router.lifespan_context(self.app)
        await self._lifespan.__aenter__()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url='http://test',
            headers={'Authorization': 'Bearer tok'},
        )
        return self

    async def __aexit__(self, *exc):
        await self.client.aclose()
        await self._lifespan.__aexit__(*exc)
        await self.service.__aexit__(*exc)


async def test_web_api_memory_suggestion_endpoints_and_errors(tmp_path):
    mem = FakeLongTermMemory()
    turns = [
        _suggest_turn('c1', content='原建议', category='fact', why='理由'),
        _suggest_turn('c2', content='第二条', category='preference'),
        loop_reply('完成'),
    ]
    svc = _make_service(tmp_path, turns, memory=mem)
    async with _ApiClient(svc, memory=mem) as web:
        await svc.query_result('hi', 's1', user_id='local', request_id='r1')

        # Extra field rejected -> 400
        extra = await web.client.post(
            '/api/sessions/s1/turns/request:r1/memory-suggestions/0',
            json={'action': 'accept', 'extra': True},
        )
        assert extra.status_code == 400

        # Empty edited content -> 400
        empty = await web.client.post(
            '/api/sessions/s1/turns/request:r1/memory-suggestions/0',
            json={'action': 'accept', 'content': '   '},
        )
        assert empty.status_code == 400

        # Out-of-range index -> 400
        bad_idx = await web.client.post(
            '/api/sessions/s1/turns/request:r1/memory-suggestions/100',
            json={'action': 'accept'},
        )
        assert bad_idx.status_code == 400

        # Missing suggestion -> 404
        missing = await web.client.post(
            '/api/sessions/s1/turns/request:r1/memory-suggestions/5',
            json={'action': 'accept'},
        )
        assert missing.status_code == 404

        # Accept with edited content -> 200
        ok = await web.client.post(
            '/api/sessions/s1/turns/request:r1/memory-suggestions/0',
            json={'action': 'accept', 'content': '改写后的记忆'},
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body['decision'] == 'accepted'
        assert body['memory']['content'] == '改写后的记忆'
        assert body['memory']['category'] == 'fact'
        assert mem.explicit_calls[0]['source'] == 'suggested'

        # Duplicate decision -> 409
        dup = await web.client.post(
            '/api/sessions/s1/turns/request:r1/memory-suggestions/0',
            json={'action': 'dismiss'},
        )
        assert dup.status_code == 409

        # Dismiss second -> 200
        dis = await web.client.post(
            '/api/sessions/s1/turns/request:r1/memory-suggestions/1',
            json={'action': 'dismiss'},
        )
        assert dis.status_code == 200
        assert dis.json()['decision'] == 'dismissed'
        assert dis.json()['memory'] is None

    # Disabled long-term memory -> 404
    svc_off = _make_service(tmp_path / 'off', [], memory=None)
    async with _ApiClient(svc_off, memory=None) as web_off:
        resp = await web_off.client.post(
            '/api/sessions/s1/turns/request:r1/memory-suggestions/0',
            json={'action': 'accept'},
        )
        assert resp.status_code == 404
        assert resp.json()['code'] == 'memory_disabled'


async def test_shared_memory_owner_matches_for_post_memories_and_suggestions(tmp_path):
    # With personas ON
    mem = FakeLongTermMemory()
    personas_dir = str(tmp_path / 'personas')
    turns = [_suggest_turn('c1', content='人设记忆', category='fact'), loop_reply('ok')]
    svc = _make_service(tmp_path / 'arch', turns, memory=mem, personas_dir=personas_dir)
    async with _ApiClient(svc, memory=mem) as web:
        coder = svc.personas.create('local', '编程助手', '写代码', {})
        svc.personas.bind('local', 's-coder', coder.persona_id)

        # POST /api/memories on custom persona session -> owned by coder
        r1 = await web.client.post('/api/memories', json={'content': '手写1', 'session_id': 's-coder'})
        assert r1.status_code == 201 and r1.json()['persona_id'] == coder.persona_id

        # POST /api/memories with shared=True -> shared (None)
        r2 = await web.client.post('/api/memories', json={'content': '手写2', 'session_id': 's-coder', 'shared': True})
        assert r2.status_code == 201 and r2.json()['persona_id'] is None

        # POST /api/memories on default persona session -> shared (None)
        svc.personas.bind('local', 's-default', 'default')
        r3 = await web.client.post('/api/memories', json={'content': '手写3', 'session_id': 's-default'})
        assert r3.status_code == 201 and r3.json()['persona_id'] is None

        # Suggestion accepted on custom persona session -> owned by coder
        await svc.query_result('hi', 's-coder', user_id='local', request_id='r1')
        r4 = await web.client.post(
            '/api/sessions/s-coder/turns/request:r1/memory-suggestions/0',
            json={'action': 'accept'},
        )
        assert r4.status_code == 200
        assert r4.json()['memory']['persona_id'] == coder.persona_id

    # With personas OFF
    mem2 = FakeLongTermMemory()
    svc2 = _make_service(tmp_path / 'arch2', [], memory=mem2, personas_dir='')
    async with _ApiClient(svc2, memory=mem2) as web2:
        r5 = await web2.client.post('/api/memories', json={'content': '手写无 persona', 'session_id': 's1'})
        assert r5.status_code == 201
        assert 'persona_id' not in r5.json()
        assert mem2.explicit_calls[0]['persona_id'] is None


# ---- 7. Frontend static checks ---------------------------------------------------------


def test_app_js_memory_suggestions_and_security_invariants():
    source = (STATIC / 'app.js').read_text(encoding='utf-8')
    assert '建议记住' in source
    assert '改一下再记' in source
    assert 'memory-suggestions' in source
    # Strip the existing SVG XML namespace constant before checking for URLs.
    scrubbed = source.replace("const SVG_NS = 'http://www.w3.org/2000/svg';", '')
    for forbidden in ('localStorage', 'innerHTML', 'outerHTML', 'eval(', 'http://', 'https://'):
        assert forbidden not in scrubbed, f'forbidden substring {forbidden!r} found in app.js'


# ---- 8. CLI interactive, single run & --show-limits ------------------------------------


async def test_cli_interactive_keep_skip_and_no_suggestions(tmp_path):
    mem = FakeLongTermMemory()
    turns = [
        _suggest_turn('c1', content='项目用 Python 3.13', category='project', why='用户提到'),
        _suggest_turn('c2', content='回答用中文', category='preference'),
        _suggest_turn('c3', content='不需要这条', category='fact'),
        loop_reply('第一轮完成'),
        loop_reply('第二轮无建议'),
    ]
    async with _make_service(tmp_path, turns, memory=mem) as svc:
        inputs = iter([
            '/keep 1',                      # before any turn -> 刚才那轮没有建议。
            '第一轮提问',
            '/keep 1',                      # accept original
            '/keep 2 回答一律用中文',          # accept edited
            '/skip 3',                      # dismiss
            '/keep 1',                      # already decided
            '第二轮提问',
            '/keep 1',                      # cleared after turn without suggestions
            '/exit',
        ])

        async def fake_read(prompt):
            try:
                return next(inputs)
            except StopIteration:
                raise EOFError()

        out: list[str] = []
        args = SimpleNamespace(session_id='cli-s1', user_id='local', goal=None)
        code = await interactive(svc, args, read_line=fake_read, write=out.append, memory=mem, is_tty=False)
        assert code == 0

    joined = '\n'.join(out)
    assert '建议记住：' in joined
    assert '  1. 项目用 Python 3.13（用户提到）' in joined
    assert '输入 /keep 编号 记住，/keep 编号 新内容 改写后记住，/skip 编号 忽略。' in joined
    assert out.count('刚才那轮没有建议。') == 2
    assert out.count('已记住。') == 2
    assert out.count('已忽略。') == 1
    assert '这条建议已经处理过。' in joined
    assert [c['content'] for c in mem.explicit_calls] == ['项目用 Python 3.13', '回答一律用中文']
    assert all(c['source'] == 'suggested' for c in mem.explicit_calls)


def test_cli_single_run_report_prints_without_saving_and_show_limits():
    res = AgentRunResult(
        task_id='t1',
        status=TaskStatus.COMPLETED,
        content='回答正文',
        steps=(),
        execution_count=1,
        replan_count=0,
        memory_suggestions=(
            {'index': 0, 'content': '项目用 Python 3.13', 'category': 'project', 'why': '理由'},
        ),
    )
    out: list[str] = []
    report(res, out.append)
    joined = '\n'.join(out)
    assert '建议记住：' in joined
    assert '  1. 项目用 Python 3.13（理由）' in joined
    assert '（这些建议没有保存；在交互模式里才能保存。）' in joined

    args = build_parser().parse_args(['--show-limits'])
    limits_text = show_limits(args)
    assert '建议记住' in limits_text
    assert f'{MEMORY_SUGGESTIONS_PER_TASK} 条' in limits_text
    assert f'{MEMORY_SUGGESTION_MAX_CHARS} 字符' in limits_text
    assert f'{MEMORY_SUGGESTION_WHY_MAX_CHARS} 字符' in limits_text
