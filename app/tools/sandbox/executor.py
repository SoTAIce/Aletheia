"""Host-side Docker sandbox for running workspace code (sandbox-step2-001).

Every run starts a fresh container from a fixed image with fixed limits
(docs/sandbox_execution_design.md section 6.2). Models never choose limits,
images, mounts or commands: callers can only run one workspace Python file or
pytest. Only the per-task workspace is mounted. Output is capped while it is
read, a timeout kills and removes the container, and results carry no host
details beyond exit code, flags and capped output.
run_python_code runs a short inline snippet with the workspace mounted read-only,
so read-only tasks can compute values without changing any file (D-028).
Secret files and directories inside the workspace are masked with empty mounts, and
existing auto-run locations (.github, .vscode, ...) are mounted read-only (D-029).

This is isolation against faulty or ordinary malicious code, not against
kernel exploits (see design section 10).
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath

from app.tools.filesystem.file_access import is_protected_write_path, is_secret_path

DEFAULT_IMAGE = 'aletheia-sandbox:py313'
LABEL = 'aletheia.sandbox=1'
MASK_SCAN_LIMIT = 20_000                     # workspace entries checked for secrets per run
SANDBOX_TOOLS = frozenset({'run_tests', 'run_python', 'run_python_code'})
_SCAN_SKIP = frozenset({'.venv', 'venv', 'node_modules', '__pycache__'})
_ARG = re.compile(r'[\w .,:=+@/-]{0,200}')


def host_call_timeout_seconds(limits: 'SandboxLimits | None' = None) -> float:
    """How long a caller must wait for one run so the sandbox's own timeout result arrives.

    Run limit, then up to 30 s for `docker rm -f` and 10 s for the CLI to exit (see _execute),
    plus room for container start-up on Docker Desktop.
    """
    return (limits or SandboxLimits()).timeout_seconds + 30 + 10 + 20


def host_path_pattern(paths) -> re.Pattern | None:
    """Matches these host directories in the docker CLI's messages (D-130): with either slash, and as
    Docker Desktop writes a Windows drive (/host_mnt/c/..., /run/desktop/mnt/host/c/...)."""
    forms = set()
    for path in (p if isinstance(p, PurePath) else PurePath(p) for p in paths):
        parts = [re.escape(part) for part in path.parts[1:]]
        drive = path.drive[:1] if re.fullmatch(r'[A-Za-z]:', path.drive) else ''
        # A one-part POSIX path (/tmp, /root) also exists inside the container: leave it alone.
        if not path.is_absolute() or len(parts) < (1 if drive else 2):
            continue
        body = r'[\\/]+'.join(parts)
        if drive:
            forms.add(rf'(?i:(?:{drive}:[\\/]+|/(?:host_mnt|run/desktop/mnt/host)/{drive}/){body})')
        else:
            forms.add(re.escape(path.anchor) + body)
    if not forms:
        return None
    return re.compile(f"(?:{'|'.join(sorted(forms, key=len, reverse=True))})(?![\\w-])")


class SandboxError(RuntimeError):
    """The request was refused before Docker ran, or the sandbox is unusable."""


@dataclass(frozen=True)
class SandboxLimits:
    timeout_seconds: float = 30
    memory: str = '512m'
    cpus: str = '1'
    pids: int = 128
    tmpfs_mb: int = 64
    output_chars: int = 20_000
    max_args: int = 16
    code_chars: int = 8_000


@dataclass(frozen=True)
class RunResult:
    exit_code: int | None
    timed_out: bool
    output: str
    truncated: bool
    seconds: float

    @property
    def killed(self) -> bool:
        """Exit 137 = SIGKILL, usually the memory limit (the container is gone, so not inspectable)."""
        return self.exit_code == 137

    def summary(self) -> str:
        if self.timed_out:
            status = 'timed out (limit reached, process killed)'
        elif self.killed:
            status = 'killed (exit 137, likely memory limit)'
        else:
            status = f'exit code {self.exit_code}'
        note = ' [output truncated]' if self.truncated else ''
        return f'{status}; {self.seconds:.1f}s{note}\n{self.output}'


@dataclass(frozen=True)
class AnalysisRun:
    raw: str
    truncated: bool
    nonce: str
    exit_code: int | None
    timed_out: bool
    seconds: float


ANALYSIS_DEFAULT_LIMITS = SandboxLimits(timeout_seconds=60, memory='1g', output_chars=40_000_000)
ANALYSIS_MAX_READ_BYTES = 30 * 1024 * 1024


class DockerSandbox:
    def __init__(self, workspace, *, image: str = DEFAULT_IMAGE, limits: SandboxLimits = SandboxLimits(),
                 docker: str = 'docker', popen=subprocess.Popen, run=subprocess.run, denied=()):
        root = Path(workspace)
        if not root.is_dir() or root.is_symlink():
            raise SandboxError('workspace must be an existing directory')
        self.workspace = root.resolve(strict=True)
        # Folders the user closed to the agent (workspace-001) inside the workspace, as lower-case
        # relative parts: masked with empty mounts like secrets, and refused as run paths.
        self._denied = frozenset(
            tuple(part.lower() for part in d.relative_to(self.workspace).parts)
            for d in (Path(x).resolve() for x in denied)
            if d != self.workspace and d.is_relative_to(self.workspace))
        temp = tempfile.gettempdir()
        self._host_paths = host_path_pattern(
            {root.absolute(), self.workspace, os.path.expanduser('~'), temp, os.path.realpath(temp)})
        self.image, self.limits, self.docker = image, limits, docker
        self._popen, self._run = popen, run

    # ---- request validation (before Docker runs) ----
    def _workspace_path(self, path: str, *, kind: str) -> str:
        if not isinstance(path, str) or not path.strip() or '\x00' in path:
            raise SandboxError('path must be a nonempty relative path')
        posix = PurePosixPath(path.replace('\\', '/'))
        if posix.is_absolute() or re.match(r'^[A-Za-z]:', path) or '..' in posix.parts:
            raise SandboxError('path must stay inside the workspace')
        host = self.workspace.joinpath(*posix.parts)
        current = self.workspace
        for part in posix.parts:  # refuse links anywhere on the way
            current = current / part
            if current.is_symlink():
                raise SandboxError('links are not allowed')
        if self._is_denied(posix.parts):
            raise SandboxError('path is in a folder the user has closed to the agent')
        if kind == 'file' and not host.is_file():
            raise SandboxError('file does not exist in the workspace')
        if kind == 'any' and not host.exists():
            raise SandboxError('path does not exist in the workspace')
        return str(PurePosixPath('/work', *posix.parts))

    def _args(self, args) -> list[str]:
        args = list(args or ())
        if len(args) > self.limits.max_args or any(
                not isinstance(a, str) or not _ARG.fullmatch(a) for a in args):
            raise SandboxError('arguments must be a few short plain strings')
        return args

    def _is_denied(self, parts) -> bool:
        lowered = tuple(part.lower() for part in parts)
        return any(lowered[:len(d)] == d for d in self._denied)

    # ---- protected paths inside the workspace (D-029) ----
    def protected_mounts(self, empty_file: str | None, *, workspace_mode: str = 'rw') -> list[str]:
        """Mount flags that hide secrets and freeze existing auto-run paths for one run."""
        flags, seen, stack = [], 0, [(self.workspace, (), False)]
        while stack:
            directory, parts, frozen = stack.pop()   # frozen: already inside a read-only mount
            try:
                children = sorted(os.scandir(directory), key=lambda e: e.name)
            except OSError:
                continue
            for entry in children:
                seen += 1
                if seen > MASK_SCAN_LIMIT:
                    raise SandboxError('workspace has too many files to check for secrets')
                rel = (*parts, entry.name)
                target = str(PurePosixPath('/work', *rel))
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    if self._is_denied(rel):
                        flags += ['--tmpfs', f'{target}:ro,size=4k']
                        continue
                    if entry.name.lower() in _SCAN_SKIP:
                        continue
                    if is_secret_path(rel):
                        flags += ['--tmpfs', f'{target}:ro,size=4k']     # an empty, unwritable directory
                        continue
                    freeze = workspace_mode == 'rw' and not frozen and is_protected_write_path(rel)
                    if freeze:
                        flags += ['--volume', f'{entry.path}:{target}:ro']
                    stack.append((entry.path, rel, frozen or freeze))   # secrets inside still get masked
                elif entry.is_file():
                    if is_secret_path(rel) or self._is_denied(rel):
                        if empty_file is None:
                            raise SandboxError('an empty mask file is required')
                        flags += ['--volume', f'{empty_file}:{target}:ro']
                    elif workspace_mode == 'rw' and not frozen and is_protected_write_path(rel):
                        flags += ['--volume', f'{entry.path}:{target}:ro']
        return flags

    # ---- docker command ----
    def build_command(self, argv: list[str], name: str, *, workspace_mode: str = 'rw',
                      empty_file: str | None = None, image: str | None = None,
                      limits: SandboxLimits | None = None) -> list[str]:
        lim = limits or self.limits
        img = image or self.image
        if workspace_mode not in ('rw', 'ro'):
            raise SandboxError('workspace mode must be rw or ro')
        masks = self.protected_mounts(empty_file, workspace_mode=workspace_mode)
        return [
            self.docker, 'run', '--rm', '--name', name, '--label', LABEL,
            '--network', 'none',
            '--read-only', '--tmpfs', f'/tmp:rw,noexec,nosuid,size={lim.tmpfs_mb}m',
            '--user', '1000:1000', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--memory', lim.memory, '--memory-swap', lim.memory, '--cpus', lim.cpus,
            '--pids-limit', str(lim.pids),
            '--env', 'PYTHONDONTWRITEBYTECODE=1', '--env', 'HOME=/tmp',
            '--volume', f'{self.workspace}:/work:{workspace_mode}', *masks, '--workdir', '/work',
            img, *argv,
        ]

    def run_python(self, path: str, args=()) -> RunResult:
        target = self._workspace_path(path, kind='file')
        if not target.endswith('.py'):
            raise SandboxError('only .py files can be run')
        return self._execute(['python', target, *self._args(args)])

    def run_python_code(self, code: str) -> RunResult:
        """Run inline Python with the workspace read-only; workspace modules are importable."""
        if not isinstance(code, str) or not code.strip() or '\x00' in code:
            raise SandboxError('code must be nonempty text')
        if len(code) > self.limits.code_chars:
            raise SandboxError(f'code must be at most {self.limits.code_chars} characters')
        return self._execute(['python', '-c', code], workspace_mode='ro')

    def run_tests(self, path: str | None = None) -> RunResult:
        argv = ['python', '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '--color=no']
        if path:
            argv.append(self._workspace_path(path, kind='any'))
        return self._execute(argv)

    def run_analysis(self, code: str, *, wrapper_source: str, image: str,
                     limits: SandboxLimits | None = None) -> AnalysisRun:
        """Run analysis code via the host wrapper with the workspace read-only (D-112)."""
        lim = limits or ANALYSIS_DEFAULT_LIMITS
        if not isinstance(code, str) or not code.strip() or '\x00' in code:
            raise SandboxError('code must be nonempty text')
        if len(code) > lim.code_chars:
            raise SandboxError(f'code must be at most {lim.code_chars} characters')
        nonce = secrets.token_hex(16)
        inner_timeout = f'{max(1.0, lim.timeout_seconds - 8):g}'
        result = self._execute(
            ['python', '-c', wrapper_source, nonce, code, inner_timeout],
            workspace_mode='ro', image=image, limits=lim,
            max_read_bytes=ANALYSIS_MAX_READ_BYTES,
        )
        return AnalysisRun(
            raw=result.output, truncated=result.truncated, nonce=nonce,
            exit_code=result.exit_code, timed_out=result.timed_out, seconds=result.seconds,
        )

    # ---- execution ----
    def _execute(self, argv: list[str], *, workspace_mode: str = 'rw',
                 image: str | None = None, limits: SandboxLimits | None = None,
                 max_read_bytes: int | None = None) -> RunResult:
        # The empty file that masks secrets lives outside the workspace and only for this run.
        with tempfile.TemporaryDirectory(prefix='aletheia-sbx-mask-') as mask_dir:
            empty = Path(mask_dir, 'empty')
            empty.write_bytes(b'')
            return self._execute_with(argv, workspace_mode, str(empty),
                                      image=image, limits=limits, max_read_bytes=max_read_bytes)

    def _execute_with(self, argv: list[str], workspace_mode: str, empty_file: str, *,
                      image: str | None = None, limits: SandboxLimits | None = None,
                      max_read_bytes: int | None = None) -> RunResult:
        lim = limits or self.limits
        name = 'aletheia-sbx-' + uuid.uuid4().hex[:12]
        cmd = self.build_command(argv, name, workspace_mode=workspace_mode, empty_file=empty_file,
                                 image=image, limits=lim)
        # The docker CLI itself needs the host env (DOCKER_HOST etc.); the container gets none of it.
        started = time.monotonic()
        try:
            proc = self._popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        except OSError as exc:
            raise SandboxError('docker is not available') from exc
        kept, total = bytearray(), [0]
        cap = max_read_bytes if max_read_bytes is not None else lim.output_chars * 4

        def drain():
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    return
                total[0] += len(chunk)
                if len(kept) < cap:
                    kept.extend(chunk[:cap - len(kept)])

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        timed_out = False
        try:
            proc.wait(timeout=lim.timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            self.remove(name)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        reader.join(timeout=5)
        text = kept.decode('utf-8', errors='replace')
        if self._host_paths is not None:
            # When docker itself fails, its message names the mounted folders.
            text = self._host_paths.sub('<host path>', text)
        truncated = total[0] > len(kept) or len(text) > lim.output_chars
        return RunResult(None if timed_out else proc.returncode, timed_out,
                         text[:lim.output_chars], truncated, time.monotonic() - started)

    def remove(self, name: str) -> None:
        self._run([self.docker, 'rm', '-f', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  timeout=30, check=False)

    # ---- availability and cleanup ----
    def image_available(self, image: str) -> bool:
        try:
            done = self._run([self.docker, 'image', 'inspect', image], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, timeout=20, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return done.returncode == 0

    def available(self) -> bool:
        return self.image_available(self.image)

    def leftover_containers(self) -> list[str]:
        done = self._run([self.docker, 'ps', '-aq', '--filter', f'label={LABEL}'], capture_output=True,
                         text=True, timeout=20, check=False)
        return done.stdout.split() if done.returncode == 0 else []
