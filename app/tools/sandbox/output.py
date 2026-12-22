"""Keep the start and the end of long program output (D-137, docs/sandbox_output_plan.md).

Errors, the list of failed tests and their total are at the end, so the middle is what goes.
"""

from __future__ import annotations

import codecs
import re

# Tools whose result is program output: their archived results get a preview of both ends.
OUTPUT_TOOLS = frozenset({'run_tests', 'run_python', 'run_python_code', 'run_analysis'})
HEAD_PARTS = 4                # one part in four from the start, the rest from the end
MIN_LIMIT = 200               # below this there is no room for two ends and the note
SPARE_CHARS = 4096            # kept on top of the limit, so a half path at the gap is never shown


def _note(left: int, hint: str, offset: int) -> str:
    return f'[... {left} characters omitted here{hint.format(offset=offset)} ...]\n'


def shorten(text: str, limit: int, hint: str = '', *, end: str | None = None, gap: int = 0) -> str:
    """At most limit characters: the start, a host note, the end; cut at line ends where possible.

    hint is added to the note, with {offset} as the length of the start. When gap characters were
    already dropped, text is what came before them and end what came after."""
    if end is None:
        if len(text) <= limit:
            return text
        end, total = text, len(text)
    else:
        total = len(text) + gap + len(end)
    room = limit - len(_note(total, hint, limit)) - 1
    if limit < MIN_LIMIT or room < MIN_LIMIT // 2:
        return text[:limit]
    head = text[:room // HEAD_PARTS]
    cut = head.rfind('\n') + 1
    if cut > len(head) // 2:
        head = head[:cut]
    tail = end[-(room - len(head)):]
    cut = tail.find('\n') + 1
    if 0 < cut < len(tail) // 2:
        tail = tail[cut:]
    line_end = '' if head.endswith('\n') else '\n'
    return head + line_end + _note(total - len(head) - len(tail), hint, len(head)) + tail


class BothEnds:
    """The start and the end of output that arrives in pieces; memory stays bounded."""

    def __init__(self, limit: int) -> None:
        self.limit, self._keep = limit, limit + SPARE_CHARS
        self._decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self._head = self._tail = ''
        self._total = 0

    def feed(self, data: bytes, final: bool = False) -> None:
        text = self._decoder.decode(data, final)
        self._total += len(text)
        room = self._keep - len(self._head)
        if room > 0:
            self._head, text = self._head + text[:room], text[room:]
        if text:
            self._tail = (self._tail + text)[-self._keep:]

    def result(self, hide: re.Pattern | None = None) -> tuple[str, bool]:
        """(text, whether something was left out); hide is replaced before anything is cut."""
        def clean(text):
            return text if hide is None else hide.sub('<host path>', text)
        head, tail = self._head, self._tail
        gap = self._total - len(head) - len(tail)
        if gap <= 0:
            text = clean(head + tail)
            return shorten(text, self.limit), len(text) > self.limit
        # A path cut in two at the gap is not recognized and stays at the very edge: hide the whole
        # ones first, then drop the half lines there, or the spare characters when a line is longer.
        head, tail = clean(head), clean(tail)
        cut = head.rfind('\n', max(0, len(head) - SPARE_CHARS)) + 1 or max(0, len(head) - SPARE_CHARS)
        gap, head = gap + len(head) - cut, head[:cut]
        cut = tail.find('\n', 0, SPARE_CHARS) + 1 or SPARE_CHARS
        gap, tail = gap + len(tail) - len(tail[cut:]), tail[cut:]
        return shorten(head, self.limit, end=tail, gap=gap), True
