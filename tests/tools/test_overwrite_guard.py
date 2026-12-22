"""write_file replaces an existing file only when the calling loop has seen all of its current content
(D-138, docs/overwrite_guard_plan.md). Real filesystem server processes, scripted model, no network."""

import codecs
from contextlib import asynccontextmanager
import json
import os
from types import SimpleNamespace

import pytest

from app.agent.agent_loop import AgentLoopRunner
from app.agent.delegation import DelegatingLoopRunner, DelegationOptions, READ_TOOLS
from app.agent.step_models import ModelTurn, ToolCall, ToolMessage
from app.services.context_manager import ContextManager
from app.services.conversation_archive import ConversationArchive
from app.tools.filesystem.read_record import ReadRecord
from app.tools.mcp_client import MCPClient
from app.tools.mcp_tool_adapter import MCPToolAdapter, UserMCPToolAdapter
from app.tools.mcp_tool_loader import register_mcp_tools
from app.tools.tool_loader import local_mcp_servers
from app.tools.tool_registry import ToolRegistry, calling_as
from test_sandbox_step1 import _context
from test_tool_argument_repair import Scripted

TEXT = 'l1\nl2\nl3\nl4\n'
NEW = 'new\n'
SHOWN = 8000


class Files:
    """A registry over a real server process; every call names its loop."""

    def __init__(self, registry, root):
        self.registry, self.root = registry, root

    async def __call__(self, name, path, loop='A', shown=SHOWN, **arguments):
        with calling_as(loop, shown):
            return await self.registry.invoke(ToolCall('c', name, {'path': path, **arguments}))

    def put(self, name, data):
        (self.root / name).write_bytes(data if isinstance(data, bytes) else data.encode('utf-8'))

    async def allowed(self, path='a.txt', **options):
        result = await self('write_file', path, content=NEW, overwrite=True, **options)
        assert result.success, result.error
        assert (self.root / path).read_bytes() == NEW.encode()

    async def refused(self, path='a.txt', **options):
        """The refusal's text; the file must be unchanged byte for byte."""
        before = (self.root / path).read_bytes()
        result = await self('write_file', path, content=NEW, overwrite=True, **options)
        assert not result.success
        assert (self.root / path).read_bytes() == before
        assert str(self.root) not in result.error and self.root.name not in result.error
        return result.error.removeprefix('Error executing tool write_file: ')


@asynccontextmanager
async def served(read_root, write_root):
    """Entered and left in one task, as MCP connections must be."""
    registry = ToolRegistry()
    parameters, = local_mcp_servers(filesystem_root=read_root, write_root=write_root)
    async with MCPClient.connect(parameters) as client:
        await register_mcp_tools(client, registry)
        yield registry


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / 'HostOnlyFolder'
    folder.mkdir()
    return folder


# ---- what is refused ----

async def test_content_the_loop_has_not_seen_is_kept(root):
    async with served(root, root) as registry:
        files = Files(registry, root)

        files.put('a.txt', TEXT)
        assert await files.refused() == (
            "not written: 'a.txt' exists and you have not read it. Read it with read_file(path='a.txt'), "
            'or change part of it with edit_file.')

        await files('read_file', 'a.txt')
        files.put('a.txt', TEXT + 'the user added this\n')
        assert "'a.txt' has changed since you read it. Read it with read_file(path='a.txt')," in await files.refused()

        files.put('part.txt', TEXT)
        await files('read_file', 'part.txt', start_line=1, max_lines=2)
        assert ("you have not seen all of 'part.txt' (next unread line: 3). Read it with "
                "read_file(path='part.txt', start_line=3, max_lines=2), or") in await files.refused('part.txt')

        files.put('team.txt', TEXT)
        await files('read_file', 'team.txt', loop='B')
        assert 'you have not read it' in await files.refused('team.txt')
        await files.allowed('team.txt', loop='B')


async def test_a_file_that_cannot_be_read_is_kept(root):
    async with served(root, root) as registry:
        files = Files(registry, root)
        for name, data, reason in [
                ('huge.txt', b'y' * 70_000, 'is too large to read'),
                ('binary.dat', b'\x00\x01\xff\xfe\x00', 'read_file cannot read it')]:
            files.put(name, data)
            assert not (await files('read_file', name)).success
            text = await files.refused(name)
            assert reason in text and text.endswith('Write to a new file name instead.')


async def test_a_result_shown_as_a_preview_does_not_count(root):
    line = 'x' * 99 + '\n'
    async with served(root, root) as registry:
        files = Files(registry, root)
        files.put('long.txt', line * 200)
        assert len((await files('read_file', 'long.txt')).content) == 20_000
        text = await files.refused('long.txt')
        assert '(next unread line: 1)' in text and 'start_line=1, max_lines=79) and continue to the end' in text

        # Following the advice, part by part, is enough; each part is short enough to be shown whole.
        first, reads = 1, 0
        while first <= 200:
            result = await files('read_file', 'long.txt', start_line=first, max_lines=79)
            assert len(result.content) <= SHOWN
            first, reads = first + 79, reads + 1
        assert reads == 3
        await files.allowed('long.txt')

        files.put('oneline.txt', 'x' * 20_000)
        await files('read_file', 'oneline.txt')
        assert 'line 1 of' in (text := await files.refused('oneline.txt')) and 'too long to be shown' in text

        # A manager without an archive never shortens results.
        files.put('long.txt', line * 200)
        await files('read_file', 'long.txt', shown=None)
        await files.allowed('long.txt', shown=None)


# ---- what is allowed ----

async def test_content_the_loop_knows_may_be_replaced(root):
    async with served(root, root) as registry:
        files = Files(registry, root)
        files.put('a.txt', TEXT)
        await files('read_file', 'a.txt')
        await files.allowed()
        await files.allowed()                                   # its own content

        files.put('parts.txt', TEXT)
        for start, count in [(3, 2), (1, 2), (2, 2)]:           # out of order and overlapping
            await files('read_file', 'parts.txt', start_line=start, max_lines=count)
        await files.allowed('parts.txt')

        files.put('edited.txt', TEXT)
        await files('read_file', 'edited.txt')
        assert (await files('edit_file', 'edited.txt', old='l2', new='L2')).success
        await files.allowed('edited.txt')

        files.put('empty.txt', b'')
        await files.allowed('empty.txt')
        await files.allowed('new.txt')

        created = await files('write_file', 'created.txt', content='x\n')
        assert created.success
        await files.allowed('created.txt')


async def test_an_edit_does_not_stand_for_reading(root):
    async with served(root, root) as registry:
        files = Files(registry, root)
        files.put('a.txt', TEXT)
        assert (await files('edit_file', 'a.txt', old='l2', new='L2')).success      # edit_file is unchanged
        assert 'you have not read it' in await files.refused()

        # Another loop's edit changes what this loop has read.
        await files('read_file', 'a.txt')
        assert (await files('edit_file', 'a.txt', loop='B', old='l3', new='L3')).success
        assert 'has changed since you read it' in await files.refused()


async def test_a_file_that_changed_between_two_parts_must_be_read_again(root):
    async with served(root, root) as registry:
        files = Files(registry, root)
        files.put('a.txt', TEXT)
        await files('read_file', 'a.txt', start_line=1, max_lines=2)
        files.put('a.txt', TEXT.replace('l1', 'L1'))
        await files('read_file', 'a.txt', start_line=3)
        assert '(next unread line: 1)' in await files.refused()


@pytest.mark.parametrize('data', [
    TEXT.replace('\n', '\r\n').encode(), codecs.BOM_UTF8 + TEXT.encode(), '第一行\n第二行\n'.encode('gb18030'),
    'no newline at the end'.encode(), codecs.BOM_UTF8], ids=['crlf', 'bom', 'gb18030', 'no-newline', 'only-bom'])
async def test_encodings_and_line_ends(root, data):
    async with served(root, root) as registry:
        files = Files(registry, root)
        files.put('a.txt', data)
        await files.refused()
        assert (await files('read_file', 'a.txt')).success
        await files.allowed()


async def test_the_same_file_under_another_name(root):
    async with served(root, root) as registry:
        files = Files(registry, root)
        files.put('a.txt', TEXT)
        await files('read_file', './A.TXT' if os.name == 'nt' else './a.txt')
        await files.allowed()


async def test_a_write_root_outside_the_read_root_keeps_the_old_rule(root, tmp_path):
    output = tmp_path / 'output'
    output.mkdir()
    async with served(root, output) as registry:
        files = Files(registry, output)
        files.put('report.md', TEXT)
        plain = await files('write_file', 'report.md', content=NEW)
        assert plain.error.endswith("file already exists (overwrite is false): 'report.md'")
        await files.allowed('report.md')


async def test_a_write_root_inside_the_read_root_names_the_path_to_read(root):
    output = root / 'out'
    output.mkdir()
    async with served(root, output) as registry:
        files = Files(registry, output)
        files.put('report.md', TEXT)
        result = await files('write_file', 'report.md', content=NEW, overwrite=True)
        assert "read_file(path='out/report.md')" in result.error
        await files('read_file', 'out/report.md')
        await files.allowed('report.md')


async def test_a_protected_path_is_still_refused_as_such(root):
    async with served(root, root) as registry:
        files = Files(registry, root)
        files.put('.env', 'SECRET=1\n')
        assert (await files.refused('.env')).startswith('path is protected')


# ---- the record ----

def test_a_gap_between_parts_is_found():
    record = ReadRecord()
    for first, last in [(1, 3), (5, 9)]:
        record.read('A', 'f', b'data', first, last, 9)
    assert record.problem('A', 'f', b'data') == ('partial', 4)
    record.read('A', 'f', b'data', 4, 4, 9)
    assert record.problem('A', 'f', b'data') is None
    assert record.problem('A', 'f', b'other') == ('changed', 1)
    assert record.problem('B', 'f', b'data') == ('unread', 1)


# ---- whole loops ----

def call(identity, name, **arguments):
    return ModelTurn(tool_calls=(ToolCall(identity, name, arguments),))


def results(model):
    """The tool results in the last request, by call id."""
    return {m.call_id: json.loads(m.content) for m in model.requests[-1] if isinstance(m, ToolMessage)}


async def test_a_refused_loop_reads_and_then_writes(root, tmp_path):
    (root / 'a.txt').write_text('x' * 60 + '\n' + TEXT, encoding='utf-8')
    model = Scripted(call('w1', 'write_file', path='a.txt', content='1'),
                     call('w2', 'write_file', path='a.txt', content='2', overwrite=True),
                     call('r', 'read_file', path='a.txt'),
                     call('w3', 'write_file', path='a.txt', content='3', overwrite=True), ModelTurn('done'))
    manager = ContextManager(archive=ConversationArchive(tmp_path / 'archive', 's'))
    async with served(root, root) as registry:
        output = await AgentLoopRunner(model, registry, context_manager=manager).run(_context())
    assert output.content == 'done' and (root / 'a.txt').read_text(encoding='utf-8') == '3'
    seen = results(model)
    assert [seen[i]['success'] for i in ('w1', 'w2', 'r', 'w3')] == [False, False, True, True]
    assert ("file already exists (overwrite is false): 'a.txt'; to replace it, read all of it first and set "
            'overwrite=true; to change part of it, use edit_file') in seen['w1']['error']
    assert 'aletheia/' not in str(model.requests)               # the model never sees the loop's id


async def test_a_loop_whose_read_was_cut_to_a_preview_is_refused(root, tmp_path):
    (root / 'a.txt').write_text(('y' * 79 + '\n') * 20, encoding='utf-8')
    model = Scripted(call('r', 'read_file', path='a.txt'),
                     call('w', 'write_file', path='a.txt', content='2', overwrite=True), ModelTurn('done'))
    manager = ContextManager(archive=ConversationArchive(tmp_path / 'archive', 's'), tool_result_chars=1000)
    async with served(root, root) as registry:
        await AgentLoopRunner(model, registry, context_manager=manager).run(_context())
    seen = results(model)
    assert seen['r']['truncated'] and 'start_line=1, max_lines=11)' in seen['w']['error']


async def test_team_members_do_not_share_what_they_read(root):
    (root / 'a.txt').write_text(TEXT, encoding='utf-8')
    model = Scripted(call('d1', 'delegate', task='look'), call('r', 'read_file', path='a.txt'), ModelTurn('seen'),
                     call('d2', 'delegate', task='write'),
                     call('w', 'write_file', path='a.txt', content='2', overwrite=True), ModelTurn('refused'),
                     ModelTurn('answer'))
    options = DelegationOptions(allowed_tools=READ_TOOLS | {'write_file'})
    async with served(root, root) as registry:
        output = await DelegatingLoopRunner(model, registry, options).run(_context())
    write = next(r for r in output.tool_results if r.tool_name == 'write_file')
    assert not write.success and 'you have not read it' in write.error
    assert (root / 'a.txt').read_text(encoding='utf-8') == TEXT


# ---- who is told ----

class Client:
    def __init__(self):
        self.sent = []

    async def call_tool(self, name, arguments, **options):
        self.sent.append((name, options.get('meta')))
        return SimpleNamespace(content=[], structuredContent=None, isError=False)


async def test_only_the_file_tools_get_the_loop_id():
    client = Client()
    def tool(name):
        return SimpleNamespace(name=name, description='d', inputSchema={'type': 'object'}, annotations=None)
    with calling_as('loop', 5):
        for name in ('read_file', 'run_tests', 'web_search'):
            await MCPToolAdapter(client, tool(name)).invoke({})
        await UserMCPToolAdapter(client, tool('read_file'), server_name='mine', effect='read',
                                 timeout_seconds=1).invoke({})
    await MCPToolAdapter(client, tool('read_file')).invoke({})
    assert [meta for _, meta in client.sent] == [
        {'aletheia/reader': 'loop', 'aletheia/shown_chars': 5}, None, None, None, None]


async def test_the_tool_schemas_show_nothing_of_it(root):
    async with served(root, root) as registry:
        schemas = {d.name: set(d.input_schema['properties']) for d in registry.list_definitions()}
    assert schemas['read_file'] == {'path', 'start_line', 'max_lines'}
    assert schemas['write_file'] == {'path', 'content', 'overwrite'}
    assert schemas['edit_file'] == {'path', 'old', 'new', 'replace_all'}
