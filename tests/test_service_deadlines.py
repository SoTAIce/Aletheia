"""Milvus requests have deadlines, and model clients do not stop the event loop (D-142).

A fake Milvus server on a random loopback port answers the real pymilvus and langchain-milvus, and
records the deadline of every request it receives. No real service or model is called.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import ssl
import threading
import time
from types import SimpleNamespace

import grpc
from langchain_core.documents import Document
from openai import AsyncOpenAI
from pymilvus import connections, utility
from pymilvus.grpc_gen import common_pb2, milvus_pb2, milvus_pb2_grpc, schema_pb2
import pytest

from app.core import milvus_client, model_http
from app.core.milvus_client import MilvusClientManager, MilvusConnectError
from app.core.shared_attempt import SharedAttempt
from app.services.knowledge_builder import KnowledgeBuilder
from app.services.vector_store_manager import VectorStoreManager
from app.tools import knowledge_tool

DEADLINE = 1.0          # seconds given to ordinary requests here; enough to connect on a busy machine
PATIENCE = 8.0          # a call still running after this has no working deadline


# ---- A fake Milvus ----------------------------------------------------------------------

def pair(key, value):
    return common_pb2.KeyValuePair(key=key, value=value)


def status():
    return common_pb2.Status()


FIELDS = [
    schema_pb2.FieldSchema(fieldID=100, name='id', is_primary_key=True, data_type=21,
                           type_params=[pair('max_length', '100')]),
    schema_pb2.FieldSchema(fieldID=101, name='vector', data_type=101, type_params=[pair('dim', '1024')]),
    schema_pb2.FieldSchema(fieldID=102, name='content', data_type=21, type_params=[pair('max_length', '8000')]),
    schema_pb2.FieldSchema(fieldID=103, name='metadata', data_type=23),
]


def rows(request):
    """One row, then nothing: the iterator asks for ids after the last one it saw."""
    one = ' > ' not in request.expr
    text = lambda name, value: schema_pb2.FieldData(  # noqa: E731
        type=21, field_name=name, scalars=schema_pb2.ScalarField(
            string_data=schema_pb2.StringArray(data=[value] * one)))
    return milvus_pb2.QueryResults(status=status(), fields_data=[
        text('id', 'r1'), text('content', 'alpha notes'),
        schema_pb2.FieldData(type=23, field_name='metadata', scalars=schema_pb2.ScalarField(
            json_data=schema_pb2.JSONArray(data=[b'{"_source": "a.md"}'] * one)))])


class Milvus(milvus_pb2_grpc.MilvusServiceServicer):
    def __init__(self):
        self.seen, self.hang, self.unavailable = [], set(), set()
        self.loaded, self.released, self.port, self.server = True, threading.Event(), 0, None

    def start(self):
        self.server = grpc.server(ThreadPoolExecutor(16))
        milvus_pb2_grpc.add_MilvusServiceServicer_to_server(self, self.server)
        self.port = self.server.add_insecure_port(f'127.0.0.1:{self.port}')
        self.server.start()

    def stop(self):
        self.server.stop(0).wait(5)

    def names(self):
        return [name for name, _ in self.seen]

    def answer(self, name, request):
        if name == 'LoadCollection':
            self.loaded = True
        ids = schema_pb2.IDs(str_id=schema_pb2.StringArray(data=['x']))
        return {
            'Connect': lambda: milvus_pb2.ConnectResponse(status=status(), identifier=1),
            'DescribeCollection': lambda: milvus_pb2.DescribeCollectionResponse(
                status=status(), collectionID=7, collection_name='biz', consistency_level=2,
                schema=schema_pb2.CollectionSchema(name='biz', fields=FIELDS)),
            'GetLoadState': lambda: milvus_pb2.GetLoadStateResponse(status=status(), state=3 if self.loaded else 1),
            'LoadCollection': status,
            'GetLoadingProgress': lambda: milvus_pb2.GetLoadingProgressResponse(status=status(), progress=100),
            'DescribeIndex': lambda: milvus_pb2.DescribeIndexResponse(
                status=status(), index_descriptions=[milvus_pb2.IndexDescription(
                    index_name='v', indexID=1, field_name='vector', params=[
                        pair('index_type', 'IVF_FLAT'), pair('metric_type', 'L2'), pair('params', '{"nlist": 128}')])]),
            'Query': lambda: rows(request),
            'Search': lambda: milvus_pb2.SearchResults(status=status(), results=schema_pb2.SearchResultData(
                num_queries=1, top_k=0, topks=[0])),
            'Insert': lambda: milvus_pb2.MutationResult(status=status(), insert_cnt=1, IDs=ids),
            'Delete': lambda: milvus_pb2.MutationResult(status=status(), delete_cnt=1),
        }[name]()


def handle(name):
    def handler(self, request, context):
        left = context.time_remaining()
        self.seen.append((name, None if left is None or left > 1e6 else left))
        if name in self.unavailable:
            context.abort(grpc.StatusCode.UNAVAILABLE, 'starting')
        if name in self.hang:
            self.released.wait(60)
        return self.answer(name, request)
    return handler


for _name in dir(milvus_pb2_grpc.MilvusServiceServicer):
    if _name[0].isupper():
        setattr(Milvus, _name, handle(_name))


class Embeddings:
    def embed_documents(self, texts):
        return [[0.1] * 1024 for _ in texts]

    def embed_query(self, text):
        return [0.1] * 1024


@pytest.fixture
def milvus(monkeypatch):
    server = Milvus()
    server.start()
    monkeypatch.setattr(milvus_client.config, 'milvus_host', '127.0.0.1')
    monkeypatch.setattr(milvus_client.config, 'milvus_port', server.port)
    monkeypatch.setattr(milvus_client.config, 'milvus_timeout', int(DEADLINE * 1000))
    yield server
    server.released.set()
    server.stop()
    for alias, _ in connections.list_connections():
        if alias == 'default' or str(server.port) in alias:
            connections.disconnect(alias)


@pytest.fixture
def store(milvus):
    return VectorStoreManager(MilvusClientManager(), Embeddings())


def outcome(call, patience=PATIENCE):
    """What call returned or raised, and how long it took; fails if it is still running."""
    result = {}

    def work():
        started = time.monotonic()
        try:
            result['value'] = call()
        except Exception as exc:
            result['error'] = exc
        result['seconds'] = time.monotonic() - started
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(patience)
    assert not thread.is_alive(), f'still waiting after {patience} seconds'
    return SimpleNamespace(**{'value': None, 'error': None, **result})


def ok(call):
    result = outcome(call)
    assert result.error is None, repr(result.error)
    return result.value


# ---- Every request has a deadline -------------------------------------------------------

def test_every_request_that_reaches_the_server_has_a_deadline(milvus, store):
    milvus.loaded = False
    ok(lambda: store._client_manager.connect())
    ok(store.get_vector_store)
    ok(lambda: store.search_with_scores('q'))
    assert 'Search' in milvus.names()        # the configured server; writing is safe from here on
    assert [d.page_content for d in ok(store.list_documents)] == ['alpha notes']
    assert ok(store.list_sources) == {'a.md'} and ok(store.source_counts) == {'a.md': 1}
    ok(lambda: store.replace_source('a.md', [Document(page_content='x', metadata={'_source': 'a.md'})]))
    ok(lambda: store.delete_by_source('a.md'))
    ok(lambda: store.delete_by_id('r1'))
    ok(store._client_manager.ping)
    assert {'Connect', 'DescribeCollection', 'GetLoadState', 'LoadCollection', 'GetLoadingProgress',
            'DescribeIndex', 'Query', 'Search', 'Insert', 'Delete'} <= set(milvus.names())
    assert [name for name, left in milvus.seen if left is None] == []
    loading = {'LoadCollection', 'GetLoadingProgress'}
    assert all(30 < left <= 61 for name, left in milvus.seen if name in loading)
    assert all(left <= 2.1 for name, left in milvus.seen if name not in loading)


def test_a_deadline_chosen_by_the_caller_is_kept(milvus, store):
    ok(lambda: store._client_manager.connect())
    milvus.seen.clear()
    handler = connections._fetch_handler('default')
    ok(lambda: utility.has_collection('biz', timeout=9))
    ok(lambda: handler.has_collection('biz', 9))
    ok(lambda: handler.load_collection('biz', timeout=9))
    assert [name for name, left in milvus.seen if not 8 < left <= 9.2] == [] and len(milvus.seen) == 4


@pytest.mark.parametrize('how, request_name', [
    ('hang', 'Connect'), ('hang', 'DescribeCollection'), ('unavailable', 'DescribeCollection')])
def test_a_server_that_is_not_ready_fails_the_connection_soon(milvus, store, how, request_name):
    getattr(milvus, how).add(request_name)
    result = outcome(store._client_manager.connect)
    assert isinstance(result.error, MilvusConnectError) and request_name in milvus.names()
    assert result.seconds > DEADLINE * 0.9        # it was waited for, or tried again, until the deadline


def test_a_server_lost_later_fails_the_next_read_soon_and_is_found_again(milvus, store):
    ok(store.source_counts)
    milvus.stop()
    milvus.seen.clear()
    for read in (store.source_counts, store.list_sources, store.list_documents):
        assert outcome(read).error is not None
    milvus.start()
    end = time.monotonic() + 20
    while outcome(store.source_counts).error is not None:
        assert time.monotonic() < end, 'the connection did not recover'
    assert 'LoadCollection' not in milvus.names()


def test_a_collection_is_loaded_only_when_it_is_not(milvus, store):
    ok(store.source_counts)
    ok(store.source_counts)
    assert 'LoadCollection' not in milvus.names()
    milvus.loaded = False
    ok(store.source_counts)
    assert milvus.names().count('LoadCollection') == 1


def test_the_status_asks_the_server(milvus, store):
    builder = KnowledgeBuilder(index_service=SimpleNamespace(_store_manager=store))
    assert ok(builder.health)['milvus'] is True
    milvus.stop()
    assert ok(builder.health)['milvus'] is False


# ---- Waiting together -------------------------------------------------------------------

@pytest.mark.parametrize('entry', ['connection', 'keyword index', 'vector store'])
def test_threads_that_waited_for_a_server_that_is_down_fail_together(milvus, store, monkeypatch, entry):
    milvus.stop()
    monkeypatch.setattr(knowledge_tool, 'vector_store_manager', store)
    monkeypatch.setattr(knowledge_tool.config, 'rag_retrieval_mode', 'hybrid')
    knowledge_tool.invalidate_keyword_index()
    call = {'connection': store._client_manager.connect, 'keyword index': knowledge_tool.get_keyword_retriever,
            'vector store': store.get_vector_store}[entry]
    tries, connect = [], milvus_client.connections.connect
    started = threading.Event()

    def counted(**kwargs):
        tries.append(1)
        started.set()
        time.sleep(0.3)                       # the others arrive meanwhile
        return connect(**kwargs)
    monkeypatch.setattr(milvus_client, 'connections', SimpleNamespace(
        connect=counted, has_connection=connections.has_connection, disconnect=connections.disconnect))
    errors = []

    def work():
        try:
            call()
        except Exception as exc:
            errors.append(exc)
    threads = [threading.Thread(target=work, daemon=True) for _ in range(4)]
    threads[0].start()
    assert started.wait(5)
    for thread in threads[1:]:
        thread.start()
    for thread in threads:
        thread.join(PATIENCE)
    assert len(errors) == 4 and all(isinstance(error, MilvusConnectError) for error in errors)
    assert len(tries) == 1
    assert isinstance(outcome(call).error, MilvusConnectError) and len(tries) == 2     # who comes later tries


def test_only_the_named_failure_is_shared_and_a_success_clears_it():
    attempt, entered, leave, results = SharedAttempt(KeyError), threading.Event(), threading.Event(), []

    def first(error):
        try:
            with attempt():
                entered.set()
                assert leave.wait(5)
                if error is not None:
                    raise error
        except (KeyError, ValueError):
            pass

    def second():
        try:
            with attempt():
                results.append('tried')
        except KeyError:
            results.append('shared')
    for error in (KeyError('down'), ValueError('mine'), None):
        entered.clear(), leave.clear()
        one = threading.Thread(target=first, args=(error,), daemon=True)
        one.start()
        assert entered.wait(5)
        two = threading.Thread(target=second, daemon=True)
        two.start()
        time.sleep(0.1)
        leave.set()
        one.join(5), two.join(5)
    assert results == ['shared', 'tried', 'tried']


def test_someone_who_waited_through_a_failure_and_a_later_success_goes_ahead():
    attempt, real = SharedAttempt(), threading.RLock()

    class WaitsWhileOthersWork:
        def __enter__(self):
            attempt.lock = real
            with pytest.raises(KeyError), attempt():
                raise KeyError('down')
            with attempt():
                pass                              # it came back meanwhile
            real.acquire()

        def __exit__(self, *exc):
            real.release()
    attempt.lock = WaitsWhileOthersWork()
    done = []
    with attempt():
        done.append(1)
    assert done == [1]


# ---- Model clients ----------------------------------------------------------------------

@pytest.fixture
def certificates(monkeypatch):
    """Counts how often certificates are read, and on which thread."""
    reads, real = [], ssl.create_default_context

    def read(*args, **kwargs):
        reads.append(threading.current_thread())
        return real(*args, **kwargs)
    monkeypatch.setattr(ssl, 'create_default_context', read)
    monkeypatch.setattr(model_http, '_context', None)
    monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:9')
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:9')
    return reads


@pytest.fixture
def service(monkeypatch):
    from app.services.rag_agent_service import RagAgentService
    from app.config import config
    monkeypatch.setattr(config, 'dashscope_api_key', 'test-key')
    monkeypatch.setattr(config, 'agent_model_base_url', '')
    return RagAgentService(mcp_servers=(), include_knowledge=False)


async def test_tasks_share_certificates_read_once_off_the_event_loop(certificates, service):
    async def task():
        async with service._base_models() as models:
            client = models.main._client
            assert not client.is_closed()
        assert client.is_closed()
        return client
    clients = await asyncio.gather(task(), task(), task())
    clients.append(await task())
    assert len({id(client._client) for client in clients}) == 4          # only the certificates are shared
    assert len(certificates) == 1 and certificates[0] is not threading.main_thread()


async def test_a_client_keeps_the_defaults_it_had(certificates):
    def settings(client):
        inner = client._client

        def pool(transport):
            transport = transport._pool
            context = transport._ssl_context
            return (type(transport).__name__, transport._max_connections, transport._max_keepalive_connections,
                    transport._keepalive_expiry, context.verify_mode, context.check_hostname,
                    len(context.get_ca_certs()))
        return (client.timeout, client.max_retries, inner.follow_redirects, inner.trust_env, inner.timeout,
                pool(inner._transport), {str(k.pattern): v and pool(v) for k, v in inner._mounts.items()})
    options = dict(api_key='k', base_url='https://x.test/v1', timeout=30.0, max_retries=0)
    before, after = AsyncOpenAI(**options), AsyncOpenAI(**options, http_client=await model_http.model_http_client())
    old, new = settings(before), settings(after)
    # The request's own timeout is always sent, so the inner client's default does not matter.
    assert old[:4] == new[:4] and old[5:] == new[5:] and len(new[6]) >= 2
    await before.close()
    await after.close()


async def test_other_work_goes_on_while_the_certificates_are_read(certificates, monkeypatch):
    entered, release, expired = threading.Event(), threading.Event(), []

    def slow():
        entered.set()
        expired.append(not release.wait(10))
        return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    monkeypatch.setattr(model_http.httpx, 'create_ssl_context', slow)
    task = asyncio.create_task(model_http.model_http_client())
    async with asyncio.timeout(10):
        while not entered.is_set():
            await asyncio.sleep(0.005)
    for _ in range(20):
        await asyncio.sleep(0.001)
    assert not task.done() and expired == []
    release.set()
    await (await task).aclose()
    assert expired == [False]
