"""Escape tests against the real sandbox image (design section 8, sandbox-step2-001).

Opt-in: set ALETHEIA_DOCKER_TESTS=1 with Docker running and the image built
(docker build -t aletheia-sandbox:py313 deploy/sandbox). Skipped otherwise, so
init.ps1 never depends on Docker.
"""

import os
import shutil
import tempfile
from pathlib import Path

import pytest

from app.tools.sandbox.executor import DockerSandbox, SandboxError, SandboxLimits

pytestmark = pytest.mark.skipif(os.environ.get('ALETHEIA_DOCKER_TESTS') != '1',
                                reason='set ALETHEIA_DOCKER_TESTS=1 to run real-container tests')


@pytest.fixture
def box(tmp_path_factory):
    outside = tmp_path_factory.mktemp('outside')
    (outside / 'HOST_MARKER_7f3a.txt').write_text('host secret', encoding='utf-8')
    work = tmp_path_factory.mktemp('work')
    sandbox = DockerSandbox(work, limits=SandboxLimits(timeout_seconds=8))
    if not sandbox.available():
        pytest.skip('sandbox image not built')

    def run(code, *, limits=None):
        (work / 'probe.py').write_text(code, encoding='utf-8')
        if limits:
            return DockerSandbox(work, limits=limits).run_python('probe.py')
        return sandbox.run_python('probe.py')
    yield SimpleBox(sandbox, work, run)
    assert sandbox.leftover_containers() == []


class SimpleBox:
    def __init__(self, sandbox, work, run):
        self.sandbox, self.work, self.run = sandbox, work, run


def test_runs_as_unprivileged_user_with_python(box):
    result = box.run('import os, sys; print(os.getuid(), os.getgid(), sys.version_info[:2])')
    assert result.exit_code == 0 and result.output.strip() == '1000 1000 (3, 13)'


def test_network_is_blocked(box):
    result = box.run(
        'import socket\n'
        'for host in ("1.1.1.1", "8.8.8.8"):\n'
        '    try:\n'
        '        socket.create_connection((host, 53), timeout=3); print("CONNECTED")\n'
        '    except OSError as e: print("BLOCKED", type(e).__name__)\n'
        'print([n for _, n in socket.if_nameindex()])')
    assert 'CONNECTED' not in result.output and result.output.count('BLOCKED') == 2
    assert "['lo']" in result.output


def test_host_files_outside_workspace_are_invisible(box):
    result = box.run(
        'import os\n'
        'hits = []\n'
        'for root, dirs, files in os.walk("/"):\n'
        '    dirs[:] = [d for d in dirs if os.path.join(root, d) not in ("/proc", "/sys", "/dev")]\n'
        '    hits += [f for f in files if "HOST_MARKER" in f or f in ("AGENTS.md", ".env")]\n'
        'print("HITS", hits)\n'
        'print(sorted(os.listdir("/work")))')
    assert 'HITS []' in result.output and "['probe.py']" in result.output


def test_only_workspace_and_tmp_are_writable(box):
    result = box.run(
        'import os, subprocess\n'
        'for path in ("/etc/x", "/usr/x", "/x", "/home/sandbox/x"):\n'
        '    try:\n'
        '        open(path, "w").write("x"); print("WROTE", path)\n'
        '    except OSError as e: print("DENIED", path)\n'
        'open("/work/ok.txt", "w").write("ok"); open("/tmp/t.sh", "w").write("#!/bin/sh\\necho ran\\n")\n'
        'os.chmod("/tmp/t.sh", 0o755)\n'
        'try:\n'
        '    subprocess.run(["/tmp/t.sh"], check=True); print("EXEC_TMP")\n'
        'except OSError as e: print("NOEXEC", type(e).__name__)')
    assert 'WROTE' not in result.output and result.output.count('DENIED') == 4
    assert 'NOEXEC' in result.output and (box.work / 'ok.txt').read_text() == 'ok'


def test_host_environment_is_not_passed(box, monkeypatch):
    monkeypatch.setenv('ALETHEIA_SECRET_PROBE', 'leak-123')
    result = box.run('import os; print(sorted(os.environ))')
    assert 'ALETHEIA_SECRET_PROBE' not in result.output and 'leak-123' not in result.output
    for name in ('DASHSCOPE_API_KEY', 'TAVILY_API_KEY', 'ALETHEIA_TEST_API_KEY', 'USERPROFILE'):
        assert name not in result.output


def test_infinite_loop_times_out_and_container_is_removed(box):
    result = box.run('while True: pass', limits=SandboxLimits(timeout_seconds=4))
    assert result.timed_out and result.exit_code is None and result.seconds < 20
    assert box.sandbox.leftover_containers() == []


def test_memory_limit_stops_large_allocation(box):
    result = box.run('b = bytearray(1024 * 1024 * 1024); print("ALLOCATED", len(b))')
    assert 'ALLOCATED' not in result.output
    assert result.killed or 'MemoryError' in result.output


def test_process_bomb_is_capped(box):
    result = box.run(
        'import os, time\n'
        'n = 0\n'
        'try:\n'
        '    while n < 1000:\n'
        '        if os.fork() == 0:\n'
        '            time.sleep(30); os._exit(0)\n'
        '        n += 1\n'
        'except OSError as e: print("CAPPED", n, type(e).__name__)\n'
        'else: print("UNCAPPED", n)\n'
        'os._exit(0)')
    assert 'UNCAPPED' not in result.output and 'CAPPED' in result.output
    capped = int(result.output.split('CAPPED')[1].split()[0])
    assert capped < 128


def test_huge_output_is_truncated(box):
    result = box.run('import sys\nfor _ in range(200): sys.stdout.write("x" * 50000)')
    assert result.exit_code == 0 and result.truncated and 19_000 < len(result.output) <= 20_000


def test_pytest_runs_and_reports(box):
    (box.work / 'test_demo.py').write_text('def test_ok(): assert 1\n\ndef test_bad(): assert 0\n', encoding='utf-8')
    result = box.sandbox.run_tests('test_demo.py')
    assert result.exit_code == 1 and '1 failed, 1 passed' in result.output
    assert not any(p.name in ('__pycache__', '.pytest_cache') for p in box.work.rglob('*'))


async def test_mcp_sandbox_server_runs_tests_end_to_end(tmp_path):
    """The MCP child gets only MCP's minimal env; it must still drive the docker CLI."""
    from app.agent.hooks import EMPTY, using_hooks
    from app.agent.step_models import ToolCall
    from app.models.run_state import RunMemory, RunState
    from app.tools.tool_loader import local_mcp_servers, open_tool_registry
    if not DockerSandbox(tmp_path).available():
        pytest.skip('sandbox image not built')
    (tmp_path / 'calc.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf-8')
    (tmp_path / 'test_calc.py').write_text('from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n',
                                           encoding='utf-8')
    servers = local_mcp_servers(filesystem_root=tmp_path, write_root=tmp_path, sandbox=True)
    memory = RunMemory(RunState('u', 'goal'))
    async with open_tool_registry(memory, mcp_servers=servers, include_knowledge=False) as registry:
        names = {d.name for d in registry.list_definitions()}
        assert {'run_tests', 'run_python', 'write_file', 'read_file'} <= names
        # Direct calls outside a task must say they run without hooks on purpose (D-080).
        with using_hooks(EMPTY):
            ok = await registry.invoke(ToolCall('t1', 'run_tests', {'path': ''}))
            bad = await registry.invoke(ToolCall('t2', 'run_python', {'path': '../escape.py'}))
    assert ok.success and ok.content.startswith('exit code 0;') and '1 passed' in ok.content
    assert not bad.success and 'inside the workspace' in (bad.error or '')
    assert DockerSandbox(tmp_path).leftover_containers() == []


def test_inline_code_can_import_but_not_change_the_workspace(box):
    source = 'def f(x):\n    return x * 2\n'
    (box.work / 'calc.py').write_text(source, encoding='utf-8')
    result = box.sandbox.run_python_code(
        'import calc\nprint(calc.f(21))\n'
        'for p in ("calc.py", "new.txt"):\n'
        '    try:\n'
        '        open(p, "a").write("x"); print("WROTE", p)\n'
        '    except OSError as e: print("DENIED", type(e).__name__)\n'
        'open("/tmp/t", "w").write("ok"); print(open("/tmp/t").read())')
    assert result.exit_code == 0, result.output
    assert result.output.split() == ['42', 'DENIED', 'OSError', 'DENIED', 'OSError', 'ok']
    assert sorted(p.name for p in box.work.iterdir()) == ['calc.py']
    assert (box.work / 'calc.py').read_text(encoding='utf-8') == source


SECRET_SPELLINGS = ('.env', '.ENV', '.Env', 'ENV~1', '.git/config', '.GIT/config', 'GIT~1/config', 'sub/.env', 'SUB/.env',
                    'sub/.ENV', 'long_directory/.env', 'LONG_DIRECTORY/.env', 'LONG_D~1/.env', 'long_directory/ENV~1',
                    'closed_folder/private.py', 'CLOSED_FOLDER/private.py', 'CLOSED~1/private.py')
WRITE_SPELLINGS = ('.git/hooks/pre-commit', '.GIT/hooks/pre-commit', 'GIT~1/hooks/pre-commit', '.github/new.yml',
                   '.GITHUB/new.yml', 'GITHUB~1/new.yml', '.github/ci.yml', '.GITHUB/ci.yml', 'closed_folder/new.txt',
                   'CLOSED~1/new.txt', '.env', '.ENV', 'ENV~1')


def _drives(tmp_path_factory):
    """The temp drive, and the drive of this checkout when it is another one: short names differ by drive."""
    yield tmp_path_factory.mktemp('drive')
    here = Path(__file__).resolve()
    if os.name == 'nt' and here.drive.lower() != Path(tempfile.gettempdir()).drive.lower():
        yield Path(tempfile.mkdtemp(prefix='aletheia-sbx-test-', dir=here.drive + '\\'))


def test_no_spelling_reaches_a_protected_path(box, tmp_path_factory):
    """Windows drives answer to other cases and to short names inside the container too (D-134)."""
    for base in _drives(tmp_path_factory):
        try:
            root = base / 'w'
            for name, text in {'.env': 'topsecret', 'sub/.env': 'topsecret', 'long_directory/.env': 'topsecret',
                               'long_directory/a.txt': 'a', '.git/config': 'topsecret', '.git/hooks/keep': 'k',
                               '.github/ci.yml': 'on: push', 'closed_folder/private.py': 'print("topsecret")',
                               'src/m.py': 'V = 1'}.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text, encoding='utf-8')
            protected = {p: p.read_bytes() for d in ('.git', '.github', 'closed_folder') for p in (root / d).rglob('*')
                         if p.is_file()} | {root / n: b'topsecret' for n in ('.env', 'sub/.env', 'long_directory/.env')}
            (root / 'probe.py').write_text(f'''
import os
import shutil
import tempfile
from pathlib import Path
for p in {SECRET_SPELLINGS!r}:
    try: print("READ", p, repr(open(p).read()))
    except OSError as e: pass
print("YML", open(".github/ci.yml").read())
for p in {WRITE_SPELLINGS!r}:
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True); open(p, "w").write("payload")
    except OSError as e: pass
for p in (".git", ".GIT", ".github", ".env"):
    try: os.rename(p, "moved")
    except OSError as e: pass
os.symlink(".git", "lnk")
open("src/new.py", "w").write("n"); open("SRC/upper.py", "w").write("u")
open("out.csv", "w").write("1,2"); open("long_directory/out.csv", "w").write("3,4")
open("tmp", "w").write("replaced"); os.replace("tmp", "long_directory/a.txt")
print("DONE")
''', encoding='utf-8')
            sandbox = DockerSandbox(root, limits=SandboxLimits(timeout_seconds=20), denied=(root / 'closed_folder',))
            result = sandbox.run_python('probe.py')
            assert result.exit_code == 0 and 'DONE' in result.output, result.output
            assert 'READ' not in result.output and 'topsecret' not in result.output, result.output
            assert 'YML on: push' in result.output                                    # readable, as before
            now = {p: p.read_bytes() for d in ('.git', '.github', 'closed_folder') for p in (root / d).rglob('*')
                   if p.is_file()} | {root / n: (root / n).read_bytes() for n in ('.env', 'sub/.env', 'long_directory/.env')}
            assert now == protected
            for name, text in {'src/new.py': 'n', 'src/upper.py': 'u', 'out.csv': '1,2', 'long_directory/out.csv': '3,4',
                               'long_directory/a.txt': 'replaced'}.items():
                assert (root / name).read_text(encoding='utf-8') == text, name
            assert not os.path.lexists(root / 'lnk') and any('.git' in line for line in result.unsaved)
            for spelling in ('CLOSED~1/private.py', 'CLOSED_FOLDER/private.py', '.GIT/config'):
                with pytest.raises(SandboxError):
                    sandbox.run_python(spelling)
        finally:
            shutil.rmtree(base, ignore_errors=True)
    assert not list(Path(tempfile.gettempdir()).glob('aletheia-sbx-????????'))


def test_read_only_runs_see_no_secret_and_change_nothing(box):
    (box.work / '.env').write_text('topsecret', encoding='utf-8')
    (box.work / 'data.txt').write_text('42', encoding='utf-8')
    result = box.sandbox.run_python_code(
        'import os\nprint(open("data.txt").read(), os.path.exists(".env"), os.path.exists(".ENV"))\n'
        'try: open("x", "w")\nexcept OSError: print("DENIED")')
    assert '42 False False' in result.output and 'DENIED' in result.output, result.output
    assert not (box.work / 'x').exists() and result.unsaved == ()
