"""Directory-to-vector-store indexing orchestration."""

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from loguru import logger

from app.config import config
from app.core.milvus_client import MilvusCollectionError, MilvusConnectError
from app.services.vector_embedding_service import (
    EmbeddingConfigError, EmbeddingRequestError, EmbeddingResponseError,
)
from app.services.document_splitter_service import document_splitter_service
from app.services.document_text import EXTRACTED_SUFFIXES, DocumentTextError, extract_file
from app.services.vector_store_manager import vector_store_manager
from app.services.workspace import WorkspacePolicy
from app.tools.filesystem.file_access import is_secret_path


class IndexStageError(RuntimeError):
    """保留原异常链和消息，并标明建库失败阶段（D-070）。"""

    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage


def _write_failure_stage(exc: BaseException) -> str:
    pending = [exc]
    seen: set[int] = set()
    chain: list[BaseException] = []
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        chain.append(current)
        pending.extend(e for e in (current.__cause__, current.__context__) if e is not None)
    if any(isinstance(e, MilvusConnectError) for e in chain):
        return "connect"
    if any(isinstance(e, MilvusCollectionError) for e in chain):
        return "collection"
    if any(isinstance(e, EmbeddingConfigError) for e in chain):
        return "embed_config"
    if any(isinstance(e, (EmbeddingRequestError, EmbeddingResponseError)) for e in chain):
        return "embed"
    return "write"


@dataclass
class IndexingResult:
    success: bool = False
    directory_path: str = ""
    total_files: int = 0
    success_count: int = 0
    fail_count: int = 0
    start_time: datetime | None = None
    end_time: datetime | None = None
    error_message: str = ""
    failed_files: dict[str, str] = field(default_factory=dict)

    def increment_success_count(self) -> None:
        self.success_count += 1

    def increment_fail_count(self) -> None:
        self.fail_count += 1

    def add_failed_file(self, file_path: str, error: str) -> None:
        self.failed_files[file_path] = error

    def get_duration_ms(self) -> int:
        if self.start_time and self.end_time:
            return int((self.end_time - self.start_time).total_seconds() * 1000)
        return 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "directory_path": self.directory_path,
            "total_files": self.total_files,
            "success_count": self.success_count,
            "fail_count": self.fail_count,
            "duration_ms": self.get_duration_ms(),
            "error_message": self.error_message,
            "failed_files": self.failed_files.copy(),
        }


# Directories that are never knowledge: version control, environments, caches (D-068).
EXCLUDED_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".idea", ".vscode",
})

BLOCKED_MESSAGES = {
    "closed": "这个文件在禁止读写的目录里，不能入库。",
    "secret": "这个文件在密钥名单里，不能入库。",
}


def blocked_reason(policy: WorkspacePolicy, *paths: Path) -> Literal["closed", "secret"] | None:
    """Why a file may not enter the knowledge base (D-133), by its absolute paths alone.

    The same folders are closed to the file tools (D-074) and the same names secret (D-029).
    Pass the path as listed and as resolved, so a link cannot hide where the file really is.
    """
    if policy.is_closed(*paths):
        return "closed"
    if any(is_secret_path(path.parts) for path in paths):
        return "secret"
    return None


@dataclass(frozen=True)
class FileScan:
    """Files to index, and the supported files left out, by reason."""

    files: list[Path]
    secret: list[Path]
    closed: list[Path]


class VectorIndexService:
    def __init__(
        self,
        splitter: Any = document_splitter_service,
        store_manager: Any = vector_store_manager,
        upload_path: str = "./uploads",
    ) -> None:
        self.upload_path = upload_path
        self._splitter = splitter
        self._store_manager = store_manager

    def index_directory(self, directory_path: str | None = None) -> IndexingResult:
        result = IndexingResult(start_time=datetime.now())
        try:
            directory = Path(directory_path or self.upload_path).resolve()
            if not directory.is_dir():
                raise ValueError(f"directory does not exist or is not a directory: {directory}")

            result.directory_path = str(directory)
            files = self.supported_files(directory)
            result.total_files = len(files)

            for path in files:
                try:
                    self.index_single_file(path)
                    result.increment_success_count()
                except Exception as exc:
                    result.increment_fail_count()
                    result.add_failed_file(str(path), str(exc))
                    # 只记异常类型：异常原文可能带文档内容或服务商返回（D-033）。
                    logger.error("Failed to index file: {} ({})", path, type(exc).__name__)

            result.success = result.fail_count == 0
            if result.fail_count:
                result.error_message = f"{result.fail_count} file(s) failed to index"
        except Exception as exc:
            result.error_message = str(exc)
            logger.error("Directory indexing failed ({})", type(exc).__name__)
        finally:
            result.end_time = datetime.now()
        return result

    @staticmethod
    def supported_files(directory: str | Path, exclude=()) -> list[Path]:
        """The files a build would index, see scan_files."""
        return VectorIndexService.scan_files(directory, exclude).files

    @staticmethod
    def scan_files(directory: str | Path, exclude=(), policy: WorkspacePolicy | None = None) -> FileScan:
        """按路径段前缀排除相对路径；保留既有目录过滤和排序。

        剩下的文件再去掉禁止读写的目录和密钥文件（D-133），分开列出，不读内容。
        """
        prefixes = []
        for value in exclude:
            normalized = value.replace("\\", "/")
            # 两端包裹的斜杠可去掉；盘符、UNC 和单端绝对路径不能转成相对路径。
            if (PureWindowsPath(normalized).drive
                    or (normalized.startswith("/") and not normalized.endswith("/"))
                    or ".." in normalized.split("/")):
                raise ValueError("排除路径无效：请使用不含 .. 的相对路径")
            parts = PurePosixPath(normalized.strip("/")).parts
            if not parts:
                raise ValueError("排除路径无效：路径不能为空")
            prefixes.append(parts)
        root = Path(directory).resolve()
        supported = {suffix.lower() for suffix in config.rag_supported_extensions}
        candidates = sorted(
            path
            for path in root.rglob("*")
            if path.is_file()
            and path.suffix.lower() in supported
            and not any(part in EXCLUDED_DIRS for part in path.relative_to(root).parts[:-1])
            and not any(path.relative_to(root).parts[:len(prefix)] == prefix for prefix in prefixes)
        )
        policy = policy or WorkspacePolicy.from_config()
        scan = FileScan([], [], [])
        lists = {None: scan.files, "secret": scan.secret, "closed": scan.closed}
        for path in candidates:
            lists[blocked_reason(policy, path, path.resolve())].append(path)
        return scan

    def _split_with_notes(self, file_path: str | Path) -> tuple[str, list, list[str]]:
        path = Path(file_path).resolve()
        # Checked again here: a caller may pass any path, and a link may have changed since the scan.
        reason = blocked_reason(WorkspacePolicy.from_config(), Path(file_path).absolute(), path)
        if reason is not None:
            raise DocumentTextError(BLOCKED_MESSAGES[reason])
        if not path.is_file():
            raise ValueError(f"file does not exist: {path}")
        suffix = path.suffix.lower()
        if suffix not in {
            ext.lower() for ext in config.rag_supported_extensions
        }:
            raise ValueError(f"unsupported file extension: {path.suffix}")
        normalized_path = path.as_posix()
        if suffix in EXTRACTED_SUFFIXES:
            extracted = extract_file(path)
            return normalized_path, self._splitter.split_extracted(extracted, normalized_path), list(extracted.notes)
        content = path.read_text(encoding="utf-8-sig")
        return normalized_path, self._splitter.split_document(content, normalized_path), []

    def _split(self, file_path: str | Path) -> tuple[str, list]:
        normalized_path, docs, _ = self._split_with_notes(file_path)
        return normalized_path, docs

    def count_chunks(self, file_path: str | Path) -> int:
        """Split only, for a dry run: no embedding call and no vector store access (D-068)."""
        return len(self._split(file_path)[1])

    def count_chunks_with_notes(self, file_path: str | Path) -> tuple[int, int, list[str]]:
        """Split only and return (chunk_count, total_chars, extraction_notes)."""
        _, docs, notes = self._split_with_notes(file_path)
        return len(docs), sum(len(getattr(doc, "page_content", "")) for doc in docs), notes

    def index_single_file(self, file_path: str | Path) -> int:
        path = Path(file_path).resolve()
        try:
            normalized_path, documents = self._split(file_path)
        except Exception as exc:
            raise IndexStageError("read", f"failed to index {path}: {exc}") from exc
        try:
            return self._store_manager.replace_source(normalized_path, documents)
        except Exception as exc:
            raise IndexStageError(_write_failure_stage(exc), f"failed to index {path}: {exc}") from exc

    def close(self) -> None:
        close = getattr(self._store_manager, "close", None)
        if callable(close):
            close()


vector_index_service = VectorIndexService()
