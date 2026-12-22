"""Long program output keeps its start and its end, at every place that shortens it (D-137)."""

import base64
import json
import random
import re
import tracemalloc

import pytest

from app.agent.step_models import ToolResult
from app.services.context_manager import ContextManager
from app.services.conversation_archive import ConversationArchive
from app.tools.analysis_tool import AnalysisTool
from app.tools.context_archive_tool import ContextArchiveTool
from app.tools.sandbox import analysis_wrapper
from app.tools.sandbox.executor import AnalysisRun
from app.tools.sandbox.output import MIN_LIMIT, OUTPUT_TOOLS, BothEnds, shorten
from tests.test_sandbox_executor import FakeProc, _sandbox

NOTE = re.compile(r'\[\.\.\. (\d+) characters omitted here.*\.\.\.\]\n')
ROWS = ''.join(f'row {i}\n' for i in range(5000))
FAILURE = 'first line\n' + ROWS + 'ValueError: bad input\n'


def parts(text):
    """(start, omitted characters, end) of a shortened text."""
    [note] = NOTE.finditer(text)
    return text[:note.start()], int(note.group(1)), text[note.end():]


# ---- the cut itself ----

def test_text_within_the_limit_is_untouched():
    text = 'x' * 1000
    assert shorten(text, 1000) is text and shorten('', 1000) == ''
    assert len(shorten(text + 'y', 1000)) <= 1000 and shorten(text + 'y', 1000).endswith('xy')


@pytest.mark.parametrize('limit', [MIN_LIMIT, 1200, 8000, 20_000])
def test_both_ends_stay_and_whole_lines_are_shown(limit):
    short = shorten(FAILURE, limit)
    start, left, end = parts(short)
    assert len(short) <= limit and len(short) > limit * 0.9
    assert FAILURE.startswith(start) and start.endswith('\n') and FAILURE.endswith('\n' + end)
    assert len(start) + left + len(end) == len(FAILURE) and len(end) > 2 * len(start)


@pytest.mark.parametrize('text', ['x' * 50_000, 'start\n' + 'x' * 50_000 + '\nend', '中文' * 25_000],
                         ids=['one line', 'long middle line', 'chinese'])
def test_very_long_lines_are_cut_inside(text):
    short = shorten(text, 1200)
    start, left, end = parts(short)
    assert 1000 < len(short) <= 1200 and short.endswith(text[-3:]) and short.startswith(text[:5])


def test_no_room_for_two_ends_keeps_the_start():
    assert shorten(FAILURE, 50) == FAILURE[:50]


# ---- the sandbox run ----

@pytest.mark.parametrize('proc, status', [
    (dict(returncode=1), 'exit code 1; '), (dict(returncode=137), 'killed'), (dict(returncode=137, hang=True), 'timed out')])
def test_a_long_run_shows_its_end(tmp_path, proc, status):
    (tmp_path / 'main.py').write_text('', encoding='utf-8')
    sandbox, _, _ = _sandbox(tmp_path, FakeProc(FAILURE.encode(), **proc))
    result = sandbox.run_python('main.py')
    summary = result.summary()
    assert result.truncated and len(result.output) <= 20_000
    assert summary.startswith(status) and summary.splitlines()[0].endswith(' [output truncated]')
    assert summary.splitlines()[1] == 'first line' and summary.endswith('ValueError: bad input\n')


@pytest.mark.parametrize('size', [0, 999, 1000, 1001, 5000, 5096, 9000, 10_191, 10_192, 10_193, 200_000])
def test_pieces_give_the_same_result_as_the_whole_text(size):
    source = random.Random(size)
    text = ''.join(source.choice('ab中é😀\n') for _ in range(size))
    data, ends = text.encode(), BothEnds(1000)
    while data:                                     # pieces end inside characters
        step = source.randint(1, 3000)
        ends.feed(data[:step])
        data = data[step:]
    ends.feed(b'', final=True)
    result, cut = ends.result()
    assert cut is (size > 1000) and len(result) <= 1000
    if not cut:
        assert result == text
    else:
        start, left, end = parts(result)
        assert text.startswith(start.rstrip('\n')) and text.endswith(end) and '\ufffd' not in result
        assert abs(len(start) + left + len(end) - size) <= 1


def test_memory_does_not_grow_with_the_output():
    ends, piece = BothEnds(20_000), b'x' * 65_536
    tracemalloc.start()
    for _ in range(800):                            # 50 MB
        ends.feed(piece)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 2_000_000 and ends.result()[1]


@pytest.mark.parametrize('line_end', ['\n', ' '])
def test_a_host_path_cut_at_the_gap_is_not_shown(line_end):
    path = r'C:\Users\Some One\work'
    data = (path + line_end) * 5000
    for shift in range(len(path) + 1):
        ends = BothEnds(20_000)
        ends.feed(('.' * shift + data).encode(), final=True)
        text, cut = ends.result(re.compile(re.escape(path)))
        assert cut and len(text) > 5000 and '<host path>' in text
        assert not re.search(r'Users|Some|One|\\work', text), shift


# ---- what goes into the context ----

@pytest.mark.parametrize('tool', sorted(OUTPUT_TOOLS))
async def test_the_preview_of_program_output_shows_the_end_and_where_to_read_on(tmp_path, tool):
    archive = ConversationArchive(tmp_path, 's')
    manager = ContextManager(archive=archive, window_tokens=32768, output_tokens=8192)
    content = 'exit code 1; 0.5s\n' + FAILURE[-12_000:]
    view = await manager.project_tool_result(ToolResult('c', tool, True, content))
    assert view['truncated'] and view['total_chars'] == len(content) and len(view['content']) <= 1200
    start, left, end = parts(view['content'])
    assert start.startswith('exit code 1; ') and end.endswith('ValueError: bad input\n')
    offset = int(re.search(r'read_context_artifact, offset (\d+)', view['content']).group(1))
    rest = await ContextArchiveTool(archive, 8000).invoke({'ref': view['storage_ref'], 'offset': offset, 'limit': 50})
    assert content.startswith(start + rest.content[:50])      # reading on there continues the start


async def test_other_previews_and_failed_calls_are_unchanged(tmp_path):
    manager = ContextManager(archive=ConversationArchive(tmp_path, 's'), window_tokens=32768, output_tokens=8192)
    for result in (ToolResult('c', 'read_file', True, FAILURE), ToolResult('c', 'search_web', True, FAILURE),
                   ToolResult('c', 'run_tests', False, FAILURE, 'refused')):
        assert (await manager.project_tool_result(result))['content'] == FAILURE[:1200]
    short = await manager.project_tool_result(ToolResult('c', 'run_tests', True, 'exit code 0; 0.1s\n1 passed\n'))
    assert short['content'] == 'exit code 0; 0.1s\n1 passed\n' and 'storage_ref' not in short


# ---- data analysis ----

@pytest.mark.parametrize('text', [FAILURE, 'x' * 50_000, 'x' * 20_000, 'x' * 20_001, 'a\n'],
                         ids=['lines', 'one line', 'at the limit', 'one over', 'short'])
def test_the_wrapper_in_the_container_cuts_like_the_host(text):
    short = analysis_wrapper._shorten(text)
    assert len(short) <= analysis_wrapper.MAX_OUTPUT_CHARS
    if len(text) <= analysis_wrapper.MAX_OUTPUT_CHARS:
        assert short == text
    else:
        start, left, end = parts(short)
        assert text.startswith(start.rstrip('\n')) and text.endswith(end)
        assert abs(len(start) + left + len(end) - len(text)) <= 1


async def test_a_long_analysis_keeps_its_last_line_and_its_saved_files(tmp_path):
    payload = {'exit_code': 1, 'timed_out': False, 'output': FAILURE[:1000] + FAILURE[-15_000:], 'skipped': [],
               'output_truncated': False,
               'files': [{'name': 'a.txt', 'size': 2, 'data': base64.b64encode(b'ok').decode()}]}
    run = AnalysisRun(f'{analysis_wrapper.PREFIX}n0 {json.dumps(payload)}\n', False, 'n0', 1, False, 0.5)

    class Sandbox:
        def run_analysis(self, *args, **kwargs):
            return run
    out = await AnalysisTool(Sandbox(), ConversationArchive(tmp_path, 's'), 't', max_chars=8000).invoke({'code': 'x'})
    assert out.success and len(out.content) <= 8000 and out.content.startswith('exit code 1; ')
    assert 'ValueError: bad input' in out.content and 'Files saved:\n- a.txt' in out.content
