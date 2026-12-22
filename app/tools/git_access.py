"""Read-only git access and task change snapshots, shared by the filesystem MCP server and service (D-114)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

from app.tools.filesystem.file_access import (
    FileAccess,
    _SECRET_DIRS,
    _SECRET_FILES,
    _SECRET_SUFFIXES,
)

GIT_OUTPUT_BYTES = 64 * 1024
GIT_TIMEOUT_SECONDS = 15
GIT_LOG_MAX = 50
GIT_LOG_DEFAULT = 20
GIT_BLAME_DEFAULT_LINES = 80
GIT_BLAME_MAX_LINES = 400
CHANGES_MAX_TRACKED = 2000
CHANGES_MAX_LISTED = 200
CHANGES_HASH_MAX_BYTES = 5 * 1024 * 1024

_TRUNCATION_NOTE = '\n[output truncated at 64 KB; narrow it with path or stat_only=true]'
_REF_PART = re.compile(r'[A-Za-z0-9._/@~^-]{1,100}')
_BLAME_LINE = re.compile(r'^\^?([0-9a-f]+)(?:\s+.*?)?\s+\((.+?)\s+(\d{4}-\d{2}-\d{2})\s+(\d+)\)\s?(.*)$')
# Only what git needs to find itself and the user's config; never API keys or GIT_* overrides.
_ENV_ALLOWED = ('PATH', 'PATHEXT', 'SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'COMSPEC', 'USERPROFILE', 'HOME',
                'HOMEDRIVE', 'HOMEPATH', 'APPDATA', 'LOCALAPPDATA', 'PROGRAMDATA', 'TEMP', 'TMP', 'TMPDIR',
                'USERNAME', 'USER', 'LOGNAME', 'LANG')
_FILTER_KEYS = ('clean', 'smudge', 'process')
_ABSOLUTE_PATH = re.compile(r"""(?:^|[\s'"(=:])(?:[A-Za-z]:[\\/]|[\\/])""")


def _safe_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key.upper() in _ENV_ALLOWED}
    env['GIT_OPTIONAL_LOCKS'] = '0'
    env['GIT_TERMINAL_PROMPT'] = '0'
    env['GIT_PAGER'] = 'cat'
    env['LC_ALL'] = 'C.UTF-8'
    return env


def _check_single_ref(part: str) -> bool:
    if not part or part.startswith('-') or ':' in part or '..' in part:
        return False
    return bool(_REF_PART.fullmatch(part))


def _check_ref(value: str, *, allow_range: bool = False) -> str:
    if not isinstance(value, str) or not value or len(value) > 100 or ':' in value:
        raise ValueError('invalid ref')
    if allow_range and ('...' in value or '..' in value):
        sep = '...' if '...' in value else '..'
        left, _, right = value.partition(sep)
        if not _check_single_ref(left) or not _check_single_ref(right):
            raise ValueError('invalid ref')
        return value
    if not _check_single_ref(value):
        raise ValueError('invalid ref')
    return value


def _check_filter_str(name: str, value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f'{name} must be a string')
    if not value or len(value) > 200 or '\n' in value or '\r' in value or '\x00' in value:
        raise ValueError(f'invalid {name}')
    return value


def _error_line(stderr: str, subcommand: str) -> str:
    """git's first real error line. Warnings are skipped, and a line naming an absolute path (such as
    the user's git config) is replaced: it would reach the model provider (D-130)."""
    lines = (line.strip() for line in stderr.splitlines())
    first = next((line for line in lines if line and not line.lower().startswith(('warning:', 'hint:'))), '')
    if not first or _ABSOLUTE_PATH.search(first):
        return f'git {subcommand} failed'
    return first[:200]


def _format_branch_header(header: str) -> str:
    text = header[3:] if header.startswith('## ') else header
    if text.startswith('No commits yet on '):
        return f'branch {text[len("No commits yet on "):]} (no commits yet)'
    if text.startswith('HEAD ('):
        return f'branch {text}'
    bracket = ''
    if '[' in text and text.endswith(']'):
        idx = text.rfind('[')
        bracket = text[idx + 1:-1].strip()
        text = text[:idx].strip()
    name = text.split('...', 1)[0].strip()
    return f'branch {name} ({bracket})' if bracket else f'branch {name}'


def _count_file_lines(path: Path) -> tuple[int | None, int | None]:
    try:
        size = path.stat().st_size
        if size > CHANGES_HASH_MAX_BYTES:
            return None, None
        data = path.read_bytes()
    except OSError:
        return None, None
    if b'\x00' in data:
        return None, None
    return len(data.splitlines()), 0


class GitAccess:
    """Bounded, read-only git wrapper scoped to one working directory (D-114)."""

    def __init__(
        self,
        root: Path,
        denied: tuple = (),
        *,
        runner=None,
        toplevel: Path | None = None,
        prefix: str = '',
    ) -> None:
        self._root = Path(root).resolve(strict=True)
        self._denied = tuple(Path(d).resolve() for d in denied)
        self._runner = runner or subprocess.run
        self._file_access = FileAccess(self._root, denied=self._denied)
        self._toplevel = Path(toplevel).resolve(strict=True) if toplevel is not None else self._root
        self._prefix = prefix.strip('/')
        self._overrides: list[str] | None = None

    def _filter_overrides(self) -> list[str]:
        """'-c filter.<name>.clean=' etc. for every configured filter driver: .gitattributes can
        attach a driver to any path, and diff, blame and status would run its command (D-114)."""
        if self._overrides is not None:
            return self._overrides
        cmd = self._build_cmd(self._root, 'config', ['--name-only', '--get-regexp', r'^filter\.'])
        try:
            completed = self._runner(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, timeout=GIT_TIMEOUT_SECONDS,
                                     env=_safe_env(), check=False)
        except subprocess.TimeoutExpired:
            raise ValueError(f'git timed out after {GIT_TIMEOUT_SECONDS} seconds') from None
        except OSError as exc:
            raise ValueError(f'git failed: {type(exc).__name__}') from None
        if completed.returncode not in (0, 1):     # 1: no filter configured
            err = completed.stderr
            err = err.decode('utf-8', errors='replace') if isinstance(err, (bytes, bytearray)) else str(err or '')
            if 'dubious ownership' in err.lower():
                raise ValueError('this repository is owned by another user; git refuses to read it')
            raise ValueError('git config could not be read')
        raw = completed.stdout
        text = raw.decode('utf-8', errors='replace') if isinstance(raw, (bytes, bytearray)) else str(raw or '')
        names = sorted({line.strip()[len('filter.'):].rpartition('.')[0]
                        for line in text.splitlines() if line.strip().lower().startswith('filter.')} - {''})
        overrides: list[str] = []
        for name in names:
            for key in _FILTER_KEYS:
                overrides += ['-c', f'filter.{name}.{key}=']
            overrides += ['-c', f'filter.{name}.required=false']
        self._overrides = overrides
        return overrides

    @classmethod
    def detect(cls, root: Path | str, denied: tuple = (), *, runner=None) -> GitAccess | None:
        if runner is None and shutil.which('git') is None:
            return None
        try:
            root_path = Path(root).resolve(strict=True)
        except OSError:
            return None
        if not root_path.is_dir():
            return None
        run_fn = runner or subprocess.run
        cmd = cls._build_cmd(root_path, 'rev-parse', ['--show-toplevel'])
        try:
            completed = run_fn(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=GIT_TIMEOUT_SECONDS,
                env=_safe_env(),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if completed.returncode != 0:
            return None
        raw = completed.stdout
        text = raw.decode('utf-8', errors='replace').strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
        if not text:
            return None
        try:
            toplevel = Path(text).resolve(strict=True)
        except OSError:
            return None
        if not root_path.is_relative_to(toplevel):
            return None
        rel = root_path.relative_to(toplevel)
        prefix = '' if rel == Path('.') else rel.as_posix()
        return cls(root_path, denied=denied, runner=runner, toplevel=toplevel, prefix=prefix)

    @staticmethod
    def _build_cmd(cwd: Path, subcommand: str, args: list[str], overrides: list[str] = ()) -> list[str]:
        cmd = [
            'git', '--no-pager',
            '-c', 'core.pager=cat',
            '-c', 'core.fsmonitor=false',
            '-c', 'log.showSignature=false',
            '-c', 'diff.external=',
            '-c', 'core.quotepath=false',
            '-c', 'color.ui=false',
            *overrides,
            '-C', str(cwd),
            subcommand,
        ]
        if subcommand in ('diff', 'show', 'log'):
            cmd.extend(['--no-ext-diff', '--no-textconv'])
        elif subcommand == 'blame':
            cmd.append('--no-textconv')
        cmd.extend(args)
        return cmd

    def _run(
        self,
        subcommand: str,
        args: list[str],
        *,
        cwd: Path | None = None,
        input_bytes: bytes | None = None,
        truncate: bool = True,
    ) -> str:
        cmd = self._build_cmd(cwd or self._root, subcommand, args, self._filter_overrides())
        kwargs: dict = {
            'stdout': subprocess.PIPE,
            'stderr': subprocess.PIPE,
            'timeout': GIT_TIMEOUT_SECONDS,
            'env': _safe_env(),
            'check': False,
        }
        if input_bytes is not None:
            kwargs['input'] = input_bytes
        else:
            kwargs['stdin'] = subprocess.DEVNULL
        try:
            completed = self._runner(cmd, **kwargs)
        except subprocess.TimeoutExpired:
            raise ValueError(f'git timed out after {GIT_TIMEOUT_SECONDS} seconds') from None
        except OSError as exc:
            raise ValueError(f'git failed: {type(exc).__name__}') from None
        stdout = completed.stdout
        stderr = completed.stderr
        out_bytes = bytes(stdout) if isinstance(stdout, (bytes, bytearray)) else str(stdout or '').encode('utf-8')
        err_text = (
            stderr.decode('utf-8', errors='replace')
            if isinstance(stderr, (bytes, bytearray))
            else str(stderr or '')
        )
        if completed.returncode != 0:
            if 'dubious ownership' in err_text.lower():
                raise ValueError('this repository is owned by another user; git refuses to read it')
            raise ValueError(_error_line(err_text, subcommand))
        if truncate and len(out_bytes) > GIT_OUTPUT_BYTES:
            return out_bytes[:GIT_OUTPUT_BYTES].decode('utf-8', errors='replace') + _TRUNCATION_NOTE
        return out_bytes.decode('utf-8', errors='replace')

    def _resolve_scope_path(self, path: str) -> Path:
        if not isinstance(path, str):
            raise TypeError('path must be a string')
        if not path.strip():
            raise ValueError('path must not be empty')
        if '\x00' in path:
            raise ValueError('path must not contain null bytes')
        relative = Path(path)
        if relative.drive or relative.root:
            raise ValueError('path must be relative')
        if '..' in relative.parts:
            raise ValueError('parent directory traversal is not allowed')
        if ':' in path:
            raise ValueError('alternate data streams are not allowed')
        candidate = self._root / relative
        if candidate.is_dir():
            return self._file_access.resolve_directory_path(path)
        return self._file_access.resolve_read_path(path)

    def _pathspecs(self, path: str | None = None) -> list[str]:
        if path is not None:
            resolved = self._resolve_scope_path(path)
            sub = resolved.relative_to(self._root)
            sub_posix = '' if sub == Path('.') else sub.as_posix()
            if self._prefix and sub_posix:
                scope = f'{self._prefix}/{sub_posix}'
            else:
                scope = self._prefix or sub_posix
        else:
            scope = self._prefix
        specs = [f':(top,literal){scope}']   # a user path is a path, never a glob
        # Case-insensitive globs match file_access.py's secret checks on Windows and Unix.
        for name in sorted(_SECRET_DIRS):
            specs.append(f':(top,exclude,glob,icase)**/{name}/**')
        for name in sorted(_SECRET_FILES):
            specs.append(f':(top,exclude,glob,icase)**/{name}')
        for suffix in _SECRET_SUFFIXES:
            specs.append(f':(top,exclude,glob,icase)**/*{suffix}')
        specs.append(':(top,exclude,glob,icase)**/.env.*')
        for denied in self._denied:
            if denied.is_relative_to(self._toplevel):
                rel = denied.relative_to(self._toplevel)
                if rel != Path('.'):
                    specs.append(f':(top,exclude,literal){rel.as_posix()}')
        return specs

    def _to_root_rel(self, repo_path: str) -> str:
        if not self._prefix:
            return repo_path
        prefix_slash = self._prefix + '/'
        if repo_path.startswith(prefix_slash):
            return repo_path[len(prefix_slash):]
        return repo_path

    # ---- read tools -------------------------------------------------------------------

    def status(self) -> str:
        raw = self._run('status', ['--porcelain=v1', '--branch', '-z', '--', *self._pathspecs()])
        tokens = raw.split('\x00')
        lines: list[str] = []
        idx = 0
        if tokens and tokens[0].startswith('## '):
            lines.append(_format_branch_header(tokens[0]))
            idx = 1
        entries: list[str] = []
        while idx < len(tokens):
            token = tokens[idx]
            idx += 1
            if not token or len(token) < 4:
                continue
            xy = token[:2]
            path = self._to_root_rel(token[3:])
            if xy[0] in ('R', 'C') and idx < len(tokens):
                orig = self._to_root_rel(tokens[idx])
                idx += 1
                entries.append(f'{xy} {orig} -> {path}')
            else:
                entries.append(f'{xy} {path}')
        if entries:
            lines.extend(entries)
        else:
            lines.append('clean')
        return '\n'.join(lines)

    def log(
        self,
        path: str | None = None,
        ref: str | None = None,
        max_count: int = GIT_LOG_DEFAULT,
        since: str | None = None,
        author: str | None = None,
        grep: str | None = None,
        pickaxe: str | None = None,
    ) -> str:
        if type(max_count) is not int or not 1 <= max_count <= GIT_LOG_MAX:
            raise ValueError(f'max_count must be an integer between 1 and {GIT_LOG_MAX}')
        checked_ref = _check_ref(ref, allow_range=True) if ref is not None else None
        since = _check_filter_str('since', since)
        author = _check_filter_str('author', author)
        grep = _check_filter_str('grep', grep)
        pickaxe = _check_filter_str('pickaxe', pickaxe)
        args = [
            '--date=short',
            '--format=%h%x09%ad%x09%an%x09%s',
            '--name-status',
            f'--max-count={max_count}',
        ]
        if since is not None:
            args.append(f'--since={since}')
        if author is not None:
            args.append(f'--author={author}')
        if grep is not None:
            args.append(f'--grep={grep}')
        if pickaxe is not None:
            args.append(f'-S{pickaxe}')
        args.append('--end-of-options')
        if checked_ref is not None:
            args.append(checked_ref)
        args.append('--')
        args.extend(self._pathspecs(path))
        out = self._run('log', args)
        return out.strip() or 'no commits'

    def diff(
        self,
        path: str | None = None,
        base: str | None = None,
        target: str | None = None,
        staged: bool = False,
        stat_only: bool = False,
    ) -> str:
        if type(staged) is not bool:
            raise ValueError('staged must be true or false')
        if type(stat_only) is not bool:
            raise ValueError('stat_only must be true or false')
        if target is not None and base is None:
            raise ValueError('target requires base')
        checked_base = _check_ref(base, allow_range=False) if base is not None else None
        checked_target = _check_ref(target, allow_range=False) if target is not None else None
        args = ['--relative']
        if staged:
            args.append('--cached')
        if stat_only:
            args.append('--numstat')
        args.append('--end-of-options')
        if checked_base is not None:
            args.append(checked_base)
        if checked_target is not None:
            args.append(checked_target)
        args.append('--')
        args.extend(self._pathspecs(path))
        out = self._run('diff', args)
        return out.strip() or 'no differences'

    def show(
        self,
        ref: str,
        path: str | None = None,
        stat_only: bool = False,
    ) -> str:
        checked_ref = _check_ref(ref, allow_range=False)
        if type(stat_only) is not bool:
            raise ValueError('stat_only must be true or false')
        args = [
            '--date=short',
            '--format=%h%x09%ad%x09%an%x09%s',
            '--relative',
        ]
        if stat_only:
            args.append('--numstat')
        args.extend(['--end-of-options', checked_ref, '--', *self._pathspecs(path)])
        return self._run('show', args).strip()

    def blame(
        self,
        path: str,
        start_line: int = 1,
        max_lines: int = GIT_BLAME_DEFAULT_LINES,
    ) -> str:
        if type(start_line) is not int or start_line < 1:
            raise ValueError('start_line must be a positive integer')
        if type(max_lines) is not int or not 1 <= max_lines <= GIT_BLAME_MAX_LINES:
            raise ValueError(f'max_lines must be an integer between 1 and {GIT_BLAME_MAX_LINES}')
        resolved = self._file_access.resolve_read_path(path)
        rel_file = resolved.relative_to(self._root).as_posix()
        args = [
            '--date=short',
            '-L', f'{start_line},+{max_lines}',
            '--end-of-options',
            '--', rel_file,
        ]
        raw = self._run('blame', args)
        formatted: list[str] = []
        for line in raw.splitlines():
            match = _BLAME_LINE.match(line)
            if match:
                sha, author, date, lineno, content = match.groups()
                formatted.append(f'{sha[:8]} {date} {author.strip()} {lineno}: {content}')
            else:
                formatted.append(line)
        return '\n'.join(formatted)

    # ---- task change report -----------------------------------------------------------

    def snapshot(self) -> dict[str, dict] | None:
        raw = self._run(
            'status',
            ['--porcelain=v1', '-z', '--untracked-files=all', '--', *self._pathspecs()],
            truncate=False,
        )
        tokens = raw.split('\x00')
        entries: list[tuple[str, str, str]] = []
        idx = 0
        while idx < len(tokens):
            token = tokens[idx]
            idx += 1
            if not token or len(token) < 4:
                continue
            xy = token[:2]
            repo_path = token[3:]
            if xy[0] in ('R', 'C') and idx < len(tokens):
                idx += 1
            entries.append((self._to_root_rel(repo_path), repo_path, xy))
            if len(entries) > CHANGES_MAX_TRACKED:
                return None

        result: dict[str, dict] = {}
        to_hash: list[tuple[str, str]] = []
        for rel_path, repo_path, xy in entries:
            disk_path = self._toplevel / repo_path
            if 'D' in xy:
                result[rel_path] = {'state': xy, 'digest': None}
                continue
            try:
                info = disk_path.lstat()
            except OSError:
                result[rel_path] = {'state': xy, 'digest': None}
                continue
            if not stat.S_ISREG(info.st_mode):
                result[rel_path] = {'state': xy, 'digest': ('other', info.st_size, info.st_mtime_ns)}
            elif info.st_size > CHANGES_HASH_MAX_BYTES or '\n' in repo_path or '\r' in repo_path:
                result[rel_path] = {'state': xy, 'digest': (info.st_size, info.st_mtime_ns)}
            else:
                result[rel_path] = {'state': xy, 'digest': None}
                to_hash.append((rel_path, repo_path))

        if to_hash:
            payload = ('\n'.join(repo_path for _, repo_path in to_hash) + '\n').encode('utf-8')
            hashed = self._run(
                'hash-object',
                ['--no-filters', '--stdin-paths'],   # never run a configured clean filter
                cwd=self._toplevel,
                input_bytes=payload,
                truncate=False,
            )
            digests = [line.strip() for line in hashed.splitlines() if line.strip()]
            for (rel_path, _), digest in zip(to_hash, digests):
                result[rel_path]['digest'] = digest
        return result

    def changes(self, before: dict[str, dict], after: dict[str, dict]) -> list[dict]:
        changed: list[tuple[str, dict, bool]] = []
        for rel_path, info in after.items():
            prev = before.get(rel_path)
            if prev is None:
                changed.append((rel_path, info, False))
            elif info['digest'] != prev['digest']:
                changed.append((rel_path, info, True))
            elif 'D' in info['state'] and 'D' not in prev['state']:
                changed.append((rel_path, info, True))

        if not changed:
            return []
        changed.sort(key=lambda item: item[0])
        more = max(0, len(changed) - CHANGES_MAX_LISTED)
        listed = changed[:CHANGES_MAX_LISTED]

        tracked_paths = [rel_path for rel_path, info, _ in listed if info['state'] != '??']
        numstats: dict[str, tuple[int | None, int | None]] = {}
        if tracked_paths:
            try:
                raw = self._run(
                    'diff',
                    ['HEAD', '--numstat', '--relative', '-z', '--',
                     *(f':(literal){p}' for p in tracked_paths)],
                    truncate=False,
                )
                for entry in raw.split('\x00'):
                    if not entry:
                        continue
                    parts = entry.split('\t', 2)
                    if len(parts) != 3:
                        continue
                    add_s, del_s, path = parts
                    if add_s == '-' or del_s == '-':
                        numstats[path] = (None, None)
                    else:
                        numstats[path] = (int(add_s), int(del_s))
            except ValueError:
                # Unborn HEAD (no commits yet): fall back to line counts below.
                numstats = {}

        items: list[dict] = []
        for rel_path, info, preexisting in listed:
            xy = info['state']
            if 'D' in xy:
                status = 'deleted'
            elif xy == '??' or 'A' in xy:
                status = 'added'
            else:
                status = 'modified'

            if rel_path in numstats:
                added, deleted = numstats[rel_path]
            elif status == 'deleted':
                added, deleted = 0, None
            else:
                added, deleted = _count_file_lines(self._root / rel_path)

            items.append({
                'path': rel_path,
                'status': status,
                'added': added,
                'deleted': deleted,
                'preexisting': preexisting,
            })

        if more:
            items.append({'path': None, 'more': more})
        return items
