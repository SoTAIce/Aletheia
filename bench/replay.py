"""Record a task's model responses once, then replay the whole task offline (D-129, docs/ci_replay_plan.md).

Everything is real except the provider: the service, the loop, the request building and response parsing,
the filesystem tool process. The seam is HTTP: `rag_agent_service.AsyncOpenAI` gets a client whose
transport is a Player (recorded responses) or a Recorder (forwards to the real provider).

A recording (tests/fixtures/replay/<name>.json) holds the scenario, the responses reduced to what the app
reads, and what the host did: a summary of every request and of every turn's result. tests/test_replay.py
replays them; bench/record_replay.py makes them. What a request summary leaves out on purpose: the text of
the system prompt, of the task context and of tool descriptions, so rewording them breaks no recording.
"""

from __future__ import annotations

import contextlib
import getpass
import json
from pathlib import Path
import re
import tempfile

import httpx
import openai

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / 'bench' / 'tasks'
RECORDINGS = ROOT / 'tests' / 'fixtures' / 'replay'
FAKE_URL, FAKE_KEY = 'https://replay.invalid/v1', 'replay'
SESSION = 'replay'
_FLAGS = ('answer_envelope', 'unverified_changes', 'cut_short', 'json_answer', 'contract', 'notices')


# ---- the providers ----

class Player:
    """Serves the recorded responses in order. Out of responses it answers HTTP 400, which the app does
    not retry, so a replay that asks for more fails at once."""

    def __init__(self, responses):
        self._responses, self.requests, self.extra = list(responses), [], 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if len(self.requests) >= len(self._responses):
            self.extra += 1
            return httpx.Response(400, json={'error': {'message': 'the recording has no more responses',
                                                       'code': 'replay_exhausted'}})
        self.requests.append(json.loads(request.content))
        return httpx.Response(200, json=self._responses[len(self.requests) - 1])

    @property
    def unused(self) -> int:
        return len(self._responses) - len(self.requests)


class Recorder:
    """Forwards to the real provider and keeps the reduced responses. The app gets the reduced response
    too, so it already runs on what a replay will serve. Failed calls are passed on, not recorded."""

    def __init__(self, client: httpx.AsyncClient):
        self._client, self.requests, self.responses, self.failed, self._calls = client, [], [], 0, 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        headers = {k: v for k, v in request.headers.items() if k.lower() in ('authorization', 'content-type')}
        real = await self._client.request(request.method, request.url, content=request.content, headers=headers)
        if real.status_code != 200:
            self.failed += 1
            return httpx.Response(real.status_code, content=real.content,
                                  headers={'content-type': real.headers.get('content-type', 'application/json')})
        self.requests.append(json.loads(request.content))
        self.responses.append(self._reduce(real.json()))
        return httpx.Response(200, json=self.responses[-1])

    def _reduce(self, body: dict) -> dict:
        """Text, tool calls, finish reason, usage and model; ids are renumbered, all else is dropped."""
        choices = []
        for index, choice in enumerate(body.get('choices') or []):
            raw, message = choice.get('message') or {}, {}
            message['role'], message['content'] = raw.get('role'), raw.get('content')
            if raw.get('tool_calls'):
                message['tool_calls'] = []
                for call in raw['tool_calls']:
                    self._calls += 1
                    function = call.get('function') or {}
                    message['tool_calls'].append({'id': f'call_{self._calls}', 'type': call.get('type'),
                                                  'function': {'name': function.get('name'),
                                                               'arguments': function.get('arguments')}})
            choices.append({'index': index, 'finish_reason': choice.get('finish_reason'), 'message': message})
        usage = body.get('usage') or {}
        kept = {k: usage.get(k) for k in ('prompt_tokens', 'completion_tokens', 'total_tokens')}
        return {'id': f'response-{len(self.responses) + 1}', 'object': 'chat.completion', 'created': 0,
                'model': body.get('model'), 'choices': choices, 'usage': kept}


# ---- running a scenario ----

@contextlib.contextmanager
def _settings(model: dict, base_url: str, api_key: str, archive: Path):
    """The global settings at their defaults, whatever .env and the environment say, and the endpoint."""
    from app.config import Settings, config
    neutral = Settings.model_construct(
        dashscope_base_url=base_url, dashscope_api_key=api_key, conversation_storage_dir=str(archive),
        personas_dir='', model_profiles_file='', permissions_file='', mcp_servers_file='', schedules_file='',
        **model)
    before = {name: getattr(config, name) for name in Settings.model_fields}
    # Setting a field also marks it as set by the user, which some settings read (model_profiles_file).
    marked = set(config.model_fields_set)
    try:
        for name in before:
            setattr(config, name, getattr(neutral, name))
        yield
    finally:
        for name, value in before.items():
            setattr(config, name, value)
        config.model_fields_set.intersection_update(marked)


def _start_files(scenario: dict) -> dict[str, str]:
    files = dict(scenario.get('files') or {})
    if scenario.get('task'):
        folder = TASKS / scenario['task']
        for name in json.loads((folder / 'task.json').read_text(encoding='utf-8'))['files']:
            files[name] = (folder / name).read_text(encoding='utf-8')     # any line ending becomes LF
    return files


def _tree(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): p.read_bytes().decode('utf-8', 'replace')
            for p in sorted(root.rglob('*')) if p.is_file()}


async def run_scenario(scenario: dict, provider, *, base_url=FAKE_URL, api_key=FAKE_KEY) -> dict:
    """Run every turn of a scenario against a provider; returns what the host did (recording 'expected')."""
    import app.services.rag_agent_service as service_module
    from app.agent.__main__ import team_options_for
    from app.models.taskstate import TaskStatus
    from app.tools.tool_loader import local_mcp_servers

    real_client = service_module.AsyncOpenAI
    def client(**kwargs):
        return openai.AsyncOpenAI(
            **(kwargs | {'http_client': httpx.AsyncClient(transport=httpx.MockTransport(provider))}))

    with tempfile.TemporaryDirectory(prefix='aletheia-replay-', ignore_cleanup_errors=True) as folder:
        work = Path(folder).resolve()
        root, archive = work / 'root', work / 'archive'
        root.mkdir()
        archive.mkdir()
        for name, text in _start_files(scenario).items():
            (root / name).write_bytes(text.encode('utf-8'))
        before = _tree(root)
        mode = scenario.get('mode', 'single')
        writes = bool(scenario.get('write'))
        turns, results, previous = scenario['turns'], [], None
        with _settings(scenario.get('model') or {}, base_url, api_key, archive):
            service_module.AsyncOpenAI = client
            try:
                async with service_module.RagAgentService(
                        mcp_servers=local_mcp_servers(filesystem_root=root, write_root=root if writes else None),
                        include_knowledge=False, execution_mode=mode,
                        team_options=team_options_for(mode, root if writes else None)) as service:
                    for turn in turns:
                        resume = None
                        if turn.get('answers'):
                            if previous is None or previous.status is not TaskStatus.BLOCKED:
                                results.append({'status': 'not blocked, nothing to answer'})
                                break
                            resume = previous.task_id
                        previous = await service.query_result(turn['say'], SESSION, resume_task_id=resume)
                        results.append(_result(previous, work))
            finally:
                service_module.AsyncOpenAI = real_client
        after = _tree(root)
        written = {name: text for name, text in after.items() if before.get(name) != text}
        return {**summarize(provider.requests, work), 'results': results,
                'written': written, 'deleted': sorted(set(before) - set(after))}


def _result(result, work: Path) -> dict:
    usage = result.usage or {}
    return normalized({'status': result.status.value, 'content': result.content,
                       'failure_kind': result.failure_kind, 'model_calls': usage.get('model_calls'),
                       'flags': {k: usage[k] for k in _FLAGS if k in usage}}, work)


# ---- what is compared ----

_UUID = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
_OS_TEXT = re.compile(r'(\[WinError \d+\]) [^:"]*')
_TIME = re.compile(r'\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?')


def normalized(value, work: Path | None = None):
    """The value with run-specific text replaced: the work folder, uuids, and Windows error texts, which come
    in the machine's language. Times are replaced only when they
    are of this run's kind (with microseconds or a zone); times in a task's own files stay."""
    if isinstance(value, dict):
        return {k: normalized(v, work) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalized(v, work) for v in value]
    if not isinstance(value, str):
        return value
    if work is not None:
        # A path in JSON inside JSON has its separators escaped more than once.
        path = r'[\\/]+'.join(re.escape(part) for part in re.split(r'[\\/]+', str(work)))
        value = re.sub(path, '<work>', value, flags=re.IGNORECASE)
    value = _OS_TEXT.sub(r'\1 <text>', _UUID.sub('<uuid>', value))
    return _TIME.sub(lambda m: '<time>' if re.search(r'\.\d+|Z$|[+-]\d\d:\d\d$', m.group()) else m.group(), value)


def _without_descriptions(schema):
    if isinstance(schema, dict):
        return {k: ({n: _without_descriptions(s) for n, s in v.items()} if k == 'properties' and isinstance(v, dict)
                    else _without_descriptions(v))
                for k, v in schema.items() if k != 'description'}
    if isinstance(schema, list):
        return [_without_descriptions(v) for v in schema]
    return schema


def _message(index: int, message: dict, work) -> dict:
    content = message.get('content')
    if index == 0 and message['role'] == 'system':
        return {'role': 'system', 'content': '<system prompt>'}
    if message['role'] == 'user' and isinstance(content, str):
        try:
            context = json.loads(content)
        except ValueError:
            context = None
        if isinstance(context, dict) and 'active_goal' in context:
            return {'role': 'user', 'context_fields': list(context)}
    return normalized(message, work)


def summarize(requests, work: Path | None = None) -> dict:
    """Requests as compared (plan section 4.3). Each names its tool set by number and, instead of repeating
    messages, the earlier request it continues ('from') and how many of its messages it keeps ('keep')."""
    toolsets, full, out = [], [], []
    for request in requests:
        fields = {k: v for k, v in request.items() if k not in ('messages', 'tools')}
        if 'prompt_cache_key' in fields:
            fields['prompt_cache_key'] = '<key>'
        tools = [{'name': t['function']['name'], 'parameters': _without_descriptions(t['function'].get('parameters'))}
                 for t in request.get('tools') or []]
        if tools not in toolsets:
            toolsets.append(tools)
        messages = [_message(i, m, work) for i, m in enumerate(request['messages'])]
        source, keep = None, 0
        for i, earlier in enumerate(full):
            shared = 0
            for a, b in zip(earlier, messages):
                if a != b:
                    break
                shared += 1
            if shared and shared >= keep:
                source, keep = i, shared
        out.append({'fields': fields, 'tools': toolsets.index(tools), 'from': source, 'keep': keep,
                    'messages': messages[keep:]})
        full.append(messages)
    return {'toolsets': toolsets, 'requests': out}


def differences(expected, actual, path='') -> list[str]:
    """Where two values differ, as 'path: expected -> actual' lines."""
    def short(value):
        text = json.dumps(value, ensure_ascii=False)
        return text if len(text) <= 160 else text[:160] + '…'
    if isinstance(expected, dict) and isinstance(actual, dict):
        return [line for k in dict.fromkeys([*expected, *actual])
                for line in ([f'{path}.{k}: missing'] if k not in actual else [f'{path}.{k}: unexpected {short(actual[k])}']
                             if k not in expected else differences(expected[k], actual[k], f'{path}.{k}'))]
    if isinstance(expected, list) and isinstance(actual, list):
        lines = [f'{path}: {len(expected)} items -> {len(actual)}'] if len(expected) != len(actual) else []
        return lines + [line for i, (a, b) in enumerate(zip(expected, actual))
                        for line in differences(a, b, f'{path}[{i}]')]
    if type(expected) is type(actual) and expected == actual:
        return []
    if isinstance(expected, str) and isinstance(actual, str):
        at = next((i for i, (a, b) in enumerate(zip(expected, actual)) if a != b), min(len(expected), len(actual)))
        start = max(0, at - 40)
        return [f'{path} (from character {at}): {short(expected[start:at + 80])} -> {short(actual[start:at + 80])}']
    return [f'{path}: {short(expected)} -> {short(actual)}']


# ---- files ----

def leaks(text: str, secrets=(), user: str | None = None, home: str | None = None) -> list[str]:
    """Kinds of private data found in a recording's text (the repository is public); never the data."""
    user = user if user is not None else getpass.getuser()
    home = home if home is not None else str(Path.home())
    plain = re.sub(r'[\\/]+', '/', text)      # however often the separators were escaped
    found = []
    if any(s and s in text for s in secrets) or re.search(r'\bsk-[A-Za-z0-9_-]{16,}', text):
        found.append('key')
    if re.search(r'https?://', text):
        found.append('url')
    if (home and re.sub(r'[\\/]+', '/', home).lower() in plain.lower()
            or re.search(r'[A-Za-z]:/Users/', plain, re.IGNORECASE)):
        found.append('home folder')
    if user and re.search(rf'(?<![A-Za-z0-9]){re.escape(user)}(?![A-Za-z0-9])', text, re.IGNORECASE):
        found.append('user name')
    if re.search(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}', text):
        found.append('e-mail')
    return found


def dump(recording: dict) -> str:
    return json.dumps(recording, ensure_ascii=False, indent=1) + '\n'


def save(path: Path, recording: dict) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(dump(recording).encode('utf-8'))


def load(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding='utf-8'))


async def replay(recording: dict) -> tuple[dict, list[str]]:
    """Replay a recording: what the host did now, and every difference from the recording."""
    player = Player(recording['responses'])
    actual = await run_scenario(recording['scenario'], player)
    problems = []
    if player.extra:
        problems.append(f'asked for {player.extra} more model call(s) than recorded')
    if player.unused:
        problems.append(f'{player.unused} recorded response(s) not used')
    return actual, problems + differences(recording['expected'], actual)
