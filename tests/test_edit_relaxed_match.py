"""D-120: edit_file tolerates trailing spaces, indentation and punctuation, one match per tier.

Only temporary directories; no model, network or Docker.
"""

from __future__ import annotations

import codecs
import json
from types import SimpleNamespace

import pytest

from app.agent.hooks import HookedTool, HookSet, edit_match_of, using_hooks
from app.agent.run_meter import RunMeter, metering
from app.agent.step_models import ToolDefinition, ToolOutput
from app.agent.trace_view import build_trace, render_text
from app.tools.filesystem.file_access import FileAccess
from app.tools.filesystem.server import create_server


def access(tmp_path, **kwargs):
    root = tmp_path / 'root'
    root.mkdir(exist_ok=True)
    return root, FileAccess(root, write_root=root, **kwargs)


def edit(tmp_path, content: bytes, old: str, new: str, **kwargs):
    root, files = access(tmp_path)
    (root / 'a.py').write_bytes(content)
    done = files.edit_file('a.py', old, new, **kwargs)
    return done, (root / 'a.py').read_bytes()


# ---- 1. Each tier matches ----

def test_exact_match_result_is_unchanged(tmp_path):
    done, data = edit(tmp_path, b'one\ntwo\nthree\n', 'two\n', 'TWO\n')
    assert done == {'replacements': 1, 'line': 2}
    assert data == b'one\nTWO\nthree\n'


def test_trailing_whitespace_in_file_or_old(tmp_path):
    done, data = edit(tmp_path, b'a\nx = 1   \ny = 2\nz\n', 'x = 1\ny = 2  \n', 'x = 10\ny = 20\n')
    assert done == {'replacements': 1, 'line': 2, 'last_line': 3, 'match': 'trailing_space'}
    assert data == b'a\nx = 10\ny = 20\nz\n'


def test_file_indented_deeper_shifts_new(tmp_path):
    content = b'class A:\n    def f(self):\n        return 1\n'
    done, data = edit(tmp_path, content, 'def f(self):\n    return 1\n', 'def f(self):\n    return 2\n')
    assert done['match'] == 'indent' and done['indent'] == 'deeper'
    assert (done['line'], done['last_line']) == (2, 3)
    assert data == b'class A:\n    def f(self):\n        return 2\n'


def test_file_indented_less_shifts_new_back(tmp_path):
    content = b'def f():\n    return 1\n'
    done, data = edit(tmp_path, content, '    def f():\n        return 1', '    def f():\n        return 3')
    assert done['match'] == 'indent' and done['indent'] == 'shallower'
    assert data == b'def f():\n    return 3\n'


@pytest.mark.parametrize('typed', [
    'print(\u201chi\u201d)',          # curly double quotes
    'print(\u2018hi\u2019)',          # curly single quotes (file uses ')
    'x\u2014y',                       # em dash for hyphen
    'a\u00a0=\u00a01',                # no-break spaces
    'a\u3000= 1',                     # ideographic space
])
def test_punctuation_and_special_spaces(tmp_path, typed):
    originals = {
        'print(\u201chi\u201d)': 'print("hi")',
        'print(\u2018hi\u2019)': "print('hi')",
        'x\u2014y': 'x-y',
        'a\u00a0=\u00a01': 'a = 1',
        'a\u3000= 1': 'a = 1',
    }
    original = originals[typed]
    done, data = edit(tmp_path, f'top\n{original}\nend\n'.encode(), typed + '\n', 'CHANGED \u201cq\u201d\n')
    assert done['match'] == 'unicode'
    # new is written as given, not normalized.
    assert data == 'top\nCHANGED \u201cq\u201d\nend\n'.encode()


def test_leading_blank_line_and_no_final_newline_in_old(tmp_path):
    done, data = edit(tmp_path, b'a\nb  \nc\n', '\nb\n', '\nB\n')
    assert done['match'] == 'trailing_space'
    assert data == b'a\nB\nc\n'
    done, data = edit(tmp_path, b'a\nb  \nc\n', 'b\t', 'B')
    assert done['match'] == 'trailing_space'
    assert data == b'a\nB\nc\n'


# ---- 2. Several matches are refused, wider tiers are not tried ----

def test_several_matches_in_a_tier_are_refused(tmp_path):
    root, files = access(tmp_path)
    (root / 'a.py').write_bytes(b'x = 1 \ny\nx = 1  \n')
    with pytest.raises(ValueError, match='appears 2 times when spacing differences are ignored'):
        files.edit_file('a.py', 'x = 1\n', 'x = 2\n')
    assert (root / 'a.py').read_bytes() == b'x = 1 \ny\nx = 1  \n'


def test_a_unique_narrow_tier_wins_over_a_wider_ambiguous_one(tmp_path):
    # Tier 1 matches only the first line; tier 2 would see both and refuse.
    done, data = edit(tmp_path, b'v = 1 \n    v = 1\n', 'v = 1\t\n', 'v = 2\n')
    assert done['match'] == 'trailing_space'
    assert data == b'v = 2\n    v = 1\n'


def test_indent_tier_with_two_consistent_places_is_refused(tmp_path):
    root, files = access(tmp_path)
    (root / 'a.py').write_bytes(b'  if a:\n    go()\n    if a:\n      go()\n')
    with pytest.raises(ValueError, match='appears 2 times'):
        files.edit_file('a.py', 'if a:\n  go()\n', 'if b:\n  go()\n')


# ---- 3. Indentation rules ----

def test_inconsistent_indent_difference_does_not_match(tmp_path):
    root, files = access(tmp_path)
    (root / 'a.py').write_bytes(b'    if a:\n      go()\n')     # +4 on the first line, +2 on the second
    with pytest.raises(ValueError, match='old text not found'):
        files.edit_file('a.py', 'if a:\n    go()\n', 'if b:\n    go()\n')


def test_new_that_cannot_lose_the_prefix_is_refused(tmp_path):
    root, files = access(tmp_path)
    (root / 'a.py').write_bytes(b'f()\n')
    with pytest.raises(ValueError, match="new does not share old's indentation"):
        files.edit_file('a.py', '    f()\n', 'g()\n')
    assert (root / 'a.py').read_bytes() == b'f()\n'


def test_tabs_and_spaces_are_not_converted(tmp_path):
    root, files = access(tmp_path)
    (root / 'a.py').write_bytes(b'\tif a:\n\t\tgo()\n')
    with pytest.raises(ValueError, match='old text not found'):
        files.edit_file('a.py', 'if a:\n    go()\n', 'if b:\n    go()\n')


def test_tab_prefix_is_kept_when_shifting(tmp_path):
    done, data = edit(tmp_path, b'\tif a:\n\t    go()\n', 'if a:\n    go()\n', 'if b:\n    stop()\n')
    assert done['indent'] == 'deeper'
    assert data == b'\tif b:\n\t    stop()\n'


# ---- 4. The rest of the file is untouched ----

def test_crlf_bom_and_missing_final_newline_are_kept(tmp_path):
    content = codecs.BOM_UTF8 + b'head\r\n  x = 1  \r\ntail'
    done, data = edit(tmp_path, content, 'x = 1\n', 'x = 2\ny = 3\n')
    assert done['match'] == 'indent'
    assert data == codecs.BOM_UTF8 + b'head\r\n  x = 2\r\n  y = 3\r\ntail'


def test_last_line_without_newline(tmp_path):
    done, data = edit(tmp_path, b'a\nb  ', 'b\n', 'B\n')
    assert done['match'] == 'trailing_space'
    assert data == b'a\nB'


def test_deleting_whole_lines_takes_their_line_ends(tmp_path):
    done, data = edit(tmp_path, b'keep\ndrop \nkeep2\n', 'drop\n', '')
    assert done['match'] == 'trailing_space'
    assert data == b'keep\nkeep2\n'


def test_replace_all_uses_the_exact_tier_only(tmp_path):
    root, files = access(tmp_path)
    (root / 'a.py').write_bytes(b'x = 1 \nx = 1 \n')
    with pytest.raises(ValueError, match='old text not found'):
        files.edit_file('a.py', 'x = 1\n', 'x = 2\n', replace_all=True)


def test_write_limit_still_applies_to_relaxed_edits(tmp_path):
    root, files = access(tmp_path, max_write_bytes=20)
    (root / 'a.py').write_bytes(b'x = 1 \n')
    with pytest.raises(ValueError, match='would exceed the write limit'):
        files.edit_file('a.py', 'x = 1\n', 'x = ' + '9' * 30 + '\n')
    assert (root / 'a.py').read_bytes() == b'x = 1 \n'


# ---- 5. Not-found message ----

def test_not_found_lists_the_closest_lines(tmp_path):
    root, files = access(tmp_path)
    lines = ['def total(items):', '    return sum(items)', '', 'def count(items):', '    return len(items)']
    (root / 'a.py').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    with pytest.raises(ValueError) as caught:
        files.edit_file('a.py', 'def totals(item):\n    pass\n', 'x')
    message = str(caught.value)
    assert message.startswith('old text not found; read the lines again with read_file and copy them exactly')
    assert 'Closest lines in the file:\n1: def total(items):' in message
    assert '5:' not in message


def test_not_found_listing_is_bounded(tmp_path):
    root, files = access(tmp_path)
    (root / 'a.py').write_text(''.join(f'value_{i} = "{"x" * 400}"\n' for i in range(50)), encoding='utf-8')
    with pytest.raises(ValueError) as caught:
        files.edit_file('a.py', f'value_9 = "{"x" * 390}y"', 'z')
    listing = str(caught.value).split('Closest lines in the file:\n', 1)[1]
    rows = listing.split('\n')
    assert len(rows) == 5
    assert all(len(row) <= 205 for row in rows)
    assert len(listing) <= 2000


def test_not_found_hints_when_new_is_already_there(tmp_path):
    root, files = access(tmp_path)
    (root / 'a.py').write_bytes(b'x = 2\n')
    with pytest.raises(ValueError, match='new already appears in the file; the change may already be made'):
        files.edit_file('a.py', 'x = 1', 'x = 2')


def test_no_similar_lines_means_no_listing(tmp_path):
    root, files = access(tmp_path)
    (root / 'a.py').write_bytes(b'alpha\n')
    with pytest.raises(ValueError) as caught:
        files.edit_file('a.py', 'zzzzzz', 'q')
    assert str(caught.value) == 'old text not found; read the lines again with read_file and copy them exactly'


# ---- 6. Server wording ----

async def _call_edit(tmp_path, content: bytes, old: str, new: str) -> str:
    root = tmp_path / 'root'
    root.mkdir(exist_ok=True)
    (root / 'a.py').write_bytes(content)
    server = create_server(root, write_root=root)
    result = await server.call_tool('edit_file', {'path': 'a.py', 'old': old, 'new': new})
    blocks = result[0] if isinstance(result, tuple) else result
    return '\n'.join(block.text for block in blocks)


async def test_server_wording_for_exact_and_relaxed(tmp_path):
    exact = await _call_edit(tmp_path, b'a\nb\n', 'b\n', 'B\n')
    assert exact.startswith('Edited a.py: replaced 1 occurrence(s) starting at line 2.')
    assert 'Matched' not in exact
    relaxed = await _call_edit(tmp_path, b'a\nb  \n', 'b\n', 'B\n')
    assert 'Matched ignoring trailing whitespace; replaced lines 2-2.' in relaxed
    indented = await _call_edit(tmp_path, b'if a:\n    go()\n', 'go() \n', 'stop()\n')
    assert 'Matched ignoring indentation (the file is indented more; new was shifted to match)' in indented
    quoted = await _call_edit(tmp_path, b'say("hi")\n', 'say(\u201chi\u201d)\n', 'say("bye")\n')
    assert 'Matched after normalizing quotes, dashes and special spaces; replaced lines 1-1.' in quoted


# ---- 7. Host classification, usage and trace ----

@pytest.mark.parametrize('success, content, error, expected', [
    (True, 'Edited a.py: replaced 1 occurrence(s) starting at line 2.', None, 'exact'),
    (True, 'Edited a.py: ... Matched ignoring trailing whitespace; replaced lines 2-2.', None, 'trailing_space'),
    (True, 'Edited a.py: ... Matched ignoring indentation (the file ...', None, 'indent'),
    (True, 'Edited a.py: ... Matched after normalizing quotes, dashes ...', None, 'unicode'),
    (False, '', 'Error executing tool edit_file: old text not found; read the lines', 'not_found'),
    (False, 'Error executing tool edit_file: old text appears 2 times; include', None, 'multiple'),
    (False, '', 'path is protected', 'other'),
])
def test_edit_match_of(success, content, error, expected):
    assert edit_match_of(success, content, error) == expected


class FakeEdit:
    def __init__(self, *outputs: ToolOutput) -> None:
        self.definition = ToolDefinition('edit_file', 'edit', {'type': 'object'}, effect='write')
        self._outputs = list(outputs)

    async def invoke(self, arguments):
        return self._outputs.pop(0)


async def test_after_tool_event_usage_and_trace(tmp_path):
    secret = 'SECRET_OLD_TEXT_313'
    tool = HookedTool(FakeEdit(
        ToolOutput(True, 'Edited a.py: replaced 1 occurrence(s) starting at line 2.'),
        ToolOutput(True, 'Edited a.py: x. Matched ignoring indentation (the file is indented more; ...'),
        ToolOutput(False, '', error='old text not found; Closest lines in the file:\n1: ' + secret),
    ))
    events = []
    with metering(RunMeter()) as meter, using_hooks(HookSet((SimpleNamespace(observe=events.append),))):
        for _ in range(3):
            await tool.invoke({'path': 'a.py', 'old': secret, 'new': 'y'})
    after = [e for e in events if e['type'] == 'after_tool']
    assert [e['edit_match'] for e in after] == ['exact', 'indent', 'not_found']
    assert secret not in json.dumps(after)
    assert meter.snapshot()['edit'] == {'exact': 1, 'relaxed': 1, 'not_found': 1, 'multiple': 0}

    records = [
        {'type': 'audit', 'version': 2, 'trace': True, 'events': 0, 'dropped': 0},
        {'t': 0.0, 'type': 'task_start', 'task_id': 'abcdef12', 'span_id': 'T', 'parent_id': None},
        *({**e, 't': 0.1} for e in events),
    ]
    rendered = render_text(build_trace(records))
    assert '宽容：缩进' in rendered
    assert '找不到原文' in rendered


async def test_usage_has_no_edit_key_without_edit_calls():
    with metering(RunMeter()) as meter:
        pass
    assert 'edit' not in meter.snapshot()
