"""Host-local data-analysis tool backed by DockerSandbox (docs/data_analysis_plan.md, D-112)."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
from pathlib import Path
import re
import time

from app.agent.step_models import ToolDefinition, ToolOutput
from app.tools.sandbox.executor import SandboxError, SandboxLimits
from app.tools.sandbox.output import MIN_LIMIT, shorten

logger = logging.getLogger(__name__)

ANALYSIS_IMAGE = 'aletheia-sandbox:py313-data'
MAX_FILES = 10
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
OUTPUT_TYPES = {
    '.png': 'image/png',
    '.svg': 'image/svg+xml',
    '.csv': 'text/csv',
    '.json': 'application/json',
    '.txt': 'text/plain',
    '.md': 'text/markdown',
}
MAX_SESSION_OUTPUT_BYTES = 500 * 1024 * 1024
ANALYSIS_TIMEOUT_SECONDS = 60
ANALYSIS_MEMORY = '1g'

_ENVELOPE_PREFIX = 'ALETHEIA-ANALYSIS-'
_MAX_OUTPUT_CHARS = 20_000
_MAX_CODE_CHARS = 8_000
_MAX_NAME_CHARS = 100
_CSV_PREVIEW_LINES = 20
_CSV_PREVIEW_LINE_CHARS = 300
_PNG_HEADER = b'\x89PNG\r\n\x1a\n'
_DISALLOWED_NAME_CHARS = re.compile(r'[^A-Za-z0-9._\-\u4e00-\u9fff]')
_WRAPPER_PATH = Path(__file__).resolve().parent / 'sandbox' / 'analysis_wrapper.py'
_WRAPPER_SOURCE: str | None = None


def wrapper_source() -> str:
    """Read the in-container wrapper script source once."""
    global _WRAPPER_SOURCE
    if _WRAPPER_SOURCE is None:
        _WRAPPER_SOURCE = _WRAPPER_PATH.read_text(encoding='utf-8')
    return _WRAPPER_SOURCE


def format_size(size: int) -> str:
    if size < 1024:
        return f'{size} B'
    if size < 1024 * 1024:
        return f'{max(1, round(size / 1024))} KB'
    return f'{size / (1024 * 1024):.1f} MB'


def sanitize_filename(name: str, index: int = 1) -> str:
    """Keep only ASCII alphanumerics, ._- and Chinese characters, up to 100 chars."""
    raw = str(name or '').replace('\\', '/').rsplit('/', 1)[-1]
    orig_ext = Path(raw).suffix.lower()
    clean_ext = _DISALLOWED_NAME_CHARS.sub('', orig_ext)
    if clean_ext and not clean_ext.startswith('.'):
        clean_ext = '.' + clean_ext
    cleaned = _DISALLOWED_NAME_CHARS.sub('', raw)
    if len(cleaned) > _MAX_NAME_CHARS:
        if clean_ext and cleaned.lower().endswith(clean_ext) and len(clean_ext) < _MAX_NAME_CHARS:
            stem = cleaned[:len(cleaned) - len(clean_ext)]
            cleaned = stem[:_MAX_NAME_CHARS - len(clean_ext)] + clean_ext
        else:
            cleaned = cleaned[:_MAX_NAME_CHARS]
    if not cleaned or cleaned.startswith('.'):
        return f'output-{index}{clean_ext}'
    return cleaned


def validate_file(name: str, data: bytes, *, index: int = 1) -> tuple[str | None, str | None, str | None]:
    """Validate one file returned from the container.

    Returns (clean_name, media_type, None) on success, or (None, None, chinese_reason) on rejection.
    """
    clean_name = sanitize_filename(name, index=index)
    ext = Path(clean_name).suffix.lower()
    if ext not in OUTPUT_TYPES:
        return None, None, f'{clean_name}：不支持的文件类型'
    if not isinstance(data, (bytes, bytearray)):
        return None, None, f'{clean_name}：文件内容无效'
    if len(data) > MAX_FILE_BYTES:
        return None, None, f'{clean_name}：文件超过 {MAX_FILE_BYTES // (1024 * 1024)} MB 上限'
    media_type = OUTPUT_TYPES[ext]
    if ext == '.png':
        if not bytes(data).startswith(_PNG_HEADER):
            return None, None, f'{clean_name}：不是有效的 PNG 文件'
    elif ext == '.svg':
        try:
            text = bytes(data).decode('utf-8')
        except UnicodeDecodeError:
            return None, None, f'{clean_name}：不是有效的 SVG 文件'
        head = text.lstrip('\ufeff \t\r\n').lower()
        if not (head.startswith('<svg') or head.startswith('<?xml')):
            return None, None, f'{clean_name}：不是有效的 SVG 文件'
    else:
        try:
            bytes(data).decode('utf-8')
        except UnicodeDecodeError:
            return None, None, f'{clean_name}：不是有效的 UTF-8 文本文件'
    return clean_name, media_type, None


def parse_envelope(raw: str, nonce: str) -> dict:
    """Extract the last envelope line matching the per-run nonce."""
    prefix = f'{_ENVELOPE_PREFIX}{nonce} '
    text = raw if isinstance(raw, str) else ''
    candidate = None
    for line in text.splitlines():
        if line.startswith(prefix):
            candidate = line[len(prefix):]
    if candidate is None:
        return {
            'exit_code': None,
            'timed_out': False,
            'output': text[:_MAX_OUTPUT_CHARS],
            'output_truncated': len(text) > _MAX_OUTPUT_CHARS,
            'files': [],
            'skipped': [],
            'note': '未找到有效的结果封包，按无文件处理。',
        }
    try:
        parsed = json.loads(candidate)
    except (ValueError, TypeError):
        return {
            'exit_code': None,
            'timed_out': False,
            'output': text[:_MAX_OUTPUT_CHARS],
            'output_truncated': len(text) > _MAX_OUTPUT_CHARS,
            'files': [],
            'skipped': [],
            'note': '结果封包 JSON 损坏，按无文件处理。',
        }
    if not isinstance(parsed, dict):
        return {
            'exit_code': None,
            'timed_out': False,
            'output': text[:_MAX_OUTPUT_CHARS],
            'output_truncated': len(text) > _MAX_OUTPUT_CHARS,
            'files': [],
            'skipped': [],
            'note': '结果封包格式无效，按无文件处理。',
        }
    out_raw = parsed.get('output')
    out_str = out_raw if isinstance(out_raw, str) else ''
    out_truncated = bool(parsed.get('output_truncated')) or len(out_str) > _MAX_OUTPUT_CHARS
    exit_code = parsed.get('exit_code')
    if exit_code is not None and type(exit_code) is not int:
        exit_code = None
    files = parsed.get('files') if isinstance(parsed.get('files'), list) else []
    skipped = parsed.get('skipped') if isinstance(parsed.get('skipped'), list) else []
    return {
        'exit_code': exit_code,
        'timed_out': bool(parsed.get('timed_out')),
        'output': out_str[:_MAX_OUTPUT_CHARS],
        'output_truncated': out_truncated,
        'files': files,
        'skipped': skipped,
        'note': None,
    }


def _csv_preview(data: bytes) -> str:
    text = data.decode('utf-8', errors='replace')
    lines = text.splitlines()[:_CSV_PREVIEW_LINES]
    return '\n'.join('  ' + line[:_CSV_PREVIEW_LINE_CHARS] for line in lines)


class AnalysisTool:
    """Host-local tool that runs Python data analysis in Docker and archives output files."""

    def __init__(self, sandbox, archive, task_id: str, max_chars: int = 16000,
                 clock=time.monotonic, *, image: str = ANALYSIS_IMAGE) -> None:
        if type(max_chars) is not int or max_chars < 1:
            raise ValueError('max_chars must be a positive integer')
        self._sandbox = sandbox
        self._archive = archive
        self._task_id = task_id
        self._max_chars = max_chars
        self._clock = clock
        self._image = image
        self.outputs: list[dict] = []

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            'run_analysis',
            'Run Python data analysis in an isolated sandbox and collect generated charts or tables. '
            'The workspace is mounted read-only; write files to /tmp/out to hand them back '
            '(png, svg, csv, json, txt, md; at most 10 files, 5 MB each, 20 MB total). '
            'The host attaches saved files below your answer, so do not link to or mention /tmp/out paths '
            'in the answer; refer to files by name only. '
            'numpy, pandas and matplotlib are available with the Agg backend and a CJK font. '
            'No network, 60 seconds, 1 GB memory. '
            'You cannot see images: print the key numbers you rely on. '
            'Use read_context_artifact on a returned ref to read full saved CSV, JSON or text files.',
            {
                'type': 'object',
                'properties': {
                    'code': {'type': 'string', 'minLength': 1, 'maxLength': _MAX_CODE_CHARS},
                },
                'required': ['code'],
                'additionalProperties': False,
            },
            effect='read',  # D-087
        )

    def _run_and_collect(self, code: str) -> str:
        limits = SandboxLimits(
            timeout_seconds=ANALYSIS_TIMEOUT_SECONDS,
            memory=ANALYSIS_MEMORY,
            output_chars=40_000_000,
        )
        run = self._sandbox.run_analysis(
            code, wrapper_source=wrapper_source(), image=self._image, limits=limits,
        )
        envelope = parse_envelope(run.raw, run.nonce)
        timed_out = run.timed_out or envelope['timed_out']
        exit_code = envelope['exit_code'] if envelope['exit_code'] is not None else run.exit_code
        if timed_out:
            status = 'timed out (limit reached, process killed)'
        elif exit_code == 137:
            status = 'killed (exit 137, likely memory limit)'
        else:
            status = f'exit code {exit_code}'
        trunc_note = ' [output truncated]' if envelope['output_truncated'] else ''
        header = f'{status}; {run.seconds:.1f}s{trunc_note}'

        skipped_lines: list[str] = []
        for entry in envelope['skipped']:
            if isinstance(entry, dict):
                sname = sanitize_filename(entry.get('name', 'file'))
                reason = str(entry.get('reason') or 'skipped')
                skipped_lines.append(f'{sname}：{reason}')

        saved_lines: list[str] = []
        session_total = self._archive.output_bytes_total()
        accepted_count = 0
        accepted_bytes = 0
        for idx, item in enumerate(envelope['files'], start=1):
            if not isinstance(item, dict):
                skipped_lines.append(f'output-{idx}：文件记录格式无效')
                continue
            raw_name = item.get('name')
            if accepted_count >= MAX_FILES:
                skipped_lines.append(f'{sanitize_filename(raw_name, index=idx)}：超过单次 {MAX_FILES} 个文件上限')
                continue
            raw_b64 = item.get('data')
            if not isinstance(raw_b64, str):
                skipped_lines.append(f'{sanitize_filename(raw_name, index=idx)}：文件内容无效')
                continue
            try:
                data = base64.b64decode(raw_b64, validate=True)
            except (binascii.Error, ValueError):
                skipped_lines.append(f'{sanitize_filename(raw_name, index=idx)}：文件内容编码无效')
                continue
            clean_name, media_type, error = validate_file(raw_name, data, index=idx)
            if error is not None or clean_name is None or media_type is None:
                skipped_lines.append(error or f'output-{idx}：文件校验失败')
                continue
            if accepted_bytes + len(data) > MAX_TOTAL_BYTES:
                skipped_lines.append(f'{clean_name}：超过单次 {MAX_TOTAL_BYTES // (1024 * 1024)} MB 总量上限')
                continue
            if session_total + len(data) > MAX_SESSION_OUTPUT_BYTES:
                skipped_lines.append(
                    f'{clean_name}：超过会话输出总量上限（{MAX_SESSION_OUTPUT_BYTES // (1024 * 1024)} MB）'
                )
                continue
            sha256 = hashlib.sha256(data).hexdigest()
            ref = self._archive.save_bytes(
                data,
                kind='output',
                metadata={
                    'name': clean_name,
                    'media_type': media_type,
                    'size': len(data),
                    'sha256': sha256,
                    'task_id': self._task_id,
                },
            )
            accepted_count += 1
            accepted_bytes += len(data)
            session_total += len(data)
            self.outputs.append({
                'ref': ref,
                'name': clean_name,
                'media_type': media_type,
                'size': len(data),
            })
            line = f'- {clean_name} ({media_type}, {format_size(len(data))}) ref={ref}'
            if media_type == 'text/csv':
                preview = _csv_preview(data)
                if preview:
                    line = f'{line}\n{preview}'
            saved_lines.append(line)

        sections = [header]
        if envelope['note']:
            sections.append(envelope['note'])
        after = []
        if saved_lines:
            after.append('\nFiles saved:\n' + '\n'.join(saved_lines))
        if skipped_lines:
            after.append('\nSkipped:\n' + '\n'.join(f'- {reason}' for reason in skipped_lines))
        if envelope['output']:
            # The printed text gives way first, so the list of saved files stays whole (D-137).
            room = self._max_chars - sum(len(part) + 1 for part in (*sections, *after))
            sections.append(shorten(envelope['output'], max(room, MIN_LIMIT)))
        return shorten('\n'.join([*sections, *after]), self._max_chars)

    async def invoke(self, arguments) -> ToolOutput:
        if not isinstance(arguments, dict) or set(arguments) != {'code'}:
            return ToolOutput(False, '', error='Expected code')
        code = arguments.get('code')
        if not isinstance(code, str) or not code.strip() or '\x00' in code or len(code) > _MAX_CODE_CHARS:
            return ToolOutput(False, '', error=f'code must be nonempty text of at most {_MAX_CODE_CHARS} characters')
        try:
            text = await asyncio.to_thread(self._run_and_collect, code)
        except SandboxError as exc:
            logger.warning('Analysis sandbox refused request: %s', type(exc).__name__)
            return ToolOutput(False, '', error=f'Analysis sandbox unavailable: {type(exc).__name__}')
        except Exception as exc:
            logger.warning('Analysis tool failed: %s', type(exc).__name__)
            return ToolOutput(False, '', error=f'Analysis failed: {type(exc).__name__}')
        return ToolOutput(True, text)
