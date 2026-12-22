"""What a sandbox run is shown, and what comes back from it (D-134). No Docker: the launcher is faked and
plays the container by changing the skeleton folder. Real containers: tests/test_sandbox_docker.py."""

import io
import os
from pathlib import Path

import pytest

from app.tools.sandbox import workspace_view
from app.tools.sandbox.executor import DockerSandbox, SandboxError, SandboxLimits


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / 'w'
    files = {
        '.env': 'SECRET', '.env.example': 'KEY=', '.git/config': 'SECRET', 'server.pem': 'SECRET', 'main.py': 'print(1)',
        'src/pkg/a.py': 'A', 'conf/.ENV': 'SECRET', 'conf/deep/x.key': 'SECRET', 'conf/deep/b.txt': 'b', 'conf/c.txt': 'c',
        'conf/plain/d.txt': 'd', '.github/ci.yml': 'on: push', '.vscode/tasks.json': '{}', '.vscode/my.key': 'SECRET',
        'sitecustomize.py': 's', 'closed/p.txt': 'SECRET', 'node_modules/x/.env': 'not scanned',
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding='utf-8')
    return root


class Container:
    """A fake docker launcher. act(work) plays the container on the skeleton folder."""

    def __init__(self, act=lambda work: None, hang=False):
        self.act, self.hang, self.mounts, self.shown, self.work = act, hang, {}, {}, None

    def __call__(self, command, **kwargs):
        volumes = [command[i + 1] for i, part in enumerate(command) if part == '--volume']
        for volume in volumes:
            source, target, mode = volume.rsplit(':', 2)
            self.mounts[target] = (source, mode)
        assert '/tmp:rw' in ' '.join(command) and command.count('--tmpfs') == 1
        self.work = Path(self.mounts.pop('/work')[0])
        self.shown = {p.relative_to(self.work).as_posix(): p.read_bytes() for p in self.work.rglob('*') if p.is_file()}
        self.act(self.work)
        return Process(self.hang)


class Process:
    returncode = 0

    def __init__(self, hang):
        self.stdout, self.hang = io.BytesIO(b'ok\n'), hang

    def wait(self, timeout=None):
        if self.hang:
            import subprocess
            self.hang = False
            raise subprocess.TimeoutExpired('docker', timeout)

    def kill(self):
        pass


def sandbox(workspace, container, **kw):
    return DockerSandbox(workspace, popen=container, run=lambda *a, **k: None, denied=(workspace / 'closed',), **kw)


def tree(root):
    return {p.relative_to(root).as_posix(): p.read_text(encoding='utf-8') for p in root.rglob('*') if p.is_file()}


# ---- shown ----

def test_protected_and_closed_paths_are_not_mounted_at_all(workspace):
    container = Container()
    before = tree(workspace)
    result = sandbox(workspace, container).run_python('main.py')
    root = workspace.resolve()
    assert container.mounts == {
        '/work/src': (str(root / 'src'), 'rw'), '/work/conf/plain': (str(root / 'conf/plain'), 'rw'),
        '/work/node_modules': (str(root / 'node_modules'), 'rw'), '/work/.github': (str(root / '.github'), 'ro'),
        '/work/.vscode/tasks.json': (str(root / '.vscode/tasks.json'), 'ro'),
        '/work/sitecustomize.py': (str(root / 'sitecustomize.py'), 'ro')}
    assert container.shown == {'.env.example': b'KEY=', 'main.py': b'print(1)', 'conf/c.txt': b'c', 'conf/deep/b.txt': b'b',
                               '.vscode/tasks.json': b'', 'sitecustomize.py': b''}      # empty: covered by its mount
    assert not container.work.parent.exists()
    assert result.unsaved == () and 'not saved' not in result.summary() and tree(workspace) == before


def test_read_only_runs_mount_everything_read_only_and_save_nothing(workspace):
    container = Container(lambda work: (work / 'main.py').write_text('changed', encoding='utf-8'))
    before = tree(workspace)
    result = sandbox(workspace, container).run_python_code('1')
    assert {mode for _, mode in container.mounts.values()} == {'ro'}
    assert '/work/.github' in container.mounts and not any('SECRET' in str(v) for v in container.shown.values())
    assert result.unsaved == () and tree(workspace) == before


def test_a_workspace_without_protected_paths_is_mounted_as_it_is(tmp_path):
    (tmp_path / 'main.py').write_text('print(1)', encoding='utf-8')
    container = Container()
    DockerSandbox(tmp_path, popen=container).run_python('main.py')
    assert container.work == tmp_path.resolve() and container.mounts == {}


def test_a_closed_folder_inside_a_skipped_folder_is_left_out(workspace):
    (workspace / 'node_modules/shut').mkdir()
    (workspace / 'node_modules/shut/p.txt').write_text('SECRET', encoding='utf-8')
    container = Container()
    DockerSandbox(workspace, popen=container, denied=(workspace / 'node_modules/shut',)).run_python('main.py')
    assert '/work/node_modules' not in container.mounts
    assert not any('shut' in name for name in (*container.mounts, *container.shown))


def test_a_folder_that_cannot_be_checked_is_shown_empty(workspace, monkeypatch):
    scandir = os.scandir

    def refuse(path):
        if Path(path).name == 'pkg':
            raise PermissionError('no access')
        return scandir(path)
    monkeypatch.setattr(workspace_view.os, 'scandir', refuse)
    container = Container()
    sandbox(workspace, container).run_python('main.py')
    assert not any(target.startswith('/work/src') for target in container.mounts)
    assert not any(name.startswith('src') for name in container.shown)


def test_large_files_are_mounted_instead_of_copied(workspace, monkeypatch):
    monkeypatch.setattr(workspace_view, 'COPY_FILE_BYTES', 4)
    container = Container()
    sandbox(workspace, container).run_python('main.py')
    assert container.mounts['/work/main.py'] == (str(workspace.resolve() / 'main.py'), 'rw')
    monkeypatch.setattr(workspace_view, 'COPY_FILE_BYTES', 100)
    monkeypatch.setattr(workspace_view, 'COPY_TOTAL_BYTES', 5)
    container = Container()
    sandbox(workspace, container).run_python('main.py')
    assert sum(map(len, container.shown.values())) <= 5 and '/work/main.py' in container.mounts


def test_too_many_mounts_and_too_many_entries_are_refused(workspace, monkeypatch):
    from app.tools.sandbox import executor
    started = Container()
    monkeypatch.setattr(executor, 'COMMAND_CHARS', 700)
    with pytest.raises(SandboxError, match='too many folders'):
        sandbox(workspace, started).run_python('main.py')
    monkeypatch.setattr(executor, 'MASK_SCAN_LIMIT', 5)
    with pytest.raises(SandboxError, match='too many files'):
        sandbox(workspace, started).run_python('main.py')
    assert started.work is None


# ---- saved ----

def test_changed_and_new_files_come_back(workspace):
    def act(work):
        (work / 'main.py').write_text('changed', encoding='utf-8')
        (work / 'conf/deep/b.txt').unlink()                              # a deletion stays in the run
        (work / 'out/sub').mkdir(parents=True)
        (work / 'out/sub/new.csv').write_text('1,2', encoding='utf-8')
        (work / 'src').joinpath('by_other_case.py').write_text('u', encoding='utf-8')     # SRC/... lands here
    before = tree(workspace)
    result = sandbox(workspace, Container(act)).run_python('main.py')
    assert result.unsaved == ()
    assert tree(workspace) == before | {'main.py': 'changed', 'out/sub/new.csv': '1,2', 'src/by_other_case.py': 'u'}


def test_a_run_that_timed_out_is_saved_too(workspace):
    container = Container(lambda work: (work / 'part.txt').write_text('half', encoding='utf-8'), hang=True)
    result = sandbox(workspace, container, limits=SandboxLimits(timeout_seconds=1)).run_python('main.py')
    assert result.timed_out and tree(workspace)['part.txt'] == 'half'


def test_protected_places_are_never_written_back(workspace):
    def act(work):
        for name in ('.env', '.GIT/hooks/pre-commit', 'conf/.env', 'closed/n.txt', 'CLOSED/n.txt', '.github/new.yml',
                     '.idea/run.xml', 'usercustomize.py', 'x.pth'):
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text('payload', encoding='utf-8')
    before = tree(workspace)
    result = sandbox(workspace, Container(act)).run_python('main.py')
    assert tree(workspace) == before
    text = result.summary()
    assert text.startswith('exit code 0;') and '[host: not saved to the workspace: ' in text
    assert '.env (path is protected' in text and str(workspace) not in text
    assert len(result.unsaved) >= 8


def test_the_users_own_change_during_the_run_wins(workspace):
    def act(work):
        (work / 'main.py').write_text('from the sandbox', encoding='utf-8')
        (work / 'both.txt').write_text('from the sandbox', encoding='utf-8')
        (workspace / 'main.py').write_text('from the user', encoding='utf-8')
        (workspace / 'both.txt').write_text('from the user', encoding='utf-8')
    result = sandbox(workspace, Container(act)).run_python('main.py')
    files = tree(workspace)
    assert files['main.py'] == files['both.txt'] == 'from the user'
    assert result.unsaved == ('both.txt (the workspace has another version)', 'main.py (the workspace has another version)')


def test_links_are_not_written_back_and_the_note_is_short(workspace, tmp_path):
    def act(work):
        try:
            os.symlink(tmp_path, work / 'link', target_is_directory=True)
        except OSError:
            import _winapi
            _winapi.CreateJunction(str(tmp_path), str(work / 'link'))
        for i in range(30):
            (work / f'k{i:02}.pem').write_text('x', encoding='utf-8')
    (tmp_path / 'outside.txt').write_text('stay', encoding='utf-8')
    result = sandbox(workspace, Container(act)).run_python('main.py')
    assert not os.path.lexists(workspace / 'link') and 'link (links are not allowed)' in result.unsaved
    assert '; and 21 more]' in result.summary()
    assert (tmp_path / 'outside.txt').read_text(encoding='utf-8') == 'stay'   # cleaning up follows no link


def test_a_folder_that_is_a_link_on_the_host_is_not_written_through(workspace, tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    try:
        os.symlink(outside, workspace / 'jump', target_is_directory=True)
    except OSError:
        import _winapi
        _winapi.CreateJunction(str(outside), str(workspace / 'jump'))

    def act(work):
        assert not (work / 'jump').exists()
        (work / 'jump').mkdir()
        (work / 'jump/x.txt').write_text('x', encoding='utf-8')
    result = sandbox(workspace, Container(act)).run_python('main.py')
    assert list(outside.iterdir()) == [] and result.unsaved


def test_a_failed_start_leaves_no_folder_behind(workspace):
    seen = []

    def fail(command, **kw):
        seen.append(Path(next(part for part in command if part.endswith(':/work:rw'))[:-len(':/work:rw')]))
        raise OSError('no docker')
    with pytest.raises(SandboxError, match='docker'):
        sandbox(workspace, fail).run_python('main.py')
    assert seen and not seen[0].parent.exists()


# ---- run paths ----

def test_run_paths_use_the_real_name(workspace):
    box = sandbox(workspace, Container())
    if os.name == 'nt':
        assert box._workspace_path('SRC/PKG/A.PY', kind='file') == '/work/src/pkg/a.py'
    for path in ('closed/p.txt', '.git/config', '.env'):
        with pytest.raises(SandboxError, match='closed|protected'):
            box._workspace_path(path, kind='any')
    assert box._workspace_path('.', kind='any') == '/work'
