"""What one sandbox run sees of the workspace: everything except protected paths (D-134).

Protected paths used to be covered with empty mounts. On Windows drives the container opens files
without regard to case and by DOS short names, so '.ENV' or 'GIT~1' went around the cover. Now a
protected path is not mounted at all, and no spelling reaches it:

- a workspace without protected paths is mounted as it is;
- otherwise /work is a skeleton folder made for this run. Folders without protected paths are mounted
  into it; files lying beside protected ones are copied in and, after a read-write run, changed and new
  files are copied back by the host, under the same checks as write_file.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from app.tools.filesystem.file_access import FileAccess, is_protected_write_path, is_secret_path

SCAN_SKIP = frozenset({'.venv', 'venv', 'node_modules', '__pycache__'})
COPY_FILE_BYTES = 20 * 1024 * 1024           # larger files are mounted one by one
COPY_TOTAL_BYTES = 200 * 1024 * 1024         # per run; the rest is mounted
SHOWN_NAMES = 10
MAX_SAVED_DEPTH = 64
_LINK_TAGS = (0xA0000003, 0xA000001D)        # IO_REPARSE_TAG_MOUNT_POINT, IO_REPARSE_TAG_LX_SYMLINK


class ViewError(RuntimeError):
    """The workspace cannot be shown safely."""


@dataclass
class _Node:
    path: str
    parts: tuple[str, ...]
    folder: bool
    frozen: bool                              # auto-run place: readable, never written
    split: bool = False                       # a protected path is inside: show the children one by one
    children: list['_Node'] = field(default_factory=list)


def _is_link(info: os.stat_result) -> bool:
    """Symbolic links, Windows junctions, and the links a container makes on a Windows drive."""
    return stat.S_ISLNK(info.st_mode) or getattr(info, 'st_reparse_tag', 0) in _LINK_TAGS


def _signature(path) -> tuple[int, int] | None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns


def discard(folder) -> None:
    """Remove a run's folder with whatever a container left in it, without following links."""
    pending, folders = [str(folder)], []
    while pending:
        current = pending.pop()
        folders.append(current)
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
                plain = not getattr(info, 'st_reparse_tag', 0)
                if stat.S_ISDIR(info.st_mode) and plain:
                    pending.append(entry.path)
                    continue
                if stat.S_ISREG(info.st_mode) and plain:
                    os.chmod(entry.path, stat.S_IWRITE | stat.S_IREAD)     # a read-only copy
            except OSError:
                pass
            for remove in (os.unlink, os.rmdir):
                try:
                    remove(entry.path)
                    break
                except OSError:
                    continue
    for current in reversed(folders):
        try:
            os.rmdir(current)
        except OSError:
            pass


class WorkspaceView:
    def __init__(self, workspace: Path, *, denied_folders=(), is_denied=lambda parts: False,
                 writable: bool = True, scan_limit: int = 20_000) -> None:
        self.workspace, self.writable = workspace, writable
        self._denied_folders, self._is_denied = tuple(denied_folders), is_denied
        self._scan_limit, self._seen = scan_limit, 0
        self._copies: dict[tuple[str, ...], tuple] = {}    # parts -> (workspace signature, copy signature)
        self._mounted_files: set[tuple[str, ...]] = set()
        self._copied_bytes = 0
        self._root = _Node(str(workspace), (), True, False)
        self._scan(self._root)

    @property
    def whole(self) -> bool:
        """Nothing is protected: the workspace itself can be mounted."""
        return not self._root.split

    # ---- which paths are shown ----
    def _scan(self, node: _Node) -> None:
        try:
            entries = sorted(os.scandir(node.path), key=lambda e: e.name)
        except OSError:
            node.split = True                  # cannot be checked: shown as an empty folder
            return
        for entry in entries:
            self._seen += 1
            if self._seen > self._scan_limit:
                raise ViewError('workspace has too many files to check for secrets')
            parts = (*node.parts, entry.name)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                node.split = True
                continue
            if _is_link(info):
                continue
            if self._is_denied(parts) or is_secret_path(parts):
                node.split = True
                continue
            frozen = self.writable and is_protected_write_path(parts)
            child = _Node(entry.path, parts, stat.S_ISDIR(info.st_mode), frozen)
            node.children.append(child)
            if child.folder and (entry.name.lower() not in SCAN_SKIP or self._holds_closed(parts)):
                self._scan(child)
            node.split |= child.split or (frozen and not node.frozen)

    def _holds_closed(self, parts: tuple[str, ...]) -> bool:
        folder = os.path.normcase(self.workspace.joinpath(*parts))
        return any(os.path.normcase(closed).startswith(folder + os.sep) for closed in self._denied_folders)

    # ---- the skeleton ----
    def build(self, skeleton: Path) -> list[str]:
        """Fill the skeleton folder and return the docker mount flags, /work first."""
        skeleton.mkdir(exist_ok=True)
        os.chmod(skeleton, 0o777)              # the container user is not the host user on Linux
        mode = 'rw' if self.writable else 'ro'
        flags = ['--volume', f'{skeleton}:/work:{mode}']
        self._fill(self._root, skeleton, flags)
        return flags

    def _fill(self, node: _Node, folder: Path, flags: list[str]) -> None:
        for child in node.children:
            place = folder / child.parts[-1]
            mode = 'rw' if self.writable and not child.frozen else 'ro'
            mount = ['--volume', f'{child.path}:/work/{"/".join(child.parts)}:{mode}']
            if child.folder:
                place.mkdir()
                os.chmod(place, 0o777)
                if child.split:
                    self._fill(child, place, flags)
                else:
                    flags += mount
            elif child.frozen or not self._copy_in(child, place):
                place.touch()
                self._mounted_files.add(child.parts)
                flags += mount

    def _copy_in(self, node: _Node, place: Path) -> bool:
        before = _signature(node.path)
        if before is None or before[0] > COPY_FILE_BYTES or self._copied_bytes + before[0] > COPY_TOTAL_BYTES:
            return False
        try:
            shutil.copy2(node.path, place)
        except OSError:
            place.unlink(missing_ok=True)
            return False
        self._copied_bytes += before[0]
        self._copies[node.parts] = (before, _signature(place))
        return True

    # ---- after the run ----
    def save(self, skeleton: Path) -> tuple[str, ...]:
        """Copy changed and new files back. Returns one line per file that was not saved."""
        if not self.writable:
            return ()
        access = FileAccess(self.workspace, write_root=self.workspace, denied=self._denied_folders)
        problems: list[str] = []
        self._save_folder(access, skeleton, (), problems)
        return tuple(problems)

    def _save_folder(self, access: FileAccess, folder: Path, parts: tuple[str, ...], problems: list[str]) -> None:
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            here = (*parts, entry.name)
            name = '/'.join(here)
            if here in self._mounted_files:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if getattr(info, 'st_reparse_tag', 0) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    problems.append(f'{name} (links are not allowed)')
                elif stat.S_ISDIR(info.st_mode):
                    if len(here) > MAX_SAVED_DEPTH:
                        raise _NotSaved('too many nested folders')
                    if not (self.workspace / name).is_dir():
                        access.resolve_write_path(name).mkdir()
                    self._save_folder(access, Path(entry.path), here, problems)      # each file is checked
                else:
                    self._save_file(access, Path(entry.path), here)
            except _NotSaved as exc:
                problems.append(f'{name} ({exc})')
            except PermissionError as exc:
                # FileAccess's own refusals carry no errno; a system error may name host paths (D-130).
                problems.append(f'{name} ({exc if exc.errno is None else "access denied, or the file is in use"})')
            except (OSError, ValueError):
                problems.append(f'{name} (could not be written)')

    def _save_file(self, access: FileAccess, source: Path, parts: tuple[str, ...]) -> None:
        known = self._copies.get(parts)
        if known is not None and _signature(source) == known[1]:
            return
        target = access.resolve_write_path('/'.join(parts))
        if _signature(target) != (known[0] if known is not None else None):
            raise _NotSaved('the workspace has another version')
        temporary = None
        try:
            with open(source, 'rb') as data, tempfile.NamedTemporaryFile(
                    'wb', dir=target.parent, prefix='.aletheia-', suffix='.tmp', delete=False) as file:
                temporary = Path(file.name)
                shutil.copyfileobj(data, file)
            if known is not None:
                shutil.copymode(target, temporary)
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


class _NotSaved(Exception):
    pass


def unsaved_note(problems: tuple[str, ...]) -> str:
    if not problems:
        return ''
    more = f'; and {len(problems) - SHOWN_NAMES} more' if len(problems) > SHOWN_NAMES else ''
    return f'\n[host: not saved to the workspace: {"; ".join(problems[:SHOWN_NAMES])}{more}]'
