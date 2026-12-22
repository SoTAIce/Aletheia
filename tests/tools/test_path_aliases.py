"""One file, several Windows names: protected and closed paths stay closed under all of them (D-132)."""

import os
from pathlib import Path

import pytest

from app.agent.permission_rules import RuleGate, parse_permission_rules
from app.tools.filesystem import file_access
from app.tools.filesystem.file_access import DENIED_MESSAGE, PROTECTED_MESSAGE, FileAccess

LONG_NAMES = ('.git', '.env', '.github', 'closed_folder', 'long_file_name.txt', 'long_directory')


def short_name(path: Path) -> str:
    import ctypes
    buffer = ctypes.create_unicode_buffer(1000)
    ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    return Path(buffer.value).name


@pytest.fixture
def root(tmp_path):
    root = tmp_path / 'w'
    for name in ('.git/hooks', '.github', 'closed_folder', 'long_directory'):
        (root / name).mkdir(parents=True)
    for name in ('.env', 'long_file_name.txt', 'closed_folder/keep_this.txt', 'long_directory/.env'):
        (root / name).write_text('abc', encoding='utf-8')
    return root


@pytest.fixture
def short(root):
    if os.name != 'nt':
        pytest.skip('DOS short names exist on Windows only')
    names = {name: short_name(root / name) for name in LONG_NAMES}
    if any(names[name] == name for name in LONG_NAMES):
        pytest.skip('this drive makes no short names')
    return names


def access(root):
    return FileAccess(root, write_root=root, denied=(root / 'closed_folder',))


def tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}


# ---- real short names ----

@pytest.mark.parametrize('parts, message', [
    (('.git', 'hooks', 'pre-commit'), PROTECTED_MESSAGE), (('.git', 'new.txt'), PROTECTED_MESSAGE),
    (('.github', 'w.yml'), PROTECTED_MESSAGE), (('.env',), PROTECTED_MESSAGE),
    (('long_directory', '.env'), PROTECTED_MESSAGE),
    (('closed_folder', 'new.txt'), DENIED_MESSAGE), (('closed_folder', 'keep_this.txt'), DENIED_MESSAGE)])
def test_short_names_do_not_reach_protected_or_closed_paths(root, short, parts, message):
    before = tree(root)
    path = '/'.join(short.get(part, part) for part in parts)
    with pytest.raises(PermissionError) as wrote:
        access(root).write_file(path, 'payload', overwrite=True)
    with pytest.raises(PermissionError) as created:
        access(root).write_file(path, 'payload')
    with pytest.raises(PermissionError) as edited:
        access(root).edit_file(path, 'abc', 'payload')
    assert {str(e.value) for e in (wrote, created, edited)} == {message}
    assert tree(root) == before


def test_an_ordinary_file_keeps_its_long_name(root, short):
    access(root).edit_file(short['long_file_name.txt'], 'abc', 'edited')
    access(root).write_file(f"{short['long_directory']}/new.txt", 'x')
    files = tree(root)
    assert files['long_file_name.txt'] == b'edited' and files['long_directory/new.txt'] == b'x'
    assert not any('~' in name for name in files)


# ---- any machine ----

def test_the_real_name_decides(root, monkeypatch):
    """The same check without short names on the drive: realpath reports another name."""
    real = os.path.realpath
    monkeypatch.setattr(file_access.os.path, 'realpath', lambda path, **kw: real(
        str(path).replace('ALIAS~1', '.git').replace('ALIAS~2', 'closed_folder')))
    (root / 'ALIAS~1').mkdir()
    (root / 'ALIAS~2').mkdir()
    for path, message in (('ALIAS~1/hook', PROTECTED_MESSAGE), ('ALIAS~2/a.txt', DENIED_MESSAGE)):
        with pytest.raises(PermissionError) as refused:
            access(root).write_file(path, 'x')
        assert str(refused.value) == message


def test_a_file_really_named_with_a_tilde_is_ordinary(root):
    access(root).write_file('notes~1.txt', 'one')
    access(root).edit_file('notes~1.txt', 'one', 'two')
    assert (root / 'notes~1.txt').read_text(encoding='utf-8') == 'two'


@pytest.mark.skipif(os.name != 'nt', reason='Windows ignores case')
def test_another_case_does_not_rename_the_file(root):
    access(root).edit_file('LONG_FILE_NAME.TXT', 'abc', 'edited')
    assert tree(root)['long_file_name.txt'] == b'edited'


# ---- permission rules ----

@pytest.mark.parametrize('path', ['PRIVAT~1/a.txt', 'private/A1B2C3~1.TXT', 'private./a.txt', 'private /a.txt', 'X~12'])
async def test_a_path_that_may_be_another_name_still_meets_ask_and_deny_rules(path):
    def gate(action, windows=True):
        rules = parse_permission_rules({'rule': [{'action': action, 'tool': 'read_file', 'path': 'private'}]})
        return RuleGate(rules, case_insensitive=windows)
    event = {'tool': 'read_file', 'effect': 'read', 'args_preview': {'path': path}}
    assert not (await gate('deny').check(event)).allow
    assert not (await gate('ask').check(event)).allow                  # nobody can answer here
    assert gate('allow')._matched_rules(event) == []
    if not path.startswith('private/'):
        assert (await gate('deny', windows=False).check(event)).allow  # elsewhere it is just a name


@pytest.mark.parametrize('path', ['src/a.txt', 'backup~old/a.txt', 'a_long_name~1/a.txt', 'v1.2.3~1', '~1', '.env.example', '.'])
async def test_ordinary_names_are_still_compared_as_written(path):
    rules = parse_permission_rules({'rule': [{'action': 'deny', 'tool': 'read_file', 'path': 'private'}]})
    event = {'tool': 'read_file', 'effect': 'read', 'args_preview': {'path': path}}
    assert (await RuleGate(rules, case_insensitive=True).check(event)).allow
