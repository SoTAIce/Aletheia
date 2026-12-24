"""The notes shown under an answer: one table, rendered by the host (D-127, docs/finish_pipeline_plan.md).

A finished run's usage carries host flags (unverified_changes, code_not_run, cut_short, json_answer, long_reply), the
meter's count of calls no one could confirm (unanswered) and, when the provider looked wrong, a
host-written provider notice. answer_notices turns them into
[{'code', 'text'}] in display order; LoopRun puts that list into usage['notices'], and the web
history recomputes it from an archived run's flags. The command line, the web page and the desktop
client only show the texts, so a new note is one row in NOTICES plus the check that sets its flag.
"""

from __future__ import annotations

_BUDGET = '注意：这次任务用完了工具调用额度，最后的回答是额度用完后直接给出的，可能没有做完。'

# code -> text, in display order. The provider notice, written by app/agent/provider_state.py, comes last.
NOTICES = {
    'unverified_changes': '注意：这次改了文件，但最后一次修改之后没有通过的运行，结果未经验证。',   # D-087
    'code_not_run': '注意：团队写了代码，但没有实际运行过，回答里说的“已核对”只是读代码得出的，请自己运行一遍再用。'
                    '启动时加 --sandbox 可以让团队运行代码。',                                        # D-144
    'cut_short.rounds': _BUDGET,                                                                   # D-123
    'cut_short.calls': _BUDGET,
    'cut_short.stall': '注意：这次任务反复读同样的内容，宿主让它提前收尾，最后的回答可能没有做完。',
    'cut_short.refused': '注意：这次任务反复尝试没有人可以确认的调用，宿主让它提前收尾，最后的回答可能没有做完。',   # D-147
    'json_answer': '注意：回答是一段 JSON，不是纯文字，可能没有回答你的问题。',                         # D-125
    'long_reply.joined': '注意：回答超过了单次输出上限，是分几次写完再拼起来的，请检查中间和结尾有没有缺漏。',   # D-135
    'long_reply.unfinished': '注意：回答太长，超过了单次输出上限，最后没有写完。',
    'unanswered': '注意：有调用要你确认才能执行，但当时没有人可以回答，都被拒绝了，回答可能因此缺内容。'
                  '可以在权限规则文件里允许需要的工具。',                                              # D-147
}
CUT_SHORT_REASONS = ('rounds', 'calls', 'stall', 'refused')
LONG_REPLIES = ('joined', 'unfinished')
_VALUES = {'cut_short': CUT_SHORT_REASONS, 'long_reply': LONG_REPLIES}     # flags that are not true/false
MAX_PROVIDER_NOTICE_CHARS = 300

# Flags of a finished loop: (runner attribute, step log key, usage key). LoopRun copies a set flag
# from the loop that wrote the answer (answered_by, D-136) to the step log and, for the run's last step of a completed task, to usage.
ANSWER_FLAGS = (
    ('unverified', 'unverified', 'unverified_changes'),
    ('code_not_run', 'code_not_run', 'code_not_run'),
    ('cut_short', 'cut_short', 'cut_short'),
    ('json_answer', 'json_answer', 'json_answer'),
    ('long_reply', 'long_reply', 'long_reply'),
)


def flag_value(key: str, value):
    """The flag's value when it is set and well formed, else None."""
    if key in _VALUES:
        return value if value in _VALUES[key] else None
    return True if value is True else None


def unanswered_count(usage: dict) -> int | None:
    """How many calls were refused because no one could confirm them, or None (D-147)."""
    value = usage.get('unanswered')
    return value if type(value) is int and value > 0 else None


def answer_notices(usage) -> list[dict]:
    """[{'code', 'text'}] for a run's usage, in display order; [] when there is nothing to say."""
    if not isinstance(usage, dict):
        return []
    notes = []
    for _, _, key in ANSWER_FLAGS:
        value = flag_value(key, usage.get(key))
        if value is None:
            continue
        code = f'{key}.{value}' if key in _VALUES else key
        notes.append({'code': code, 'text': NOTICES[code]})
    if unanswered_count(usage) is not None:
        notes.append({'code': 'unanswered', 'text': NOTICES['unanswered']})
    provider = usage.get('provider')
    text = None
    if isinstance(provider, dict):
        # The meter's summary carries the text; a summary without it is read the same way.
        from app.agent.provider_state import notice
        text = provider.get('notice') or notice(provider)
    if isinstance(text, str) and text and len(text) <= MAX_PROVIDER_NOTICE_CHARS:
        notes.append({'code': 'provider', 'text': text})
    return notes
