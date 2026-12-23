"""What happened to each scheduled task last time, kept across restarts (D-139, docs/schedule_status_plan.md).

One small JSON file, data/schedules_state.json: per task the last run's planned time, end, status,
reason code and answer notice codes, the number of failures in a row and when the task was paused.
Never the goal, the answer or an error text. A file that is damaged or cannot be written costs only
the record: the tasks run as before.
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
from pathlib import Path
import re

from app.agent.notices import NOTICES
from app.agent.runtime import FAILURE_MESSAGES
from app.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

DEFAULT_STATE_PATH = PROJECT_ROOT / 'data' / 'schedules_state.json'
PAUSE_AFTER_FAILURES = 3

# The run's own endings. 'interrupted' has no known result: the backend stopped in the middle.
SETTLED = frozenset({'completed', 'failed', 'cancelled', 'interrupted'})
_STATUSES = SETTLED | {'running', 'skipped'}
_CODE_RE = re.compile(r'^[a-z][a-z0-9_.]{0,63}$')
_MAX_NOTICES = 10

# Reason codes that are not a failure kind of the run itself.
_REASONS = {
    'blocked': '任务停下来等回答，但定时任务没有人能回答。',
    'workspace_invalid': '任务的工作目录不能用了，请检查 schedules.toml 里的 workspace。',
    'session_busy': '到点时这个会话还有任务在运行，等了一阵仍没有轮到。',
    'too_many_runs': '到点时同时运行的任务已达上限，等了一阵仍没有轮到。',
    'shutdown': '后端关闭时任务还没有跑完。',
    'request_unfinished': '后端中途停止，这次没有留下结果。',
    'request_conflict': '这个时间点已经用原来的内容提交过，没有再跑。',
}


def reason_text(code: str | None) -> str | None:
    """A fixed Chinese sentence for a stored reason code."""
    if code is None:
        return None
    return FAILURE_MESSAGES.get(code) or _REASONS.get(code) or f'任务没有正常结束（{code}）。'


def notice_text(code: str) -> str:
    return NOTICES.get(code) or '注意：这次运行有提示，请打开会话查看。'


def write_json(path: Path, data: dict) -> None:
    """Replace a small JSON file in one step."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def _when(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return value if datetime.fromisoformat(value).tzinfo is None else None
    except ValueError:
        return None


def _code(value) -> str | None:
    return value if isinstance(value, str) and _CODE_RE.fullmatch(value) else None


def _empty(fingerprint: str | None = None) -> dict:
    return {'fingerprint': fingerprint, 'planned_at': None, 'finished_at': None, 'status': 'never',
            'reason': None, 'notices': [], 'failures': 0, 'paused_at': None}


def _read_record(raw) -> dict | None:
    """One stored record with every field checked, or None when it is not one."""
    if not isinstance(raw, dict) or not isinstance(raw.get('fingerprint'), str):
        return None
    record = _empty(raw['fingerprint'])
    planned = _when(raw.get('planned_at'))
    if raw.get('status') in _STATUSES and planned is not None:
        notices = raw.get('notices') if isinstance(raw.get('notices'), list) else []
        record.update(status=raw['status'], planned_at=planned, finished_at=_when(raw.get('finished_at')),
                      reason=_code(raw.get('reason')),
                      notices=[c for c in notices if _code(c)][:_MAX_NOTICES])
    failures = raw.get('failures')
    if type(failures) is int and failures > 0:
        record['failures'] = failures
    record['paused_at'] = _when(raw.get('paused_at'))
    return record


class ScheduleStates:
    """The records of the enabled tasks; without a path they live in memory only."""

    def __init__(self, schedules, path: str | Path | None = None) -> None:
        self._path = None if path is None else Path(path)
        self._records = self._load()          # keeps the records of tasks that are switched off
        changed = False
        for schedule in schedules:
            fingerprint = schedule.fingerprint()
            record = self._records.get(schedule.name)
            if record is None:
                self._records[schedule.name] = _empty(fingerprint)
            elif record['fingerprint'] != fingerprint:
                # The user changed the task, so its old failures say nothing about the new one.
                record.update(fingerprint=fingerprint, failures=0, paused_at=None)
                changed = True
        if changed:
            self._save()

    def _load(self) -> dict[str, dict]:
        if self._path is None:
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, RecursionError) as exc:
            logger.warning('Schedule state not readable, starting empty: %s', type(exc).__name__)
            return {}
        if not isinstance(raw, dict):
            logger.warning('Schedule state not readable, starting empty: not an object')
            return {}
        records = {name: _read_record(item) for name, item in raw.items()}
        return {name: record for name, record in records.items() if record is not None}

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            write_json(self._path, self._records)
        except OSError as exc:
            logger.warning('Schedule state not saved: %s', type(exc).__name__)

    def get(self, name: str) -> dict:
        return dict(self._records[name])

    def paused(self, name: str) -> bool:
        return self._records[name]['paused_at'] is not None

    def settled(self, name: str, planned_at: datetime) -> bool:
        """Whether this planned time, or a later one, already has an ending."""
        record = self._records[name]
        return record['status'] in SETTLED and datetime.fromisoformat(record['planned_at']) >= planned_at

    def begin(self, name: str, planned_at: datetime) -> None:
        self._records[name].update(status='running', planned_at=planned_at.isoformat(), finished_at=None,
                                   reason=None, notices=[])
        self._save()

    def finish(self, name: str, planned_at: datetime, status: str, now: datetime, *,
               reason: str | None = None, notices=()) -> bool:
        """Record an ending; True when it is the failure that pauses the task."""
        record = self._records[name]
        record.update(status=status, planned_at=planned_at.isoformat(),
                      finished_at=now.isoformat(timespec='seconds'), reason=_code(reason),
                      notices=[c for c in notices if _code(c)][:_MAX_NOTICES])
        pausing = False
        if status == 'completed':
            record['failures'] = 0
        elif status == 'failed':
            record['failures'] += 1
            pausing = record['failures'] >= PAUSE_AFTER_FAILURES and record['paused_at'] is None
            if pausing:
                record['paused_at'] = now.isoformat(timespec='seconds')
        self._save()
        return pausing

    def resume(self, name: str) -> None:
        """Let a paused task run again at its next time; KeyError for an unknown name."""
        record = self._records[name]
        if record['paused_at'] is not None:
            record.update(paused_at=None, failures=0)
            self._save()
