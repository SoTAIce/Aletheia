"""Secrets, VCS internals and auto-run files stay out of the model's reach (D-029)."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.tools.filesystem.file_access import FileAccess, PROTECTED_MESSAGE
from app.tools.sandbox.executor import DockerSandbox, SandboxError, host_call_timeout_seconds


@pytest.fixture
def workspace(tmp_path):
    files = {
        '.env': 'API_KEY=secret', '.env.local': 'x', '.env.example': 'API_KEY=', 'sub/.env': 'x',
        '.git/config': '[core]', '.git/hooks/pre-commit': '#!/bin/sh', 'server.pem': 'x', 'sub/deploy.key': 'x',
        '.github/workflows/ci.yml': 'on: push', '.vscode/tasks.json': '{}', 'sitecustomize.py': '',
        'lib.pth': '', 'conftest.py': '', 'main.py': 'print(1)', '.gitignore': '*.log',
        'node_modules/.env': 'skipped by the sandbox scan',
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
    return tmp_path


def _access(root):
    return FileAccess(root, write_root=root)


@pytest.mark.parametrize('path', ['.env', '.env.local', 'sub/.env', '.git/config', 'server.pem',
                                  'sub/deploy.key', 'SUB/.ENV'])
def test_secret_files_cannot_be_read(workspace, path):
    with pytest.raises(PermissionError, match='protected'):
        _access(workspace).read_file(path)


@pytest.mark.parametrize('path', ['.env.example', '.github/workflows/ci.yml', 'conftest.py', '.gitignore'])
def test_ordinary_and_auto_run_files_stay_readable(workspace, path):
    assert isinstance(_access(workspace).read_file(path), str)


def test_listing_hides_secrets_and_refuses_secret_directories(workspace):
    access = _access(workspace)
    names = {e['name'] for e in access.list_directory('.', limit=100)['entries']}
    assert {'.env', '.env.local', '.git', 'server.pem'}.isdisjoint(names)
    assert {'.env.example', '.github', 'main.py', 'sub', 'conftest.py'} <= names
    assert {e['name'] for e in access.list_directory('sub')['entries']} == set()
    with pytest.raises(PermissionError, match='protected'):
        access.list_directory('.git')


@pytest.mark.parametrize('path', ['.env', 'sub/.env', '.git/hooks/pre-commit', '.git/new', '.github/workflows/ci.yml',
                                  '.vscode/tasks.json', 'sitecustomize.py', 'lib.pth', 'new.pem', '.idea/x.xml'])
def test_secret_and_auto_run_paths_cannot_be_written(workspace, path):
    with pytest.raises(PermissionError, match='protected'):
        _access(workspace).write_file(path, 'payload', overwrite=True)


def test_ordinary_writes_still_work(workspace):
    access = _access(workspace)
    access.write_file('conftest.py', 'import pytest\n', overwrite=True)    # tests may need fixtures
    access.write_file('notes.md', 'ok')
    assert (workspace / 'notes.md').read_text(encoding='utf-8') == 'ok'
    assert (workspace / '.env').read_text(encoding='utf-8') == 'API_KEY=secret'


def test_the_sandbox_needs_its_own_mounts_when_something_is_protected(workspace):
    """What is mounted instead is in tests/test_sandbox_mounts.py (D-134)."""
    with pytest.raises(SandboxError, match='protected'):
        DockerSandbox(workspace).build_command(['python'], 'n')


def test_sandbox_tools_wait_long_enough_for_the_sandbox_timeout():
    from app.tools import mcp_client
    assert host_call_timeout_seconds() > 30 + 30 + 10
    calls = []

    class Session:
        async def call_tool(self, name, arguments=None, read_timeout_seconds=None):
            calls.append((name, read_timeout_seconds))
            return SimpleNamespace()
    client = mcp_client.MCPClient(Session())
    asyncio.run(client.call_tool('run_tests', {}))
    asyncio.run(client.call_tool('run_python_code', {'code': '1'}))
    asyncio.run(client.call_tool('read_file', {'path': 'a'}))
    assert calls == [('run_tests', timedelta(seconds=host_call_timeout_seconds())),
                     ('run_python_code', timedelta(seconds=host_call_timeout_seconds())), ('read_file', None)]

