"""How the loop's finish checks read a final reply that is not plain text (D-128).

Before those checks the loop cuts a copy of the host's task context off the front of an answer
(D-148, cut_leading_echo); it is always on too.

Two kinds of checks, used by app/agent/loop_finish.py:

- Whether the model answered at all; always on, whatever the provider: an empty reply, an empty
  JSON object (D-115 "hollow") and the host's task context sent back (D-119 "echo").
- Format repairs for providers that wrap answers in JSON or answer with a tool's arguments
  (D-107, D-115): on only when the model's profile turns them on (ModelProfile.answer_repairs).
  Off, such a reply is kept as it is and a JSON object is still flagged (D-125).

Most of these replies came from the provider's JSON mode, which the loops asked for until D-128.
"""

from __future__ import annotations

import json
import re

from app.agent.step_models import CONTEXT_FIELDS, StepExecutionContext

EMPTY_REMINDER = 'HOST: reply with the final answer as plain text, or call a tool.'
ECHO_REMINDER = ('HOST: your reply repeats the task context the host sent you; that is not an answer. '
                 'Answer the active goal in plain text, using the tool results above, or call a tool.')
HOLLOW_REMINDER = 'HOST: your reply was an empty JSON object. Reply with the final answer as plain text, not JSON.'
ENVELOPE_REMINDER = 'HOST: reply with the final answer as plain text, not wrapped in JSON.'


def tool_args_reminder(tool_name: str) -> str:
    return (f'HOST: your reply looks like the arguments of tool {tool_name}. '
            'Call the tool, or reply with the final answer.')


def format_repairs_on(model) -> bool:
    """The format repairs of this model's profile; a model without a profile keeps them on."""
    profile = getattr(model, 'profile', None)
    return profile is None or getattr(profile, 'answer_repairs', True) is not False


_FENCE_RE = re.compile(r'^```(?:json)?[ \t]*\r?\n(.*?)\r?\n```$', re.DOTALL | re.IGNORECASE)


def _json_object(text: str):
    """The JSON object a reply consists of (possibly in one code block), else None."""
    body = text.strip()
    match = _FENCE_RE.match(body)
    if match is not None:
        body = match.group(1).strip()
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def tool_args_match(text: str, tools, skip=frozenset()) -> str | None:
    """Name of an available tool (not in skip) whose properties cover every key of a nonempty JSON
    object reply, else None (D-107)."""
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict) or not parsed:
        return None
    keys = set(parsed)
    for tool in tools:
        if tool.name in skip:
            continue
        props = tool.input_schema.get('properties') if isinstance(tool.input_schema, dict) else None
        if isinstance(props, dict) and keys.issubset(props):
            return tool.name
    return None


def _has_content(value) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if item.strip():
                return True
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            return True
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def answer_envelope(text: str) -> tuple[str, str | None]:
    """Classify a final reply (D-115): ('plain', None), ('hollow', None), ('single', inner_text) or ('other', None)."""
    parsed = _json_object(text)
    if parsed is None:
        return ('plain', None)
    if not _has_content(parsed):
        return ('hollow', None)
    if len(parsed) == 1:
        value = next(iter(parsed.values()))
        if isinstance(value, str) and value.strip():
            return ('single', value.strip())
    return ('other', None)


def _is_context(parsed: dict, context: StepExecutionContext) -> bool:
    """Whether a JSON object is this task's context: its task_id is this task's, or its active_goal
    is this goal next to another context field (D-119)."""
    if context.task_id and parsed.get('task_id') == context.task_id:
        return True
    return (bool(context.active_goal) and parsed.get('active_goal') == context.active_goal
            and any(key in parsed for key in CONTEXT_FIELDS if key != 'active_goal'))


_FENCE_OPEN_RE = re.compile(r'```(?:json)?[ \t]*\r?\n\s*', re.IGNORECASE)
_FENCE_CLOSE_RE = re.compile(r'\s*\n```[ \t]*(?:\r?\n|$)')


def _leading_object(text: str):
    """The JSON object text starts with (possibly in its own code block) and where it ends, else None."""
    fence = _FENCE_OPEN_RE.match(text)
    try:
        parsed, end = json.JSONDecoder().raw_decode(text, fence.end() if fence else 0)
    except (ValueError, RecursionError):
        return None
    if fence is not None:
        close = _FENCE_CLOSE_RE.match(text, end)
        if close is None:
            return None
        end = close.end()
    return (parsed, end) if isinstance(parsed, dict) else None


def _behind_echoes(text: str, context: StepExecutionContext) -> str | None:
    """What follows the copies of this task's context the text starts with ('' when nothing does);
    None when it does not start with one."""
    rest, found = text.strip(), False
    while (leading := _leading_object(rest)) is not None and _is_context(leading[0], context):
        rest, found = rest[leading[1]:].strip(), True
    return rest if found else None


def context_echo(text: str, context: StepExecutionContext) -> bool:
    """True when the whole reply is the host's task context sent back (D-119), once or several times
    (D-148); each copy is a JSON object, possibly in its own code block."""
    return _behind_echoes(text, context) == ''


def cut_leading_echo(text: str, context: StepExecutionContext) -> str | None:
    """The answer behind a copy of the host's task context at its start, or several copies (D-148).

    None when nothing is cut: the reply does not start with this task's context, or nothing follows
    it (context_echo handles that reply). An echo anywhere else in the reply is not looked for."""
    return _behind_echoes(text, context) or None


def expects_json(context: StepExecutionContext) -> bool:
    """True when active_goal or constraints mention JSON (case-insensitive, D-115)."""
    if 'json' in (context.active_goal or '').lower():
        return True
    return any('json' in (c.content or '').lower() for c in context.constraints)
