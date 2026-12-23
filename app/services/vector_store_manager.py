"""Lazy, shared LangChain Milvus vector store management."""

from contextlib import contextmanager
from typing import Any, Callable, Iterator
from uuid import uuid4

from langchain_core.documents import Document
from langchain_milvus import Milvus
from loguru import logger

from app.config import config
from app.core.milvus_client import MilvusClientManager, milvus_manager
from app.core.shared_attempt import SharedAttempt
from app.services import knowledge_version
from app.services.vector_embedding_service import vector_embedding_service


class VectorStoreManager:
    def __init__(
        self,
        client_manager: MilvusClientManager = milvus_manager,
        embedding_service: Any = vector_embedding_service,
        vector_store_factory: Callable[..., Any] = Milvus,
        on_change: Callable[[], bool] | None = None,
    ) -> None:
        self.collection_name = getattr(
            client_manager, "collection_name", client_manager.COLLECTION_NAME
        )
        self._client_manager = client_manager
        self._embedding_service = embedding_service
        self._vector_store_factory = vector_store_factory
        self._vector_store: Any | None = None
        self._attempt = SharedAttempt()
        self._on_change = on_change
        # The last write could not be announced: a running web backend will not notice it (D-141).
        self.change_unannounced = False

    @contextmanager
    def _changing(self) -> Iterator[None]:
        """Announce a write, also a failed one: part of it may have reached the store."""
        try:
            yield
        finally:
            if self._on_change is not None:
                self.change_unannounced = not self._on_change()

    def _initialize_vector_store(self) -> Any:
        with self._attempt():
            if self._vector_store is not None:
                return self._vector_store
            self._client_manager.connect()
            self._vector_store = self._vector_store_factory(
                embedding_function=self._embedding_service,
                collection_name=self.collection_name,
                # As a uri: langchain-milvus ignores host and port and uses localhost:19530 (D-142).
                connection_args={
                    "uri": f"http://{config.milvus_host}:{config.milvus_port}",
                    "timeout": config.milvus_timeout / 1000,
                },
                auto_id=False,
                drop_old=False,
                text_field="content",
                vector_field="vector",
                primary_field="id",
                metadata_field="metadata",
            )
            return self._vector_store

    def get_vector_store(self) -> Any:
        return self._initialize_vector_store()

    def add_document(self, documents: list[Document]) -> list[str]:
        if not documents:
            return []
        ids = [str(uuid4()) for _ in documents]
        vector_store = self.get_vector_store()
        with self._changing():
            result = vector_store.add_documents(documents, ids=ids)
        logger.info("Added {} chunks to vector store", len(documents))
        return list(result)

    @staticmethod
    def _escape_filter_string(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    def delete_by_source(self, file_path: str) -> int:
        self._client_manager.connect()
        collection = self._client_manager.get_collection()
        escaped_path = self._escape_filter_string(file_path)
        with self._changing():
            result = collection.delete(f'metadata["_source"] == "{escaped_path}"')
        return int(getattr(result, "delete_count", 0))

    def replace_source(self, source: str, documents: list[Document]) -> int:
        """先写新块再删旧块；写入失败时不触碰旧块（D-070）。"""
        if not documents:
            self.delete_by_source(source)
            return 0
        new_ids = self.add_document(documents)
        if len(new_ids) != len(documents) or len(set(new_ids)) != len(new_ids):
            raise RuntimeError("新块编号不完整，已保留旧块")
        self._client_manager.connect()
        collection = self._client_manager.get_collection()
        escaped_source = self._escape_filter_string(source)
        ids = ', '.join(f'"{self._escape_filter_string(item)}"' for item in new_ids)
        with self._changing():
            collection.delete(f'metadata["_source"] == "{escaped_source}" and id not in [{ids}]')
        return len(new_ids)

    def list_sources(self, batch_size: int = 1000) -> set[str]:
        """只读迭代来源；不依赖含已删记录的实体统计或 offset 窗口。"""
        self._client_manager.connect(read_only=True)
        collection = self._client_manager.get_loaded_collection()
        sources: set[str] = set()
        iterator = collection.query_iterator(
            expr='id != ""', output_fields=["metadata"],
            batch_size=max(1, int(batch_size)),
        )
        try:
            while True:
                rows = iterator.next()
                if not rows:
                    break
                for row in rows:
                    source = (row.get("metadata") or {}).get("_source")
                    if isinstance(source, str) and source:
                        sources.add(source)
        finally:
            iterator.close()
        return sources

    def source_counts(self, batch_size: int = 1000) -> dict[str, int]:
        """Read-only scan counting chunks per _source without trusting num_entities."""
        self._client_manager.connect(read_only=True)
        collection = self._client_manager.get_loaded_collection()
        counts: dict[str, int] = {}
        iterator = collection.query_iterator(
            expr='id != ""', output_fields=["metadata"],
            batch_size=max(1, int(batch_size)),
        )
        try:
            while True:
                rows = iterator.next()
                if not rows:
                    break
                for row in rows:
                    source = (row.get("metadata") or {}).get("_source")
                    if isinstance(source, str) and source:
                        counts[source] = counts.get(source, 0) + 1
        finally:
            iterator.close()
        return counts

    def delete_by_id(self, vector_id: str) -> int:
        self._client_manager.connect()

        collection = self._client_manager.get_collection()

        escaped_id = self._escape_filter_string(vector_id)

        with self._changing():
            result = collection.delete(
                f'id == "{escaped_id}"'
            )

        return int(
            getattr(result, "delete_count", 0)
        )

    def similarity_search(self, query: str, k: int | None = None) -> list[Document]:
        if not query or not query.strip():
            return []
        vector_store = self.get_vector_store()
        return list(vector_store.similarity_search(query, k=k or config.rag_top_k))

    def search_with_scores(self, query: str, k: int | None = None) -> list[tuple[Document, float]]:
        """Return documents with Milvus L2 distances (smaller is better).

        The scored API is the canonical retrieval path for enhanced RAG. A
        backend without score support is an integration error, not an empty
        result, so callers cannot silently lose ranking information.
        """
        if not query or not query.strip():
            return []
        vector_store = self.get_vector_store()
        method = getattr(vector_store, "similarity_search_with_score", None)
        if not callable(method):
            raise RuntimeError("vector store does not support scored L2 retrieval")
        matches = method(query, k=k or config.rag_top_k, timeout=config.milvus_timeout / 1000)
        return [(document, float(distance)) for document, distance in matches]

    def list_documents(self, batch_size: int = 1000) -> list[Document]:
        """Load the current collection snapshot for an in-memory lexical index.

        和 list_sources 一样用查询迭代器逐批读取：num_entities 在压缩前仍计入已删记录，
        offset 加 limit 又有 16384 的窗口上限，两者都会让大集合或删过块的集合读不全或误报。
        """
        self._client_manager.connect()
        collection = self._client_manager.get_loaded_collection()
        documents: list[Document] = []
        iterator = collection.query_iterator(
            expr='id != ""', output_fields=["id", "content", "metadata"],
            batch_size=max(1, int(batch_size)), timeout=config.milvus_timeout / 1000,
        )
        try:
            while True:
                rows = iterator.next()
                if not rows:
                    break
                for row in rows:
                    metadata = dict(row.get("metadata") or {})
                    metadata.setdefault("chunk_id", str(row.get("id", "")))
                    documents.append(
                        Document(page_content=str(row.get("content", "")), metadata=metadata)
                    )
        finally:
            iterator.close()
        return documents

    def close(self) -> None:
        with self._attempt.lock:
            self._vector_store = None
            self._client_manager.close()


# Looked up at each write, so tests can point the file elsewhere.
vector_store_manager = VectorStoreManager(on_change=lambda: knowledge_version.mark_changed())
