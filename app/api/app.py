"""FastAPI application: sessions, runs with progress events, long-term memory (D-046).

The caller owns the RagAgentService (and the long-term memory service); the app owns
the runs and waits for or cancels them on shutdown. user_id is fixed by the server,
never taken from a request. Every error body is {"code", "message"} without exception text.
"""

import asyncio
import base64
import binascii
import hmac
import json
import logging
import math
import re
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.agent.run_limits import SESSION_SEARCH_WEB_LIMIT
from app.api.runs import ApiError, RunManager, service_error
from app.services.workspace import system_drive

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 20000
_ID = re.compile(r'[A-Za-z0-9._:-]{1,128}')
_OUTPUT_REF = re.compile(r'[A-Za-z0-9._:-]{1,200}')
_STATUS_CODES = {404: 'not_found', 405: 'method_not_allowed'}
STATIC = Path(__file__).with_name('static')
# The page loads only its own script and stylesheet and talks only to this origin (D-047).
PAGE_FILES = {'app.js': 'text/javascript; charset=utf-8', 'app.css': 'text/css; charset=utf-8'}
SECURITY_HEADERS = {
    'Content-Security-Policy': ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                                "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"),
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    'X-Frame-Options': 'DENY',
}


class RunOptionsIn(BaseModel):
    """Choices for one message; an omitted one takes the server default (D-051)."""
    model_config = ConfigDict(extra='forbid')
    mode: Literal['single', 'team', 'auto'] | None = None
    runner: Literal['loop'] | None = None        # plan mode was removed (D-076)
    write: StrictBool | None = None
    memory: StrictBool | None = None
    workspace: str | None = None                 # workspace-001: the working directory for this task
    workspace_confirmed: StrictBool | None = None  # the user confirmed a directory on the system drive
    output_schema: dict | None = None            # D-093: JSON Schema for the final answer


class MessageIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    content: str
    request_id: str
    resume_task_id: str | None = None
    question_id: str | None = None
    options: RunOptionsIn | None = None
    attachments: list[str] | None = None         # refs from POST .../attachments (workspace-001)
    command: str | None = None                   # a personal command of the session's persona; content is the whole line


class WorkspaceIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: str


class PickIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    initial: str | None = None                   # the folder the window opens in


class InstructionsConfirmIn(BaseModel):
    """Confirm a working directory's project instructions file by its SHA-256 digest (D-096)."""
    model_config = ConfigDict(extra='forbid')
    workspace: str | None = None
    workspace_confirmed: StrictBool = False
    digest: str = Field(min_length=1, max_length=128)


class AttachmentIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str
    content: str


class AttachmentFileIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str
    data: str


class ApprovalIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    approval_id: str
    decision: str


class MemoryIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    content: str
    # With personas on, the memory belongs to this session's persona unless shared
    # (docs/persona_memory_plan.md); without a session it is shared, as before.
    session_id: str | None = None
    shared: StrictBool = False


class MemorySuggestionDecisionIn(BaseModel):
    """Accept (optionally edited) or dismiss a model-proposed memory suggestion (D-113)."""
    model_config = ConfigDict(extra='forbid')
    action: Literal['accept', 'dismiss']
    content: str | None = None


class PersonaIn(BaseModel):
    """A persona to create or change (docs/persona_plan.md); in options null removes a default."""
    model_config = ConfigDict(extra='forbid')
    name: str | None = Field(default=None, max_length=200)
    instructions: str | None = Field(default=None, max_length=20000)
    options: dict[str, StrictBool | str | None] | None = None


class BtwIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: str | None = Field(default=None, max_length=20000)
    undo: StrictBool = False


class CommandIn(BaseModel):
    """A personal command to create or change (docs/personal_commands_plan.md); null removes usage,
    mode or write. Fields left out keep their value."""
    model_config = ConfigDict(extra='forbid')
    name: str | None = Field(default=None, max_length=40)
    description: str | None = Field(default=None, max_length=200)
    usage: str | None = Field(default=None, max_length=300)
    args: Literal['required', 'optional', 'none'] | None = None
    mode: Literal['single', 'team'] | None = None
    write: StrictBool | None = None
    template: str | None = Field(default=None, max_length=20000)

    def fields(self) -> dict:
        return {key: getattr(self, key) for key in ('description', 'usage', 'args', 'mode', 'write')
                if key in self.model_fields_set}


class SessionPersonaIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    persona_id: str


class KnowledgePreviewIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    directory: str = Field(min_length=1, max_length=500)
    exclude: list[str] = Field(default_factory=list, max_length=100)
    prune: StrictBool = False


class KnowledgeBuildIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    preview_id: str = Field(min_length=1, max_length=128)


class KnowledgeSourceDeleteIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: str = Field(min_length=1, max_length=4096)


def _check_id(name: str, value: str | None, *, required: bool = True) -> None:
    if value is None and not required:
        return
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ApiError(400, 'invalid_input', f'{name} 只能包含字母、数字和 ._:-，长度 1～128。')


def _memory_view(record) -> dict:
    return {'memory_id': record.memory_id, 'category': record.category.value, 'content': record.content,
            'created_at': record.created_at.isoformat()}


def create_app(service, *, user_id: str, access_token: str = '', memory=None, write_enabled: bool = False,
               write_default: bool | None = None,
               max_concurrent_runs: int = 2, event_retention_seconds: float = 1800.0,
               shutdown_timeout_seconds: float = 30.0, clock=None,
               approval_tools: frozenset[str] = frozenset(), approval_wait_seconds: float = 300.0,
               max_run_tokens: int | None = None, max_run_seconds: float | None = None,
               folder_picker=None, mcp_servers=(), history_compression: str = 'off',
               schedules=(), schedule_clock=None, schedule_state_path=None,
               knowledge=None, knowledge_writes: bool = False) -> FastAPI:
    """An empty access_token disables authentication; the launcher only allows that on loopback."""
    options = {} if clock is None else {'clock': clock}
    runs = RunManager(service, user_id=user_id, max_concurrent=max_concurrent_runs,
                      retention_seconds=event_retention_seconds, approval_tools=frozenset(approval_tools),
                      approval_wait_seconds=approval_wait_seconds,
                      max_run_tokens=max_run_tokens, max_run_seconds=max_run_seconds, **options)
    enabled_schedules = tuple(s for s in schedules if s.enabled)
    scheduler = None
    if enabled_schedules:
        from app.api.schedules import Scheduler
        sched_opts = {} if schedule_clock is None else {'clock': schedule_clock}
        scheduler = Scheduler(runs, enabled_schedules, state_path=schedule_state_path, **sched_opts)
    knowledge_task: asyncio.Task | None = None

    @asynccontextmanager
    async def lifespan(app):
        if scheduler is not None:
            scheduler.start()
        yield
        if scheduler is not None:
            await scheduler.stop()
        if knowledge is not None:
            knowledge.cancel()
        if knowledge_task is not None and not knowledge_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(knowledge_task), timeout=shutdown_timeout_seconds)
            except asyncio.TimeoutError:
                knowledge_task.cancel()
                with suppress(asyncio.CancelledError):
                    await knowledge_task
        await runs.aclose(shutdown_timeout_seconds)
        if scheduler is not None:
            await scheduler.aclose()        # after the runs, so that their endings are recorded (D-139)

    app = FastAPI(title='Aletheia', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.runs = runs
    app.state.scheduler = scheduler
    app.state.knowledge_task = None

    @app.middleware('http')
    async def security_headers(request, call_next):
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        response.headers.setdefault('Cache-Control', 'no-store')
        return response

    @app.get('/', include_in_schema=False)
    async def page():
        return FileResponse(STATIC / 'index.html', media_type='text/html; charset=utf-8')

    @app.get('/static/{name}', include_in_schema=False)
    async def page_file(name: str):
        if name not in PAGE_FILES:
            raise ApiError(404, 'not_found', '请求无法处理。')
        return FileResponse(STATIC / name, media_type=PAGE_FILES[name])

    @app.exception_handler(ApiError)
    async def api_error(request, exc: ApiError):
        return JSONResponse({'code': exc.code, 'message': exc.message}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse({'code': 'invalid_input', 'message': '请求格式不对。'}, status_code=400)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return JSONResponse({'code': _STATUS_CODES.get(exc.status_code, 'http_error'), 'message': '请求无法处理。'},
                            status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def unexpected(request, exc):
        logger.warning('Web request failed: %s', type(exc).__name__)
        return JSONResponse({'code': 'internal_error', 'message': '服务内部错误。'}, status_code=500)

    def authorize(authorization: str | None = Header(default=None)) -> None:
        if not access_token:
            return
        scheme, _, token = (authorization or '').partition(' ')
        if scheme.lower() != 'bearer' or not hmac.compare_digest(token.encode(), access_token.encode()):
            raise ApiError(401, 'unauthorized', '缺少或错误的访问令牌。')

    def need_personas():
        store = getattr(service, 'personas', None)
        if store is None:
            raise ApiError(404, 'personas_disabled', '个性化人设没有开启。')
        return store

    async def persona_call(function, *args, **kwargs):
        """A persona store call off the event loop; its refusals become Chinese API errors."""
        try:
            return await asyncio.to_thread(function, *args, **kwargs)
        except Exception as exc:
            error = service_error(exc)
            if error.code == 'internal_error':
                logger.warning('Persona call failed: %s', type(exc).__name__)
            raise error from None

    def persona_options(session_id: str) -> dict:
        """The defaults of the session's persona, or none when personas are off."""
        store = getattr(service, 'personas', None)
        if store is None:
            return {}
        return store.get(user_id, store.session_persona_id(user_id, session_id)).options

    def memory_view(record) -> dict:
        """A memory for the page; with personas on, also whom it belongs to."""
        view = _memory_view(record)
        store = getattr(service, 'personas', None)
        if store is not None:
            from app.agent.persona_commands import memory_label
            persona_id = getattr(record, 'persona_id', None)
            view['persona_id'] = persona_id
            view['persona_name'] = memory_label(store, user_id, persona_id) if persona_id else None
            if view['persona_name'] == '已删除的人设':
                view['persona_name'] = None
        return view

    def need_memory():
        if memory is None:
            raise ApiError(404, 'memory_disabled', '长期记忆没有开启。')
        return memory

    async def call(coro):
        try:
            return await coro
        except ApiError:
            raise
        except Exception as exc:
            error = service_error(exc)
            if error.code == 'internal_error':
                logger.warning('Web call failed: %s', type(exc).__name__)
            raise error from None

    guarded = [Depends(authorize)]

    def run_options() -> dict:
        offered = service.run_options()
        return {'modes': list(offered['modes']), 'default_mode': offered['default_mode'],
                'runners': list(offered['runners']), 'default_runner': offered['default_runner'],
                'write_available': write_enabled,
                'write_default': write_enabled if write_default is None else bool(write_default and write_enabled),
                'memory_available': offered['memory_available'], 'memory_default': offered['memory_available'],
                'sandbox_available': bool(offered.get('sandbox_available')),
                **({'workspace_available': True, 'default_workspace': offered.get('default_workspace'),
                    'system_drive': system_drive(), 'folder_picker': folder_picker is not None}
                   if offered.get('workspace_available') else {})}

    def resolve(requested: dict, persona: dict | None = None) -> dict:
        """Fill omitted choices with the defaults; refuse ones this server cannot honour (D-051).
        A choice the session's persona sets and the request omits stays None, so the service takes
        it from the persona and reports it (docs/persona_plan.md); one it cannot honour is skipped."""
        offered = run_options()
        persona = persona or {}
        left = set()
        if requested.get('mode') is None and persona.get('mode') in offered['modes']:
            left.add('mode')
        if requested.get('write') is None and 'write' in persona and (
                not persona['write'] or offered['write_available']):
            left.add('write')
        if requested.get('memory') is None and 'use_memory' in persona and (
                not persona['use_memory'] or offered['memory_available']):
            left.add('memory')
        if requested.get('mode') is not None and requested['mode'] not in offered['modes']:
            raise ApiError(400, 'mode_unavailable', '服务启动时没有准备团队能力，只能使用普通模式。')
        if requested.get('runner') is not None and requested['runner'] not in offered['runners']:
            raise ApiError(400, 'runner_unavailable', '这台服务不能使用单一循环。')
        if requested.get('write') and not offered['write_available']:
            raise ApiError(400, 'write_unavailable', '服务启动时没有指定写入目录，不能写文件。')
        if requested.get('memory') and not offered['memory_available']:
            raise ApiError(400, 'memory_unavailable', '长期记忆没有开启，不能使用。')
        if requested.get('output_schema') is not None:
            from app.agent.output_contract import OutputContract
            try:
                OutputContract(requested['output_schema'])
            except ValueError:
                raise ApiError(400, 'invalid_input', '输出格式要求（output_schema）不合法。') from None
            effective_mode = requested.get('mode') if requested.get('mode') is not None else (
                persona.get('mode') if 'mode' in left else offered['default_mode'])
            if effective_mode == 'team':
                raise ApiError(400, 'invalid_input', '团队模式暂不支持输出格式要求（output_schema）。')
        resolved_place = {}
        if requested.get('workspace') is not None:
            if not offered.get('workspace_available'):
                raise ApiError(400, 'workspace_unavailable', '这台服务不能更换工作目录。')
            check = service.check_workspace(requested['workspace'])
            if check.problem is not None:
                raise ApiError(400, 'workspace_invalid', check.message)
            if check.system_drive and not requested.get('workspace_confirmed'):
                raise ApiError(409, 'workspace_confirmation_required', '这个目录在系统盘上，需要你确认后才能使用。')
            resolved_place = {'workspace': check.path, 'workspace_confirmed': bool(check.system_drive)}
        return {**resolved_place,
                'mode': None if 'mode' in left else requested.get('mode') or offered['default_mode'],
                'runner': requested.get('runner') or offered['default_runner'],
                'write': None if 'write' in left else (
                    offered['write_default'] if requested.get('write') is None else requested['write']),
                'memory': None if 'memory' in left else (
                    offered['memory_default'] if requested.get('memory') is None else requested['memory'])}

    @app.get('/api/health', dependencies=guarded)
    async def health():
        # 'personas' only when they are on, so the answer of a server without them stays as it was.
        rules = getattr(service, 'permission_rules', None)
        return {'status': 'ok', 'longterm_memory': memory is not None, 'write_enabled': write_enabled,
                **({'personas': True} if getattr(service, 'personas', None) is not None else {}),
                **({'knowledge': True} if knowledge is not None else {}),
                'project_instructions': getattr(service, 'instructions_trust', None) is not None,
                'active_runs': runs.active_count, 'options': run_options(),
                'approval_tools': sorted(approval_tools),
                'permission_rules': len(rules) if rules else 0,
                'mcp_servers': [{'name': item['name'], 'tools': item['tools']} for item in mcp_servers],
                'history_compression': history_compression,
                'schedules': scheduler.status() if scheduler is not None else []}

    @app.post('/api/schedules/{name}/resume', dependencies=guarded)
    async def schedule_resume(name: str):
        """Let a scheduled task paused after repeated failures run again at its next time (D-139)."""
        try:
            if scheduler is None:
                raise KeyError(name)
            return scheduler.resume(name)
        except KeyError:
            raise ApiError(404, 'schedule_not_found', '找不到这个定时任务。') from None

    @app.get('/api/sessions', dependencies=guarded)
    async def sessions(limit: int = 50):
        return {'sessions': await call(service.list_sessions(user_id=user_id, limit=limit))}

    @app.get('/api/search', dependencies=guarded)
    async def search(q: str = '', limit: int = SESSION_SEARCH_WEB_LIMIT):
        return await call(service.search_sessions(q, user_id=user_id, limit=limit))

    @app.get('/api/sessions/{session_id}/turns', dependencies=guarded)
    async def turns(session_id: str, limit: int = 20):
        _check_id('session_id', session_id)
        return {'turns': await call(service.session_turns(session_id, user_id=user_id, limit=limit))}

    @app.get('/api/sessions/{session_id}/outputs/{ref}', dependencies=guarded)
    async def session_output(session_id: str, ref: str):
        """Download one analysis output artifact belonging to this session (D-112)."""
        _check_id('session_id', session_id)
        if not isinstance(ref, str) or not _OUTPUT_REF.fullmatch(ref):
            raise ApiError(400, 'invalid_input', '文件引用格式不对。')
        found = await call(service.read_output(session_id, ref, user_id=user_id))
        if found is None:
            raise ApiError(404, 'not_found', '找不到这个文件。')
        data, meta = found
        media_type = meta.get('media_type') or 'application/octet-stream'
        name = str(meta.get('name') or 'output')
        headers = {'Content-Disposition': f"attachment; filename*=UTF-8''{quote(name, safe='')}"}
        if media_type == 'image/svg+xml':
            headers['Content-Security-Policy'] = 'sandbox'
        return Response(content=data, media_type=media_type, headers=headers)

    @app.get('/api/sessions/{session_id}/tasks/{task_id}/trace', dependencies=guarded)
    async def trace(session_id: str, task_id: str):
        """The runs of one task as span trees, from its audit files (trace-001, D-073)."""
        _check_id('session_id', session_id)
        _check_id('task_id', task_id)
        runs = await call(service.task_traces(session_id, task_id, user_id=user_id))
        if not runs:
            raise ApiError(404, 'trace_unavailable', '这次任务没有执行记录（可能是未开启归档或审计）。')
        return {'runs': runs}

    @app.post('/api/sessions/{session_id}/messages', status_code=202, dependencies=guarded)
    async def message(session_id: str, body: MessageIn):
        _check_id('session_id', session_id)
        _check_id('request_id', body.request_id)
        _check_id('resume_task_id', body.resume_task_id, required=False)
        _check_id('question_id', body.question_id, required=False)
        if not body.content.strip() or len(body.content) > MAX_MESSAGE_CHARS:
            raise ApiError(400, 'invalid_input', f'消息不能为空，最长 {MAX_MESSAGE_CHARS} 字。')
        if body.question_id is not None and body.resume_task_id is None:
            raise ApiError(400, 'invalid_input', '回答问题时需要同时给出任务编号。')
        requested = body.options.model_dump(exclude_none=True) if body.options is not None else {}
        if body.resume_task_id is not None and requested.get('output_schema') is not None:
            raise ApiError(400, 'invalid_input', '回答问题时不能再指定输出格式要求（output_schema）。')
        attachments = tuple(body.attachments or ())
        if len(attachments) > 5 or not all(isinstance(r, str) and 0 < len(r) <= 200 for r in attachments):
            raise ApiError(400, 'invalid_input', '一条消息最多附带 5 个文件。')
        if attachments and body.resume_task_id is not None:
            raise ApiError(400, 'invalid_input', '回答问题时不能附带文件，请在新消息里附带。')
        if attachments:
            requested['attachments'] = list(attachments)     # part of the request, for idempotency
        if body.command is not None:
            # A personal command (docs/personal_commands_plan.md): the service reads it from the
            # task's persona; part of the request, for idempotency.
            from app.services.personal_commands import split_line
            parts = split_line(body.content)
            if body.resume_task_id is not None or need_personas() is None or parts is None \
                    or parts[0] != body.command:
                raise ApiError(400, 'invalid_input', '命令要以 /命令名 开头，而且只能在新消息里用。')
            requested['command'] = body.command
        # A resumed task keeps the choices it started with, so the request's own are ignored (D-051).
        options = None
        if body.resume_task_id is None:
            options = resolve(requested, await persona_call(persona_options, session_id))
        run, created = runs.start(session_id, body.content, body.request_id,
                                  resume_task_id=body.resume_task_id, question_id=body.question_id,
                                  options=options, requested=requested, attachments=attachments)
        payload = {'run_id': run.run_id, 'events': f'/api/runs/{run.run_id}/events', 'created': created}
        return JSONResponse(payload, status_code=202 if created else 200)

    @app.post('/api/workspace/check', dependencies=guarded)
    async def workspace_check(body: WorkspaceIn):
        """Whether a directory can be the working directory (workspace-001); lists nothing."""
        if not run_options().get('workspace_available'):
            raise ApiError(404, 'workspace_unavailable', '这台服务不能更换工作目录。')
        return (await asyncio.to_thread(service.check_workspace, body.path)).view()

    @app.post('/api/workspace/pick', dependencies=guarded)
    async def workspace_pick(body: PickIn):
        """Open the system's choose-a-folder window on this machine (loopback only) and check the answer."""
        if folder_picker is None or not run_options().get('workspace_available'):
            raise ApiError(404, 'picker_unavailable', '这台服务不能弹出选择目录的窗口，请直接填写路径。')
        from app.services.folder_picker import FolderPickerBusy
        try:
            path = await folder_picker(body.initial)
        except FolderPickerBusy as exc:
            raise ApiError(409, 'picker_busy', str(exc)) from None
        except OSError:
            raise ApiError(500, 'picker_failed', '没能打开选择目录的窗口，请直接填写路径。') from None
        if not path:
            return {'path': None}
        return (await asyncio.to_thread(service.check_workspace, path)).view()

    def _need_instructions():
        if getattr(service, 'instructions_trust', None) is None:
            raise ApiError(404, 'instructions_unavailable', '项目说明文件功能没有开启。')

    def _resolve_instructions_workspace(workspace: str | None, workspace_confirmed: bool = False) -> str | None:
        if workspace is None or workspace == '':
            return None
        if not run_options().get('workspace_available'):
            raise ApiError(400, 'workspace_unavailable', '这台服务不能更换工作目录。')
        check = service.check_workspace(workspace)
        if check.problem is not None:
            raise ApiError(400, 'workspace_invalid', check.message)
        if check.system_drive and not workspace_confirmed:
            raise ApiError(409, 'workspace_confirmation_required', '这个目录在系统盘上，需要你确认后才能使用。')
        return check.path

    @app.get('/api/instructions', dependencies=guarded)
    async def instructions_get(workspace: str | None = None, workspace_confirmed: bool = False):
        """Inspect project instructions in the default or chosen working directory (D-096)."""
        _need_instructions()
        target = _resolve_instructions_workspace(workspace, workspace_confirmed)
        found = await asyncio.to_thread(service.instructions_status, target)
        if found is None:
            return {'status': 'none'}
        return found.api_view()

    @app.post('/api/instructions/confirm', dependencies=guarded)
    async def instructions_confirm(body: InstructionsConfirmIn):
        """Confirm a project instructions file after verifying its current SHA-256 digest (D-096)."""
        _need_instructions()
        target = _resolve_instructions_workspace(body.workspace, body.workspace_confirmed)
        from app.services.project_instructions import InstructionsChanged
        try:
            confirmed = await asyncio.to_thread(service.confirm_instructions, target, body.digest)
        except InstructionsChanged as exc:
            raise ApiError(409, 'instructions_changed', exc.message) from None
        return confirmed.api_view()

    @app.post('/api/sessions/{session_id}/attachments', status_code=201, dependencies=guarded)
    async def attach(session_id: str, body: AttachmentIn):
        """Keep a text file dropped into the message box; the next message names its ref."""
        _check_id('session_id', session_id)
        from app.services.rag_agent_service import MAX_ATTACHMENT_CHARS
        if not body.content or len(body.content) > MAX_ATTACHMENT_CHARS or '\x00' in body.content:
            raise ApiError(400, 'invalid_input', f'只能附带文本文件，最长 {MAX_ATTACHMENT_CHARS:,} 字符。')
        if not body.name.strip() or len(body.name) > 500:
            raise ApiError(400, 'invalid_input', '文件名不对。')
        try:
            return await service.save_attachment(session_id, body.name, body.content, user_id=user_id)
        except ValueError as exc:
            if 'archive' in str(exc):
                raise ApiError(400, 'attachments_unavailable', '服务没有开启对话归档，不能附带文件。') from None
            raise ApiError(400, 'invalid_input', '附件不符合要求。') from None

    @app.post('/api/sessions/{session_id}/attachments/file', status_code=201, dependencies=guarded)
    async def attach_file(session_id: str, body: AttachmentFileIn):
        """Extract text from a PDF, Word, or HTML attachment and store it in the archive."""
        _check_id('session_id', session_id)
        from app.services.document_text import DocumentTextError, EXTRACTED_SUFFIXES, MAX_FILE_BYTES
        from app.services.rag_agent_service import MAX_ATTACHMENT_CHARS
        if not body.name.strip() or len(body.name) > 500:
            raise ApiError(400, 'invalid_input', '文件名不对。')
        max_b64_len = math.ceil(MAX_FILE_BYTES / 3) * 4
        if len(body.data) > max_b64_len:
            raise ApiError(413, 'attachment_too_large', '文件超过 20 MB。')
        suffix = Path(body.name.replace('\\', '/').rsplit('/', 1)[-1].strip()).suffix.lower()
        if suffix not in EXTRACTED_SUFFIXES:
            raise ApiError(400, 'invalid_input', '只能附带 PDF、Word（.docx）、网页（.html）或 UTF-8 文本文件。')
        if not body.data:
            raise ApiError(400, 'invalid_input', '文件内容无效。')
        try:
            raw = base64.b64decode(body.data, validate=True)
        except (binascii.Error, ValueError):
            raise ApiError(400, 'invalid_input', '文件内容编码不对。') from None
        if len(raw) > MAX_FILE_BYTES:
            raise ApiError(413, 'attachment_too_large', '文件超过 20 MB。')
        try:
            return await service.save_attachment_file(session_id, body.name, raw, user_id=user_id)
        except DocumentTextError as exc:
            raise ApiError(400, 'invalid_input', exc.message) from None
        except ValueError as exc:
            msg = str(exc)
            if 'archive' in msg:
                raise ApiError(400, 'attachments_unavailable', '服务没有开启对话归档，不能附带文件。') from None
            if 'unsupported attachment format' in msg:
                raise ApiError(400, 'invalid_input', '只能附带 PDF、Word（.docx）、网页（.html）或 UTF-8 文本文件。') from None
            if 'attachment text too long' in msg:
                raise ApiError(400, 'invalid_input', f'提取出的文字超过 {MAX_ATTACHMENT_CHARS:,} 字符。') from None
            raise ApiError(400, 'invalid_input', '附件不符合要求。') from None

    @app.get('/api/runs/{run_id}', dependencies=guarded)
    async def run_state(run_id: str):
        return runs.get(run_id).snapshot()

    @app.get('/api/runs/{run_id}/events', dependencies=guarded)
    async def run_events(run_id: str, last_event_id: str | None = Header(default=None)):
        run = runs.get(run_id)
        after = int(last_event_id) if last_event_id and last_event_id.isdigit() else 0

        async def stream():
            async for event in run.follow(after):
                data = json.dumps(event, ensure_ascii=False)
                yield f"id: {event['id']}\nevent: {event['type']}\ndata: {data}\n\n"

        return StreamingResponse(stream(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/runs/{run_id}/approvals', dependencies=guarded)
    async def approve(run_id: str, body: ApprovalIn):
        # The user's answer to a waiting side-effect tool call (D-061).
        return runs.answer_approval(run_id, body.approval_id, body.decision).snapshot()

    @app.post('/api/runs/{run_id}/cancel', dependencies=guarded)
    async def cancel(run_id: str):
        return (await runs.cancel(run_id)).snapshot()

    @app.get('/api/personas', dependencies=guarded)
    async def personas(session_id: str | None = None):
        store = need_personas()
        _check_id('session_id', session_id, required=False)
        listing = await persona_call(store.list_personas, user_id)
        current = await persona_call(store.session_persona_id, user_id, session_id) if session_id else None
        return {'personas': listing, 'current': current}

    @app.get('/api/personas/{persona_id}', dependencies=guarded)
    async def persona_detail(persona_id: str):
        _check_id('persona_id', persona_id)
        view = (await persona_call(need_personas().get, user_id, persona_id)).view()
        # How many memories go with it if it is deleted; None when long-term memory is off.
        view['memories'] = (await call(memory.count_persona(user_id, persona_id))
                            if memory is not None and persona_id != 'default' else None)
        # How many personal commands go with it (docs/personal_commands_plan.md).
        view['commands'] = await persona_call(need_personas().commands.count, user_id, persona_id)
        return view

    @app.post('/api/personas', status_code=201, dependencies=guarded)
    async def persona_create(body: PersonaIn):
        store = need_personas()
        options = {k: v for k, v in (body.options or {}).items() if v is not None}
        persona = await persona_call(store.create, user_id, body.name or '', body.instructions or '', options)
        return persona.view()

    @app.put('/api/personas/{persona_id}', dependencies=guarded)
    async def persona_update(persona_id: str, body: PersonaIn):
        store = need_personas()
        _check_id('persona_id', persona_id)
        changes = {}
        if body.name is not None:
            changes['name'] = body.name
        if body.instructions is not None:
            changes['instructions'] = body.instructions
        if body.options is not None:
            changes['options'] = body.options
        return (await persona_call(store.update, user_id, persona_id, **changes)).view()

    @app.delete('/api/personas/{persona_id}', dependencies=guarded)
    async def persona_delete(persona_id: str):
        """Delete a persona and its memories: the memories first, so a failure leaves both."""
        store = need_personas()
        _check_id('persona_id', persona_id)
        await persona_call(store.get, user_id, persona_id)           # 404 before touching memories
        if persona_id == 'default':
            await persona_call(store.delete, user_id, persona_id)    # refused: the default stays
        deleted = 0
        if memory is not None:
            try:
                deleted = await memory.forget_persona(user_id, persona_id)
            except Exception as exc:
                logger.warning('Persona memories not deleted: %s', type(exc).__name__)
                raise ApiError(500, 'persona_memories_failed', '删除这个人设的记忆失败，人设没有删除。') from None
        await persona_call(store.delete, user_id, persona_id)
        return {'deleted': persona_id, 'memories_deleted': deleted}

    @app.post('/api/personas/{persona_id}/btw', dependencies=guarded)
    async def persona_btw(persona_id: str, body: BtwIn):
        store = need_personas()
        _check_id('persona_id', persona_id)
        if body.undo:
            return (await persona_call(store.undo_btw, user_id, persona_id)).view()
        return (await persona_call(store.btw, user_id, persona_id, body.text or '')).view()

    # ---- personal commands of one persona (docs/personal_commands_plan.md) ------------------

    def need_command_name(name: str) -> str:
        from app.services.personal_commands import check_name
        try:
            return check_name(name)
        except Exception as exc:
            raise service_error(exc) from None

    @app.get('/api/personas/{persona_id}/commands', dependencies=guarded)
    async def commands(persona_id: str):
        _check_id('persona_id', persona_id)
        book = need_personas().commands
        return {'commands': await persona_call(book.list_commands, user_id, persona_id)}

    @app.get('/api/personas/{persona_id}/commands/{name}', dependencies=guarded)
    async def command_detail(persona_id: str, name: str):
        _check_id('persona_id', persona_id)
        book = need_personas().commands
        return (await persona_call(book.get, user_id, persona_id, need_command_name(name))).view()

    @app.post('/api/personas/{persona_id}/commands', status_code=201, dependencies=guarded)
    async def command_create(persona_id: str, body: CommandIn):
        _check_id('persona_id', persona_id)
        book = need_personas().commands
        created = await persona_call(book.create, user_id, persona_id, need_command_name(body.name or ''),
                                     body.fields(), body.template)
        return created.view()

    @app.put('/api/personas/{persona_id}/commands/{name}', dependencies=guarded)
    async def command_update(persona_id: str, name: str, body: CommandIn):
        _check_id('persona_id', persona_id)
        if body.name is not None and body.name != name:
            raise ApiError(400, 'invalid_input', '命令不能改名：新建一个，再删掉旧的。')
        book = need_personas().commands
        changed = await persona_call(book.update, user_id, persona_id, need_command_name(name),
                                     body.fields(), body.template)
        return changed.view()

    @app.delete('/api/personas/{persona_id}/commands/{name}', dependencies=guarded)
    async def command_delete(persona_id: str, name: str):
        _check_id('persona_id', persona_id)
        book = need_personas().commands
        await persona_call(book.delete, user_id, persona_id, need_command_name(name))
        return {'deleted': name}

    @app.post('/api/personas/{persona_id}/commands/{name}/reset', dependencies=guarded)
    async def command_reset(persona_id: str, name: str):
        _check_id('persona_id', persona_id)
        book = need_personas().commands
        return (await persona_call(book.reset, user_id, persona_id, need_command_name(name))).view()

    @app.get('/api/sessions/{session_id}/persona', dependencies=guarded)
    async def session_persona(session_id: str):
        store = need_personas()
        _check_id('session_id', session_id)
        chosen = await persona_call(store.session_persona_id, user_id, session_id)
        return (await persona_call(store.get, user_id, chosen)).view(text=False)

    @app.put('/api/sessions/{session_id}/persona', dependencies=guarded)
    async def bind_persona(session_id: str, body: SessionPersonaIn):
        store = need_personas()
        _check_id('session_id', session_id)
        _check_id('persona_id', body.persona_id)
        return (await persona_call(store.bind, user_id, session_id, body.persona_id)).view(text=False)

    @app.get('/api/memories', dependencies=guarded)
    async def memories(limit: int = 20, offset: int = 0):
        records = await call(need_memory().list_memories(user_id, limit=limit, offset=offset))
        return {'memories': [memory_view(r) for r in records]}

    @app.post('/api/memories', status_code=201, dependencies=guarded)
    async def remember(body: MemoryIn):
        store = need_memory()
        if not body.content.strip():
            raise ApiError(400, 'invalid_input', '记忆内容不能为空。')
        _check_id('session_id', body.session_id, required=False)
        owner = (
            await persona_call(service.memory_owner, user_id, body.session_id, shared=body.shared)
            if callable(getattr(service, 'memory_owner', None)) else {}
        )
        return memory_view(await call(store.remember_explicit(user_id, body.content, **owner)))

    @app.post('/api/sessions/{session_id}/turns/{turn_id}/memory-suggestions/{index}', dependencies=guarded)
    async def decide_memory_suggestion(
        session_id: str, turn_id: str, index: int, body: MemorySuggestionDecisionIn,
    ):
        need_memory()
        _check_id('session_id', session_id)
        _check_id('turn_id', turn_id)
        if index < 0 or index > 99:
            raise ApiError(400, 'invalid_input', '建议编号必须在 0～99 之间。')
        from app.services.rag_agent_service import MemorySuggestionError
        try:
            result = await service.decide_memory_suggestion(
                session_id, turn_id, index,
                accept=(body.action == 'accept'),
                content=body.content,
                user_id=user_id,
            )
        except MemorySuggestionError as exc:
            status = (
                404 if exc.code in {'memory_disabled', 'not_found'}
                else 409 if exc.code == 'already_decided'
                else 500 if exc.code == 'choice_not_saved'
                else 400
            )
            raise ApiError(status, exc.code, exc.message) from None
        except ValueError as exc:
            raise ApiError(400, 'invalid_input', str(exc)) from None
        except Exception as exc:
            error = service_error(exc)
            if error.code == 'internal_error':
                logger.warning('Memory suggestion decision failed: %s', type(exc).__name__)
            raise error from None
        if result.get('memory') is not None:
            result = {**result, 'memory': memory_view(result['memory'])}
        return result

    @app.delete('/api/memories/{memory_id}', dependencies=guarded)
    async def forget(memory_id: str):
        store = need_memory()
        _check_id('memory_id', memory_id)
        if not await call(store.forget(user_id, memory_id)):
            raise ApiError(404, 'memory_not_found', '没有这条记忆。')
        return {'deleted': memory_id}

    # ---- knowledge base management (D-110) ----------------------------------------------

    def need_knowledge(*, write: bool = False):
        if knowledge is None:
            raise ApiError(404, 'knowledge_disabled', '知识库没有启用：启动后端时去掉 --no-knowledge。')
        if write and not knowledge_writes:
            raise ApiError(403, 'knowledge_local_only', '建库和删除只能在本机（127.0.0.1）打开的页面上做。')
        return knowledge

    async def knowledge_call(function, *args, **kwargs):
        from app.services.knowledge_builder import KnowledgeError
        try:
            return await asyncio.to_thread(function, *args, **kwargs)
        except KnowledgeError as exc:
            status = (409 if exc.code in {'preview_expired', 'build_running'}
                      else 404 if exc.code == 'not_found'
                      else 503 if exc.code == 'store_unavailable'
                      else 400)
            raise ApiError(status, exc.code, exc.message) from None

    @app.get('/api/knowledge/status', dependencies=guarded)
    async def knowledge_status():
        kb = need_knowledge()
        try:
            info = await asyncio.wait_for(asyncio.to_thread(kb.health), timeout=3.0)
        except asyncio.TimeoutError:
            from app.config import config
            info = {
                'milvus': False,
                'embedding_key': bool(config.dashscope_api_key),
                'extensions': list(config.rag_supported_extensions),
                'retrieval_mode': config.rag_retrieval_mode,
            }
        return {**info, 'enabled': True, 'writes': bool(knowledge_writes)}

    @app.get('/api/knowledge/sources', dependencies=guarded)
    async def knowledge_sources():
        kb = need_knowledge()
        return await knowledge_call(kb.sources)

    @app.post('/api/knowledge/previews', dependencies=guarded)
    async def knowledge_preview(body: KnowledgePreviewIn):
        kb = need_knowledge(write=True)
        if any(len(item) > 500 for item in body.exclude):
            raise ApiError(400, 'invalid_input', '排除路径过长。')
        return await knowledge_call(kb.preview, body.directory, exclude=body.exclude, prune=body.prune)

    @app.post('/api/knowledge/builds', status_code=202, dependencies=guarded)
    async def knowledge_build(body: KnowledgeBuildIn):
        nonlocal knowledge_task
        kb = need_knowledge(write=True)
        build = await knowledge_call(kb.start_build, body.preview_id)
        knowledge_task = asyncio.create_task(asyncio.to_thread(kb.execute, build))
        app.state.knowledge_task = knowledge_task
        return build

    @app.get('/api/knowledge/builds/current', dependencies=guarded)
    async def knowledge_build_current():
        kb = need_knowledge()
        return {'build': kb.status()}

    @app.post('/api/knowledge/builds/current/cancel', dependencies=guarded)
    async def knowledge_build_cancel():
        kb = need_knowledge(write=True)
        cancelled = kb.cancel()
        return {'cancelled': cancelled, 'build': kb.status()}

    @app.delete('/api/knowledge/sources', dependencies=guarded)
    async def knowledge_source_delete(body: KnowledgeSourceDeleteIn):
        kb = need_knowledge(write=True)
        return await knowledge_call(kb.delete_source, body.source)

    return app
