"""Scheduled read-only tasks for the web backend (D-102, docs/scheduled_tasks_plan.md).

Configuration is loaded from SCHEDULES_FILE (default schedules.toml) at startup, confirmed once
per task fingerprint (persisted in data/schedules_confirmed.json), and run on an asyncio loop
attached to the FastAPI lifespan. Goal text never appears in errors, logs or health responses.
What each task did last, and the pause after repeated failures, is in schedule_state.py (D-139).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, time, timedelta
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sys
import tomllib
from typing import Any

from app.api.runs import ApiError
from app.api.schedule_state import (
    PAUSE_AFTER_FAILURES, ScheduleStates, notice_text, reason_text, write_json,
)
from app.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

MAX_SCHEDULES = 20
MAX_GOAL_CHARS = 4000
DEFAULT_MAX_SECONDS = 300.0
MIN_MAX_SECONDS = 1.0
MAX_MAX_SECONDS = 3600.0
DEFAULT_CATCH_UP_SECONDS = 12 * 3600
DEFAULT_RETRY_SECONDS = 60.0
DEFAULT_MAX_ATTEMPTS = 10
MAX_SLEEP_SLICE_SECONDS = 60.0
CLOSE_WAIT_SECONDS = 1.0
# The archive answered for an earlier start of the same time: nothing ran, so it is no failure.
_NOT_RUN = ('request_unfinished', 'request_conflict')

DEFAULT_CONFIRM_PATH = PROJECT_ROOT / 'data' / 'schedules_confirmed.json'

_NAME_RE = re.compile(r'^[A-Za-z0-9_-]{1,40}$')
_AT_RE = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')
_DAY_MAP = {'mon': 0, 'tue': 1, 'wed': 2, 'thu': 3, 'fri': 4, 'sat': 5, 'sun': 6}
_DAY_LABELS = ('周一', '周二', '周三', '周四', '周五', '周六', '周日')
_SCHEDULE_KEYS = frozenset({
    'name', 'at', 'days', 'goal', 'workspace', 'max_tokens', 'max_seconds', 'enabled',
})
_REQUIRED_KEYS = ('name', 'at', 'days', 'goal', 'max_tokens')


class ScheduleError(ValueError):
    """A schedule configuration or startup check error; Chinese message, never goal text."""


@dataclass(frozen=True, slots=True)
class Schedule:
    name: str
    at: time
    days: frozenset[int]
    goal: str
    max_tokens: int
    workspace: str | None = None
    max_seconds: float = DEFAULT_MAX_SECONDS
    enabled: bool = True

    def fingerprint(self) -> str:
        """SHA-256 of canonical JSON over all fields except enabled."""
        payload = {
            'name': self.name,
            'at': self.at.strftime('%H:%M'),
            'days': sorted(self.days),
            'goal': self.goal,
            'workspace': self.workspace,
            'max_tokens': self.max_tokens,
            'max_seconds': float(self.max_seconds),
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _parse_at(raw: Any, *, idx: int) -> time:
    if not isinstance(raw, str):
        raise ScheduleError(f'第 {idx} 个定时任务的 at 必须是 "HH:MM" 字符串')
    match = _AT_RE.fullmatch(raw)
    if not match:
        raise ScheduleError(f'第 {idx} 个定时任务的 at 格式不对（应为 "HH:MM"，00:00～23:59）')
    return time(int(match.group(1)), int(match.group(2)))


def _parse_days(raw: Any, *, idx: int) -> frozenset[int]:
    if isinstance(raw, str):
        if raw == 'daily':
            return frozenset(range(7))
        if raw == 'weekdays':
            return frozenset(range(5))
        raise ScheduleError(
            f'第 {idx} 个定时任务的 days 取值不对（字符串只认 "daily" 或 "weekdays"）'
        )
    if isinstance(raw, list):
        if not raw:
            raise ScheduleError(f'第 {idx} 个定时任务的 days 列表不能为空')
        seen: set[int] = set()
        for item in raw:
            if not isinstance(item, str) or item not in _DAY_MAP:
                raise ScheduleError(
                    f'第 {idx} 个定时任务的 days 列表只认 mon/tue/wed/thu/fri/sat/sun'
                )
            day = _DAY_MAP[item]
            if day in seen:
                raise ScheduleError(f'第 {idx} 个定时任务的 days 列表包含重复的星期 {item}')
            seen.add(day)
        return frozenset(seen)
    raise ScheduleError(
        f'第 {idx} 个定时任务的 days 必须是 "daily"、"weekdays" 或星期列表'
    )


def parse_schedules(data: dict) -> tuple[Schedule, ...]:
    """Validate a parsed TOML mapping and return a tuple of Schedule objects."""
    if not isinstance(data, dict):
        raise ScheduleError('定时任务配置文件内容必须是表结构')
    unknown_top = set(data) - {'schedule'}
    if unknown_top:
        raise ScheduleError(
            f'定时任务配置文件里有不认识的段：{", ".join(sorted(unknown_top))}（只认 [[schedule]]）'
        )
    raw_items = data.get('schedule', [])
    if not isinstance(raw_items, list):
        raise ScheduleError('定时任务配置文件的 schedule 必须是数组表（[[schedule]]）')
    if len(raw_items) > MAX_SCHEDULES:
        raise ScheduleError(f'定时任务最多 {MAX_SCHEDULES} 个（当前 {len(raw_items)} 个）')

    schedules: list[Schedule] = []
    seen_names: set[str] = set()
    for idx, body in enumerate(raw_items, start=1):
        if not isinstance(body, dict):
            raise ScheduleError(f'第 {idx} 个定时任务必须是表结构（[[schedule]]）')
        extra = set(body) - _SCHEDULE_KEYS
        if extra:
            raise ScheduleError(f'第 {idx} 个定时任务有不认识的字段：{", ".join(sorted(extra))}')
        for key in _REQUIRED_KEYS:
            if key not in body:
                raise ScheduleError(f'第 {idx} 个定时任务缺少必填字段 {key}')

        name = body['name']
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise ScheduleError(
                f'第 {idx} 个定时任务的 name 不合法（只含字母、数字、-、_，长度 1～40）'
            )
        if name in seen_names:
            raise ScheduleError(f'第 {idx} 个定时任务的 name 重复：{name}')
        seen_names.add(name)

        at = _parse_at(body['at'], idx=idx)
        days = _parse_days(body['days'], idx=idx)

        goal = body['goal']
        if not isinstance(goal, str) or not goal.strip() or '\x00' in goal:
            raise ScheduleError(f'第 {idx} 个定时任务的 goal 必须是非空字符串')
        if len(goal) > MAX_GOAL_CHARS:
            raise ScheduleError(f'第 {idx} 个定时任务的 goal 超过 {MAX_GOAL_CHARS} 字符上限')

        workspace: str | None = None
        if 'workspace' in body:
            raw_ws = body['workspace']
            if not isinstance(raw_ws, str) or not raw_ws.strip() or '\x00' in raw_ws:
                raise ScheduleError(f'第 {idx} 个定时任务的 workspace 必须是非空路径字符串')
            workspace = raw_ws.strip()

        max_tokens = body['max_tokens']
        if type(max_tokens) is not int or max_tokens < 1:
            raise ScheduleError(f'第 {idx} 个定时任务的 max_tokens 必须是正整数')

        raw_seconds = body.get('max_seconds', DEFAULT_MAX_SECONDS)
        if (
            type(raw_seconds) not in (int, float)
            or not math.isfinite(raw_seconds)
            or not (MIN_MAX_SECONDS <= raw_seconds <= MAX_MAX_SECONDS)
        ):
            raise ScheduleError(
                f'第 {idx} 个定时任务的 max_seconds 必须在 {int(MIN_MAX_SECONDS)}～{int(MAX_MAX_SECONDS)} 之间'
            )
        max_seconds = float(raw_seconds)

        enabled = body.get('enabled', True)
        if type(enabled) is not bool:
            raise ScheduleError(f'第 {idx} 个定时任务的 enabled 必须是布尔值')

        schedules.append(Schedule(
            name=name,
            at=at,
            days=days,
            goal=goal,
            max_tokens=max_tokens,
            workspace=workspace,
            max_seconds=max_seconds,
            enabled=enabled,
        ))
    return tuple(schedules)


def load_schedules(path: str | Path) -> tuple[Schedule, ...]:
    """Read and parse a schedules TOML file; errors are Chinese ScheduleError."""
    source = Path(path).resolve()
    try:
        data = tomllib.loads(source.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise ScheduleError(f'找不到定时任务配置文件 {source}') from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ScheduleError(f'读不了定时任务配置文件 {source}（{type(exc).__name__}）') from None
    except tomllib.TOMLDecodeError:
        raise ScheduleError(f'定时任务配置文件 {source} 不是合法的 TOML') from None
    return parse_schedules(data)


def next_run(schedule: Schedule, after: datetime) -> datetime:
    """Earliest scheduled local naive datetime strictly later than after."""
    base_date = after.date()
    for offset in range(8):
        day = base_date + timedelta(days=offset)
        if day.weekday() in schedule.days:
            candidate = datetime.combine(day, schedule.at)
            if candidate > after:
                return candidate
    raise ScheduleError(f'定时任务 {schedule.name} 没有可调度的星期')


def latest_due(
    schedule: Schedule,
    now: datetime,
    window_seconds: float = DEFAULT_CATCH_UP_SECONDS,
) -> datetime | None:
    """Most recent scheduled datetime <= now if within window_seconds, else None."""
    base_date = now.date()
    for offset in range(8):
        day = base_date - timedelta(days=offset)
        if day.weekday() in schedule.days:
            candidate = datetime.combine(day, schedule.at)
            if candidate <= now:
                if (now - candidate).total_seconds() <= window_seconds:
                    return candidate
                return None
    return None


def format_days(days: frozenset[int]) -> str:
    if days == frozenset(range(7)):
        return '每天'
    if days == frozenset(range(5)):
        return '工作日'
    return '、'.join(_DAY_LABELS[d] for d in sorted(days))


def format_schedule_table(schedules, *, now: datetime | None = None, paused=()) -> str:
    """Chinese startup summary table for enabled schedules; never includes goal text."""
    enabled = [s for s in schedules if s.enabled]
    if not enabled:
        return ''
    current = datetime.now() if now is None else now
    lines = [f'定时任务（已启用 {len(enabled)} 个）：']
    for s in enabled:
        nxt = ('已暂停（连续失败），在网页的“定时任务”里恢复' if s.name in paused
               else next_run(s, current).strftime('%Y-%m-%d %H:%M'))
        lines.append(
            f'  - {s.name}｜{s.at.strftime("%H:%M")}（{format_days(s.days)}）｜'
            f'下次：{nxt}｜上限：{s.max_tokens} tokens / {s.max_seconds:g}s'
        )
    return '\n'.join(lines)


def load_confirmed_fingerprints(confirm_path: str | Path | None = None) -> dict[str, str]:
    """Read stored {schedule_name: fingerprint} records; missing or corrupt files return {}."""
    target = DEFAULT_CONFIRM_PATH if confirm_path is None else Path(confirm_path)
    try:
        raw = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _save_confirmed_fingerprints(records: dict[str, str], confirm_path: Path) -> None:
    write_json(confirm_path, records)


def _format_schedule_summary(schedule: Schedule) -> str:
    preview = ' '.join(schedule.goal.split())
    if len(preview) > 80:
        preview = preview[:80] + '…'
    lines = [
        f'即将启用定时任务：{schedule.name}',
        f'  时间：{schedule.at.strftime("%H:%M")}（{format_days(schedule.days)}）',
        f'  目标：{preview}',
        f'  目录：{schedule.workspace or "（默认目录）"}',
        f'  预算：max_tokens={schedule.max_tokens}，max_seconds={schedule.max_seconds:g}',
    ]
    return '\n'.join(lines)


def confirm_schedules(
    schedules,
    *,
    confirmed: bool = False,
    confirm_path: str | Path | None = None,
    write=print,
    ask=input,
    interactive: bool | None = None,
) -> str | None:
    """Confirm each enabled schedule whose fingerprint is not yet stored (D-102).

    Returns a Chinese refusal reason, or None when every enabled schedule is confirmed.
    Confirmed fingerprints are saved to confirm_path (default data/schedules_confirmed.json).
    """
    enabled = [s for s in schedules if s.enabled]
    if not enabled:
        return None
    target = DEFAULT_CONFIRM_PATH if confirm_path is None else Path(confirm_path)
    stored = load_confirmed_fingerprints(target)
    pending = [s for s in enabled if stored.get(s.name) != s.fingerprint()]
    if not pending:
        return None

    is_interactive = sys.stdin.isatty() if interactive is None else interactive
    updated = dict(stored)
    for schedule in pending:
        write(_format_schedule_summary(schedule))
        if not confirmed:
            if not is_interactive:
                return '有未确认的定时任务，不能交互确认；确认要启动时加 --confirm-schedules。'
            try:
                answer = ask(f'允许启用定时任务 {schedule.name} 吗？输入 y 确认，其他任意输入取消：')
            except EOFError:
                answer = ''
            if answer.strip().lower() != 'y':
                return f'已取消：没有确认定时任务 {schedule.name}。'
        updated[schedule.name] = schedule.fingerprint()

    _save_confirmed_fingerprints(updated, target)
    return None


class Scheduler:
    """Asyncio loop that dispatches enabled schedules through RunManager.start_scheduled."""

    def __init__(
        self,
        runs,
        schedules,
        *,
        clock=datetime.now,
        sleep=asyncio.sleep,
        retry_seconds: float = DEFAULT_RETRY_SECONDS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        catch_up_seconds: float = DEFAULT_CATCH_UP_SECONDS,
        state_path: str | Path | None = None,
    ) -> None:
        self._runs = runs
        self._schedules = tuple(s for s in schedules if s.enabled)
        self._clock = clock
        self._sleep = sleep
        self._retry_seconds = float(retry_seconds)
        self._max_attempts = int(max_attempts)
        self._catch_up_seconds = float(catch_up_seconds)
        now = self._clock()
        self._next_at: dict[str, datetime] = {s.name: next_run(s, now) for s in self._schedules}
        self._states = ScheduleStates(self._schedules, state_path)
        self._loop_task: asyncio.Task | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._watching: set[asyncio.Task] = set()     # those whose run has started
        self._closing = False

    def start(self) -> None:
        if not self._schedules or self._loop_task is not None or self._closing:
            return
        now = self._clock()
        for s in self._schedules:
            self._next_at[s.name] = next_run(s, now)
        self._loop_task = asyncio.create_task(self._run_loop(now), name='schedule-loop')

    def status(self) -> list[dict]:
        """Public status for /api/health; never contains goal text."""
        return [self._status(s.name) for s in self._schedules]

    def _status(self, name: str) -> dict:
        record = self._states.get(name)
        return {
            'name': name,
            'next_run': None if record['paused_at'] else self._next_at[name].isoformat(),
            'last_status': record['status'],
            'last_planned_at': record['planned_at'],
            'last_finished_at': record['finished_at'],
            'last_reason': reason_text(record['reason']),
            'last_notices': [notice_text(code) for code in record['notices']],
            'failures': record['failures'],
            'paused_at': record['paused_at'],
        }

    def resume(self, name: str) -> dict:
        """Let a paused task run again from its next time on; KeyError for an unknown name (D-139)."""
        if name not in self._next_at:
            raise KeyError(name)
        self._states.resume(name)
        self._next_at[name] = next_run(next(s for s in self._schedules if s.name == name), self._clock())
        return self._status(name)

    def _track_task(self, coro, *, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        task.add_done_callback(self._watching.discard)
        return task

    def _dispatch(self, schedule: Schedule, planned_at: datetime) -> None:
        if self._states.paused(schedule.name):
            return
        self._track_task(
            self._submit_and_watch(schedule, planned_at),
            name=f'schedule-dispatch-{schedule.name}-{planned_at:%Y%m%d%H%M}',
        )

    def _finish(self, schedule: Schedule, planned_at: datetime, status: str, reason: str | None = None,
                notices=()) -> None:
        if self._states.finish(schedule.name, planned_at, status, self._clock(), reason=reason, notices=notices):
            logger.warning('Scheduled task %s paused after %d failures in a row',
                           schedule.name, PAUSE_AFTER_FAILURES)

    async def _submit(self, schedule: Schedule, planned_at: datetime):
        """The started run, or None when it could not start (the reason is recorded)."""
        for attempt in range(1, self._max_attempts + 1):
            if self._closing:
                return None
            try:
                return self._runs.start_scheduled(schedule, planned_at)[0]
            except ApiError as exc:
                if exc.code == 'shutting_down':
                    return None
                busy = exc.code in ('session_busy', 'too_many_runs')
                if busy and attempt < self._max_attempts:
                    await self._sleep(self._retry_seconds)
                    continue
                self._finish(schedule, planned_at, 'skipped' if busy else 'failed', exc.code)
                logger.warning(
                    'Scheduled task %s %s for %s (%s)',
                    schedule.name,
                    'skipped' if busy else 'rejected',
                    planned_at.strftime('%Y-%m-%d %H:%M'),
                    exc.code,
                )
                return None
        return None

    async def _submit_and_watch(self, schedule: Schedule, planned_at: datetime) -> None:
        run = await self._submit(schedule, planned_at)
        if run is None:
            return
        self._watching.add(asyncio.current_task())     # stop() leaves it alone: its ending is still to come
        self._states.begin(schedule.name, planned_at)
        while run.finished_at is None:
            changed = run._changed
            if run.finished_at is not None:
                break
            await changed.wait()
        self._finish(schedule, planned_at, *self._ending(run))

    def _ending(self, run) -> tuple[str, str | None, list[str]]:
        """(status, reason code, notice codes) of a finished run."""
        event = run.events[-1] if run.events else {}
        if run.status == 'completed':
            usage = event.get('usage')
            notes = usage.get('notices') if isinstance(usage, dict) else None
            return 'completed', None, [n['code'] for n in notes or () if isinstance(n, dict) and 'code' in n]
        if run.status == 'cancelled':
            return ('interrupted', 'shutdown', []) if self._closing else ('cancelled', None, [])
        if run.status == 'failed':
            reason = event.get('failure_kind') or event.get('code')
            return ('interrupted' if reason in _NOT_RUN else 'failed'), reason, []
        return 'failed', run.status, []

    def _catch_up(self, now: datetime) -> None:
        """At startup: the last missed time of each task, unless its ending is already known."""
        for s in self._schedules:
            due = latest_due(s, now, window_seconds=self._catch_up_seconds)
            record = self._states.get(s.name)
            if record['status'] == 'running' and (due is None or record['planned_at'] != due.isoformat()):
                # The backend stopped in the middle and the archive will not be asked again.
                self._states.finish(s.name, datetime.fromisoformat(record['planned_at']), 'interrupted', now,
                                    reason='request_unfinished')
            if due is not None and not self._states.settled(s.name, due):
                self._dispatch(s, due)

    async def _run_loop(self, initial_now: datetime) -> None:
        try:
            self._catch_up(initial_now)
            while not self._closing:
                now = self._clock()
                for s in self._schedules:
                    planned = self._next_at[s.name]
                    if planned <= now:
                        due = latest_due(s, now, window_seconds=self._catch_up_seconds)
                        if due is not None and due >= planned:
                            self._dispatch(s, due)
                        self._next_at[s.name] = next_run(s, now)
                earliest = min(self._next_at.values())
                delay = (earliest - now).total_seconds()
                wait = min(max(delay, 0.0), MAX_SLEEP_SLICE_SECONDS)
                await self._sleep(wait)
        except asyncio.CancelledError:
            return

    async def stop(self) -> None:
        """Start nothing more; runs already going are still watched until aclose (D-139)."""
        self._closing = True
        tasks = [t for t in self._bg_tasks if not t.done() and t not in self._watching]
        if self._loop_task is not None and not self._loop_task.done():
            tasks.append(self._loop_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._loop_task = None

    async def aclose(self) -> None:
        """Close after RunManager.aclose has ended the runs, so that their endings are recorded."""
        await self.stop()
        watching = [t for t in self._watching if not t.done()]
        if watching:
            _, pending = await asyncio.wait(watching, timeout=CLOSE_WAIT_SECONDS)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        self._bg_tasks.clear()
        self._watching.clear()
