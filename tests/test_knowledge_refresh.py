"""A running backend notices knowledge base writes of another process (D-141).

Two connections with their own client managers stand for two processes and share one fake Milvus.
No service, embedding or model is called.
"""

import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

from langchain_core.documents import Document
import pytest

from app.config import PROJECT_ROOT
from app.core import milvus_client
from app.knowledge.__main__ import build_parser, run
from app.schemas.rag import QueryRewriteResult
from app.services import knowledge_version
from app.services.document_splitter_service import DocumentSplitterService
from app.services.knowledge_builder import KnowledgeBuilder
from app.services.vector_index_service import VectorIndexService
from app.services.vector_store_manager import VectorStoreManager
from app.tools import knowledge_tool

NOTICE = '没能通知正在运行的网页后端'


class Server:
    """What Milvus keeps for every client: the rows and whether the collection is loaded."""

    def __init__(self):
        self.rows, self.loaded, self.log, self.scans = {}, False, [], 0
        self.on_scan = lambda: None
        self.fail_delete = self.fail_add = False
        self.dimension = None
        for number, text in enumerate(('alpha notes', 'beta notes', 'gamma rules', 'delta words')):
            self.rows[f'r{number}'] = {'id': f'r{number}', 'content': text,
                                       'metadata': {'_source': f'{number}.md', '_file_name': f'{number}.md'}}

    def need_loaded(self):
        if not self.loaded:
            raise RuntimeError('collection not loaded')

    # One object serves as the Collection of every connection.
    @property
    def schema(self):
        return SimpleNamespace(fields=[SimpleNamespace(name='vector', params={'dim': self.dimension})]
                               if self.dimension else [])

    def load(self):
        self.loaded = True

    def release(self):
        self.log.append('release')
        self.loaded = False

    def create_index(self, **kwargs):
        self.log.append('create')

    def drop_collection(self, name):
        self.log.append('drop')

    def has_collection(self, name):
        return True

    def load_state(self, name):
        return 'Loaded' if self.loaded else 'NotLoad'

    def delete(self, expr):
        if self.fail_delete:
            raise RuntimeError('delete failed')
        gone = [key for key, row in self.rows.items()
                if row['metadata']['_source'] in expr and f'"{key}"' not in expr]
        for key in gone:
            del self.rows[key]
        return SimpleNamespace(delete_count=len(gone))

    def query_iterator(self, **kwargs):
        self.need_loaded()
        self.scans += 1
        pages = [list(self.rows.values()), []]
        self.on_scan()
        return SimpleNamespace(next=lambda: pages.pop(0), close=lambda: None)


class Vectors:
    """The dense half always finds the first row, so only the keyword half can find a new one."""

    def __init__(self, server):
        self.server = server
        server.load()

    def similarity_search_with_score(self, query, k, timeout):
        self.server.need_loaded()
        row = next(iter(self.server.rows.values()))
        return [(Document(page_content=row['content'], metadata={**row['metadata'], 'chunk_id': row['id']}), 0.5)]

    def add_documents(self, documents, ids):
        if self.server.fail_add:
            raise RuntimeError('write failed')
        for key, document in zip(ids, documents):
            source = document.metadata['_source']
            self.server.rows[key] = {'id': key, 'content': document.page_content,
                                     'metadata': {'_source': source, '_file_name': source}}
        return ids


class Rewrite:
    async def rewrite(self, query, history=None):
        return QueryRewriteResult(rewritten_queries=[])


@pytest.fixture
def server(monkeypatch):
    server = Server()
    monkeypatch.setattr(milvus_client, '_patch_pymilvus_milvus_client_orm_alias', lambda: None)
    monkeypatch.setattr(milvus_client, 'connections', SimpleNamespace(
        connect=lambda **k: None, has_connection=lambda alias: True, disconnect=lambda alias: None))
    monkeypatch.setattr(milvus_client, 'utility', server)
    monkeypatch.setattr(milvus_client, 'MilvusClient', lambda **k: object())
    monkeypatch.setattr(milvus_client, 'Collection', lambda *a, **k: server)
    return server


def process(server):
    """The store of one process: its own connection to the shared server."""
    return VectorStoreManager(milvus_client.MilvusClientManager(), object(), lambda **k: Vectors(server),
                              on_change=lambda: knowledge_version.mark_changed())


@pytest.fixture
def clock(monkeypatch):
    """time.time() inside knowledge_version, as seconds after the last write."""
    clock = SimpleNamespace(after=60.0)

    def now():
        try:
            return os.stat(knowledge_version.PATH).st_mtime + clock.after
        except OSError:
            return 0.0
    monkeypatch.setattr(knowledge_version, 'time', SimpleNamespace(time=now))
    return clock


@pytest.fixture
def web(server, clock, monkeypatch):
    web = process(server)
    monkeypatch.setattr(knowledge_tool, 'vector_store_manager', web)
    monkeypatch.setattr(knowledge_tool, '_reranker_service', None)
    monkeypatch.setattr(knowledge_tool.config, 'rag_retrieval_mode', 'hybrid')
    monkeypatch.setattr(knowledge_tool.config, 'rag_enable_rerank', False)
    monkeypatch.setattr(knowledge_tool.config, 'rag_top_k', 10)
    knowledge_tool.invalidate_keyword_index()
    yield web
    knowledge_tool.invalidate_keyword_index()


async def ask(query):
    _, artifact = await knowledge_tool.asearch_knowledge(query, rewrite_service=Rewrite())
    assert artifact['status'] == 'ok', artifact['error']
    return {item['key'].split(':', 1)[-1] for item in artifact['trace'].bm25_ranking}, artifact


async def sources(query):
    return {document.metadata['_source'] for document in (await ask(query))[1]['documents']}


def new(text, source='new.md'):
    return [Document(page_content=text, metadata={'_source': source})]


# ---- Another process builds while the backend runs --------------------------------------

async def test_a_search_finds_what_another_process_wrote_and_loses_what_it_deleted(server, web):
    assert await sources('zebra') == {'0.md'}
    command = process(server)
    command.replace_source('new.md', new('zebra stripes'))
    assert 'new.md' in await sources('zebra')
    command.replace_source('new.md', new('quokka smiles'))
    assert 'new.md' in await sources('quokka') and await sources('zebra') == {'0.md'}
    command.delete_by_source('new.md')
    assert await sources('quokka') == {'0.md'}


@pytest.mark.parametrize('work', ['write', 'only list the sources'])
async def test_searches_keep_working_after_the_other_process_closed(server, web, work):
    await ask('alpha')
    command = process(server)
    if work == 'write':
        command.add_document(new('zebra stripes'))
    else:
        command.list_sources()
    command.close()
    assert server.loaded and 'release' not in server.log
    await ask('alpha')


async def test_dense_mode_keeps_working_after_the_other_process_closed(server, web, monkeypatch):
    monkeypatch.setattr(knowledge_tool.config, 'rag_retrieval_mode', 'dense')
    command = process(server)
    command.add_document(new('zebra stripes'))
    command.close()
    text, artifact = await knowledge_tool.asearch_knowledge('alpha', rewrite_service=Rewrite())
    assert artifact['status'] == 'ok' and server.scans == 0


def test_the_command_itself_reaches_a_running_backend(server, web, tmp_path):
    docs = tmp_path / 'docs'
    docs.mkdir()
    (docs / 'a.md').write_text('# Zebra\n\nzebra stripes', encoding='utf-8')
    before = knowledge_tool.get_keyword_retriever()
    lines = []
    service = VectorIndexService(DocumentSplitterService(), process(server))
    assert run(build_parser().parse_args([str(docs)]), service=service, out=lines.append) == 0
    assert knowledge_tool.get_keyword_retriever() is before               # a dry run changes nothing
    assert run(build_parser().parse_args([str(docs), '--confirm']), service=service, out=lines.append) == 0
    assert any('zebra' in item.page_content for item in knowledge_tool.get_keyword_retriever().documents)
    assert server.loaded and not any(NOTICE in line for line in lines)


def test_a_real_second_process_is_noticed(server, web):
    first = knowledge_tool.get_keyword_retriever()
    code = ('import sys, pathlib; from app.services import knowledge_version as v; '
            'v.PATH = pathlib.Path(sys.argv[1]); sys.exit(0 if v.mark_changed() else 1)')
    subprocess.run([sys.executable, '-B', '-c', code, str(knowledge_version.PATH)],
                   cwd=PROJECT_ROOT, check=True, timeout=60, stdin=subprocess.DEVNULL)
    assert knowledge_tool.get_keyword_retriever() is not first


# ---- When the file changes --------------------------------------------------------------

def test_every_write_and_failed_write_changes_the_version_and_reading_does_not(server, clock):
    store = process(server)
    seen = [knowledge_version.current()]

    def changed():
        seen.append(knowledge_version.current())
        return seen[-1] != seen[-2]

    def fails(action):
        with pytest.raises(RuntimeError):
            action()
        return changed()
    store.list_sources(), store.source_counts(), store.list_documents(), store.search_with_scores('alpha')
    assert not changed() and not knowledge_version.PATH.exists()
    store.add_document(new('one'))
    assert changed()
    store.add_document([])
    assert not changed()
    store.delete_by_source('new.md')
    assert changed()
    store.delete_by_id('r1')
    assert changed()
    server.fail_add = True
    assert fails(lambda: store.replace_source('new.md', new('two')))
    server.fail_add, server.fail_delete = False, True
    assert fails(lambda: store.delete_by_source('new.md')) and fails(lambda: store.delete_by_id('r1'))


def test_the_new_chunks_and_the_removed_old_ones_are_announced_separately(server):
    announced = []
    store = VectorStoreManager(milvus_client.MilvusClientManager(), object(), lambda **k: Vectors(server),
                               on_change=lambda: announced.append(sorted(server.rows)) or True)
    store.add_document(new('old'))
    old = set(announced[0])
    store.replace_source('new.md', new('fresh'))
    assert set(announced[1]) > old and len(announced[2]) == len(announced[1]) - 1 and len(announced) == 3


def test_only_the_shared_store_writes_the_project_file(server):
    VectorStoreManager(milvus_client.MilvusClientManager(), object(),
                       lambda **k: Vectors(server)).add_document(new('one'))
    assert not knowledge_version.PATH.exists()
    from app.services.vector_store_manager import vector_store_manager
    assert vector_store_manager._on_change() is True and knowledge_version.PATH.exists()


def test_writes_in_the_same_instant_are_told_apart():
    seen = set()
    for _ in range(50):
        assert knowledge_version.mark_changed()
        os.utime(knowledge_version.PATH, (1_000_000_000, 1_000_000_000))
        seen.add(knowledge_version.current())
    assert len(seen) == 50


# ---- How often the index is built -------------------------------------------------------

async def test_an_unchanged_knowledge_base_is_read_once(server, web):
    process(server).add_document(new('zebra stripes'))
    for _ in range(5):
        await ask('zebra')
    assert server.scans == 1


def test_threads_searching_after_a_write_build_one_index(server, web):
    knowledge_tool.get_keyword_retriever()
    process(server).add_document(new('zebra stripes'))
    server.on_scan = lambda: time.sleep(0.2)      # the others arrive while the first one reads
    found = []
    threads = [threading.Thread(target=lambda: found.append(knowledge_tool.get_keyword_retriever()))
               for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert len(found) == 4 and len({id(item) for item in found}) == 1 and server.scans == 2


def test_an_index_read_during_a_write_is_not_kept(server, web):
    command = process(server)

    def write_once():
        server.on_scan = lambda: None
        command.add_document(new('zebra stripes'))
    server.on_scan = write_once
    first = knowledge_tool.get_keyword_retriever()
    assert not any('zebra' in item.page_content for item in first.documents)
    second = knowledge_tool.get_keyword_retriever()
    assert any('zebra' in item.page_content for item in second.documents)
    assert knowledge_tool.get_keyword_retriever() is second and server.scans == 2


def test_an_index_built_right_after_a_write_is_built_once_more(server, web, clock):
    process(server).add_document(new('zebra stripes'))
    clock.after = 1.0
    early = knowledge_tool.get_keyword_retriever()
    server.rows['late'] = {'id': 'late', 'content': 'late', 'metadata': {'_source': 'new.md'}}   # visible now
    clock.after = 9.9
    assert knowledge_tool.get_keyword_retriever() is early
    clock.after = 10.0
    later = knowledge_tool.get_keyword_retriever()
    assert later is not early and later.documents[-1].page_content == 'late'
    clock.after = 5000.0
    assert knowledge_tool.get_keyword_retriever() is later and server.scans == 2


def test_a_time_in_the_future_does_not_rebuild_again_and_again(server, web, clock):
    process(server).add_document(new('zebra stripes'))
    for clock.after, scans in ((-500.0, 1), (-1.0, 1), (5.0, 1), (10.0, 2), (500.0, 2)):
        knowledge_tool.get_keyword_retriever()
        assert server.scans == scans


# ---- When the file cannot be used -------------------------------------------------------

@pytest.mark.parametrize('confirm', [True, False])
def test_the_command_says_when_it_could_not_tell_the_backend(server, tmp_path, monkeypatch, confirm):
    blocked = tmp_path / 'a file, not a folder'
    blocked.write_text('x', encoding='utf-8')
    monkeypatch.setattr(knowledge_version, 'PATH', blocked / 'knowledge_version')
    docs = tmp_path / 'docs'
    docs.mkdir()
    (docs / 'a.md').write_text('zebra stripes', encoding='utf-8')
    lines = []
    service = VectorIndexService(DocumentSplitterService(), process(server))
    args = build_parser().parse_args([str(docs)] + ['--confirm'] * confirm)
    assert run(args, service=service, out=lines.append) == 0
    assert sum(NOTICE in line for line in lines) == confirm
    assert knowledge_version.current() is None


def test_a_later_successful_note_covers_an_earlier_failed_one(server):
    answers = [False, True]
    store = VectorStoreManager(milvus_client.MilvusClientManager(), object(), lambda **k: Vectors(server),
                               on_change=lambda: answers.pop(0))
    store.add_document(new('one'))
    assert store.change_unannounced
    store.add_document(new('two'))
    assert not store.change_unannounced


@pytest.mark.parametrize('stage, dropped', [('delete', True), ('read', False)])
def test_a_web_build_whose_only_file_failed_after_writing_drops_the_index(server, web, tmp_path, monkeypatch,
                                                                          stage, dropped):
    # Without the file, the web backend's own builds must still drop the index.
    monkeypatch.setattr(knowledge_version, 'mark_changed', lambda: False)
    docs = tmp_path / 'docs'
    docs.mkdir()
    (docs / 'a.md').write_text('zebra stripes', encoding='utf-8')
    before = knowledge_tool.get_keyword_retriever()
    builder = KnowledgeBuilder(index_service=VectorIndexService(DocumentSplitterService(), web))
    build = builder.start_build(builder.preview(docs)['preview_id'])
    if stage == 'delete':
        server.fail_delete = True
    else:
        (docs / 'a.md').unlink()
    assert builder.execute(build)['phase'] == 'failed'
    assert (knowledge_tool.get_keyword_retriever() is not before) is dropped


# ---- Recreating the collection by configuration -----------------------------------------

def test_recreating_the_collection_still_releases_before_dropping(server, monkeypatch):
    server.dimension = 3
    monkeypatch.setattr(milvus_client.config, 'milvus_allow_drop_on_dimension_mismatch', True)
    manager = milvus_client.MilvusClientManager()
    manager.connect()
    assert server.log == ['release', 'drop', 'create']
    manager.close()
    assert server.log == ['release', 'drop', 'create']
