"""Milvus connection and collection lifecycle management."""

from collections.abc import Callable
import functools
import inspect
from typing import Any

from loguru import logger
from pymilvus import (
    Collection,
    CollectionSchema,
    DataType,
    FieldSchema,
    MilvusClient,
    connections,
    utility,
)

from app.config import config
from app.core.shared_attempt import SharedAttempt

# Loading reads the collection into the server's memory, slow right after Milvus starts.
LOAD_SECONDS = 60.0
PING_SECONDS = 2.0
_LOAD_METHODS = frozenset({
    "load_collection", "wait_for_loading_collection", "load_partitions", "wait_for_loading_partitions",
})


def _patch_pymilvus_milvus_client_orm_alias() -> None:
    """Keep LangChain Milvus and ORM operations on the same connection alias."""
    if getattr(_patch_pymilvus_milvus_client_orm_alias, "_done", False):
        return
    try:
        from pymilvus.milvus_client.milvus_client import MilvusClient as ClientClass
    except ImportError:
        return

    original_init = ClientClass.__init__

    def wrapped_init(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        original_init(self, *args, **kwargs)
        self._using = "default"

    ClientClass.__init__ = wrapped_init  # type: ignore[method-assign]
    setattr(_patch_pymilvus_milvus_client_orm_alias, "_done", True)


def _with_default_deadline(method: Callable[..., Any], position: int, *, loading: bool) -> Callable[..., Any]:
    @functools.wraps(method)
    def with_deadline(*args: Any, **kwargs: Any) -> Any:
        if len(args) <= position and kwargs.get("timeout") is None:
            kwargs["timeout"] = LOAD_SECONDS if loading else config.milvus_timeout / 1000
        return method(*args, **kwargs)
    return with_deadline


def _patch_pymilvus_default_deadlines() -> None:
    """Give every pymilvus request a deadline unless its caller chose one (D-142).

    Without one pymilvus retries an unavailable server 75 times, over minutes, and waits forever for
    one that does not answer. Passing deadlines ourselves is not enough: Collection() refuses the
    argument, and langchain-milvus makes requests of its own without one.
    """
    from pymilvus.client.grpc_handler import GrpcHandler
    from pymilvus.client.prepare import Prepare
    from pymilvus.client.utils import check_status
    from pymilvus.decorators import retry_on_rpc_failure, upgrade_reminder
    if getattr(_patch_pymilvus_default_deadlines, "_done", False):
        return
    for name, method in list(vars(GrpcHandler).items()):
        if name.startswith("_") or not inspect.isfunction(method):
            continue
        parameters = list(inspect.signature(method).parameters)
        if "timeout" in parameters:
            setattr(GrpcHandler, name, _with_default_deadline(
                method, parameters.index("timeout"), loading=name in _LOAD_METHODS))

    # Registering the client on a new connection takes a timeout but does not pass it to the request.
    @retry_on_rpc_failure()
    @upgrade_reminder
    def register(self: Any, user: str, host: str, timeout: float | None = None, **kwargs: Any) -> int:
        response = self._stub.Connect(request=Prepare.register_request(user, host), timeout=timeout)
        check_status(response.status)
        return response.identifier

    GrpcHandler._GrpcHandler__internal_register = _with_default_deadline(  # type: ignore[attr-defined]
        register, 3, loading=False)
    setattr(_patch_pymilvus_default_deadlines, "_done", True)


class MilvusConnectError(RuntimeError):
    """连不上 Milvus（连接、建客户端、查询集合是否存在时失败），兼容原 RuntimeError。"""


class MilvusCollectionError(RuntimeError):
    """连上了，但集合不能用：维度和配置不一致，或只读模式下集合不存在（D-070）。"""


class MilvusClientManager:
    COLLECTION_NAME = "biz"
    ID_MAX_LENGTH = 100
    CONTENT_MAX_LENGTH = 8000
    DEFAULT_SHARD_NUMBER = 2

    def __init__(self, collection_name: str | None = None) -> None:
        self.collection_name = collection_name or self.COLLECTION_NAME
        self._client: MilvusClient | None = None
        self._collection: Collection | None = None
        # Builds, searches and status checks share this connection from several threads, and
        # pymilvus keeps connections in a plain dict: opening and closing is one at a time, and
        # nobody sees a collection that is still loading (D-133). Queries do not take the lock.
        # Threads that waited for a server that turned out to be down fail with the first (D-142).
        self._attempt = SharedAttempt(MilvusConnectError)
        self._lock = self._attempt.lock

    @property
    def vector_dim(self) -> int:
        return config.embedding_dimensions

    def connect(self, *, read_only: bool = False) -> MilvusClient:
        with self._attempt():
            return self._connect(read_only=read_only)

    def ping(self) -> None:
        """Raise unless the server answers now; an open connection alone does not show that."""
        self.connect(read_only=True)
        utility.has_collection(self.collection_name, timeout=PING_SECONDS)

    def _connect(self, *, read_only: bool) -> MilvusClient:
        if self._collection is not None and self._client is not None:
            return self._client

        # Reaching the server is one failure kind, an unusable collection another, so the
        # build command does not tell the user to start a Milvus that is already running.
        try:
            _patch_pymilvus_milvus_client_orm_alias()
            _patch_pymilvus_default_deadlines()
            connections.connect(
                alias="default",
                host=config.milvus_host,
                port=str(config.milvus_port),
                timeout=config.milvus_timeout / 1000,
            )
            self._client = MilvusClient(
                uri=f"http://{config.milvus_host}:{config.milvus_port}",
                timeout=config.milvus_timeout / 1000,
            )
            exists = utility.has_collection(self.collection_name)
        except Exception as exc:
            self.close()
            if isinstance(exc, RuntimeError):
                raise MilvusConnectError(str(exc)) from exc
            raise MilvusConnectError(f"Milvus initialization failed: {exc}") from exc

        try:
            if not exists:
                if read_only:
                    raise MilvusCollectionError(f"Milvus collection does not exist: {self.collection_name}")
                self._create_collection()
            else:
                self._collection = Collection(self.collection_name)
                existing_dimension = self._get_existing_vector_dimension()
                if existing_dimension is not None and not read_only:
                    self._handle_dimension_mismatch(existing_dimension)

            self._load_collection()
            return self._client
        except Exception as exc:
            self.close()
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError(f"Milvus initialization failed: {exc}") from exc

    def _get_existing_vector_dimension(self) -> int | None:
        if self._collection is None:
            return None
        for field in self._collection.schema.fields:
            if field.name == "vector" and "dim" in getattr(field, "params", {}):
                return int(field.params["dim"])
        return None

    def _handle_dimension_mismatch(self, existing_dimension: int) -> None:
        if existing_dimension == self.vector_dim:
            return
        message = (
            f"Milvus vector dimension mismatch: collection={existing_dimension}, "
            f"configured={self.vector_dim}"
        )
        if not config.milvus_allow_drop_on_dimension_mismatch:
            raise MilvusCollectionError(
                message
                + "; automatic collection deletion is disabled. Reindex explicitly or set "
                "MILVUS_ALLOW_DROP_ON_DIMENSION_MISMATCH=true."
            )

        logger.warning("{}; recreating collection by explicit configuration", message)
        if self._collection is not None:
            self._collection.release()
            self._collection = None
        utility.drop_collection(self.collection_name)
        self._create_collection()

    def _create_collection(self) -> None:
        fields = [
            FieldSchema(
                name="id",
                dtype=DataType.VARCHAR,
                max_length=self.ID_MAX_LENGTH,
                is_primary=True,
            ),
            FieldSchema(
                name="vector",
                dtype=DataType.FLOAT_VECTOR,
                dim=self.vector_dim,
            ),
            FieldSchema(
                name="content",
                dtype=DataType.VARCHAR,
                max_length=self.CONTENT_MAX_LENGTH,
            ),
            FieldSchema(name="metadata", dtype=DataType.JSON),
        ]
        schema = CollectionSchema(
            fields=fields,
            description="Business knowledge collection",
            enable_dynamic_field=False,
        )
        self._collection = Collection(
            name=self.collection_name,
            schema=schema,
            num_shards=self.DEFAULT_SHARD_NUMBER,
        )
        self._collection.create_index(
            field_name="vector",
            index_params={
                "metric_type": "L2",
                "index_type": "IVF_FLAT",
                "params": {"nlist": 128},
            },
        )

    def _load_collection(self) -> None:
        if self._collection is None:
            self._collection = Collection(self.collection_name)
        load_state = utility.load_state(self.collection_name)
        if getattr(load_state, "name", str(load_state)) != "Loaded":
            self._collection.load()

    def get_collection(self) -> Collection:
        with self._lock:
            if self._collection is None:
                raise RuntimeError("Milvus collection is not initialized; call connect() first")
            return self._collection

    def get_loaded_collection(self) -> Collection:
        """The collection, loaded again if something unloaded it.

        Asks for the state first: a server that is down then fails after the ordinary deadline,
        not after the long one for loading.
        """
        collection = self.get_collection()
        load_state = utility.load_state(self.collection_name)
        if getattr(load_state, "name", str(load_state)) != "Loaded":
            collection.load()
        return collection

    def health_check(self) -> bool:
        if self._client is None:
            return False
        try:
            connections.list_connections()
            return True
        except Exception:
            logger.exception("Milvus health check failed")
            return False

    def close(self) -> None:
        with self._lock:
            self._close()

    def _close(self) -> None:
        # Only this process's connection. Releasing would unload the collection on the server, and
        # every search of a web backend that is still running would fail (D-141).
        self._collection = None
        try:
            if connections.has_connection("default"):
                connections.disconnect("default")
        except Exception:
            logger.exception("Failed to disconnect Milvus")
        self._client = None

    def __enter__(self) -> "MilvusClientManager":
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        self.close()


milvus_manager = MilvusClientManager()
