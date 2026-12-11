"""Deterministic tests (and opt-in real-container tests) for data analysis (D-112)."""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.agent.__main__ import build_parser, report, save_outputs_to_dir, show_limits
from app.agent.runtime import AgentRunResult
from app.agent.step_models import ModelTurn, ToolCall
from app.api.app import STATIC, create_app
from app.api.runs import terminal_event
from app.models.taskstate import TaskStatus
from app.services.conversation_archive import ConversationArchive
from app.services.rag_agent_service import RagAgentService
from app.tools.analysis_tool import (
    ANALYSIS_IMAGE,
    ANALYSIS_MEMORY,
    ANALYSIS_TIMEOUT_SECONDS,
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_SESSION_OUTPUT_BYTES,
    MAX_TOTAL_BYTES,
    AnalysisTool,
    parse_envelope,
    sanitize_filename,
    validate_file,
    wrapper_source,
)
from app.tools.context_archive_tool import ContextArchiveTool
from app.tools.sandbox.executor import (
    AnalysisRun,
    DockerSandbox,
    LABEL,
    SandboxError,
    SandboxLimits,
)

VALID_PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
VALID_SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>'
VALID_CSV = 'month,sales\n2026-01,120\n2026-02,180\n'.encode('utf-8')


class _FakeProc:
    def __init__(self, data: bytes = b'', returncode: int = 0):
        self.stdout = io.BytesIO(data)
        self.returncode = returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


class _FakeAnalysisSandbox:
    def __init__(self, runs, *, available=True):
        self._runs = list(runs)
        self._available = available
        self.calls = []
        self.inspect_calls = []

    def image_available(self, image: str) -> bool:
        self.inspect_calls.append(image)
        return self._available

    def run_analysis(self, code: str, *, wrapper_source: str, image: str, limits=None) -> AnalysisRun:
        self.calls.append((code, image, limits))
        nxt = self._runs.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _envelope_line(nonce: str, payload: dict) -> str:
    return f'ALETHEIA-ANALYSIS-{nonce} ' + json.dumps(payload, ensure_ascii=False, separators=(',', ':'))


# ---- 1. Executor command snapshot & run_analysis --------------------------------------


def test_existing_sandbox_build_command_unchanged(tmp_path):
    (tmp_path / 'main.py').write_text('print(1)\n', encoding='utf-8')
    sandbox = DockerSandbox(tmp_path)
    resolved = tmp_path.resolve()
    empty = str(tmp_path / 'empty')

    expected_rw = [
        'docker', 'run', '--rm', '--name', 'n1', '--label', LABEL,
        '--network', 'none',
        '--read-only', '--tmpfs', '/tmp:rw,noexec,nosuid,size=64m',
        '--user', '1000:1000', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
        '--memory', '512m', '--memory-swap', '512m', '--cpus', '1',
        '--pids-limit', '128',
        '--env', 'PYTHONDONTWRITEBYTECODE=1', '--env', 'HOME=/tmp',
        '--volume', f'{resolved}:/work:rw', '--workdir', '/work',
        'aletheia-sandbox:py313',
    ]
    expected_ro = [part.replace(':/work:rw', ':/work:ro') for part in expected_rw]

    assert sandbox.build_command(
        ['python', '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '--color=no'],
        'n1', workspace_mode='rw', empty_file=empty,
    ) == [*expected_rw, 'python', '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '--color=no']

    assert sandbox.build_command(
        ['python', '/work/main.py'],
        'n1', workspace_mode='rw', empty_file=empty,
    ) == [*expected_rw, 'python', '/work/main.py']

    assert sandbox.build_command(
        ['python', '-c', 'print(1)'],
        'n1', workspace_mode='ro', empty_file=empty,
    ) == [*expected_ro, 'python', '-c', 'print(1)']


def test_run_analysis_command_flags_and_image_available(tmp_path):
    captured = {}

    def popen(cmd, **kwargs):
        captured['cmd'] = cmd
        return _FakeProc(b'ok\n', returncode=0)

    inspected = []

    def run(cmd, **kwargs):
        inspected.append(cmd)
        rc = 0 if cmd[-1] == ANALYSIS_IMAGE else 1
        return SimpleNamespace(returncode=rc, stdout='')

    sandbox = DockerSandbox(tmp_path, popen=popen, run=run)
    assert sandbox.image_available(ANALYSIS_IMAGE) is True
    assert sandbox.image_available('missing:latest') is False
    assert inspected == [
        ['docker', 'image', 'inspect', ANALYSIS_IMAGE],
        ['docker', 'image', 'inspect', 'missing:latest'],
    ]

    src = wrapper_source()
    res = sandbox.run_analysis(
        'print(42)',
        wrapper_source=src,
        image=ANALYSIS_IMAGE,
        limits=SandboxLimits(timeout_seconds=ANALYSIS_TIMEOUT_SECONDS, memory=ANALYSIS_MEMORY, output_chars=40_000_000),
    )
    cmd = captured['cmd']
    assert '--network' in cmd and cmd[cmd.index('--network') + 1] == 'none'
    assert '--read-only' in cmd
    assert f'{tmp_path.resolve()}:/work:ro' in cmd
    assert cmd[cmd.index('--memory') + 1] == '1g'
    assert cmd[cmd.index('--memory-swap') + 1] == '1g'
    img_idx = cmd.index(ANALYSIS_IMAGE)
    assert cmd[img_idx + 1:img_idx + 4] == ['python', '-c', src]
    assert cmd[img_idx + 4] == res.nonce
    assert cmd[img_idx + 5] == 'print(42)'
    assert cmd[img_idx + 6] == str(ANALYSIS_TIMEOUT_SECONDS - 8)


@pytest.mark.parametrize('bad_code', ['', '   ', 'a\x00b', 'x' * 8001, None],
                         ids=['empty', 'spaces', 'nul', 'too_long', 'none'])
def test_run_analysis_rejects_invalid_code(tmp_path, bad_code):
    def never(*args, **kwargs):
        raise AssertionError('docker should not run')
    sandbox = DockerSandbox(tmp_path, popen=never)
    with pytest.raises(SandboxError, match='code'):
        sandbox.run_analysis(bad_code, wrapper_source='pass', image=ANALYSIS_IMAGE)


# ---- 2. In-container wrapper run directly with host Python ----------------------------


def _run_wrapper_locally(work_dir: Path, out_dir: Path, nonce: str, code: str, timeout: str = '15'):
    env = os.environ.copy()
    env['ALETHEIA_ANALYSIS_WORK_DIR'] = str(work_dir)
    env['ALETHEIA_ANALYSIS_OUT_DIR'] = str(out_dir)
    done = subprocess.run(
        [sys.executable, '-c', wrapper_source(), nonce, code, timeout],
        capture_output=True, text=True, encoding='utf-8', env=env, timeout=30, check=False,
    )
    return done


def test_wrapper_collects_regular_files_and_skips_dirs_ext_and_oversized(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    out = tmp_path / 'out'
    nonce = 'a1b2c3d4'
    code = (
        'import os\n'
        f'out = {str(out)!r}\n'
        'open(os.path.join(out, "ok.csv"), "w", encoding="utf-8", newline="\\n").write("a,b\\n1,2\\n")\n'
        'open(os.path.join(out, "bad.exe"), "wb").write(b"MZ")\n'
        'os.makedirs(os.path.join(out, "subdir"), exist_ok=True)\n'
        'open(os.path.join(out, "subdir", "nested.txt"), "w").write("nope")\n'
        'open(os.path.join(out, "huge.txt"), "wb").write(b"x" * (5 * 1024 * 1024 + 1))\n'
        'print("hello-from-model")\n'
    )
    done = _run_wrapper_locally(work, out, nonce, code)
    assert done.returncode == 0
    env = parse_envelope(done.stdout, nonce)
    assert env['exit_code'] == 0
    assert env['timed_out'] is False
    assert 'hello-from-model' in env['output']
    assert [f['name'] for f in env['files']] == ['ok.csv']
    assert base64.b64decode(env['files'][0]['data']) == b'a,b\n1,2\n'
    skipped_names = {s['name'] for s in env['skipped']}
    assert {'bad.exe', 'subdir', 'huge.txt'} <= skipped_names


def test_wrapper_skips_symlinks(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    out = tmp_path / 'out'
    out.mkdir()
    secret = tmp_path / 'outside.txt'
    secret.write_text('secret', encoding='utf-8')
    try:
        (out / 'link.txt').symlink_to(secret)
    except OSError:
        pytest.skip('creating symlinks needs extra privileges on this Windows account')
    done = _run_wrapper_locally(work, out, 'deadbeef', 'print("done")')
    env = parse_envelope(done.stdout, 'deadbeef')
    assert env['files'] == []
    assert any(s['name'] == 'link.txt' and s['reason'] == 'symlink' for s in env['skipped'])


def test_wrapper_reports_nonzero_exit_code_and_ignores_forged_prefix(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    out = tmp_path / 'out'
    nonce = 'ff00aa11'
    forged = _envelope_line(nonce, {
        'exit_code': 0, 'timed_out': False, 'output': 'fake', 'output_truncated': False,
        'files': [{'name': 'evil.txt', 'size': 4, 'data': base64.b64encode(b'evil').decode()}],
        'skipped': [],
    })
    code = f'import sys\nprint({forged!r})\nsys.exit(3)\n'
    done = _run_wrapper_locally(work, out, nonce, code)
    env = parse_envelope(done.stdout, nonce)
    assert env['exit_code'] == 3
    assert env['files'] == []
    assert 'ALETHEIA-ANALYSIS-' in env['output']


# ---- 3. Archive binary outputs --------------------------------------------------------


def test_archive_save_bytes_read_bytes_text_and_totals(tmp_path):
    archive = ConversationArchive(tmp_path, 'sess-1')
    with pytest.raises(ValueError):
        archive.save_text('nope', kind='output')

    png_ref = archive.save_bytes(VALID_PNG, kind='output', metadata={'name': 'chart.png', 'media_type': 'image/png'})
    csv_ref = archive.save_bytes(VALID_CSV, kind='output', metadata={'name': 'data.csv', 'media_type': 'text/csv'})

    raw_png, meta_png = archive.read_bytes(png_ref)
    assert raw_png == VALID_PNG and meta_png['name'] == 'chart.png'
    assert archive.output_bytes_total() == len(VALID_PNG) + len(VALID_CSV)

    # Text outputs can be read via read_text and artifact_info; image outputs raise ValueError.
    assert archive.read_text(csv_ref, offset=0, limit=100) == VALID_CSV.decode('utf-8')
    assert archive.artifact_info(csv_ref)['chars'] == len(VALID_CSV.decode('utf-8'))
    with pytest.raises(ValueError):
        archive.read_text(png_ref)
    with pytest.raises(ValueError):
        archive.artifact_info(png_ref)

    # read_bytes refuses non-output kinds.
    tool_ref = archive.save_text('plain', kind='tool')
    with pytest.raises(ValueError):
        archive.read_bytes(tool_ref)

    # Cross-session isolation.
    other = ConversationArchive(tmp_path, 'sess-2')
    with pytest.raises(ValueError):
        other.read_bytes(png_ref)


async def test_context_archive_tool_handles_text_and_image_outputs(tmp_path):
    archive = ConversationArchive(tmp_path, 'sess-cat')
    png_ref = archive.save_bytes(VALID_PNG, kind='output', metadata={'name': 'c.png', 'media_type': 'image/png'})
    csv_ref = archive.save_bytes(VALID_CSV, kind='output', metadata={'name': 'd.csv', 'media_type': 'text/csv'})
    tool = ContextArchiveTool(archive)

    ok = await tool.invoke({'ref': csv_ref})
    assert ok.success and '2026-01,120' in ok.content
    err = await tool.invoke({'ref': png_ref})
    assert not err.success and 'ValueError' in (err.error or '')


# ---- 4. Validation, envelope parsing & AnalysisTool -----------------------------------


def test_filename_sanitization_and_file_validation():
    assert sanitize_filename('../a b/销售-2026_1.png') == '销售-2026_1.png'
    assert sanitize_filename('.hidden.csv', index=2) == 'output-2.csv'
    assert sanitize_filename('!!!.txt', index=3) == 'output-3.txt'
    long_name = 'a' * 120 + '.csv'
    cleaned = sanitize_filename(long_name)
    assert len(cleaned) <= 100 and cleaned.endswith('.csv')

    assert validate_file('ok.png', VALID_PNG)[0:2] == ('ok.png', 'image/png')
    assert validate_file('bad.png', b'not-a-png')[2] == 'bad.png：不是有效的 PNG 文件'
    assert validate_file('ok.svg', VALID_SVG)[0:2] == ('ok.svg', 'image/svg+xml')
    assert validate_file('bad.svg', b'<html>no</html>')[2] == 'bad.svg：不是有效的 SVG 文件'
    assert validate_file('bad_bin.svg', b'\xff\xfe<svg/>')[2] == 'bad_bin.svg：不是有效的 SVG 文件'
    assert validate_file('bad.csv', b'\xff\xfe')[2] == 'bad.csv：不是有效的 UTF-8 文本文件'
    assert validate_file('x.exe', b'abc')[2] == 'x.exe：不支持的文件类型'
    assert validate_file('big.txt', b'a' * (MAX_FILE_BYTES + 1))[2] is not None


def test_parse_envelope_missing_or_corrupt():
    missing = parse_envelope('just plain stdout', 'abc')
    assert missing['files'] == [] and 'just plain stdout' in missing['output'] and missing['note']
    corrupt = parse_envelope('ALETHEIA-ANALYSIS-abc {not json', 'abc')
    assert corrupt['files'] == [] and corrupt['note']


async def test_analysis_tool_archives_files_previews_csv_and_omits_base64(tmp_path):
    archive = ConversationArchive(tmp_path, 'sess-tool')
    nonce = '11223344'
    png_b64 = base64.b64encode(VALID_PNG).decode('ascii')
    csv_lines = ['col1,col2'] + [f'r{i},{i}' for i in range(1, 30)]
    csv_bytes = ('\n'.join(csv_lines) + '\n').encode('utf-8')
    csv_b64 = base64.b64encode(csv_bytes).decode('ascii')
    raw = _envelope_line(nonce, {
        'exit_code': 0,
        'timed_out': False,
        'output': 'total=435',
        'output_truncated': False,
        'files': [
            {'name': 'chart.png', 'size': len(VALID_PNG), 'data': png_b64},
            {'name': 'summary.csv', 'size': len(csv_bytes), 'data': csv_b64},
            {'name': 'fake.png', 'size': 4, 'data': base64.b64encode(b'nope').decode('ascii')},
        ],
        'skipped': [{'name': 'big.bin', 'reason': 'unsupported extension'}],
    })
    sandbox = _FakeAnalysisSandbox([AnalysisRun(raw, False, nonce, 0, False, 1.5)])
    tool = AnalysisTool(sandbox, archive, 'task-1')

    out = await tool.invoke({'code': 'print("total=435")'})
    assert out.success is True
    assert 'exit code 0; 1.5s' in out.content
    assert 'total=435' in out.content
    assert 'chart.png (image/png' in out.content
    assert 'summary.csv (text/csv' in out.content
    assert 'r19,19' in out.content and 'r25,25' not in out.content
    assert 'fake.png：不是有效的 PNG 文件' in out.content
    assert 'big.bin：unsupported extension' in out.content
    assert png_b64 not in out.content and csv_b64 not in out.content
    assert len(tool.outputs) == 2

    saved_bytes, meta = archive.read_bytes(tool.outputs[0]['ref'])
    assert saved_bytes == VALID_PNG and meta['task_id'] == 'task-1' and len(meta['sha256']) == 64


async def test_analysis_tool_enforces_count_total_session_limits_and_sandbox_error(tmp_path, monkeypatch):
    archive = ConversationArchive(tmp_path, 'sess-limits')
    nonce = '55667788'
    twelve_files = [
        {'name': f'f{i}.txt', 'size': 2, 'data': base64.b64encode(b'ok').decode('ascii')}
        for i in range(12)
    ]
    raw = _envelope_line(nonce, {
        'exit_code': 0, 'timed_out': False, 'output': '', 'output_truncated': False,
        'files': twelve_files, 'skipped': [],
    })
    sandbox = _FakeAnalysisSandbox([
        AnalysisRun(raw, False, nonce, 0, False, 0.2),
        SandboxError('docker down'),
    ])
    tool = AnalysisTool(sandbox, archive, 'task-2')
    res = await tool.invoke({'code': 'pass'})
    assert res.success and len(tool.outputs) == MAX_FILES
    assert '超过单次 10 个文件上限' in res.content

    err = await tool.invoke({'code': 'pass'})
    assert not err.success and 'SandboxError' in (err.error or '') and 'docker down' not in (err.error or '')

    # Session output cap enforcement.
    monkeypatch.setattr('app.tools.analysis_tool.MAX_SESSION_OUTPUT_BYTES', archive.output_bytes_total() + 1)
    raw2 = _envelope_line(nonce, {
        'exit_code': 0, 'timed_out': False, 'output': '', 'output_truncated': False,
        'files': [{'name': 'over.txt', 'size': 5, 'data': base64.b64encode(b'12345').decode('ascii')}],
        'skipped': [],
    })
    tool2 = AnalysisTool(_FakeAnalysisSandbox([AnalysisRun(raw2, False, nonce, 0, False, 0.1)]), archive, 'task-3')
    res2 = await tool2.invoke({'code': 'pass'})
    assert res2.success and tool2.outputs == [] and '超过会话输出总量上限' in res2.content


# ---- 5. Service injection conditions, history turns, read_output & Web API ------------


async def test_service_injection_conditions_and_caching(tmp_path):
    seen_tools = []

    def make_model():
        model = AsyncMock()

        async def generate(messages, tools=None, **kwargs):
            seen_tools.append({t.name for t in (tools or ())})
            return ModelTurn('done')

        model.generate.side_effect = generate
        return model

    # 1. Sandbox off -> no run_analysis
    seen_tools.clear()
    async with RagAgentService(
        model=make_model(), mcp_servers=(), include_knowledge=False,
        memory_directory=tmp_path / 'mem1', default_workspace=str(tmp_path),
        sandbox_enabled=False,
    ) as svc:
        await svc.query_result('hi', 's1')
    assert 'run_analysis' not in seen_tools[0]

    # 2. Archive off -> no run_analysis
    seen_tools.clear()
    fake_sbx = _FakeAnalysisSandbox([], available=True)
    async with RagAgentService(
        model=make_model(), mcp_servers=(), include_knowledge=False,
        memory_directory='', default_workspace=str(tmp_path),
        sandbox_enabled=True, analysis_sandbox_factory=lambda ws, denied=(): fake_sbx,
    ) as svc:
        await svc.query_result('hi', 's1')
    assert 'run_analysis' not in seen_tools[0]

    # 3. Image missing -> no run_analysis
    seen_tools.clear()
    missing_sbx = _FakeAnalysisSandbox([], available=False)
    async with RagAgentService(
        model=make_model(), mcp_servers=(), include_knowledge=False,
        memory_directory=tmp_path / 'mem2', default_workspace=str(tmp_path),
        sandbox_enabled=True, analysis_sandbox_factory=lambda ws, denied=(): missing_sbx,
    ) as svc:
        await svc.query_result('hi', 's1')
        await svc.query_result('hi2', 's1')
    assert 'run_analysis' not in seen_tools[0]
    assert len(missing_sbx.inspect_calls) == 1  # cached

    # 4. All three met -> run_analysis injected, image check cached across runs
    seen_tools.clear()
    ok_sbx = _FakeAnalysisSandbox([], available=True)
    async with RagAgentService(
        model=make_model(), mcp_servers=(), include_knowledge=False,
        memory_directory=tmp_path / 'mem3', default_workspace=str(tmp_path),
        sandbox_enabled=True, analysis_sandbox_factory=lambda ws, denied=(): ok_sbx,
    ) as svc:
        await svc.query_result('hi', 's1')
        await svc.query_result('hi2', 's1')
    assert 'run_analysis' in seen_tools[0] and 'run_analysis' in seen_tools[1]
    assert len(ok_sbx.inspect_calls) == 1


async def test_end_to_end_tool_service_history_and_web_api(tmp_path):
    nonce = 'aabbccdd'
    raw = _envelope_line(nonce, {
        'exit_code': 0,
        'timed_out': False,
        'output': 'mean=150',
        'output_truncated': False,
        'files': [
            {'name': '图表.svg', 'size': len(VALID_SVG), 'data': base64.b64encode(VALID_SVG).decode('ascii')},
            {'name': 'sales.csv', 'size': len(VALID_CSV), 'data': base64.b64encode(VALID_CSV).decode('ascii')},
        ],
        'skipped': [],
    })
    sbx = _FakeAnalysisSandbox([AnalysisRun(raw, False, nonce, 0, False, 0.8)], available=True)
    model = AsyncMock()
    model.generate.side_effect = [
        ModelTurn('', tool_calls=(ToolCall('c1', 'run_analysis', {'code': 'print("mean=150")'}),)),
        ModelTurn('分析完成，均值 150。'),
    ]

    async with RagAgentService(
        model=model, mcp_servers=(), include_knowledge=False,
        memory_directory=tmp_path / 'archive', default_workspace=str(tmp_path),
        sandbox_enabled=True, analysis_sandbox_factory=lambda ws, denied=(): sbx,
    ) as svc:
        res = await svc.query_result('分析销售数据', 'sess-a', user_id='local')
        assert res.status is TaskStatus.COMPLETED
        assert len(res.outputs) == 2
        svg_ref = res.outputs[0]['ref']
        csv_ref = res.outputs[1]['ref']

        # terminal_event includes host-authored outputs.
        status, ev = terminal_event(res)
        assert status == 'completed' and len(ev['outputs']) == 2
        assert ev['outputs'][0]['name'] == '图表.svg'

        # session_turns includes outputs from archived turn result.
        turns = await svc.session_turns('sess-a', user_id='local')
        assert len(turns) == 1 and len(turns[0]['outputs']) == 2

        # read_output enforces session and user isolation.
        assert (await svc.read_output('sess-a', svg_ref, user_id='local'))[0] == VALID_SVG
        assert await svc.read_output('sess-b', svg_ref, user_id='local') is None
        assert await svc.read_output('sess-a', svg_ref, user_id='other') is None

        # Web API endpoint checks.
        app = create_app(svc, user_id='local', access_token='secret-tok')
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            # No token -> 401
            r_unauth = await client.get(f'/api/sessions/sess-a/outputs/{svg_ref}')
            assert r_unauth.status_code == 401

            headers = {'Authorization': 'Bearer secret-tok'}
            # SVG response headers
            r_svg = await client.get(f'/api/sessions/sess-a/outputs/{svg_ref}', headers=headers)
            assert r_svg.status_code == 200
            assert r_svg.content == VALID_SVG
            assert r_svg.headers['content-type'].startswith('image/svg+xml')
            assert 'attachment;' in r_svg.headers['content-disposition']
            assert "filename*=UTF-8''" in r_svg.headers['content-disposition']
            assert r_svg.headers['x-content-type-options'] == 'nosniff'
            assert r_svg.headers['content-security-policy'] == 'sandbox'

            # CSV response headers
            r_csv = await client.get(f'/api/sessions/sess-a/outputs/{csv_ref}', headers=headers)
            assert r_csv.status_code == 200
            assert r_csv.content == VALID_CSV
            assert r_csv.headers['content-type'].startswith('text/csv')
            assert r_csv.headers['content-security-policy'] != 'sandbox'

            # Cross-session ref -> 404
            r_foreign = await client.get(f'/api/sessions/sess-other/outputs/{svg_ref}', headers=headers)
            assert r_foreign.status_code == 404

            # Bad ref -> 400
            r_bad = await client.get('/api/sessions/sess-a/outputs/bad$ref', headers=headers)
            assert r_bad.status_code == 400

            # Turns API includes outputs
            r_turns = await client.get('/api/sessions/sess-a/turns', headers=headers)
            assert r_turns.status_code == 200
            assert len(r_turns.json()['turns'][0]['outputs']) == 2


# ---- 6. CLI report, --save-outputs & --show-limits ------------------------------------


async def test_cli_report_save_outputs_and_show_limits(tmp_path):
    archive = ConversationArchive(tmp_path / 'arch', 'cli-s')
    ref = archive.save_bytes(VALID_PNG, kind='output', metadata={'name': 'chart.png', 'media_type': 'image/png'})
    result = AgentRunResult(
        task_id='t1', status=TaskStatus.COMPLETED, content='好了',
        steps=(), execution_count=1, replan_count=0,
        outputs=({'ref': ref, 'name': 'chart.png', 'media_type': 'image/png', 'size': 34 * 1024},),
    )
    lines = []
    report(result, write=lines.append)
    joined = '\n'.join(lines)
    assert '生成了 1 个文件：' in joined
    assert '  chart.png（image/png，34 KB）' in joined

    # --save-outputs creates directory and avoids overwriting existing files.
    out_dir = tmp_path / 'exported'
    async with RagAgentService(
        model=AsyncMock(), mcp_servers=(), include_knowledge=False,
        memory_directory=tmp_path / 'arch',
    ) as svc:
        msgs = []
        first = await save_outputs_to_dir(svc, 'cli-s', result.outputs, out_dir, write=msgs.append)
        assert first == [out_dir / 'chart.png']
        assert (out_dir / 'chart.png').read_bytes() == VALID_PNG

        second = await save_outputs_to_dir(svc, 'cli-s', result.outputs, out_dir, write=msgs.append)
        assert second == [out_dir / 'chart-1.png']
        assert (out_dir / 'chart-1.png').read_bytes() == VALID_PNG

    # Archive disabled -> hint, no error, nothing written.
    no_arch_dir = tmp_path / 'no_arch'
    async with RagAgentService(
        model=AsyncMock(), mcp_servers=(), include_knowledge=False,
        memory_directory='',
    ) as svc_no_arch:
        msgs = []
        saved = await save_outputs_to_dir(svc_no_arch, 'cli-s', result.outputs, no_arch_dir, write=msgs.append)
        assert saved == [] and not no_arch_dir.exists()
        assert any('归档' in m for m in msgs)

    # --show-limits includes 数据分析 group.
    args = build_parser().parse_args(['--show-limits'])
    table = show_limits(args)
    assert '数据分析' in table and ANALYSIS_IMAGE in table


# ---- 7. Static checks for app.js ------------------------------------------------------


def test_app_js_static_constraints_and_syntax():
    script = (STATIC / 'app.js').read_text(encoding='utf-8')
    for forbidden in ('localStorage', 'innerHTML', 'outerHTML', 'eval('):
        assert forbidden not in script, forbidden
    stripped = script.replace("'http://www.w3.org/2000/svg'", '')
    assert 'http://' not in stripped and 'https://' not in stripped
    node = shutil.which('node')
    if node:
        done = subprocess.run([node, '--check', str(STATIC / 'app.js')], capture_output=True, text=True, check=False)
        assert done.returncode == 0, done.stderr


def test_definition_tells_model_not_to_link_container_paths(tmp_path):
    # D-117: the host attaches saved files itself; links to /tmp/out are dead in the answer.
    tool = AnalysisTool(_FakeAnalysisSandbox([]), ConversationArchive(tmp_path / 'archive', 'def-session'), 'task-def')
    text = tool.definition.description
    assert 'write files to /tmp/out' in text
    assert 'do not link to or mention /tmp/out paths' in text
    assert 'refer to files by name only' in text


# ---- 8. Opt-in real-container tests (not run unless ALETHEIA_DOCKER_TESTS=1) ----------


@pytest.mark.skipif(
    os.environ.get('ALETHEIA_DOCKER_TESTS') != '1',
    reason='set ALETHEIA_DOCKER_TESTS=1 to run real-container data-analysis tests',
)
async def test_real_container_pandas_matplotlib_and_csv(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    sandbox = DockerSandbox(work)
    if not sandbox.image_available(ANALYSIS_IMAGE):
        pytest.skip(f'{ANALYSIS_IMAGE} image not built')
    archive = ConversationArchive(tmp_path / 'archive', 'docker-analysis')
    tool = AnalysisTool(sandbox, archive, 'docker-task-1')
    code = (
        'import pandas as pd\n'
        'import matplotlib.pyplot as plt\n'
        'df = pd.DataFrame({"month": ["1月", "2月", "3月"], "sales": [10, 25, 18]})\n'
        'df.to_csv("/tmp/out/summary.csv", index=False)\n'
        'fig, ax = plt.subplots()\n'   # no font setting: the image's default must cover Chinese

        'ax.plot(df["month"], df["sales"])\n'
        'ax.set_title("月度销售趋势")\n'
        'fig.savefig("/tmp/out/trend.png")\n'
        'print("rows", len(df))\n'
    )
    out = await tool.invoke({'code': code})
    assert out.success and 'rows 3' in out.content
    assert 'missing from font' not in out.content       # Chinese glyphs found without any font setting
    names = {item['name'] for item in tool.outputs}
    assert names == {'summary.csv', 'trend.png'}
    assert sandbox.leftover_containers() == []


@pytest.mark.skipif(
    os.environ.get('ALETHEIA_DOCKER_TESTS') != '1',
    reason='set ALETHEIA_DOCKER_TESTS=1 to run real-container data-analysis tests',
)
def test_real_container_analysis_timeout(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    sandbox = DockerSandbox(work)
    if not sandbox.image_available(ANALYSIS_IMAGE):
        pytest.skip(f'{ANALYSIS_IMAGE} image not built')
    run = sandbox.run_analysis(
        'import time\ntime.sleep(30)\n',
        wrapper_source=wrapper_source(),
        image=ANALYSIS_IMAGE,
        limits=SandboxLimits(timeout_seconds=10, memory=ANALYSIS_MEMORY, output_chars=40_000_000),
    )
    env = parse_envelope(run.raw, run.nonce)
    assert run.timed_out or env['timed_out']
    assert sandbox.leftover_containers() == []
