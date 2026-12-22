"""Tool errors reach the model provider, so they never carry the host's absolute paths
(D-130, docs/tool_error_paths_plan.md). Deterministic: no model, no Docker."""

import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys

from mcp import StdioServerParameters
from mcp.server.fastmcp.exceptions import ToolError
import pytest

from app.agent.hooks import edit_match_of
from app.agent.step_models import ToolCall
from app.tools.filesystem import file_access
from app.tools.filesystem.server import create_server
from app.tools.git_access import GitAccess
from app.tools.mcp_client import MCPClient
from app.tools.mcp_tool_adapter import MCPToolAdapter
from app.tools.sandbox import executor, server as sandbox_server
from app.tools.sandbox.executor import DockerSandbox, host_path_pattern
from app.tools.tool_registry import ToolRegistry

MARK = 'HostOnlyFolder'
LONG = 'x' * 300


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / MARK
    (folder / 'sub').mkdir(parents=True)
    (folder / 'a.txt').write_text('one\n', encoding='utf-8')
    return folder


async def error_of(root, name, *, read_first=False, **arguments):
    server = create_server(root, write_root=root)
    if read_first:                                         # replacing a file needs it (D-138)
        await server.call_tool('read_file', {'path': arguments['path']})
    with pytest.raises(ToolError) as caught:
        await server.call_tool(name, arguments)
    text = str(caught.value)
    prefix = f'Error executing tool {name}: '
    assert text.startswith(prefix)
    assert MARK not in text and '.tmp' not in text and str(root.anchor) not in text
    return text[len(prefix):]


def system_error(code, *names):
    """As the operating system raises it: with the absolute paths."""
    def fail(*args, **kwargs):
        raise OSError(code, 'system text', *names)
    return fail


# ---- real failures ----

@pytest.mark.parametrize('name', ['read_file', 'list_directory', 'search_files'])
@pytest.mark.parametrize('path', ['missing.py', 'nodir/missing.py'])
async def test_a_missing_path_is_named_as_the_model_wrote_it(root, name, path):
    extra = {'pattern': 'x'} if name == 'search_files' else {}
    assert await error_of(root, name, path=path, **extra) == f"file or directory not found: '{path}'"


@pytest.mark.parametrize('name', ['git_log', 'git_diff', 'git_blame'])
async def test_git_tools_name_a_missing_path_the_same_way(root, name):
    try:
        subprocess.run(['git', 'init', '-q', str(root)], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip('git is not available')
    assert await error_of(root, name, path='missing.py') == "file or directory not found: 'missing.py'"


async def test_an_existing_file_is_not_overwritten(root):
    text = await error_of(root, 'write_file', path='a.txt', content='new')
    assert text == ("file already exists (overwrite is false): 'a.txt'; to replace it, read all of it first and "
                    "set overwrite=true; to change part of it, use edit_file")       # the advice: D-138
    assert (root / 'a.txt').read_text(encoding='utf-8') == 'one\n'


@pytest.mark.parametrize('name, extra', [
    ('read_file', {}), ('list_directory', {}), ('search_files', {'pattern': 'x'}),
    ('write_file', {'content': 'x'})])
async def test_a_name_that_is_too_long_is_cut(root, name, extra):
    text = await error_of(root, name, path=LONG, **extra)
    assert text.endswith(f": '{'x' * 200}...'")


@pytest.mark.skipif(os.name != 'nt', reason='these names are only invalid on Windows')
@pytest.mark.parametrize('name, path', [('read_file', 'a?b'), ('read_file', 'NUL'), ('list_directory', 'a?b')])
async def test_a_name_windows_refuses(root, name, path):
    assert await error_of(root, name, path=path) == f"the file system refused this path: '{path}'"


async def test_an_absolute_path_is_not_repeated(root):
    text = await error_of(root, 'list_directory', path=str(root / 'missing'))
    assert text == 'file or directory not found: the given path'


# ---- failures made by replacing a function, so they do not depend on the machine ----

DENIED = "access denied, or the file is in use: 'a.txt'"


@pytest.mark.parametrize('name, arguments', [
    ('read_file', {}), ('edit_file', {'old': 'one', 'new': 'two'}),
    ('write_file', {'content': 'x', 'overwrite': False})])
async def test_a_file_that_cannot_be_opened(root, monkeypatch, name, arguments):
    server = create_server(root, write_root=root)          # before open() is replaced
    monkeypatch.setattr(file_access.Path, 'open', system_error(errno.EACCES, str(root / 'a.txt')))
    with pytest.raises(ToolError) as caught:
        await server.call_tool(name, {'path': 'a.txt', **arguments})
    assert str(caught.value) == f'Error executing tool {name}: {DENIED}'


async def test_a_directory_that_cannot_be_listed(root, monkeypatch):
    monkeypatch.setattr(file_access.Path, 'iterdir', system_error(errno.EACCES, str(root / 'sub')))
    assert await error_of(root, 'list_directory', path='sub') == "access denied, or the file is in use: 'sub'"


@pytest.mark.parametrize('name, arguments', [
    ('write_file', {'content': 'x', 'overwrite': True}), ('edit_file', {'old': 'one', 'new': 'two'})])
async def test_a_failed_replacement_names_neither_path_and_keeps_the_file(root, monkeypatch, name, arguments):
    monkeypatch.setattr(file_access.Path, 'replace', system_error(
        errno.EACCES, str(root / '.aletheia-abc.tmp'), None, str(root / 'a.txt')))
    assert await error_of(root, name, read_first=True, path='a.txt', **arguments) == DENIED
    assert (root / 'a.txt').read_text(encoding='utf-8') == 'one\n'
    assert sorted(p.name for p in root.iterdir()) == ['a.txt', 'sub']


@pytest.mark.parametrize('code, expected', [
    (errno.ENOSPC, 'no space left on the disk'),
    (errno.EIO, "the file system reported an error: 'a.txt'")])
async def test_other_system_errors(root, monkeypatch, code, expected):
    monkeypatch.setattr(file_access.os, 'fsync', system_error(code))
    assert await error_of(root, 'write_file', read_first=True, path='a.txt', content='x', overwrite=True) == expected


async def test_an_unexpected_exception_is_reduced_to_its_type(root, monkeypatch):
    def loop(*args, **kwargs):                             # pathlib before Python 3.13
        raise RuntimeError(f'Symlink loop from {str(root)!r}')
    monkeypatch.setattr(file_access.FileAccess, 'read_lines', loop)
    assert await error_of(root, 'read_file', path='a.txt') == 'the tool failed: RuntimeError'


# ---- what must not change ----

@pytest.mark.parametrize('name, arguments, expected', [
    ('read_file', {'path': 'sub'}, 'path must point to a regular file'),
    ('read_file', {'path': '../x'}, 'parent directory traversal is not allowed'),
    ('read_file', {'path': '.env'}, None),
    ('list_directory', {'path': 'a.txt'}, 'path must point to a directory'),
    ('write_file', {'path': 'nodir/x', 'content': ''}, 'destination parent does not exist'),
    ('write_file', {'path': 'a.txt/x', 'content': ''}, 'destination parent must be a directory'),
    ('write_file', {'path': '.env', 'content': ''}, file_access.PROTECTED_MESSAGE),
    ('edit_file', {'path': 'missing.py', 'old': 'a', 'new': 'b'},
     'edit_file changes an existing file; create new files with write_file')])
async def test_our_own_messages_pass_unchanged(root, name, arguments, expected):
    if expected is None:
        (root / '.env').write_text('', encoding='utf-8')
        expected = file_access.PROTECTED_MESSAGE
    assert await error_of(root, name, **arguments) == expected


async def test_edit_failures_are_still_classified(root):
    (root / 'a.txt').write_text('one\none\n', encoding='utf-8')
    kinds = [edit_match_of(False, '', await error_of(root, 'edit_file', path='a.txt', old=old, new='z'))
             for old in ('absent text', 'one')]
    assert kinds == ['not_found', 'multiple']


def test_file_access_itself_still_raises_the_system_error(root):
    with pytest.raises(FileNotFoundError) as caught:
        file_access.FileAccess(root).read_file('missing.py')
    assert caught.value.errno == errno.ENOENT and MARK in str(caught.value)


async def test_the_wrapper_keeps_names_descriptions_and_parameters(root):
    tools = {t.name: t for t in await create_server(root, write_root=root).list_tools()}
    assert set(tools) >= {'read_file', 'search_files', 'list_directory', 'write_file', 'edit_file'}
    read = tools['read_file']
    assert list(read.inputSchema['properties']) == ['path', 'start_line', 'max_lines']
    assert read.inputSchema['required'] == ['path']
    assert read.description.startswith('Read a text file relative to the configured READ root.')
    assert read.annotations.readOnlyHint is True and tools['write_file'].annotations.readOnlyHint is False


async def test_through_the_real_server_process(root):
    parameters = StdioServerParameters(
        command=sys.executable, args=['-m', 'app.tools.filesystem.server', '--root', str(root)],
        cwd=str(Path(__file__).resolve().parents[2]), env={'PYTHONDONTWRITEBYTECODE': '1'})
    registry = ToolRegistry()
    async with MCPClient.connect(parameters) as client:
        for tool in await client.list_tools():
            registry.register(MCPToolAdapter(client, tool))
        result = await registry.invoke(ToolCall('c', 'read_file', {'path': 'missing.py'}))
    assert not result.success and "file or directory not found: 'missing.py'" in result.error
    assert MARK not in json.dumps([result.content, result.error])


# ---- git's own error output ----

@pytest.mark.parametrize('stderr, expected', [
    ("warning: unable to access 'C:/Users/jo/x': Permission denied\nfatal: bad revision 'nope'",
     "fatal: bad revision 'nope'"),
    ("warning: unable to access 'C:/Users/jo/x': Permission denied", 'git status failed'),
    ('fatal: cannot use C:/Users/jo/x as exclude file', 'git status failed'),
    ("fatal: cannot open '/home/jo/x'", 'git status failed'),
    (r'error: could not lock \\server\share\x', 'git status failed'),
    ("fatal: bad revision 'feature/x'", "fatal: bad revision 'feature/x'"),
    ('', 'git status failed')])
def test_git_errors(root, stderr, expected):
    def runner(cmd, **kwargs):
        failed = 'status' in cmd
        return subprocess.CompletedProcess(cmd, 128 if failed else 0, b'', stderr.encode() if failed else b'')
    with pytest.raises(ValueError) as caught:
        GitAccess(root, runner=runner).status()
    assert str(caught.value) == expected


# ---- sandbox ----

class Docker:
    def __init__(self, text, returncode):
        self.stdout, self.returncode = io.BytesIO(text.encode()), returncode

    def wait(self, timeout=None):
        return self.returncode


def test_docker_failures_do_not_name_the_workspace(root):
    message = (f'docker: Error response from daemon: mounts denied: the path {root} is not shared. '
               f'{root.as_posix()}/a.txt')
    box = DockerSandbox(root, popen=lambda *a, **k: Docker(message, 125))
    text = sandbox_server.run_tests_text(box)
    assert text.startswith('exit code 125;') and MARK not in text
    assert text.endswith('mounts denied: the path <host path> is not shared. <host path>/a.txt')


def test_ordinary_output_is_unchanged(root):
    output = 'File "/work/a.py", line 1, in /tmp/x and /root/y\nC:\\other\\place 1/2\n'
    box = DockerSandbox(root, popen=lambda *a, **k: Docker(output, 1))
    assert box.run_tests().output == output


@pytest.mark.parametrize('name', ['run_tests_text', 'run_python_text', 'run_python_code_text'])
def test_a_temp_folder_failure_gives_only_the_type(root, monkeypatch, name):
    box = DockerSandbox(root)
    (root / '.env').write_text('x', encoding='utf-8')          # the run needs its own folder (D-134)
    monkeypatch.setattr(executor.tempfile, 'mkdtemp', system_error(errno.EACCES, str(root)))
    (root / 'a.py').write_text('', encoding='utf-8')
    argument = {'run_tests_text': (), 'run_python_text': ('a.py',), 'run_python_code_text': ('1',)}[name]
    with pytest.raises(ValueError) as caught:
        getattr(sandbox_server, name)(box, *argument)
    assert str(caught.value) == 'the sandbox run failed on the host: PermissionError'


def test_every_spelling_of_a_windows_path():
    from pathlib import PurePosixPath, PureWindowsPath
    pattern = host_path_pattern([PureWindowsPath(r'C:\Users\jo'), PureWindowsPath(r'C:\Users\jo\work dir')])
    for text in (r'C:\Users\jo\work dir', r'c:\\users\\JO\\work dir', 'C:/Users/jo/work dir',
                 '/host_mnt/c/Users/jo/work dir', '/run/desktop/mnt/host/c/Users/jo/work dir'):
        assert pattern.sub('<host path>', f"open '{text}/a'") == "open '<host path>/a'", text
    assert pattern.sub('<host path>', r'C:\Users\jo\.docker') == r'<host path>\.docker'
    assert pattern.sub('<host path>', r'C:\Users\john and D:\Users\jo') == r'C:\Users\john and D:\Users\jo'
    posix = host_path_pattern([PurePosixPath('/home/jo/w'), PurePosixPath('/tmp'), PurePosixPath('/root')])
    assert posix.sub('<host path>', '/home/jo/w/a /tmp/a /root/a') == '<host path>/a /tmp/a /root/a'
    assert host_path_pattern([PurePosixPath('/tmp'), PureWindowsPath('C:\\')]) is None
