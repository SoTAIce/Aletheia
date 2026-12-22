"""In-container wrapper for run_analysis (docs/data_analysis_plan.md, D-112).

Standard library only: the host reads this source and passes it to `python -c`,
so no volume mount or image rebuild is needed to ship it.

Anti-forgery note: model code already has write access to /tmp/out, so forging
an envelope line grants no extra capability; the host still takes only the last
line matching the per-run random nonce and re-validates every returned file.
"""

import base64
import json
import os
import subprocess
import sys

PREFIX = 'ALETHEIA-ANALYSIS-'
MAX_OUTPUT_CHARS = 20_000
MAX_FILES = 10
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
ALLOWED_EXTS = {'.png', '.svg', '.csv', '.json', '.txt', '.md'}

# Overridable via env for offline host tests only; never set inside the container.
OUT_DIR = os.environ.get('ALETHEIA_ANALYSIS_OUT_DIR') or '/tmp/out'
WORK_DIR = os.environ.get('ALETHEIA_ANALYSIS_WORK_DIR') or '/work'


def _emit(nonce, payload):
    sys.stdout.write(PREFIX + nonce + ' ' + json.dumps(payload, ensure_ascii=False, separators=(',', ':')) + '\n')
    sys.stdout.flush()


def _shorten(text):
    """The start and the end of long output, as app/tools/sandbox/output.py does it on the host (D-137)."""
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    room = MAX_OUTPUT_CHARS - 80
    head = text[:room // 4]
    cut = head.rfind('\n') + 1
    if cut > len(head) // 2:
        head = head[:cut]
    tail = text[-(room - len(head)):]
    cut = tail.find('\n') + 1
    if 0 < cut < len(tail) // 2:
        tail = tail[cut:]
    left = len(text) - len(head) - len(tail)
    return head + ('' if head.endswith('\n') else '\n') + '[... %d characters omitted here ...]\n' % left + tail


def _collect_files(out_dir):
    files = []
    skipped = []
    total_bytes = 0
    try:
        entries = sorted(os.scandir(out_dir), key=lambda e: e.name)
    except OSError:
        return files, skipped
    for entry in entries:
        name = entry.name
        try:
            is_regular = entry.is_file(follow_symlinks=False)
        except OSError:
            skipped.append({'name': name, 'reason': 'unreadable'})
            continue
        if not is_regular:
            reason = 'symlink' if entry.is_symlink() else 'directory'
            skipped.append({'name': name, 'reason': reason})
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext not in ALLOWED_EXTS:
            skipped.append({'name': name, 'reason': 'unsupported extension'})
            continue
        if len(files) >= MAX_FILES:
            skipped.append({'name': name, 'reason': 'file count limit'})
            continue
        try:
            size = entry.stat(follow_symlinks=False).st_size
        except OSError:
            skipped.append({'name': name, 'reason': 'unreadable'})
            continue
        if size > MAX_FILE_BYTES:
            skipped.append({'name': name, 'reason': 'file too large'})
            continue
        if total_bytes + size > MAX_TOTAL_BYTES:
            skipped.append({'name': name, 'reason': 'total size limit'})
            continue
        try:
            with open(entry.path, 'rb') as handle:
                data = handle.read(MAX_FILE_BYTES + 1)
        except OSError:
            skipped.append({'name': name, 'reason': 'unreadable'})
            continue
        if len(data) > MAX_FILE_BYTES:
            skipped.append({'name': name, 'reason': 'file too large'})
            continue
        if total_bytes + len(data) > MAX_TOTAL_BYTES:
            skipped.append({'name': name, 'reason': 'total size limit'})
            continue
        total_bytes += len(data)
        files.append({
            'name': name,
            'size': len(data),
            'data': base64.b64encode(data).decode('ascii'),
        })
    return files, skipped


def _main():
    nonce = sys.argv[1] if len(sys.argv) > 1 else ''
    try:
        code = sys.argv[2]
        timeout = float(sys.argv[3])
        os.makedirs(OUT_DIR, exist_ok=True)
        code_dir = os.path.dirname(os.path.abspath(OUT_DIR)) or '/tmp'
        code_path = os.path.join(code_dir, 'aletheia_code.py')
        with open(code_path, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(code)
        timed_out = False
        try:
            done = subprocess.run(
                [sys.executable, code_path],
                cwd=WORK_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
            )
            exit_code = done.returncode
            raw_out = done.stdout or b''
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = None
            raw_out = exc.stdout or b''
        if isinstance(raw_out, bytes):
            text = raw_out.decode('utf-8', errors='replace')
        else:
            text = str(raw_out)
        output_truncated = len(text) > MAX_OUTPUT_CHARS
        output = _shorten(text)
        files, skipped = _collect_files(OUT_DIR)
        _emit(nonce, {
            'exit_code': exit_code,
            'timed_out': timed_out,
            'output': output,
            'output_truncated': output_truncated,
            'files': files,
            'skipped': skipped,
        })
    except Exception as exc:
        _emit(nonce, {
            'exit_code': None,
            'timed_out': False,
            'output': type(exc).__name__,
            'output_truncated': False,
            'files': [],
            'skipped': [],
        })


if __name__ == '__main__':
    _main()
