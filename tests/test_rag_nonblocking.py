"""Knowledge retrieval leaves the event loop free (D-133): offline, with stores that hang on purpose."""

import asyncio
import importlib
import threading
import time
from types import SimpleNamespace

from langchain_core.documents import Document
import pytest

from app.agent.agent_loop import LOOP_STEP, AgentLoopRunner, LoopOptions
from app.agent.loop_run import LoopRun
from app.agent.run_meter import RunMeter, metering, record_auxiliary
from app.agent.step_models import ModelTurn, ToolCall
from app.core import milvus_client
from app.models.run_state import RunMemory, RunState
from app.models.taskstate import TaskStatus
from app.schemas.rag import QueryRewriteResult
from app.services.keyword_retriever import InMemoryBM25Retriever
from app.services.rag_search_service import RagSearchService
from app.services.vector_store_manager import VectorStoreManager
from app.tools import knowledge_tool
from app.tools.knowledge_registry_tool import KnowledgeRegistryTool
from app.tools.tool_registry import ToolRegistry

GATE_SECONDS = 10     # only a fallback, so a broken build fails instead of hanging

TEXTS = ('asyncio timeout handling', 'milvus index settings', 'event loop and asyncio tasks',
         'timeout for a query', 'cooking notes')
DOCS = [Document(page_content=text, metadata={'doc_id': f'd{n}', '_source': f'd{n}.md', '_file_name': f'd{n}.md'})
        for n, text in enumerate(TEXTS)]


class Gate:
    """Blocks the calling thread until released, and knows whether anyone gave up waiting."""

    def __init__(self):
        self.entered, self.release, self.expired, self.calls = threading.Event(), threading.Event(), False, 0

    def __call__(self):
        self.calls += 1
        self.entered.set()
        if not self.release.wait(GATE_SECONDS):
            self.expired = True

    async def reached(self):
        async with asyncio.timeout(GATE_SECONDS):
            while not self.entered.is_set():
                await asyncio.sleep(0.005)


class Store:
    def __init__(self, on_search=lambda: None, on_list=lambda: None):
        self.on_search, self.on_list, self.lists = on_search, on_list, 0

    def search_with_scores(self, query, k=8):
        self.on_search()
        return [(DOCS[1], 0.3), (DOCS[0], 0.2)]

    def list_documents(self):
        self.lists += 1
        self.on_list()
        return list(DOCS)


class Rewrite:
    async def rewrite(self, query, history=None):
        return QueryRewriteResult(rewritten_queries=['second', 'third'])


@pytest.fixture
def use(monkeypatch):
    """Point the knowledge tool at a fake store; nothing here reaches a service."""
    monkeypatch.setattr(knowledge_tool.config, 'rag_retrieval_mode', 'hybrid')
    monkeypatch.setattr(knowledge_tool.config, 'rag_enable_rerank', False)
    monkeypatch.setattr(knowledge_tool, '_reranker_service', None)
    monkeypatch.setattr(knowledge_tool, '_query_rewrite_service', Rewrite())

    def use(store):
        monkeypatch.setattr(knowledge_tool, 'vector_store_manager', store)
        knowledge_tool.invalidate_keyword_index()
        return store
    yield use
    knowledge_tool.invalidate_keyword_index()


async def stays_responsive(gate, call):
    """The loop keeps running other work while call hangs at the gate; then call finishes."""
    task = asyncio.create_task(call())
    await gate.reached()
    for _ in range(20):
        await asyncio.sleep(0.001)
    assert not gate.expired and not task.done()
    gate.release.set()
    return await task


async def threads_finished():
    await asyncio.get_running_loop().shutdown_default_executor()


# ---- The loop stays free ----------------------------------------------------------------

@pytest.mark.parametrize('stuck', ['on_search', 'on_list'])
async def test_a_hanging_store_does_not_stop_the_loop(use, stuck):
    gate = Gate()
    use(Store(**{stuck: gate}))
    _, artifact = await stays_responsive(gate, lambda: knowledge_tool.asearch_knowledge('asyncio timeout'))
    assert artifact['status'] == 'ok'


async def test_loading_the_reranker_does_not_stop_the_loop(use, monkeypatch):
    gate = Gate()
    use(Store())
    monkeypatch.setattr(knowledge_tool.config, 'rag_enable_rerank', True)
    monkeypatch.setattr(knowledge_tool, 'LocalCrossEncoderRerankerProvider', lambda *a, **k: gate())
    _, artifact = await stays_responsive(gate, lambda: knowledge_tool.asearch_knowledge('asyncio timeout'))
    assert artifact['status'] == 'ok'


async def test_creating_the_rewrite_service_does_not_stop_the_loop(use, monkeypatch):
    gate = Gate()
    use(Store())
    monkeypatch.setattr(knowledge_tool, '_query_rewrite_service', None)
    monkeypatch.setattr(knowledge_tool, 'ChatQwen', lambda **k: gate())
    monkeypatch.setattr(knowledge_tool, 'QueryRewriteService', lambda model: Rewrite())
    _, artifact = await stays_responsive(gate, lambda: knowledge_tool.asearch_knowledge('asyncio timeout'))
    assert artifact['status'] == 'ok' and artifact['trace'].rewrite_used


async def test_the_first_import_does_not_stop_the_loop(monkeypatch):
    gate = Gate()

    async def search(query, history):
        return 'nothing', {'status': 'empty', 'citations': []}

    class Module:
        def __getattr__(self, name):
            if name != 'asearch_knowledge':
                raise AttributeError(name)
            gate()
            return search
    importlib.import_module('app.tools.knowledge_tool')
    monkeypatch.setitem(__import__('sys').modules, 'app.tools.knowledge_tool', Module())
    tool = KnowledgeRegistryTool(RunMemory(RunState('s', 'q')))
    output = await stays_responsive(gate, lambda: tool.invoke({'query': 'q'}))
    assert output.success


# ---- Cancellation and deadlines ---------------------------------------------------------

async def test_cancelling_returns_at_once_and_starts_no_further_query(use):
    gate, reported = Gate(), []
    use(Store(on_search=gate))
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: reported.append(context))
    task = asyncio.create_task(knowledge_tool.asearch_knowledge('asyncio timeout'))
    await gate.reached()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not gate.release.is_set() and not gate.expired
    gate.release.set()
    await threads_finished()
    assert gate.calls == 1          # of three queries
    assert reported == []


async def test_a_deadline_fires_while_the_store_hangs(use):
    gate = Gate()
    use(Store(on_search=gate))
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await knowledge_tool.asearch_knowledge('asyncio timeout')
    assert not gate.expired
    gate.release.set()


@pytest.mark.parametrize('how', ['deadline', 'cancel'])
async def test_a_stopped_task_never_receives_the_late_result(use, how):
    gate = Gate()
    use(Store(on_search=gate))
    memory = RunMemory(RunState('user', 'goal'))
    registry = ToolRegistry()
    registry.register(KnowledgeRegistryTool(memory))
    turns = []

    async def generate(*args, **kwargs):
        turns.append(1)
        return ModelTurn(tool_calls=(ToolCall('c1', 'retrieve_knowledge', {'query': 'asyncio'}),))
    run = LoopRun(memory, SimpleNamespace(generate=generate), registry, step_description=LOOP_STEP,
                  runner_factory=lambda d: AgentLoopRunner(d.model, d.tool_registry, LoopOptions(), d.context_manager),
                  step_timeout_seconds=0.5 if how == 'deadline' else 60)
    task = asyncio.create_task(run.run())
    await gate.reached()
    if how == 'cancel':
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await task
        assert result.status is TaskStatus.FAILED and result.failure_kind == 'timeout'
    assert not gate.expired
    status = memory.task_state.status
    gate.release.set()
    await threads_finished()
    assert memory.resources.list_all() == [] and memory.citations._entries == {}
    assert memory.task_state.status is status is not TaskStatus.COMPLETED and len(turns) == 1


async def test_embedding_use_is_still_booked_on_the_task(use):
    use(Store(on_search=lambda: record_auxiliary('embedding', 7)))
    meter = RunMeter()
    with metering(meter):
        await knowledge_tool.asearch_knowledge('asyncio timeout')
    assert meter.auxiliary['embedding']['calls'] == 3 and meter.auxiliary['embedding']['prompt_tokens'] == 21


# ---- One keyword index, one reranker ----------------------------------------------------

def together(function, count=4):
    results, threads = [], []
    for _ in range(count):
        threads.append(threading.Thread(target=lambda: results.append(function())))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(GATE_SECONDS)
    return results


def test_threads_asking_at_once_share_one_keyword_index(use):
    store = use(Store(on_list=lambda: time.sleep(0.1)))
    results = together(knowledge_tool.get_keyword_retriever)
    assert store.lists == 1 and len(results) == 4 and len({id(item) for item in results}) == 1


def test_threads_asking_at_once_load_one_reranker_and_one_rewrite_service(use, monkeypatch):
    loaded = []

    def load(*args, **kwargs):
        time.sleep(0.1)
        loaded.append(1)
    monkeypatch.setattr(knowledge_tool.config, 'rag_enable_rerank', True)
    monkeypatch.setattr(knowledge_tool, 'LocalCrossEncoderRerankerProvider', load)
    assert len({id(item) for item in together(knowledge_tool.get_reranker_service)}) == 1 and len(loaded) == 1
    monkeypatch.setattr(knowledge_tool, '_query_rewrite_service', None)
    monkeypatch.setattr(knowledge_tool, 'ChatQwen', load)
    assert len({id(item) for item in together(knowledge_tool.get_query_rewrite_service)}) == 1 and len(loaded) == 2


def test_an_index_built_from_an_outdated_snapshot_is_not_kept(use):
    gate = Gate()
    store = use(Store(on_list=gate))
    results = []
    thread = threading.Thread(target=lambda: results.append(knowledge_tool.get_keyword_retriever()))
    thread.start()
    assert gate.entered.wait(GATE_SECONDS)
    knowledge_tool.invalidate_keyword_index()          # a build finished; must not wait for the thread
    assert thread.is_alive() and not gate.expired
    gate.release.set()
    thread.join(GATE_SECONDS)
    assert results[0] is not None                      # that one search still gets its snapshot
    assert knowledge_tool.get_keyword_retriever() is not results[0] and store.lists == 2


# ---- One Milvus connection --------------------------------------------------------------

class FakeMilvus:
    """The pymilvus entry points MilvusClientManager uses, slow enough to overlap."""

    def __init__(self, monkeypatch, problems=()):
        self.log, self.open, self.problems, self.loaded = [], set(), list(problems), threading.Event()
        self.opening, self.loading = threading.Event(), threading.Event()
        monkeypatch.setattr(milvus_client, '_patch_pymilvus_milvus_client_orm_alias', lambda: None)
        monkeypatch.setattr(milvus_client, 'connections', self)
        monkeypatch.setattr(milvus_client, 'utility', self)
        monkeypatch.setattr(milvus_client, 'MilvusClient', lambda **k: object())
        monkeypatch.setattr(milvus_client, 'Collection', self.collection)
        self.schema = SimpleNamespace(fields=[])

    def connect(self, alias, **kwargs):
        time.sleep(0.05)
        self.log.append('connect')
        self.open.add(alias)

    def has_connection(self, alias):
        return alias in self.open

    def disconnect(self, alias):
        self.log.append('disconnect')
        self.open.discard(alias)

    def has_collection(self, name):
        if self.problems:
            raise self.problems.pop()
        return True

    def collection(self, name):
        self.opening.set()
        time.sleep(0.1)
        return self

    def load_state(self, name):
        return 'NotLoad'

    def load(self):
        self.loading.set()
        time.sleep(0.1)
        self.loaded.set()

    def release(self):
        self.log.append('release')


def test_threads_connecting_at_once_open_one_loaded_connection(monkeypatch):
    fake = FakeMilvus(monkeypatch)
    manager = milvus_client.MilvusClientManager()

    def connect():
        manager.connect()
        return fake.loaded.is_set()
    first = threading.Thread(target=connect)
    first.start()
    assert fake.loading.wait(GATE_SECONDS)             # the first is connected but still loading
    assert together(connect) == [True] * 4
    first.join(GATE_SECONDS)
    assert fake.log == ['connect']


def test_a_failed_connection_does_not_close_the_one_that_worked(monkeypatch):
    fake = FakeMilvus(monkeypatch)
    manager = milvus_client.MilvusClientManager()
    first = threading.Thread(target=manager.connect)
    first.start()
    assert fake.opening.wait(GATE_SECONDS)             # connected, collection not opened yet
    fake.problems.append(OSError('down'))              # any further attempt would fail and clean up
    assert manager.connect() is not None
    first.join(GATE_SECONDS)
    assert fake.open == {'default'} and fake.log == ['connect'] and manager.get_collection() is fake


def test_a_connection_can_be_opened_after_a_failed_attempt(monkeypatch):
    fake = FakeMilvus(monkeypatch, [OSError('down')])
    manager = milvus_client.MilvusClientManager()
    with pytest.raises(milvus_client.MilvusConnectError):
        manager.connect()
    assert fake.open == set()
    assert manager.connect() is not None and fake.open == {'default'}


def test_milvus_reads_carry_the_configured_deadline(monkeypatch):
    monkeypatch.setattr('app.services.vector_store_manager.config.milvus_timeout', 2500)
    seen = {}

    class Vectors:
        def similarity_search_with_score(self, query, k, timeout):
            seen['search'] = timeout
            return []

    class Collection:
        def load(self):
            pass

        def query_iterator(self, *, timeout, **kwargs):
            seen['list'] = timeout
            return SimpleNamespace(next=lambda: [], close=lambda: None)
    client = SimpleNamespace(COLLECTION_NAME='x', connect=lambda **k: None, get_loaded_collection=Collection)
    manager = VectorStoreManager(client, vector_store_factory=lambda **k: Vectors())
    manager.search_with_scores('q', k=3)
    manager.list_documents()
    assert seen == {'search': 2.5, 'list': 2.5}


# ---- Same results -----------------------------------------------------------------------

@pytest.mark.parametrize('mode, expected', [
    ('dense', [('d0.md', 0.1, None, None), ('d2.md', 0.25, None, None), ('d1.md', 0.3, None, None),
               ('d3.md', 0.6, None, None)]),
    ('bm25', [('d3.md', None, 1.017788, None), ('d0.md', None, 0.710562, None),
              ('d2.md', None, 0.277671, None), ('d1.md', None, 0.0, None)]),
    ('hybrid', [('d0.md', 0.1, 0.710562, 0.032522), ('d3.md', 0.6, 1.017788, 0.032018),
                ('d2.md', 0.25, 0.277671, 0.032002), ('d1.md', 0.3, 0.0, 0.031498)]),
])
async def test_results_and_order_match_the_recording_from_before_the_change(mode, expected):
    found = {'asyncio timeout': [(1, .3), (0, .2), (3, .6)], 'cancel a task': [(2, .25), (0, .1)]}
    store = SimpleNamespace(search_with_scores=lambda query, k: [(DOCS[n], d) for n, d in found[query]][:k])
    service = RagSearchService(store, keyword_retriever=InMemoryBM25Retriever(DOCS), retrieval_mode=mode)
    result = await service.asearch('asyncio timeout', k=4, rewritten_queries=['cancel a task'])

    def short(value):
        return None if value is None else round(value, 6)
    assert [(c.source, c.distance, short(c.bm25_score), short(c.rrf_score))
            for c in result.built_context.citations] == expected
    assert [item['key'] for item in result.trace.final_ranking] == [f'doc_id:{row[0][:2]}' for row in expected]
