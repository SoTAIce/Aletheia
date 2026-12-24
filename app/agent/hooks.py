"""Hooks: fixed extension points around tasks, plans, model calls, tool calls and steps (D-058, D-059).

Two kinds:
- observers (``Hook.observe``) receive host-authored event dicts; they are synchronous, must
  not block, and their errors never affect the task;
- gates (``Gate.check``) run before a model call, tool call or task finish and may only allow or deny;
  an error or a timeout counts as a denial.

The hooks of a run travel in a context variable (as the run meter does), so the wrappers
around tool objects (``HookedTool``) and the base model (``HookedModel``) reach them without
passing them through every function; single mode, team members, planning and wrap-up calls
all pass through the same wrappers. Safety checks stay inside the tools: hooks can only add
restrictions. Observer events never carry tool output, model text, file contents or exception
text. Tool gates additionally receive a bounded argument preview for approval.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import itertools
import logging
import secrets
import time
from typing import Any, Callable, Protocol

from app.agent.run_meter import current_meter
from app.agent.step_models import ToolOutput, ToolsShownOnly
from app.agent.tool_calling_model import ModelRequestError
from app.tools.tool_registry import ToolRegistry, current_call_id

logger = logging.getLogger(__name__)

TASK_START, TASK_END = 'task_start', 'task_end'
BEFORE_MODEL, AFTER_MODEL = 'before_model', 'after_model'
BEFORE_TOOL, AFTER_TOOL = 'before_tool', 'after_tool'
BEFORE_FINISH = 'before_finish'
PLAN, STEP = 'plan', 'step'
SCOPE_START, SCOPE_END = 'scope_start', 'scope_end'
EVENT_TYPES = frozenset({TASK_START, TASK_END, BEFORE_MODEL, AFTER_MODEL, BEFORE_TOOL, AFTER_TOOL, PLAN, STEP,
                         SCOPE_START, SCOPE_END, BEFORE_FINISH})
GATE_EVENTS = frozenset({BEFORE_MODEL, BEFORE_TOOL, BEFORE_FINISH})

GATE_TIMEOUT_SECONDS = 5.0
# Added to the error of a call refused because no one can answer in this task (Decision.final, D-147).
UNANSWERED_NOTE = ('No one can answer in this task, so a call that needs confirmation will be refused again however '
                   'it is worded. Do not retry it. Continue with what you already have, and say in your answer '
                   'what is missing.')
# Argument values kept in a tool event when they are short scalars: locations and bounds, never
# text the model wrote (contents, patterns, queries), which is reduced to its length.
_SUMMARY_VALUE_KEYS = frozenset({'path', 'start_line', 'max_lines', 'offset', 'limit', 'max_results',
                                 'glob', 'regex', 'ignore_case', 'overwrite', 'timeout_seconds',
                                 'replace_all'})   # replace_all: edit_file (D-087)
_SUMMARY_VALUE_CHARS = 200


@dataclass(frozen=True, slots=True)
class Decision:
    allow: bool
    reason: str | None = None        # host-authored; shown to the model or the user when denied
    rule: int | None = None          # 1-based permission rule number when denied by a rule (D-094)
    scope: str | None = None         # 'all': the user allowed the rest of the task (D-118)
    final: bool = False              # denied because no one can answer in this task (D-147)

    @classmethod
    def deny(cls, reason: str, *, rule: int | None = None, final: bool = False) -> 'Decision':
        return cls(False, reason, rule=rule, final=final)


ALLOW = Decision(True)


class Hook(Protocol):
    name: str

    def observe(self, event: dict) -> None: ...


class Gate(Protocol):
    name: str
    events: frozenset[str]

    async def check(self, event: dict) -> Decision: ...


class PolicyDeniedError(ModelRequestError):
    """A gate refused a model call; nothing was sent to the provider."""

    def __init__(self, hook: str, reason: str) -> None:
        super().__init__(f'model call denied by {hook}: {reason}')
        self.hook, self.reason = hook, reason
        self.retryable = False


class HookSet:
    """The hooks of one run; immutable, assembled when the run starts."""

    def __init__(self, observers=(), gates=(), *, gate_timeout: float = GATE_TIMEOUT_SECONDS) -> None:
        self.observers, self.gates = tuple(observers), tuple(gates)
        for hook in self.observers:
            if not callable(getattr(hook, 'observe', None)):
                raise TypeError('an observer needs observe(event)')
        for gate in self.gates:
            if not callable(getattr(gate, 'check', None)):
                raise TypeError('a gate needs check(event)')
            if not set(getattr(gate, 'events', ())) <= GATE_EVENTS or not gate.events:
                raise ValueError(f'gates run only on {sorted(GATE_EVENTS)}')
        self.gate_timeout = gate_timeout

    def with_observers(self, *observers) -> 'HookSet':
        return HookSet((*self.observers, *observers), self.gates, gate_timeout=self.gate_timeout)

    def emit(self, event: dict) -> None:
        """Tell every observer, each with its own copy; failures are logged by type only."""
        for hook in self.observers:
            try:
                hook.observe(dict(event))
            except Exception as exc:
                logger.warning('Hook %s failed: %s', _name(hook), type(exc).__name__)

    async def gate(self, event: dict) -> tuple[Decision, str | None]:
        """Ask every gate for this event in order; the first denial wins. Returns the decision
        and the denying gate's name. An error or a timeout is a denial."""
        for gate in self.gates:
            if event['type'] not in gate.events:
                continue
            try:
                async with asyncio.timeout(self.gate_timeout_for(gate)):
                    decision = await gate.check(dict(event))
            except Exception as exc:          # includes TimeoutError; cancellation propagates
                logger.warning('Gate %s failed: %s', _name(gate), type(exc).__name__)
                return Decision.deny(f'{_name(gate)} could not decide'), _name(gate)
            if not isinstance(decision, Decision):
                return Decision.deny(f'{_name(gate)} gave no decision'), _name(gate)
            if not decision.allow:
                return Decision.deny(decision.reason or f'denied by {_name(gate)}', rule=decision.rule,
                                     final=decision.final), _name(gate)
        return ALLOW, None

    def gate_timeout_for(self, gate) -> float:
        """A gate may ask for longer (a person deciding); others get the default."""
        own = getattr(gate, 'timeout_seconds', None)
        return own if isinstance(own, (int, float)) and not isinstance(own, bool) and own > 0 else self.gate_timeout


def _name(hook) -> str:
    return getattr(hook, 'name', None) or type(hook).__name__


EMPTY = HookSet()
_NOT_INSTALLED = object()
_current: ContextVar[HookSet | object] = ContextVar('aletheia_hooks', default=_NOT_INSTALLED)
_purpose: ContextVar[str] = ContextVar('aletheia_model_purpose', default='step')


def current_hooks() -> HookSet:
    return installed_hooks() or EMPTY


def installed_hooks() -> HookSet | None:
    """Return the installed hooks, distinguishing an explicit EMPTY from no installation."""
    hooks = _current.get()
    return hooks if isinstance(hooks, HookSet) else None


@contextmanager
def using_hooks(hooks: HookSet):
    if not isinstance(hooks, HookSet):
        raise TypeError('hooks must be a HookSet')
    token = _current.set(hooks)
    try:
        yield hooks
    finally:
        _current.reset(token)


# Trace spans (D-073): every model call, tool call and scope gets a span id and names the scope
# it happened in, so the events of one run form a tree. Ids are short host strings.
SCOPE_KINDS = frozenset({'route', 'plan', 'step', 'member'})
_LABELS = {'index': int, 'revision': int, 'member': str}
_MAX_LABEL_CHARS = 64
_span_prefix = secrets.token_hex(2)
_span_numbers = itertools.count(1)
_span: ContextVar[str | None] = ContextVar('aletheia_trace_span', default=None)


def new_span_id() -> str:
    return f's-{_span_prefix}-{next(_span_numbers)}'


def current_span() -> str | None:
    return _span.get()


def _active(hooks: HookSet) -> bool:
    return bool(hooks.observers or hooks.gates)


def _scope_labels(labels: dict) -> dict:
    """Host values only: a step index, a plan revision, a member name. An unknown key or a
    wrong type is a programming error and raises; a long member name is cut (D-073)."""
    checked = {}
    for key, value in labels.items():
        kind = _LABELS.get(key)
        if kind is None:
            raise ValueError(f'unknown trace label {key!r}')
        if value is None:
            continue
        if kind is int and type(value) is not int:
            raise TypeError(f'trace label {key} must be an integer')
        if kind is str:
            if not isinstance(value, str):
                raise TypeError(f'trace label {key} must be a string')
            value = value[:_MAX_LABEL_CHARS]
        checked[key] = value
    return checked


@contextmanager
def trace_scope(kind: str, **labels):
    """A span around a stretch of work (a route choice, a plan, a step, a team member). Model
    and tool calls inside it name it as their parent. Without hooks it emits nothing. It never
    swallows or changes an exception; its scope_end event names the exception's type."""
    if kind not in SCOPE_KINDS:
        raise ValueError(f'unknown trace scope {kind!r}')
    labels = _scope_labels(labels)
    hooks = current_hooks()
    if not _active(hooks):
        yield None
        return
    span_id, parent_id = new_span_id(), _span.get()
    hooks.emit({'type': SCOPE_START, 'span_id': span_id, 'parent_id': parent_id, 'kind': kind, **labels})
    token = _span.set(span_id)
    started, error = time.monotonic(), None
    try:
        yield span_id
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        _span.reset(token)
        hooks.emit({'type': SCOPE_END, 'span_id': span_id, 'kind': kind,
                    'seconds': round(time.monotonic() - started, 3), 'error': error})


@contextmanager
def root_span():
    """The task span of one run (runtime.run): the outermost scope, with no parent. The runtime
    emits task_start and task_end itself, carrying this id."""
    if not _active(current_hooks()):
        yield None
        return
    span_id = new_span_id()
    token = _span.set(span_id)
    try:
        yield span_id
    finally:
        _span.reset(token)


@contextmanager
def model_purpose(purpose: str):
    """Label the model calls made inside (plan, route, ...); unlabelled calls are steps."""
    token = _purpose.set(purpose)
    try:
        yield
    finally:
        _purpose.reset(token)


def current_purpose() -> str:
    """The label of the model calls made here; the run meter books usage by it (cost-measurement)."""
    return _purpose.get()


_deadlines: ContextVar[tuple] = ContextVar('aletheia_pausable_deadlines', default=())


@contextmanager
def pausable_deadline(timeout):
    """Register an asyncio.Timeout that time spent waiting for a person should not use up (D-061)."""
    token = _deadlines.set((*_deadlines.get(), timeout))
    try:
        yield timeout
    finally:
        _deadlines.reset(token)


def extend_deadlines(seconds: float) -> None:
    """Move every registered deadline and the run meter's time budget by seconds (D-061):
    out before waiting for a person, back by whatever of that wait was not used."""
    if not seconds:
        return
    for timeout in _deadlines.get():
        when = timeout.when()
        if when is not None and not timeout.expired():
            timeout.reschedule(when + seconds)
    meter = current_meter()
    if meter is not None and meter.timeout_seconds is not None:
        meter.started += seconds


class CallbackHook:
    """The old progress callback (D-045) as an observer: it still receives only the
    'plan' and 'step' records, unchanged."""

    name = 'progress'
    FORWARDED = frozenset({PLAN, STEP})

    def __init__(self, callback: Callable[[dict], Any]) -> None:
        if not callable(callback):
            raise TypeError('callback must be callable')
        self._callback = callback

    def observe(self, event: dict) -> None:
        if event.get('type') in self.FORWARDED:
            self._callback(event)


EDIT_MATCHES = ('exact', 'trailing_space', 'indent', 'unicode', 'not_found', 'multiple', 'other')
_EDIT_RELAXED = (('Matched ignoring trailing whitespace', 'trailing_space'),
                 ('Matched ignoring indentation', 'indent'),
                 ('Matched after normalizing quotes', 'unicode'))


def edit_match_of(success: bool, content, error) -> str:
    """edit_file's match tier or failure kind (D-120), read from the filesystem server's fixed wording."""
    text = content if isinstance(content, str) else ''
    if success:
        return next((kind for marker, kind in _EDIT_RELAXED if marker in text), 'exact')
    text = f'{text}\n{error}' if isinstance(error, str) else text
    if 'old text not found' in text:
        return 'not_found'
    if 'old text appears' in text:
        return 'multiple'
    return 'other'


def summarize_arguments(arguments: dict) -> dict:
    """Host view of tool arguments: short location and bound values, otherwise only a length."""
    summary = {}
    for key, value in arguments.items() if isinstance(arguments, dict) else ():
        if not isinstance(key, str):
            continue
        if key in _SUMMARY_VALUE_KEYS and (value is None or isinstance(value, (bool, int, float))):
            summary[key] = value
        elif key in _SUMMARY_VALUE_KEYS and isinstance(value, str) and len(value) <= _SUMMARY_VALUE_CHARS:
            summary[key] = value
        elif isinstance(value, str):
            summary[key] = {'chars': len(value)}
        elif isinstance(value, (list, dict)):
            summary[key] = {'items': len(value)}
        else:
            summary[key] = {'type': type(value).__name__}
    return summary


def preview_arguments(tool_name, arguments) -> dict:
    """Bounded, host-made text for approval gates only; never send this to observers.

    Python args report characters dropped both within shown items and in omitted items.
    Unexpected values use the same metadata summaries as observer arguments.
    """
    if not isinstance(arguments, dict):
        return {}
    # Read built-in containers directly: odd subclasses must not run custom accessors.
    arguments = {key: value for key, value in dict.items(arguments) if type(key) is str}
    tool_name = tool_name if type(tool_name) is str else ''

    def text(value, limit):
        size = str.__len__(value)
        shown = str.__getitem__(value, slice(None, limit))
        return {'text': shown, 'chars': size, 'omitted_chars': size - len(shown)}

    def summary(key, value):
        try:
            return summarize_arguments({key: value})[key]
        except Exception:
            return {'type': type(value).__name__}

    def location(key, value):
        if isinstance(value, str):
            bounded = text(value, 2000)
            return bounded['text'] if not bounded['omitted_chars'] else bounded
        return summary(key, value)

    keys = {'write_file': ('path', 'overwrite', 'content'),
            'edit_file': ('path', 'old', 'new', 'replace_all'),     # D-087
            'run_python': ('path', 'args'), 'run_tests': ('path',)}
    preview = {}
    for key in keys.get(tool_name, arguments):
        if key not in arguments:
            continue
        value = arguments[key]
        if key == 'path' and tool_name in keys:
            preview[key] = location(key, value)
        elif isinstance(value, str) and ((tool_name == 'write_file' and key == 'content')
                                         or (tool_name == 'edit_file' and key in ('old', 'new'))):
            preview[key] = text(value, 20000)
        elif tool_name == 'run_python' and key == 'args' and type(value) in (list, tuple):
            items = [text(item, 200)['text'] if isinstance(item, str) else summary('', item)
                     for item in value[:16]]
            total_chars = sum(str.__len__(item) for item in value if isinstance(item, str))
            shown_chars = sum(len(item) for item in items if isinstance(item, str))
            preview[key] = {'items': items, 'total_items': len(value),
                            'omitted_items': max(0, len(value) - 16),
                            'omitted_chars': total_chars - shown_chars}
        elif isinstance(value, str):
            preview[key] = text(value, 2000)
        else:
            preview[key] = summary(key, value)
    return preview


def _not_installed_reason(call: str) -> str:
    return (f'Refused {call}: no hooks are installed for this run, so approval gates, '
            'the conversation token cap and the audit log cannot check this call. '
            'Run tasks through RagAgentService, or wrap direct calls in using_hooks(...); '
            'install EMPTY to run without hooks on purpose.')


class HookedTool:
    """A tool object whose calls pass the run's hooks. Wrapping the object, not a registry,
    keeps team members (who copy tool objects into their own registries) covered."""

    def __init__(self, tool) -> None:
        self._tool = tool
        self.definition = tool.definition

    def __getattr__(self, name):
        return getattr(self._tool, name)

    async def invoke(self, arguments: dict) -> ToolOutput:
        hooks = installed_hooks()
        if hooks is None:
            reason = _not_installed_reason(f'tool {self.definition.name!r}')
            logger.warning('%s', reason)
            return ToolOutput(False, '', error=f'not executed: {reason}')
        if not hooks.observers and not hooks.gates:
            return await self._tool.invoke(arguments)
        from app.agent.tool_effects import effect_of, has_side_effect
        from app.agent.tool_trust import egress_of, untrusted_output_of
        name = self.definition.name
        effect = effect_of(self.definition)     # D-087
        base = {'tool': name, 'call_id': current_call_id(), 'side_effect': has_side_effect(effect),
                'effect': effect,
                'span_id': new_span_id(), 'parent_id': _span.get()}
        hooks.emit({'type': BEFORE_TOOL, **base, 'args_summary': summarize_arguments(arguments)})
        # Gate-then-invoke relies on sequential tool calls; recheck gates if calls ever run in parallel.
        decision, denied_by = await hooks.gate({'type': BEFORE_TOOL, **base,
                                                'egress': egress_of(self.definition),     # D-118
                                                'args_summary': summarize_arguments(arguments),
                                                'args_preview': preview_arguments(name, arguments)})
        if not decision.allow:
            denied = {'type': AFTER_TOOL, **base, 'success': False, 'chars': 0, 'seconds': 0.0,
                      'denied_by': denied_by}
            if decision.rule is not None:
                denied['rule'] = decision.rule
            error = f'not executed: {decision.reason}'
            if decision.final:
                # D-147: counted on the meter, where the loop and the user's note read it.
                denied['unanswered'] = True
                error = f'{error}. {UNANSWERED_NOTE}'
                meter = current_meter()
                if meter is not None:
                    meter.record_unanswered()
            hooks.emit(denied)
            return ToolOutput(False, '', error=error)
        started = time.monotonic()
        try:
            output = await self._tool.invoke(arguments)
        except BaseException as exc:
            hooks.emit({'type': AFTER_TOOL, **base, 'success': False, 'chars': 0,
                        'seconds': round(time.monotonic() - started, 3), 'error': type(exc).__name__})
            raise
        success = getattr(output, 'success', None)
        content = getattr(output, 'content', '')
        done = {'type': AFTER_TOOL, **base, 'success': success is True,
                'chars': len(content) if isinstance(content, str) else 0,
                'seconds': round(time.monotonic() - started, 3)}
        # D-118: a host-made flag only, never the output itself.
        if success is True and (untrusted_output_of(self.definition) or getattr(output, 'untrusted', False) is True):
            done['untrusted_output'] = True
        if name == 'edit_file':
            # D-120: the match tier or failure kind from the tool's fixed wording; never its text.
            done['edit_match'] = edit_match_of(success is True, content, getattr(output, 'error', None))
            meter = current_meter()
            if meter is not None:
                meter.record_edit(done['edit_match'])
        hooks.emit(done)
        return output


class HookedToolRegistry(ToolRegistry):
    """The task's registry: every tool registered here is wrapped once in HookedTool."""

    def register(self, tool) -> None:
        super().register(tool if isinstance(tool, HookedTool) else HookedTool(tool))


class HookedModel:
    """The base model with the run's hooks around every call (planning, steps, team members,
    routing, wrap-up and repairs all reach the base model)."""

    def __init__(self, model) -> None:
        self._model = model

    def __getattr__(self, name):
        return getattr(self._model, name)

    async def generate(self, messages, tools):
        hooks = installed_hooks()
        if hooks is None:
            purpose = 'wrap_up' if isinstance(tools, ToolsShownOnly) else _purpose.get()
            reason = _not_installed_reason(f'model call for purpose {purpose!r}')
            logger.warning('%s', reason)
            raise PolicyDeniedError('hooks_not_installed', reason)
        purpose = 'wrap_up' if isinstance(tools, ToolsShownOnly) else _purpose.get()
        # The call runs under its purpose, so the run meter books its usage there (cost-measurement).
        with model_purpose(purpose):
            if not hooks.observers and not hooks.gates:
                return await self._model.generate(messages, tools)
            return await self._observed(hooks, purpose, messages, tools)

    async def _observed(self, hooks, purpose, messages, tools):
        callable_tools = 0 if isinstance(tools, ToolsShownOnly) else len(tools)
        span = {'span_id': new_span_id(), 'parent_id': _span.get()}
        before = {'type': BEFORE_MODEL, 'purpose': purpose, 'message_count': len(messages),
                  'tool_count': len(tools), 'callable_tools': callable_tools, **span}
        # Tokens the request fitter added to its estimate for this call (D-122); a number only, and
        # left out when zero so events stay as they were without a relay's hidden addition.
        from app.services.request_fitter import current_calibration
        calibration = current_calibration()
        if calibration:
            before['calibration'] = calibration
        hooks.emit(before)
        decision, denied_by = await hooks.gate(before)
        if not decision.allow:
            hooks.emit({'type': AFTER_MODEL, 'purpose': purpose, 'denied_by': denied_by, 'success': False, **span})
            raise PolicyDeniedError(denied_by, decision.reason)
        meter = current_meter()
        logged = len(meter.call_log) if meter is not None else None
        started = time.monotonic()
        try:
            turn = await self._model.generate(messages, tools)
        except BaseException as exc:
            hooks.emit({'type': AFTER_MODEL, 'purpose': purpose, 'success': False,
                        'seconds': round(time.monotonic() - started, 3), 'error': type(exc).__name__,
                        **_usage_since(meter, logged), **span})
            raise
        hooks.emit({'type': AFTER_MODEL, 'purpose': purpose, 'success': True,
                    'seconds': round(time.monotonic() - started, 3),
                    'tool_calls': len(getattr(turn, 'tool_calls', ()) or ()),
                    **_usage_since(meter, logged), **span})
        return turn


def _usage_since(meter, logged) -> dict:
    """Provider usage of the calls this model call made (retries included), from the meter."""
    if meter is None or logged is None:
        return {'provider_calls': None, 'prompt_tokens': None, 'completion_tokens': None, 'cached_tokens': None,
                'response_model': None, 'host_estimate': None, 'provider_ratio': None, 'provider_state': None}
    entries = meter.call_log[logged:]
    # The model name the provider reported for its last answer: a short label, never text (D-073).
    names = [name for name in getattr(meter, 'response_models', ())[logged:] if name]

    def total(key):
        values = [entry.get(key) for entry in entries if entry.get(key) is not None]
        return sum(values) if values else None
    # The host's size of the last request and how the provider's count compares (provider-state-001).
    from app.agent.provider_state import band, ratio
    estimates = list(getattr(meter, 'host_estimates', ()))[logged:]
    estimate = estimates[-1] if estimates else None
    value = ratio(entries[-1].get('prompt'), estimate) if entries else None
    fields = {'provider_calls': len(entries), 'prompt_tokens': total('prompt'),
              'completion_tokens': total('completion'), 'cached_tokens': total('cached'),
              'response_model': names[-1] if names else None, 'host_estimate': estimate,
              'provider_ratio': value, 'provider_state': band(value) if entries else None}
    # The model profile's name (stage 4d-2), only for a model built from a profile.
    profile = entries[-1].get('profile') if entries else None
    if isinstance(profile, str):
        fields['profile'] = profile
    return fields
