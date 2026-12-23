"""Shared knowledge base preview, build, cancel, and source management (D-110)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable, Iterable

from loguru import logger

from app.services.workspace import WorkspacePolicy

MAX_FAILURES_BEFORE_ANY_SUCCESS = 3
STAGE_LABELS = {
    'read': '读取或切块失败',
    'connect': '连接 Milvus 失败',
    'collection': 'Milvus 集合不可用',
    'embed_config': '没有配置嵌入密钥',
    'embed': '调用嵌入接口失败',
    'write': '写入 Milvus 失败',
}

MAX_PREVIEW_ITEMS = 500
MAX_PREVIEWS = 20
MAX_BUILD_FAILURES = 200
MAX_SOURCES = 2000
MAX_SOURCE_CHARS = 4096


class KnowledgeError(ValueError):
    """User-facing knowledge management error with a code and Chinese message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


def _exception_type(exc: BaseException) -> str:
    seen = set()
    while exc.__cause__ is not None and id(exc) not in seen:
        seen.add(id(exc))
        exc = exc.__cause__
    return type(exc).__name__


def _extraction_message(exc: BaseException) -> str | None:
    """The fixed Chinese reason of a DocumentTextError in the cause chain (D-111), if any."""
    from app.services.document_text import DocumentTextError
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, DocumentTextError):
            return exc.message
        exc = exc.__cause__
    return None


def _failure(exc: BaseException) -> str:
    message = _extraction_message(exc)
    if message is not None:     # fixed text written by the extractor, never document content
        return f"{STAGE_LABELS['read']}：{message}"
    label = STAGE_LABELS.get(getattr(exc, 'stage', None))
    return f'{label}，{_exception_type(exc)}' if label else _exception_type(exc)


def _read_failure(exc: BaseException) -> str:
    if getattr(exc, 'stage', None) in STAGE_LABELS:
        return _failure(exc)
    return f"{STAGE_LABELS['read']}，{_exception_type(exc)}"


def _stop_hint(stages: list[str | None]) -> str:
    kinds = set(stages)
    if kinds == {'connect'}:
        return '请先启动 Milvus，例如 docker compose -f deploy/milvus/compose.yaml start。'
    if kinds == {'collection'}:
        return ('Milvus 在运行，但知识库集合不能用（常见原因是向量维度和 EMBEDDING_DIMENSIONS 不一致）；'
                '请核对配置，确需重建时见 MILVUS_ALLOW_DROP_ON_DIMENSION_MISMATCH 的说明。')
    if kinds == {'embed_config'}:
        return '请在 .env 里配置 DASHSCOPE_API_KEY。'
    if kinds == {'embed'}:
        return '嵌入接口调用失败，请检查密钥、网络和额度。'
    return '请先检查 Milvus 是否在运行、DASHSCOPE_API_KEY 是否已配置。'


def source_prefix(root: Path) -> str:
    # 磁盘根（C:/、/）的 as_posix 已以斜杠结尾，不能再补一个，否则前缀成了 C:// 匹配不到来源。
    return root.as_posix().rstrip('/') + '/'


def stale_sources(root: Path, files: Iterable[Path], sources: Iterable[str]) -> list[str]:
    """Return sorted sources under root that are not in the current file list."""
    current = {path.resolve().as_posix() for path in files}
    prefix = source_prefix(root)
    return sorted(source for source in sources if source.startswith(prefix) and source not in current)


def _store_failure(exc: BaseException) -> tuple[str, str]:
    from app.core.milvus_client import MilvusCollectionError, MilvusConnectError
    if isinstance(exc, MilvusConnectError):
        return 'connect', f'连接 Milvus 失败，{_exception_type(exc)}'
    if isinstance(exc, MilvusCollectionError):
        return 'collection', f'Milvus 集合不可用，{_exception_type(exc)}'
    return 'write', f'列出来源失败，{_exception_type(exc)}'


@dataclass(frozen=True)
class _PreviewRecord:
    preview_id: str
    root: Path
    files: tuple[Path, ...]
    prune_sources: tuple[str, ...]
    created_at: float
    expires_at: float


@dataclass
class _BuildJob:
    build_id: str
    preview_id: str
    root: Path
    files: tuple[Path, ...]
    prune_sources: tuple[str, ...]
    cancel_event: threading.Event = field(default_factory=threading.Event)
    state: dict[str, Any] = field(default_factory=dict)

    def snapshot(self) -> dict[str, Any]:
        copy = dict(self.state)
        copy['failures'] = [dict(item) for item in self.state.get('failures', ())]
        return copy


class KnowledgeBuilder:
    """Thread-safe preview, build, cancel, status, and source management."""

    def __init__(
        self,
        index_service: Any = None,
        policy: Any = None,
        clock: Callable[[], float] = time.monotonic,
        preview_ttl_seconds: float = 600.0,
    ) -> None:
        if index_service is None:
            from app.services.vector_index_service import vector_index_service
            index_service = vector_index_service
        self._index_service = index_service
        self._policy = policy
        self._clock = clock
        self._preview_ttl = float(preview_ttl_seconds)
        self._lock = threading.Lock()
        self._previews: dict[str, _PreviewRecord] = {}
        self._current_build: _BuildJob | None = None

    def _purge_expired_locked(self, now: float) -> None:
        expired = [pid for pid, rec in self._previews.items() if now >= rec.expires_at]
        for pid in expired:
            del self._previews[pid]

    def _check_directory(self, directory: str | Path) -> Path:
        if self._policy is not None:
            check = self._policy.check(directory)
            if check.problem is not None:
                code = 'directory_not_found' if check.problem == 'not_found' else check.problem
                raise KnowledgeError(code, check.message or '目录不可用。')
            return Path(check.path).resolve()
        if not isinstance(directory, (str, Path)) or not str(directory).strip():
            raise KnowledgeError('invalid', '目录不能为空。')
        path = Path(directory)
        if not path.is_dir():
            raise KnowledgeError('directory_not_found', '这个目录不存在。')
        return path.resolve()

    def _blocked(self, source: str) -> str | None:
        """Why a stored source would be left out now. Sources are stored resolved: no disk access."""
        from app.services.vector_index_service import blocked_reason
        return blocked_reason(self._policy or WorkspacePolicy.from_config(), Path(source))

    def _count_file(self, path: Path) -> tuple[int, int, list[str]]:
        """Return (chunk_count, total_chars, notes) for one file without writing to Milvus."""
        from app.services.document_text import EXTRACTED_SUFFIXES, extract_file
        from app.services.vector_index_service import VectorIndexService
        count_with_notes = getattr(self._index_service, 'count_chunks_with_notes', None)
        custom_count_chunks = (
            isinstance(self._index_service, VectorIndexService)
            and (
                'count_chunks' in self._index_service.__dict__
                or type(self._index_service).count_chunks is not VectorIndexService.count_chunks
            )
        )
        if callable(count_with_notes) and not custom_count_chunks:
            chunks, chars, notes = count_with_notes(path)
            return int(chunks), int(chars), list(notes)
        chunks = int(self._index_service.count_chunks(path))
        if path.suffix.lower() in EXTRACTED_SUFFIXES:
            try:
                chars = len(extract_file(path).text) if path.is_file() else 0
            except Exception:
                chars = 0
        else:
            try:
                chars = len(path.read_text(encoding='utf-8-sig')) if path.is_file() else 0
            except OSError:
                chars = 0
        return chunks, chars, []

    def preview(self, directory: str | Path, exclude: Iterable[str] = (), prune: bool = False) -> dict[str, Any]:
        root = self._check_directory(directory)
        exclude_list = [item for item in exclude]
        try:
            scan = self._index_service.scan_files(root, exclude=exclude_list, policy=self._policy)
        except ValueError:
            raise KnowledgeError('invalid_exclude', '排除路径无效：请使用非空且不含 .. 的相对路径。') from None
        files = scan.files

        existing: dict[str, int] | None = None
        sources_known = True
        prune_error: str | None = None
        try:
            existing = self._index_service._store_manager.source_counts()
        except Exception as exc:
            sources_known = False
            _, prune_error = _store_failure(exc)
            logger.warning('Knowledge preview source scan failed: {}', type(exc).__name__)

        total_chunks = 0
        total_chars = 0
        failed = 0
        file_items: list[dict[str, Any]] = []
        for path in files:
            rel = path.relative_to(root).as_posix()
            resolved = path.resolve().as_posix()
            try:
                chunks, chars, notes = self._count_file(path)
            except Exception as exc:
                failed += 1
                if len(file_items) < MAX_PREVIEW_ITEMS:
                    file_items.append({'path': rel, 'chunks': 0, 'action': None, 'error': _read_failure(exc), 'notes': []})
                continue
            total_chunks += chunks
            total_chars += chars
            action = ('replace' if resolved in existing else 'add') if sources_known and existing is not None else None
            if len(file_items) < MAX_PREVIEW_ITEMS:
                file_items.append({'path': rel, 'chunks': chunks, 'action': action, 'error': None, 'notes': notes})

        prefix = source_prefix(root)
        if prune and sources_known and existing is not None:
            stale = stale_sources(root, files, existing.keys())
            prune_items = [{'source': src[len(prefix):], 'chunks': existing[src]} for src in stale[:MAX_PREVIEW_ITEMS]]
            prune_count = len(stale)
        else:
            stale = []
            prune_items = []
            prune_count = 0
        blocked_existing = [src for src in existing or () if src.startswith(prefix) and self._blocked(src)]

        now = self._clock()
        preview_id = secrets.token_urlsafe(16)
        record = _PreviewRecord(
            preview_id=preview_id,
            root=root,
            files=tuple(files),
            prune_sources=tuple(stale),
            created_at=now,
            expires_at=now + self._preview_ttl,
        )
        with self._lock:
            self._purge_expired_locked(now)
            self._previews[preview_id] = record
            while len(self._previews) > MAX_PREVIEWS:
                oldest = next(iter(self._previews))
                del self._previews[oldest]

        result: dict[str, Any] = {
            'preview_id': preview_id,
            'directory': str(root),
            'expires_in': int(self._preview_ttl),
            'files': file_items,
            'file_count': len(files),
            'total_chunks': total_chunks,
            'total_chars': total_chars,
            'prune': prune_items,
            'prune_count': prune_count,
            'sources_known': sources_known,
            'failed': failed,
            # Left out by name or folder alone (D-133); names of files in closed folders are not shown.
            'secret_skipped': [path.relative_to(root).as_posix() for path in scan.secret[:MAX_PREVIEW_ITEMS]],
            'secret_skipped_count': len(scan.secret),
            'closed_skipped_count': len(scan.closed),
            'blocked_existing_count': len(blocked_existing),
        }
        if prune_error is not None:
            result['prune_error'] = prune_error
        return result

    def start_build(self, preview_id: str) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            self._purge_expired_locked(now)
            if preview_id not in self._previews:
                raise KnowledgeError('preview_expired', '预演已过期或已经用过，请重新预演。')
            if self._current_build is not None and self._current_build.state.get('phase') == 'running':
                raise KnowledgeError('build_running', '已经有一个建库在进行。')
            record = self._previews.pop(preview_id)
            build_id = secrets.token_urlsafe(12)
            state: dict[str, Any] = {
                'build_id': build_id,
                'preview_id': record.preview_id,
                'phase': 'running',
                'directory': str(record.root),
                'index': 0,
                'total': len(record.files),
                'done': 0,
                'failed': 0,
                'chunks': 0,
                'current': None,
                'failures': [],
                'pruned': 0,
                'pruned_chunks': 0,
                'prune_failed': 0,
                'prune_skipped': False,
                'stop_hint': None,
            }
            job = _BuildJob(
                build_id=build_id,
                preview_id=record.preview_id,
                root=record.root,
                files=record.files,
                prune_sources=record.prune_sources,
                state=state,
            )
            self._current_build = job
            return job.snapshot()

    def execute(self, build: Any = None) -> dict[str, Any]:
        if isinstance(build, _BuildJob):
            job = build
        else:
            with self._lock:
                job = self._current_build
                if job is None:
                    raise KnowledgeError('not_found', '没有正在进行的建库。')
                if isinstance(build, dict) and build.get('build_id') and build['build_id'] != job.build_id:
                    raise KnowledgeError('not_found', '没有找到对应的建库任务。')

        stages: list[str | None] = []
        stopped = False
        cancelled = False
        mutated = False
        prefix = source_prefix(job.root)
        try:
            for idx, path in enumerate(job.files, 1):
                if job.cancel_event.is_set():
                    cancelled = True
                    break
                rel = path.relative_to(job.root).as_posix()
                with self._lock:
                    job.state['current'] = rel
                try:
                    count = self._index_service.index_single_file(path)
                except Exception as exc:
                    stages.append(getattr(exc, 'stage', None))
                    # New chunks may be in although removing the old ones failed (D-141).
                    mutated = mutated or stages[-1] != 'read'
                    reason = _failure(exc)
                    logger.warning('Knowledge build file failed: {}', type(exc).__name__)
                    with self._lock:
                        job.state['failed'] += 1
                        job.state['index'] = idx
                        if len(job.state['failures']) < MAX_BUILD_FAILURES:
                            job.state['failures'].append({'path': rel, 'reason': reason})
                        if job.state['done'] == 0 and job.state['failed'] >= MAX_FAILURES_BEFORE_ANY_SUCCESS:
                            stopped = True
                            job.state['stop_hint'] = _stop_hint(stages)
                    if stopped:
                        break
                    continue
                mutated = True
                with self._lock:
                    job.state['done'] += 1
                    job.state['chunks'] += int(count)
                    job.state['index'] = idx

            if not cancelled and job.cancel_event.is_set():
                cancelled = True

            if job.prune_sources:
                if cancelled or stopped:
                    with self._lock:
                        job.state['prune_skipped'] = True
                else:
                    store = self._index_service._store_manager
                    for source in job.prune_sources:
                        rel = source[len(prefix):] if source.startswith(prefix) else source
                        try:
                            count = store.delete_by_source(source)
                        except Exception as exc:
                            logger.warning('Knowledge prune failed: {}', type(exc).__name__)
                            with self._lock:
                                job.state['prune_failed'] += 1
                                if len(job.state['failures']) < MAX_BUILD_FAILURES:
                                    job.state['failures'].append({
                                        'path': rel,
                                        'reason': f'写入 Milvus 失败，{_exception_type(exc)}',
                                    })
                            continue
                        mutated = True
                        with self._lock:
                            job.state['pruned'] += 1
                            job.state['pruned_chunks'] += int(count)

            with self._lock:
                job.state['current'] = None
                if cancelled:
                    job.state['phase'] = 'cancelled'
                elif stopped:
                    job.state['phase'] = 'stopped'
                elif job.state['done'] == 0 and (job.state['failed'] > 0 or job.state['prune_failed'] > 0):
                    job.state['phase'] = 'failed'
                else:
                    job.state['phase'] = 'completed'
        except Exception as exc:
            logger.warning('Knowledge build failed: {}', type(exc).__name__)
            with self._lock:
                job.state['current'] = None
                job.state['phase'] = 'failed'
        finally:
            if mutated:
                from app.tools.knowledge_tool import invalidate_keyword_index
                invalidate_keyword_index()
            # No close() here: in the web server the Milvus connection is the shared singleton
            # that task retrieval also uses; closing it would break searches in flight.
            with self._lock:
                if job.state.get('phase') == 'running':
                    job.state['phase'] = 'failed'
                    job.state['current'] = None
                snapshot = job.snapshot()
        return snapshot

    def cancel(self) -> bool:
        with self._lock:
            if self._current_build is None or self._current_build.state.get('phase') != 'running':
                return False
            self._current_build.cancel_event.set()
            return True

    def status(self) -> dict[str, Any] | None:
        with self._lock:
            if self._current_build is None:
                return None
            return self._current_build.snapshot()

    def delete_source(self, source: str) -> dict[str, Any]:
        if not isinstance(source, str) or not source.strip() or len(source) > MAX_SOURCE_CHARS or '\x00' in source:
            raise KnowledgeError('invalid_source', '来源路径无效。')
        store = self._index_service._store_manager
        try:
            counts = store.source_counts()
        except Exception as exc:
            stage, reason = _store_failure(exc)
            logger.warning('Knowledge source lookup failed: {}', type(exc).__name__)
            raise KnowledgeError('store_unavailable', f'{reason}。{_stop_hint([stage])}') from None
        if source not in counts:
            raise KnowledgeError('not_found', '没有这个来源。')
        try:
            deleted = store.delete_by_source(source)
        except Exception as exc:
            logger.warning('Knowledge source delete failed: {}', type(exc).__name__)
            raise KnowledgeError('store_unavailable', f'删除来源失败（写入 Milvus 失败，{_exception_type(exc)}）。') from None
        from app.tools.knowledge_tool import invalidate_keyword_index
        invalidate_keyword_index()
        return {'source': source, 'chunks': int(deleted)}

    def sources(self) -> dict[str, Any]:
        store = self._index_service._store_manager
        try:
            counts = store.source_counts()
        except Exception as exc:
            stage, reason = _store_failure(exc)
            logger.warning('Knowledge sources list failed: {}', type(exc).__name__)
            raise KnowledgeError('store_unavailable', f'{reason}。{_stop_hint([stage])}') from None
        ordered = sorted(counts.items(), key=lambda item: item[0])
        total = len(ordered)
        truncated = total > MAX_SOURCES
        items = [{'source': src, 'chunks': cnt} for src, cnt in ordered[:MAX_SOURCES]]
        for item in items:
            if (reason := self._blocked(item['source'])) is not None:
                item['blocked'] = reason
        return {'sources': items, 'total': total, 'truncated': truncated}

    def health(self, timeout: float = 3.0) -> dict[str, Any]:
        from app.config import config
        store = getattr(self._index_service, '_store_manager', None)
        client_manager = getattr(store, '_client_manager', None)
        milvus_ok = False
        try:
            if client_manager is not None and callable(getattr(client_manager, 'connect', None)):
                client_manager.connect(read_only=True)
                milvus_ok = True
            elif store is not None and callable(getattr(store, 'source_counts', None)):
                store.source_counts()
                milvus_ok = True
        except Exception as exc:
            logger.warning('Knowledge health check failed: {}', type(exc).__name__)
            milvus_ok = False
        return {
            'milvus': milvus_ok,
            'embedding_key': bool(config.dashscope_api_key),
            'extensions': list(config.rag_supported_extensions),
            'retrieval_mode': config.rag_retrieval_mode,
        }
