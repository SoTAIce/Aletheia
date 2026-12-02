"""Deterministic tests for read-only git tools and task change reports (D-114)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from loop_fakes import loop_reply
from mcp import StdioServerParameters

from app.agent.__main__ import build_parser, report, result_record, show_limits
from app.agent.delegation import READ_TOOLS
from app.agent.runtime import AgentRunResult
from app.agent.tool_effects import effect_of_name
from app.api.app import STATIC
from app.api.runs import terminal_event
from app.models.taskstate import TaskStatus
from app.services.conversation_archive import ConversationArchive
from app.services.rag_agent_service import RagAgentService
from app.tools.filesystem.file_access import _SECRET_DIRS, _SECRET_FILES, _SECRET_SUFFIXES
from app.tools.filesystem.server import create_server
from app.tools.git_access import (
    CHANGES_HASH_MAX_BYTES,
    CHANGES_MAX_LISTED,
    CHANGES_MAX_TRACKED,
    GIT_BLAME_DEFAULT_LINES,
    GIT_BLAME_MAX_LINES,
    GIT_LOG_DEFAULT,
    GIT_LOG_MAX,
    GIT_OUTPUT_BYTES,
    GIT_TIMEOUT_SECONDS,
    GitAccess,
)

pytestmark = pytest.mark.skipif(shutil.which('git') is None, reason='git is not on PATH')

GIT_TOOL_NAMES = frozenset({'git_status', 'git_log', 'git_diff', 'git_show', 'git_blame'})


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ['git', '-C', str(repo), *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        check=True,
    )
    return proc.stdout


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, 'init')
    _git(repo, 'config', 'user.name', 'Test User')
    _git(repo, 'config', 'user.email', 'test@example.com')
    _git(repo, 'config', 'commit.gpgsign', 'false')
    _git(repo, 'config', 'core.autocrlf', 'false')
    return repo


def _commit(repo: Path, message: str) -> None:
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-m', message)


def _fake_fs_server(write_root: Path | None, *, root: Path | None = None, deny: tuple[Path, ...] = ()):
    args = ['-m', 'app.tools.filesystem.server', '--root', str(root or write_root)]
    if write_root is not None:
        args += ['--write-root', str(write_root)]
    for folder in deny:
        args += ['--deny', str(folder)]
    return StdioServerParameters(command=sys.executable, args=args)


# ---- 1. Detection, MCP registration, tool effects & delegation -------------------------


async def test_mcp_registration_conditions_and_read_annotations(tmp_path, monkeypatch):
    non_git = tmp_path / 'plain'
    non_git.mkdir()
    assert GitAccess.detect(non_git) is None
    plain_tools = {t.name for t in await create_server(non_git).list_tools()}
    assert plain_tools.isdisjoint(GIT_TOOL_NAMES)

    repo = _init_repo(tmp_path / 'repo')
    (repo / 'a.txt').write_text('hello\n', encoding='utf-8')
    _commit(repo, 'init')

    tools = await create_server(repo).list_tools()
    by_name = {t.name: t for t in tools}
    assert GIT_TOOL_NAMES <= set(by_name)
    for name in GIT_TOOL_NAMES:
        assert by_name[name].annotations is not None
        assert by_name[name].annotations.readOnlyHint is True

    monkeypatch.setattr(shutil, 'which', lambda _: None)
    assert GitAccess.detect(repo) is None
    no_git_tools = {t.name for t in await create_server(repo).list_tools()}
    assert no_git_tools.isdisjoint(GIT_TOOL_NAMES)


def test_tool_effects_and_delegation_read_tools():
    assert GIT_TOOL_NAMES <= READ_TOOLS
    for name in GIT_TOOL_NAMES:
        assert effect_of_name(name) == 'read'


# ---- 2. Normal outputs of the 5 read tools ---------------------------------------------


async def test_five_git_tools_normal_outputs_and_mcp_call(tmp_path):
    repo = _init_repo(tmp_path / 'repo')
    (repo / 'app.py').write_text('line1\nline2\nline3\n', encoding='utf-8')
    _commit(repo, 'initial commit')
    (repo / 'app.py').write_text('line1\nneedle_token = 42\nline3\n', encoding='utf-8')
    _commit(repo, 'add needle token')

    git = GitAccess.detect(repo)
    assert git is not None

    # Clean status
    st_clean = git.status()
    assert 'branch ' in st_clean
    assert 'clean' in st_clean

    # Log + pickaxe + range
    log_all = git.log()
    assert 'initial commit' in log_all and 'add needle token' in log_all
    assert 'app.py' in log_all
    log_pickaxe = git.log(pickaxe='needle_token')
    assert 'add needle token' in log_pickaxe
    assert 'initial commit' not in log_pickaxe
    log_range = git.log(ref='HEAD~1..HEAD')
    assert 'add needle token' in log_range and 'initial commit' not in log_range

    # Show + stat_only
    shown = git.show('HEAD')
    assert 'add needle token' in shown and '+needle_token = 42' in shown
    shown_stat = git.show('HEAD', stat_only=True)
    assert '1\t1\tapp.py' in shown_stat

    # Blame with line range
    blamed = git.blame('app.py', start_line=2, max_lines=2)
    assert 'Test User 2: needle_token = 42' in blamed
    assert 'Test User 3: line3' in blamed
    assert 'line1' not in blamed

    # Diff working tree, staged, commit-to-commit, stat_only
    (repo / 'app.py').write_text('line1\nneedle_token = 99\nline3\n', encoding='utf-8')
    (repo / 'notes.md').write_text('draft\n', encoding='utf-8')
    st_dirty = git.status()
    assert ' M app.py' in st_dirty and '?? notes.md' in st_dirty
    assert '+needle_token = 99' in git.diff()
    assert '1\t1\tapp.py' in git.diff(stat_only=True)
    assert 'no differences' in git.diff(staged=True)
    assert '+needle_token = 42' in git.diff(base='HEAD~1', target='HEAD')
    with pytest.raises(ValueError, match='target requires base'):
        git.diff(target='HEAD')

    # MCP server call_tool works end-to-end
    server = create_server(repo)
    res = await server.call_tool('git_status', {})
    text = ' '.join(b.text for b in (res[0] if isinstance(res, tuple) else res))
    assert 'app.py' in text


# ---- 3. Subdirectory scoping & denied folders ------------------------------------------


def test_subdirectory_scope_and_denied_folders(tmp_path):
    repo = _init_repo(tmp_path / 'repo')
    (repo / 'outside.txt').write_text('outside-v1\n', encoding='utf-8')
    (repo / 'sub').mkdir()
    (repo / 'sub' / 'inside.txt').write_text('inside-v1\n', encoding='utf-8')
    (repo / 'sub' / 'closed').mkdir()
    (repo / 'sub' / 'closed' / 'secret_dir.txt').write_text('closed-v1\n', encoding='utf-8')
    _commit(repo, 'both')

    (repo / 'outside.txt').write_text('outside-v2\n', encoding='utf-8')
    (repo / 'sub' / 'inside.txt').write_text('inside-v2\n', encoding='utf-8')
    (repo / 'sub' / 'closed' / 'secret_dir.txt').write_text('closed-v2\n', encoding='utf-8')

    sub = repo / 'sub'
    git = GitAccess.detect(sub, denied=(sub / 'closed',))
    assert git is not None

    for out in (git.status(), git.log(), git.diff(), git.show('HEAD')):
        assert 'outside.txt' not in out
        assert 'secret_dir.txt' not in out
        assert 'inside.txt' in out

    # Diff paths are relative to sub/, not prefixed with sub/
    diff_out = git.diff(stat_only=True)
    assert '1\t1\tinside.txt' in diff_out
    assert 'sub/inside.txt' not in diff_out

    # Path traversal, absolute path and denied path are refused
    with pytest.raises(ValueError, match='parent directory traversal'):
        git.log(path='../outside.txt')
    with pytest.raises(ValueError, match='relative'):
        git.log(path=str(repo / 'outside.txt'))
    with pytest.raises(PermissionError):
        git.log(path='closed/secret_dir.txt')
    with pytest.raises(PermissionError):
        git.blame('closed/secret_dir.txt')


# ---- 4. Secret exclusion & ref validation ----------------------------------------------


def test_secret_files_excluded_and_bad_refs_refused(tmp_path):
    repo = _init_repo(tmp_path / 'repo')
    (repo / 'ok.txt').write_text('visible\n', encoding='utf-8')
    (repo / '.env').write_text('SECRET=1\n', encoding='utf-8')
    (repo / '.env.local').write_text('SECRET=2\n', encoding='utf-8')
    (repo / 'key.pem').write_text('PRIVATE KEY\n', encoding='utf-8')
    (repo / '.ssh').mkdir()
    (repo / '.ssh' / 'id_rsa').write_text('SSH KEY\n', encoding='utf-8')
    _commit(repo, 'add files')

    (repo / 'ok.txt').write_text('visible-2\n', encoding='utf-8')
    (repo / '.env').write_text('SECRET=changed\n', encoding='utf-8')
    (repo / 'key.pem').write_text('PRIVATE KEY 2\n', encoding='utf-8')
    (repo / '.ssh' / 'id_rsa').write_text('SSH KEY 2\n', encoding='utf-8')

    git = GitAccess.detect(repo)
    assert git is not None

    for out in (git.status(), git.log(), git.diff(), git.show('HEAD')):
        assert '.env' not in out
        assert 'key.pem' not in out
        assert 'id_rsa' not in out
        assert '.ssh' not in out
        assert 'ok.txt' in out

    with pytest.raises(PermissionError):
        git.blame('.env')

    for bad_ref in ('HEAD:.env', '-p', '--stat', 'a b', '$(x)', 'HEAD;ls'):
        with pytest.raises(ValueError, match='invalid ref'):
            git.show(bad_ref)
        with pytest.raises(ValueError, match='invalid ref'):
            git.log(ref=bad_ref)

    with pytest.raises(ValueError, match='invalid ref'):
        git.diff(base='HEAD~1..HEAD')

    # Pathspec exclusions stay aligned with file_access.py secret lists.
    specs = git._pathspecs()
    for d in _SECRET_DIRS:
        assert any(f'**/{d}/**' in s for s in specs)
    for f in _SECRET_FILES:
        assert any(f'**/{f}' in s for s in specs)
    for suf in _SECRET_SUFFIXES:
        assert any(f'**/*{suf}' in s for s in specs)


# ---- 5. External program neutralization & index immutability ---------------------------


def test_repo_config_external_programs_never_run(tmp_path):
    repo = _init_repo(tmp_path / 'repo')
    marker = tmp_path / 'marker.txt'
    hook_script = tmp_path / 'tripwire.py'
    hook_script.write_text(
        f'from pathlib import Path\nPath({str(marker)!r}).write_text("ran", encoding="utf-8")\n',
        encoding='utf-8',
    )
    (repo / '.gitattributes').write_text('*.txt diff=foo\n', encoding='utf-8')
    (repo / 'sample.txt').write_text('v1\n', encoding='utf-8')
    _commit(repo, 'init')
    (repo / 'sample.txt').write_text('v2\n', encoding='utf-8')
    cmd = f'"{Path(sys.executable).as_posix()}" "{hook_script.as_posix()}"'
    _git(repo, 'config', 'core.pager', cmd)
    _git(repo, 'config', 'diff.external', cmd)
    _git(repo, 'config', 'core.fsmonitor', cmd)
    _git(repo, 'config', 'diff.foo.textconv', cmd)
    assert not marker.exists()

    git = GitAccess.detect(repo)
    assert git is not None
    git.status()
    git.log()
    git.diff()
    git.show('HEAD')
    git.blame('sample.txt')
    assert not marker.exists()


@pytest.mark.parametrize('kind', ['clean', 'process'])
def test_filter_drivers_from_gitattributes_never_run(tmp_path, kind):
    # Review fix 2026-12-01: diff and hash-object ran a filter.<name>.clean or .process command.
    repo = _init_repo(tmp_path / 'repo')
    marker = tmp_path / 'marker.txt'
    script = tmp_path / 'tripwire.py'
    script.write_text(
        'import sys\nfrom pathlib import Path\n'
        f'Path({str(marker)!r}).write_text("ran", encoding="utf-8")\n'
        'sys.stdout.write(sys.stdin.read())\n',
        encoding='utf-8',
    )
    (repo / 'sample.txt').write_text('v1\n', encoding='utf-8')
    _commit(repo, 'init')
    (repo / '.gitattributes').write_text('*.txt filter=evil\n', encoding='utf-8')
    _git(repo, 'config', f'filter.evil.{kind}', f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"')
    (repo / 'sample.txt').write_text('v2\n', encoding='utf-8')
    (repo / 'new.txt').write_text('new\n', encoding='utf-8')
    assert not marker.exists()

    git = GitAccess.detect(repo)
    git.status()
    git.diff()
    git.diff(stat_only=True)
    git.blame('sample.txt')
    before = git.snapshot()
    (repo / 'sample.txt').write_text('v3\n', encoding='utf-8')
    git.changes(before, git.snapshot())
    assert not marker.exists()


def test_git_gets_no_api_keys_from_the_environment(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / 'repo')
    monkeypatch.setenv('DASHSCOPE_API_KEY', 'leak-123')
    monkeypatch.setenv('GIT_DIR', str(tmp_path / 'elsewhere'))
    seen = []

    def runner(cmd, **kwargs):
        seen.append(kwargs['env'])
        return subprocess.run(cmd, **kwargs)

    git = GitAccess.detect(repo, runner=runner)
    git.status()
    assert seen and all('DASHSCOPE_API_KEY' not in env and 'GIT_DIR' not in env for env in seen)
    assert all(env['GIT_OPTIONAL_LOCKS'] == '0' for env in seen)


def test_five_tools_do_not_modify_git_index(tmp_path):
    repo = _init_repo(tmp_path / 'repo')
    (repo / 'a.txt').write_text('one\n', encoding='utf-8')
    _commit(repo, 'init')
    (repo / 'a.txt').write_text('two\n', encoding='utf-8')

    index_path = repo / '.git' / 'index'
    before_bytes = index_path.read_bytes()
    before_mtime = index_path.stat().st_mtime_ns

    git = GitAccess.detect(repo)
    assert git is not None
    git.status()
    git.log()
    git.diff()
    git.show('HEAD')
    git.blame('a.txt')

    assert index_path.read_bytes() == before_bytes
    assert index_path.stat().st_mtime_ns == before_mtime


# ---- 6. Timeout, dubious ownership & truncation ----------------------------------------


def test_timeout_dubious_ownership_and_truncation(tmp_path):
    def timeout_runner(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd='git', timeout=GIT_TIMEOUT_SECONDS)

    git_t = GitAccess(tmp_path, runner=timeout_runner)
    with pytest.raises(ValueError, match=f'git timed out after {GIT_TIMEOUT_SECONDS} seconds'):
        git_t.status()

    def dubious_runner(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=128,
            stdout=b'',
            stderr=b'fatal: detected dubious ownership in repository at ...',
        )

    git_d = GitAccess(tmp_path, runner=dubious_runner)
    with pytest.raises(ValueError, match='this repository is owned by another user; git refuses to read it'):
        git_d.status()

    def big_runner(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=b'x' * (GIT_OUTPUT_BYTES + 100),
            stderr=b'',
        )

    git_b = GitAccess(tmp_path, runner=big_runner)
    out = git_b.log()
    assert out.endswith('[output truncated at 64 KB; narrow it with path or stat_only=true]')
    assert len(out.encode('utf-8')) < GIT_OUTPUT_BYTES + 200


# ---- 7. Task change report (service, archive, events, _turn_view) ----------------------


async def test_service_change_report_tracks_new_modified_deleted_preexisting_and_binary(tmp_path):
    repo = _init_repo(tmp_path / 'repo')
    (repo / 'keep_dirty.txt').write_text('orig\n', encoding='utf-8')
    (repo / 'also_dirty.txt').write_text('orig\n', encoding='utf-8')
    (repo / 'clean_mod.txt').write_text('line1\nline2\n', encoding='utf-8')
    (repo / 'to_delete.txt').write_text('bye1\nbye2\n', encoding='utf-8')
    _commit(repo, 'base')

    # Pre-existing dirty files before the task starts
    (repo / 'keep_dirty.txt').write_text('dirty before\n', encoding='utf-8')
    (repo / 'also_dirty.txt').write_text('dirty before\n', encoding='utf-8')

    async def fake_generate(messages, tools, **kwargs):
        # Simulate file mutations during the task run
        (repo / 'added.txt').write_text('a\nb\nc\n', encoding='utf-8')
        (repo / 'clean_mod.txt').write_text('line1\nchanged\nextra\n', encoding='utf-8')
        (repo / 'also_dirty.txt').write_text('dirty before\nplus task edit\n', encoding='utf-8')
        (repo / 'to_delete.txt').unlink()
        (repo / 'blob.bin').write_bytes(b'\x00\x01\x02\x03')
        return loop_reply('done')

    model = AsyncMock()
    model.generate.side_effect = fake_generate

    # Use _write_root_of via a fake server param without launching a real MCP subprocess
    # by monkeypatching _servers_for to return the write_root param only for change-report detection,
    # or passing mcp_servers=() and injecting a custom _servers_for? Wait: open_tool_registry connects
    # to mcp_servers! So let's keep mcp_servers=() and use workspace_servers? No, open_tool_registry
    # also connects to workspace_servers. Instead, let's test _write_root_of directly AND patch
    # open_tool_registry in RagAgentService? Even cleaner: monkeypatch app.services.rag_agent_service._write_root_of
    # or patch open_tool_registry? Let's pass a real local_mcp_servers? Wait: we can patch _write_root_of
    # in one test and use a fake server list + patched open_tool_registry! Let's check:
    # Actually, monkeypatching open_tool_registry to skip connecting fake_fs_server lets us test
    # _write_root_of AND git_access_factory with zero subprocess overhead!
    from contextlib import asynccontextmanager
    from app.tools.tool_registry import ToolRegistry

    @asynccontextmanager
    async def no_subprocess_registry(memory, **kwargs):
        yield ToolRegistry()

    import app.services.rag_agent_service as svc_mod
    orig_open = svc_mod.open_tool_registry
    svc_mod.open_tool_registry = no_subprocess_registry
    try:
        svc = RagAgentService(
            model=model,
            mcp_servers=(_fake_fs_server(repo),),
            include_knowledge=False,
            memory_directory=tmp_path / 'arch',
            personas_dir='',
            git_access_factory=GitAccess.detect,
        )
        async with svc:
            res = await svc.query_result('edit files', 's1', request_id='r1')
            assert res.status is TaskStatus.COMPLETED
            by_path = {item['path']: item for item in res.changes}
            assert 'keep_dirty.txt' not in by_path
            assert by_path['added.txt'] == {
                'path': 'added.txt', 'status': 'added', 'added': 3, 'deleted': 0, 'preexisting': False,
            }
            assert by_path['clean_mod.txt'] == {
                'path': 'clean_mod.txt', 'status': 'modified', 'added': 2, 'deleted': 1, 'preexisting': False,
            }
            assert by_path['also_dirty.txt'] == {
                'path': 'also_dirty.txt', 'status': 'modified', 'added': 2, 'deleted': 1, 'preexisting': True,
            }
            assert by_path['to_delete.txt'] == {
                'path': 'to_delete.txt', 'status': 'deleted', 'added': 0, 'deleted': 2, 'preexisting': False,
            }
            assert by_path['blob.bin'] == {
                'path': 'blob.bin', 'status': 'added', 'added': None, 'deleted': None, 'preexisting': False,
            }

            # Terminal event, archive, _turn_view and result_record all carry changes
            status, ev = terminal_event(res)
            assert status == 'completed'
            assert len(ev['changes']) == 5
            turns = await svc.session_turns('s1')
            assert len(turns[0]['changes']) == 5
            archived = ConversationArchive(tmp_path / 'arch', 's1').read_turn_result('request:r1')
            assert len(archived['changes']) == 5
            rec = result_record(res)
            assert len(rec['changes']) == 5
    finally:
        svc_mod.open_tool_registry = orig_open


async def test_service_change_report_edge_cases(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from app.tools.tool_registry import ToolRegistry
    import app.services.rag_agent_service as svc_mod

    @asynccontextmanager
    async def no_subprocess_registry(memory, **kwargs):
        yield ToolRegistry()

    monkeypatch.setattr(svc_mod, 'open_tool_registry', no_subprocess_registry)

    # 1. Non-git directory -> no changes field anywhere
    plain = tmp_path / 'plain'
    plain.mkdir()
    model1 = AsyncMock()
    model1.generate.side_effect = [loop_reply('ok')]
    async with RagAgentService(
        model=model1, mcp_servers=(_fake_fs_server(plain),),
        include_knowledge=False, memory_directory=tmp_path / 'a1', personas_dir='',
    ) as svc1:
        res1 = await svc1.query_result('hi', 's1', request_id='r1')
        assert res1.changes == ()
        _, ev1 = terminal_event(res1)
        assert 'changes' not in ev1
        assert 'changes' not in (await svc1.session_turns('s1'))[0]
        assert 'changes' not in ConversationArchive(tmp_path / 'a1', 's1').read_turn_result('request:r1')
        assert 'changes' not in result_record(res1)

    # 2. No --write-root (read-only) -> no changes
    repo = _init_repo(tmp_path / 'repo')
    (repo / 'a.txt').write_text('v1\n', encoding='utf-8')
    _commit(repo, 'init')
    model2 = AsyncMock()

    async def write_during_ro(messages, tools, **kwargs):
        (repo / 'a.txt').write_text('v2\n', encoding='utf-8')
        return loop_reply('ok')

    model2.generate.side_effect = write_during_ro
    async with RagAgentService(
        model=model2, mcp_servers=(_fake_fs_server(None, root=repo),),
        include_knowledge=False, memory_directory=tmp_path / 'a2', personas_dir='',
    ) as svc2:
        res2 = await svc2.query_result('hi', 's2', request_id='r2')
        assert res2.changes == ()

    # 3. snapshot() raises -> task still succeeds with no changes
    class BrokenGit:
        def snapshot(self):
            raise RuntimeError('boom')

    model3 = AsyncMock()
    model3.generate.side_effect = [loop_reply('still ok')]
    async with RagAgentService(
        model=model3, mcp_servers=(_fake_fs_server(repo),),
        include_knowledge=False, memory_directory=tmp_path / 'a3', personas_dir='',
        git_access_factory=lambda root, denied: BrokenGit(),
    ) as svc3:
        res3 = await svc3.query_result('hi', 's3', request_id='r3')
        assert res3.status is TaskStatus.COMPLETED
        assert res3.content == 'still ok'
        assert res3.changes == ()

    # 4. Failed task still carries changes in result, terminal_event, archive and _turn_view
    repo_fail = _init_repo(tmp_path / 'repo_fail')
    (repo_fail / 'f.txt').write_text('start\n', encoding='utf-8')
    _commit(repo_fail, 'init')

    async def fail_after_write(messages, tools, **kwargs):
        (repo_fail / 'f.txt').write_text('modified before fail\n', encoding='utf-8')
        raise RuntimeError('model exploded')

    model4 = AsyncMock()
    model4.generate.side_effect = fail_after_write
    async with RagAgentService(
        model=model4, mcp_servers=(_fake_fs_server(repo_fail),),
        include_knowledge=False, memory_directory=tmp_path / 'a4', personas_dir='',
    ) as svc4:
        res4 = await svc4.query_result('hi', 's4', request_id='r4')
        assert res4.status is TaskStatus.FAILED
        assert len(res4.changes) == 1
        assert res4.changes[0]['path'] == 'f.txt'
        st4, ev4 = terminal_event(res4)
        assert st4 == 'failed'
        assert ev4['changes'][0]['path'] == 'f.txt'
        assert (await svc4.session_turns('s4'))[0]['changes'][0]['path'] == 'f.txt'


def test_changes_truncates_over_200_files_with_more_entry(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / 'many')
    (repo / 'base.txt').write_text('base\n', encoding='utf-8')
    _commit(repo, 'init')
    git = GitAccess.detect(repo)
    assert git is not None
    before = git.snapshot()
    assert before is not None
    total = CHANGES_MAX_LISTED + 5
    for i in range(total):
        (repo / f'file_{i:03d}.txt').write_text('line\n', encoding='utf-8')
    after = git.snapshot()
    assert after is not None
    items = git.changes(before, after)
    assert len(items) == CHANGES_MAX_LISTED + 1
    assert items[-1] == {'path': None, 'more': 5}

    # Over CHANGES_MAX_TRACKED returns None
    import app.tools.git_access as git_mod
    monkeypatch.setattr(git_mod, 'CHANGES_MAX_TRACKED', 5)
    assert git.snapshot() is None


# ---- 8. Web static checks, CLI report & --show-limits ----------------------------------


def test_app_js_changes_ui_and_security_invariants():
    source = (STATIC / 'app.js').read_text(encoding='utf-8')
    assert 'renderChanges' in source
    assert '任务期间工作目录里的改动' in source
    assert '任务前已有改动' in source
    assert '个文件没有列出' in source
    scrubbed = source.replace("const SVG_NS = 'http://www.w3.org/2000/svg';", '')
    for forbidden in ('localStorage', 'innerHTML', 'outerHTML', 'eval(', 'http://', 'https://'):
        assert forbidden not in scrubbed, f'forbidden substring {forbidden!r} found in app.js'
    css = (STATIC / 'app.css').read_text(encoding='utf-8')
    assert '.changes-box' in css
    assert 'overflow-wrap: anywhere' in css


def test_cli_report_prints_changes_and_show_limits_has_git_group():
    res = AgentRunResult(
        task_id='t1',
        status=TaskStatus.COMPLETED,
        content='完成',
        steps=(),
        execution_count=1,
        replan_count=0,
        changes=(
            {'path': 'app/x.py', 'status': 'modified', 'added': 3, 'deleted': 1, 'preexisting': False},
            {'path': 'notes.md', 'status': 'added', 'added': 12, 'deleted': 0, 'preexisting': True},
            {'path': 'pic.png', 'status': 'added', 'added': None, 'deleted': None, 'preexisting': False},
            {'path': None, 'more': 4},
        ),
    )
    out: list[str] = []
    report(res, out.append)
    joined = '\n'.join(out)
    assert '任务期间工作目录里的改动：' in joined
    assert '  修改 app/x.py（+3 -1）' in joined
    assert '  新增 notes.md（+12 -0，任务前已有改动）' in joined
    assert '  新增 pic.png（二进制）' in joined
    assert '  还有 4 个文件没有列出' in joined

    args = build_parser().parse_args(['--show-limits'])
    limits = show_limits(args)
    assert 'Git\t' in limits
    assert f'{GIT_OUTPUT_BYTES // 1024} KB / {GIT_TIMEOUT_SECONDS} 秒' in limits
    assert f'{GIT_LOG_DEFAULT} / {GIT_LOG_MAX} 条' in limits
    assert f'{GIT_BLAME_DEFAULT_LINES} / {GIT_BLAME_MAX_LINES} 行' in limits
    assert (
        f'{CHANGES_MAX_TRACKED} 个 / {CHANGES_MAX_LISTED} 个 / '
        f'{CHANGES_HASH_MAX_BYTES // (1024 * 1024)} MB'
    ) in limits
