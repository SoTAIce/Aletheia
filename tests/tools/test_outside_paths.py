"""The file tools do not tell whether something exists where the model may not look (D-131)."""

import os
import subprocess
from pathlib import Path

import pytest

from app.tools.filesystem import file_access
from app.tools.filesystem.file_access import DENIED_MESSAGE, OUTSIDE_MESSAGE, PROTECTED_MESSAGE, FileAccess
from app.tools.filesystem.server import create_server
from app.tools.git_access import GitAccess


@pytest.fixture
def base(tmp_path):
    for name in ('root/sub', 'root/closed/in', 'root/.git/hooks', 'root/keys', 'outside/dir'):
        (tmp_path / name).mkdir(parents=True)
    for name in ('root/a.txt', 'root/sub/b.txt', 'root/closed/p.txt', 'root/.git/config', 'root/.env',
                 'root/keys/x.pem', 'outside/file.txt'):
        (tmp_path / name).write_text('word', encoding='utf-8')
    return tmp_path


def link(place: Path, target: Path) -> None:
    try:
        os.symlink(target, place, target_is_directory=True)
    except OSError:
        if os.name != 'nt':
            pytest.skip('links cannot be made here')
        import _winapi
        _winapi.CreateJunction(str(target), str(place))


def access(base):
    return FileAccess(base / 'root', denied=(base / 'root/closed',))


def calls(files):
    return {'list': files.list_directory, 'search': lambda path: files.search_files('word', path=path),
            'read': files.read_file}


def outcome(call, path):
    try:
        call(path)
    except Exception as exc:
        return type(exc), str(exc)
    return 'worked', path


# ---- outside the root ----

@pytest.mark.parametrize('tool', ['list', 'search'])
def test_every_outside_path_gets_the_same_answer(base, tool):
    call = calls(access(base))[tool]
    outside = base / 'outside'
    paths = [str(outside / name) for name in ('', 'dir', 'file.txt', 'missing', 'file.txt/under', 'bad?name')]
    paths += [f'../outside/{name}' for name in ('dir', 'file.txt', 'missing')]
    paths += ['..', '../..', 'sub/../../outside/file.txt', '../root2', 'Q:/x', 'Q:x', '//no-such-host/share/x', '/']
    if os.name != 'nt':
        paths = [p for p in paths if not p.startswith('Q:')]
    assert {outcome(call, path) for path in paths} == {(PermissionError, OUTSIDE_MESSAGE)}


def test_an_outside_path_is_refused_without_touching_the_disk(base, monkeypatch):
    files = access(base)

    def touched(*args, **kwargs):
        raise AssertionError('the disk was asked')
    monkeypatch.setattr(file_access.os.path, 'realpath', touched)
    monkeypatch.setattr(Path, 'resolve', touched)
    monkeypatch.setattr(Path, 'is_file', touched)
    for tool in ('list', 'search'):
        for path in (str(base / 'outside/file.txt'), '../outside', '//no-such-host/share/x'):
            assert outcome(calls(files)[tool], path) == (PermissionError, OUTSIDE_MESSAGE)


def test_a_link_that_leads_outside_does_not_tell_either(base):
    root = base / 'root'
    link(root / 'jump', base / 'outside')
    (base / 'gone').mkdir()
    link(root / 'dead', base / 'gone')
    (base / 'gone').rmdir()
    (root / '.git/config').unlink()
    (root / '.git/hooks').rmdir()
    (root / '.git').rmdir()
    subprocess.run(['git', 'init', '-q', str(root)], check=True, capture_output=True)
    git = GitAccess(root)
    tools = calls(access(base)) | {'diff': lambda path: git.diff(path=path), 'blame': git.blame}
    for name, call in tools.items():
        for path in ('jump/file.txt', 'jump/dir', 'jump/missing', 'dead', 'dead/x'):
            assert outcome(call, path)[1] == OUTSIDE_MESSAGE, (name, path)


# ---- protected and closed places inside the root ----

@pytest.mark.parametrize('tool', ['list', 'search', 'read'])
def test_protected_and_closed_places_do_not_tell_what_exists(base, tool):
    call = calls(access(base))[tool]
    for path in ('.env', '.netrc', 'sub/.env', '.git', '.git/config', '.git/missing', '.ssh', '.ssh/id_rsa',
                 'keys/x.pem', 'keys/y.pem'):
        assert outcome(call, path) == (PermissionError, PROTECTED_MESSAGE), path
    for path in ('closed', 'closed/p.txt', 'closed/in', 'closed/missing', 'closed/missing/deeper'):
        assert outcome(call, path) == (PermissionError, DENIED_MESSAGE), path


# ---- inside the root nothing changes ----

def test_paths_inside_the_root_still_work(base):
    files, root = access(base), base / 'root'
    link(root / 'inner', root / 'sub')
    paths = [str(root / 'sub'), 'sub', 'sub/../sub', '../root/sub', './sub/', 'inner']
    if os.name == 'nt':
        paths += ['SUB', str(root / 'sub').upper()]
    for path in paths:
        assert [e['name'] for e in files.list_directory(path)['entries']] == ['b.txt'], path
        assert [m['path'] for m in files.search_files('word', path=path)['matches']] == ['sub/b.txt'], path
    assert files.read_file('inner/b.txt') == 'word'
    assert [m['path'] for m in files.search_files('word', path='a.txt')['matches']] == ['a.txt']


def test_a_missing_path_inside_the_root_is_still_reported_as_missing(base):
    for name, call in calls(access(base)).items():
        for path in ('missing', 'sub/missing.txt', '.env.example'):
            assert outcome(call, path)[0] is FileNotFoundError, (name, path)
    assert outcome(calls(access(base))['list'], 'a.txt') == (ValueError, 'path must point to a directory')
    assert outcome(calls(access(base))['read'], 'sub') == (ValueError, 'path must point to a regular file')
    assert outcome(calls(access(base))['read'], str(base / 'outside/file.txt')) == (ValueError, 'path must be relative')


async def test_the_model_reads_the_same_text(base):
    server = create_server(base / 'root', denied=(base / 'root/closed',))
    texts = set()
    for tool, extra in (('list_directory', {}), ('search_files', {'pattern': 'word'})):
        for path in (str(base / 'outside/file.txt'), str(base / 'outside/missing'), '../outside', 'Q:/x'):
            with pytest.raises(Exception) as refused:
                await server.call_tool(tool, {'path': path, **extra})
            texts.add(str(refused.value).split(': ', 1)[1])
    assert texts == {OUTSIDE_MESSAGE}
