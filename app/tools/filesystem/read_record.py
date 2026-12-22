"""Which files each loop has seen in full, so write_file cannot replace content nobody read (D-138).

Lives in the filesystem server process, which is started and closed with each run. A reader is one
loop: a team member's reading does not count for another member, because their contexts are separate.
"""

import hashlib
from dataclasses import dataclass, field

# Sent by the host beside a call's arguments (MCP _meta); the model neither sees nor sets them.
READER_META, SHOWN_META = 'aletheia/reader', 'aletheia/shown_chars'


@dataclass(slots=True)
class _Seen:
    digest: str
    total: int                                        # lines in the file
    ranges: list[tuple[int, int]] = field(default_factory=list)

    def next_unseen(self) -> int | None:
        """The first line that was never shown, or None when all of them were."""
        line = 1
        for first, last in sorted(self.ranges):
            if first > line:
                break
            line = max(line, last + 1)
        return line if line <= self.total else None


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ReadRecord:
    """Keyed by reader and real path; a changed file starts from nothing."""

    def __init__(self) -> None:
        self._seen: dict[tuple[str, str], _Seen] = {}

    def read(self, reader: str, path, data: bytes, first: int, last: int, total: int, *,
             shown: bool = True) -> None:
        """Lines first-last were read. shown=False: the model got only a preview, so none of them count."""
        key, digest = (reader, str(path)), _digest(data)
        entry = self._seen.get(key)
        if entry is None or entry.digest != digest:
            entry = self._seen[key] = _Seen(digest, total)
        if shown:
            entry.ranges.append((first, last))

    def wrote(self, reader: str, path, data: bytes) -> None:
        """The reader wrote these bytes itself, so it knows all of them."""
        self._seen[(reader, str(path))] = _Seen(_digest(data), 0)

    def edited(self, reader: str, path, before: bytes, after: bytes) -> None:
        """An edit keeps what the reader knew: all of the file, or not all of it."""
        if self.problem(reader, path, before) is None:
            self.wrote(reader, path, after)
        else:
            self._seen.pop((reader, str(path)), None)

    def problem(self, reader: str, path, data: bytes) -> tuple[str, int] | None:
        """Why the reader may not replace this content: ('unread' | 'changed' | 'partial', next line)."""
        if not data:
            return None                               # nothing to lose
        entry = self._seen.get((reader, str(path)))
        if entry is None:
            return 'unread', 1
        if entry.digest != _digest(data):
            return 'changed', 1
        line = entry.next_unseen()
        return None if line is None else ('partial', line)
