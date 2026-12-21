"""D-124: an archived turn carries a reduced usage (counts, host flags, the provider notice), so the web
page still shows the footer stats and the notices after a reload. docs/history_usage_plan.md.
No model is called: the model is a fake."""

import json
from pathlib import Path

from test_web_api import api, outcome, service_for

from app.services.conversation_archive import ConversationArchive
from app.services.rag_agent_service import _history_usage

FULL = {
    'model_calls': 21, 'total_tokens': 246836, 'prompt_tokens': 240000, 'cached_prompt_tokens': 200000,
    'calls_with_cache_report': 20, 'seconds': 64.348, 'cut_short': 'rounds', 'unverified_changes': True,
    'taint': {'source': 'search_web', 'asked': 1, 'denied': 0, 'extra': 'x'},
    'provider': {'state': 'padded', 'notice': '注意：请求的是 a，服务商用 b 回答，本次结果可能不可靠。', 'hidden': [4644]},
    # never shown on the page, and some grow with every call:
    'calls': [{'prompt': 1, 'completion': 1}], 'by_profile': {'default': {}}, 'by_purpose': {'step': {}},
    'answer_envelope': {'unwrapped': 1}, 'permissions': {'asked': 1}, 'estimated_cost': None,
    # the archived notes are never trusted: the page's notes are recomputed from the checked flags (D-127)
    'notices': [{'code': 'x', 'text': 'from the archive'}],
}
KEPT = {
    'model_calls': 21, 'total_tokens': 246836, 'prompt_tokens': 240000, 'cached_prompt_tokens': 200000,
    'calls_with_cache_report': 20, 'seconds': 64.348, 'cut_short': 'rounds', 'unverified_changes': True,
    'taint': {'source': 'search_web', 'asked': 1, 'denied': 0},
    'provider': {'notice': '注意：请求的是 a，服务商用 b 回答，本次结果可能不可靠。'},
    'notices': [
        {'code': 'unverified_changes', 'text': '注意：这次改了文件，但最后一次修改之后没有通过的运行，结果未经验证。'},
        {'code': 'cut_short.rounds', 'text': '注意：这次任务用完了工具调用额度，最后的回答是额度用完后直接给出的，可能没有做完。'},
        {'code': 'provider', 'text': '注意：请求的是 a，服务商用 b 回答，本次结果可能不可靠。'},
    ],
}


# ------------------------------------------------------------------ the whitelist
def test_only_what_the_page_shows_is_kept():
    assert _history_usage(FULL) == KEPT


def test_malformed_fields_are_dropped_and_the_rest_kept():
    usage = {**FULL, 'cut_short': 'odd', 'model_calls': -1, 'total_tokens': True, 'seconds': 'x',
             'unverified_changes': 'yes', 'taint': 'search_web', 'provider': {'notice': 'n' * 301}}
    kept = _history_usage(usage)
    for key in ('cut_short', 'model_calls', 'total_tokens', 'seconds', 'unverified_changes', 'taint', 'provider'):
        assert key not in kept
    assert kept['prompt_tokens'] == 240000
    assert _history_usage({'taint': {'source': 's' * 100, 'asked': -1}}) == {'taint': {'source': 's' * 60}}


def test_nothing_left_means_no_usage():
    assert _history_usage(None) is None and _history_usage([]) is None
    assert _history_usage({'calls': [], 'by_profile': {}}) is None


# ------------------------------------------------------------------ through the service and the API
def _outcome_files(tmp_path):
    # Extended paths, as the archive itself uses: under a long pytest basetemp (init.ps1) the hashed
    # session and outcome names push the full path past Windows' 260-character limit.
    root = ConversationArchive._filesystem_path(Path(tmp_path).resolve())
    return sorted(root.rglob('outcomes/*.json'))


def _rewrite_usage(path, usage):
    data = json.loads(path.read_text(encoding='utf-8'))
    if usage is None:
        data['result'].pop('usage', None)
    else:
        data['result']['usage'] = usage
    path.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding='utf-8')


async def test_a_finished_turn_keeps_its_counts_after_a_reload(tmp_path):
    async with api(service_for(tmp_path, [['Answer']], [outcome('Paris')])) as web:
        await web.send('s1', 'Capital of France?', 'r1')
        live = (await web.events('r1'))[-1]['usage']
        [turn] = (await web.client.get('/api/sessions/s1/turns')).json()['turns']
    # The fake model reports no usage, so the counts are zero; they match what the live event sent.
    assert turn['usage']['model_calls'] == live['model_calls']
    assert turn['usage']['seconds'] == live['seconds']
    assert 'calls' not in turn['usage'] and 'by_purpose' not in turn['usage']


async def test_archived_flags_and_notice_come_back_filtered(tmp_path):
    service = service_for(tmp_path, [['Answer']], [outcome('Paris')])
    async with api(service) as web:
        await web.send('s1', 'q', 'r1')
        await web.finished('r1')
        [path] = _outcome_files(tmp_path)
        _rewrite_usage(path, FULL)
        [turn] = (await web.client.get('/api/sessions/s1/turns')).json()['turns']
    assert turn['usage'] == KEPT and turn['reply'] == 'Paris'


async def test_an_old_result_without_usage_has_no_usage_key(tmp_path):
    service = service_for(tmp_path, [['Answer']], [outcome('Paris')])
    async with api(service) as web:
        await web.send('s1', 'q', 'r1')
        await web.finished('r1')
        [path] = _outcome_files(tmp_path)
        _rewrite_usage(path, None)
        [turn] = await service.session_turns('s1', user_id='local')
    assert 'usage' not in turn and turn['status'] == 'completed' and turn['reply'] == 'Paris'


# ------------------------------------------------------------------ the page
def test_the_page_passes_the_archived_usage_and_rounds_the_seconds():
    script = (Path(__file__).resolve().parent.parent / 'app' / 'api' / 'static' / 'app.js').read_text(encoding='utf-8')
    assert "agentPart(turn, turn.usage ? {usage: turn.usage} : {})" in script
    assert "secondsText(Number(usage.seconds) || 0)" in script
    assert "${usage.seconds || 0} 秒" not in script
