"""A small file that changes whenever this project writes to the knowledge base (D-141).

`python -m app.knowledge` and the web backend are separate processes: the keyword index a running
backend keeps in memory cannot see what the command wrote. Every write puts a new random value into
the file, and every search compares it. The file's time alone would not do: two quick writes can
share one.
"""

import os
import secrets
import time

from app.config import PROJECT_ROOT

PATH = PROJECT_ROOT / 'data' / 'knowledge_version'
# Milvus may answer from slightly older data (bounded consistency, 5 seconds by default), so an
# index built sooner than this after a write may lack the last chunks and is built once more.
SETTLE_SECONDS = 10.0


def mark_changed() -> bool:
    """Tell every process that the knowledge base changed; False if the file cannot be written."""
    try:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        PATH.write_text(secrets.token_hex(8) + '\n', encoding='utf-8')
    except OSError:
        return False
    return True


def current() -> tuple[bytes, bool] | None:
    """What an index read from now on belongs to; differs after a write and once it has settled."""
    try:
        with open(PATH, 'rb') as handle:
            return handle.read(64), time.time() - os.fstat(handle.fileno()).st_mtime >= SETTLE_SECONDS
    except OSError:
        return None
