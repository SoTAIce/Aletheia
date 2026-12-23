"""Web knowledge base management tests (D-110): all offline with in-memory fakes."""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from langchain_core.documents import Document
import pytest

from app.api.app import STATIC, create_app
from app.core.milvus_client import MilvusCollectionError, MilvusConnectError
from app.services.document_splitter_service import DocumentSplitterService
from app.services.knowledge_builder import KnowledgeBuilder, KnowledgeError
from app.services.rag_agent_service import RagAgentService
from app.services.vector_index_service import VectorIndexService
from app.services.vector_store_manager import VectorStoreManager
from app.services.workspace import WorkspacePolicy

TOKEN = 'test-token'
AUTH = {'Authorization': f'Bearer {TOKEN}'}


class FakeStore:
    def __init__(self, sources: dict[str, int] | None = None, *,
                 source_error: Exception | None = None,
                 write_error: Exception | None = None,
                 delete_error: Exception | None = None,
                 connect_error: Exception | None = None) -> None:
        self.sources: dict[str, int] = dict(sources or {})
        self.source_error = source_error
        self.write_error = write_error
        self.delete_error = delete_error
        self.connect_error = connect_error
        self.replaced: list[tuple[str, int]] = []
        self.deleted: list[str] = []
        self.closed = 0
        self.connect_calls: list[dict] = []
        self._client_manager = SimpleNamespace(connect=self._connect, ping=self._connect)

    def _connect(self, **kwargs):
        self.connect_calls.append(kwargs)
        if self.connect_error is not None:
            raise self.connect_error

    def source_counts(self) -> dict[str, int]:
        if self.source_error is not None:
            raise self.source_error
        return dict(self.sources)

    def replace_source(self, source: str, documents: list[Document]) -> int:
        if self.write_error is not None:
            raise self.write_error
        count = len(documents)
        self.replaced.append((source, count))
        self.sources[source] = count
        return count

    def delete_by_source(self, source: str) -> int:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(source)
        return self.sources.pop(source, 0)

    def close(self) -> None:
        self.closed += 1


def make_docs(tmp_path: Path) -> Path:
    root = tmp_path / 'docs'
    (root / 'sub').mkdir(parents=True)
    (root / 'a.md').write_text('# 标题\n\n这是第一篇知识库文档。', encoding='utf-8')
    (root / 'sub' / 'b.txt').write_text('第二篇文档内容。', encoding='utf-8')
    (root / 'ignore.png').write_bytes(b'\x89PNG')
    return root


def make_index_service(store: FakeStore) -> VectorIndexService:
    return VectorIndexService(splitter=DocumentSplitterService(), store_manager=store)


class ApiHarness:
    def __init__(self, tmp_path: Path, **options) -> None:
        self.service = RagAgentService(
            model=AsyncMock(), mcp_servers=(), include_knowledge=False, memory_directory=tmp_path,
        )
        self.app = create_app(self.service, user_id='local', access_token=TOKEN, **options)

    async def __aenter__(self):
        await self.service.__aenter__()
        self._lifespan = self.app.router.lifespan_context(self.app)
        await self._lifespan.__aenter__()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url='http://test', headers=AUTH,
        )
        return self

    async def __aexit__(self, *exc):
        await self.client.aclose()
        await self._lifespan.__aexit__(*exc)
        await self.service.__aexit__(*exc)


# ---- KnowledgeBuilder preview -----------------------------------------------------------

def test_preview_does_not_write_and_marks_add_replace_and_prune(tmp_path):
    root = make_docs(tmp_path)
    existing_a = (root / 'a.md').resolve().as_posix()
    stale = (root / 'old.md').resolve().as_posix()
    other = (tmp_path / 'other' / 'x.md').resolve().as_posix()
    store = FakeStore(sources={existing_a: 2, stale: 5, other: 3})
    builder = KnowledgeBuilder(index_service=make_index_service(store))

    preview = builder.preview(root, prune=True)
    assert preview['sources_known'] is True
    assert preview['file_count'] == 2
    assert preview['total_chunks'] >= 2
    assert preview['total_chars'] > 0
    assert preview['failed'] == 0
    by_path = {f['path']: f for f in preview['files']}
    assert by_path['a.md']['action'] == 'replace'
    assert by_path['sub/b.txt']['action'] == 'add'
    assert preview['prune'] == [{'source': 'old.md', 'chunks': 5}]
    assert preview['prune_count'] == 1
    assert store.replaced == [] and store.deleted == []


def test_preview_succeeds_when_milvus_is_unreachable_without_leaking_secrets(tmp_path):
    root = make_docs(tmp_path)
    store = FakeStore(source_error=MilvusConnectError('secret-milvus-host'))
    builder = KnowledgeBuilder(index_service=make_index_service(store))

    preview = builder.preview(root, prune=True)
    assert preview['sources_known'] is False
    assert preview['file_count'] == 2
    assert all(item['action'] is None for item in preview['files'])
    assert preview['prune'] == [] and preview['prune_count'] == 0
    assert '连接 Milvus 失败' in preview['prune_error']
    assert 'secret-milvus-host' not in preview['prune_error']


def test_preview_reports_split_failure_with_stage_and_type_only(tmp_path):
    root = tmp_path / 'bad'
    root.mkdir()
    (root / 'broken.json').write_text('{secret private', encoding='utf-8')
    (root / 'ok.txt').write_text('正常内容', encoding='utf-8')
    store = FakeStore()
    builder = KnowledgeBuilder(index_service=make_index_service(store))

    preview = builder.preview(root)
    assert preview['failed'] == 1
    bad = next(f for f in preview['files'] if f['path'] == 'broken.json')
    assert bad['action'] is None and bad['chunks'] == 0
    assert '读取或切块失败' in bad['error'] and 'JSONDecodeError' in bad['error']
    assert 'secret' not in bad['error']


def test_preview_rejects_policy_denied_directory_and_invalid_exclude(tmp_path):
    root = make_docs(tmp_path)
    denied = tmp_path / 'closed'
    denied.mkdir()
    policy = WorkspacePolicy(deny=(denied,))
    builder = KnowledgeBuilder(index_service=make_index_service(FakeStore()), policy=policy)

    with pytest.raises(KnowledgeError) as err:
        builder.preview(denied)
    assert err.value.code == 'closed'
    assert '禁止' in err.value.message

    with pytest.raises(KnowledgeError) as exc_err:
        builder.preview(root, exclude=['../escape'])
    assert exc_err.value.code == 'invalid_exclude'
    assert '排除路径无效' in exc_err.value.message


# ---- KnowledgeBuilder execute, tickets, cancel, early stop ------------------------------

def test_execute_only_processes_previewed_files_and_stale_sources(tmp_path):
    root = make_docs(tmp_path)
    stale_previewed = (root / 'gone1.md').resolve().as_posix()
    stale_later = (root / 'gone2.md').resolve().as_posix()
    store = FakeStore(sources={stale_previewed: 4})
    builder = KnowledgeBuilder(index_service=make_index_service(store))

    preview = builder.preview(root, prune=True)
    # Add a new file and a new stale source after preview; delete one previewed file.
    (root / 'late.md').write_text('新加入的文件', encoding='utf-8')
    (root / 'sub' / 'b.txt').unlink()
    store.sources[stale_later] = 9

    initial = builder.start_build(preview['preview_id'])
    assert initial['phase'] == 'running' and initial['total'] == 2
    final = builder.execute(initial)

    assert final['phase'] == 'completed'
    assert final['done'] == 1 and final['failed'] == 1
    assert [s for s, _ in store.replaced] == [(root / 'a.md').resolve().as_posix()]
    assert store.deleted == [stale_previewed]
    assert stale_later in store.sources
    assert final['pruned'] == 1 and final['pruned_chunks'] == 4
    assert store.closed == 0    # the web server's Milvus connection is shared with retrieval


def test_execute_stops_early_after_three_failures_and_skips_prune(tmp_path):
    root = tmp_path / 'many'
    root.mkdir()
    for idx in range(5):
        (root / f'{idx}.txt').write_text(f'文档 {idx}', encoding='utf-8')
    stale = (root / 'stale.md').resolve().as_posix()
    store = FakeStore(sources={stale: 2}, write_error=MilvusConnectError('secret-down'))
    builder = KnowledgeBuilder(index_service=make_index_service(store))

    preview = builder.preview(root, prune=True)
    final = builder.execute(builder.start_build(preview['preview_id']))

    assert final['phase'] == 'stopped'
    assert final['done'] == 0 and final['failed'] == 3 and final['index'] == 3
    assert final['prune_skipped'] is True
    assert 'docker compose -f deploy/milvus/compose.yaml start' in (final['stop_hint'] or '')
    assert store.deleted == [] and store.closed == 0
    assert all('secret-down' not in item['reason'] for item in final['failures'])


def test_execute_cancel_stops_between_files_and_skips_prune(tmp_path):
    root = tmp_path / 'cancel_docs'
    root.mkdir()
    for idx in range(3):
        (root / f'{idx}.txt').write_text(f'文档 {idx}', encoding='utf-8')
    stale = (root / 'stale.md').resolve().as_posix()
    store = FakeStore(sources={stale: 3})
    index_service = make_index_service(store)
    builder = KnowledgeBuilder(index_service=index_service)

    preview = builder.preview(root, prune=True)
    entered = threading.Event()
    release = threading.Event()
    original_index = index_service.index_single_file

    def slow_index(path):
        count = original_index(path)
        entered.set()
        release.wait(timeout=5)
        return count

    index_service.index_single_file = slow_index
    build = builder.start_build(preview['preview_id'])
    worker = threading.Thread(target=builder.execute, args=(build,))
    worker.start()
    assert entered.wait(timeout=5)
    assert builder.cancel() is True
    release.set()
    worker.join(timeout=5)

    status = builder.status()
    assert status is not None and status['phase'] == 'cancelled'
    assert status['done'] == 1 and status['prune_skipped'] is True
    assert len(store.replaced) == 1 and store.deleted == [] and store.closed == 0
    assert builder.cancel() is False


def test_preview_is_single_use_expires_with_clock_and_blocks_concurrent_build(tmp_path):
    root = make_docs(tmp_path)
    now = [100.0]
    store = FakeStore()
    builder = KnowledgeBuilder(
        index_service=make_index_service(store), clock=lambda: now[0], preview_ttl_seconds=600.0,
    )

    # Expired ticket
    p1 = builder.preview(root)
    now[0] += 601.0
    with pytest.raises(KnowledgeError) as exp:
        builder.start_build(p1['preview_id'])
    assert exp.value.code == 'preview_expired'

    # Single-use ticket and concurrent build lock
    p2 = builder.preview(root)
    p3 = builder.preview(root)
    build = builder.start_build(p2['preview_id'])
    with pytest.raises(KnowledgeError) as reused:
        builder.start_build(p2['preview_id'])
    assert reused.value.code == 'preview_expired'

    with pytest.raises(KnowledgeError) as running:
        builder.start_build(p3['preview_id'])
    assert running.value.code == 'build_running'

    builder.execute(build)
    # p3 is still valid after p2 finishes
    final = builder.execute(builder.start_build(p3['preview_id']))
    assert final['phase'] == 'completed'


# ---- Keyword index invalidation & VectorStoreManager.source_counts ----------------------

def test_keyword_index_invalidation_and_rebuild(tmp_path, monkeypatch):
    from app.tools import knowledge_tool as kt

    calls = []
    docs = [Document(page_content='alpha beta', metadata={'_source': '/docs/a.md'})]
    monkeypatch.setattr(kt.config, 'rag_retrieval_mode', 'hybrid')
    monkeypatch.setattr(kt.vector_store_manager, 'list_documents', lambda: (calls.append(1), list(docs))[1])
    kt.invalidate_keyword_index()

    first = kt.get_keyword_retriever()
    second = kt.get_keyword_retriever()
    assert first is second and len(calls) == 1

    # Pure preview must not invalidate
    root = make_docs(tmp_path)
    store = FakeStore(sources={(root / 'a.md').resolve().as_posix(): 2})
    builder = KnowledgeBuilder(index_service=make_index_service(store))
    preview = builder.preview(root)
    assert kt.get_keyword_retriever() is first and len(calls) == 1

    # Execute writes -> invalidates -> next retrieval rebuilds
    builder.execute(builder.start_build(preview['preview_id']))
    rebuilt = kt.get_keyword_retriever()
    assert rebuilt is not first and len(calls) == 2

    # delete_source -> invalidates -> next retrieval rebuilds
    builder.delete_source((root / 'a.md').resolve().as_posix())
    rebuilt2 = kt.get_keyword_retriever()
    assert rebuilt2 is not rebuilt and len(calls) == 3
    kt.invalidate_keyword_index()


def test_source_counts_iterates_readonly_and_always_closes_iterator():
    rows = [
        {'metadata': {'_source': '/docs/a.md'}},
        {'metadata': {'_source': '/docs/a.md'}},
        {'metadata': {'_source': '/docs/b.md'}},
        {'metadata': {}},
        {'metadata': None},
    ]
    events = []

    class Iterator:
        def __init__(self, pages, fail_second=False):
            self.pages = list(pages)
            self.fail_second = fail_second
            self.step = 0

        def next(self):
            self.step += 1
            if self.fail_second and self.step == 2:
                raise ConnectionError('dropped')
            return self.pages.pop(0) if self.pages else []

        def close(self):
            events.append('closed')

    class Collection:
        def __init__(self, fail_second=False):
            self.fail_second = fail_second

        def load(self):
            events.append('load')

        def query_iterator(self, *, expr, output_fields, batch_size):
            events.append(('iter', expr, tuple(output_fields), batch_size))
            pages = [rows[i:i + batch_size] for i in range(0, len(rows), batch_size)] + [[]]
            return Iterator(pages, fail_second=self.fail_second)

    def make_client(fail_second=False):
        col = Collection(fail_second=fail_second)
        return SimpleNamespace(
            COLLECTION_NAME='biz',
            connect=lambda **kw: events.append(('connect', kw)),
            get_loaded_collection=lambda: events.append('load') or col,
        )

    counts = VectorStoreManager(make_client()).source_counts(batch_size=2)
    assert counts == {'/docs/a.md': 2, '/docs/b.md': 1}
    assert events == [
        ('connect', {'read_only': True}),
        'load',
        ('iter', 'id != ""', ('metadata',), 2),
        'closed',
    ]

    events.clear()
    with pytest.raises(ConnectionError):
        VectorStoreManager(make_client(fail_second=True)).source_counts(batch_size=2)
    assert events[-1] == 'closed'


# ---- Web API endpoints ------------------------------------------------------------------

async def test_api_disabled_returns_404_and_keeps_health_compatible(tmp_path):
    async with ApiHarness(tmp_path, knowledge=None) as web:
        health = (await web.client.get('/api/health')).json()
        assert 'knowledge' not in health
        for method, path, body in (
            ('GET', '/api/knowledge/status', None),
            ('GET', '/api/knowledge/sources', None),
            ('POST', '/api/knowledge/previews', {'directory': str(tmp_path)}),
            ('POST', '/api/knowledge/builds', {'preview_id': 'x'}),
            ('GET', '/api/knowledge/builds/current', None),
            ('POST', '/api/knowledge/builds/current/cancel', None),
            ('DELETE', '/api/knowledge/sources', {'source': '/a.md'}),
        ):
            resp = await web.client.request(method, path, json=body)
            assert resp.status_code == 404 and resp.json()['code'] == 'knowledge_disabled'


async def test_api_non_loopback_allows_reads_and_refuses_writes(tmp_path):
    store = FakeStore(sources={'/docs/a.md': 3})
    builder = KnowledgeBuilder(index_service=make_index_service(store))
    async with ApiHarness(tmp_path, knowledge=builder, knowledge_writes=False) as web:
        health = (await web.client.get('/api/health')).json()
        assert health['knowledge'] is True

        # Auth is required
        assert (await web.client.get('/api/knowledge/status', headers={'Authorization': ''})).status_code == 401
        assert (await web.client.get('/api/knowledge/sources', headers={'Authorization': ''})).status_code == 401

        status = await web.client.get('/api/knowledge/status')
        assert status.status_code == 200
        assert status.json()['writes'] is False and status.json()['milvus'] is True

        sources = await web.client.get('/api/knowledge/sources')
        assert sources.status_code == 200
        assert sources.json() == {'sources': [{'source': '/docs/a.md', 'chunks': 3}], 'total': 1, 'truncated': False}

        current = await web.client.get('/api/knowledge/builds/current')
        assert current.status_code == 200 and current.json() == {'build': None}

        for method, path, body in (
            ('POST', '/api/knowledge/previews', {'directory': str(tmp_path)}),
            ('POST', '/api/knowledge/builds', {'preview_id': 'x'}),
            ('POST', '/api/knowledge/builds/current/cancel', None),
            ('DELETE', '/api/knowledge/sources', {'source': '/docs/a.md'}),
        ):
            resp = await web.client.request(method, path, json=body)
            assert resp.status_code == 403 and resp.json()['code'] == 'knowledge_local_only'


async def test_api_loopback_preview_build_delete_and_error_codes(tmp_path):
    root = make_docs(tmp_path)
    stale = (root / 'stale.md').resolve().as_posix()
    store = FakeStore(sources={stale: 4})
    builder = KnowledgeBuilder(index_service=make_index_service(store))
    async with ApiHarness(tmp_path, knowledge=builder, knowledge_writes=True) as web:
        # Preview
        prev = await web.client.post('/api/knowledge/previews', json={'directory': str(root), 'prune': True})
        assert prev.status_code == 200
        pid = prev.json()['preview_id']

        # Build
        started = await web.client.post('/api/knowledge/builds', json={'preview_id': pid})
        assert started.status_code == 202
        if web.app.state.knowledge_task is not None:
            await asyncio.wait_for(asyncio.shield(web.app.state.knowledge_task), timeout=5)

        cur = (await web.client.get('/api/knowledge/builds/current')).json()['build']
        assert cur['phase'] == 'completed' and cur['done'] == 2 and cur['pruned'] == 1

        # Reusing preview returns 409
        again = await web.client.post('/api/knowledge/builds', json={'preview_id': pid})
        assert again.status_code == 409 and again.json()['code'] == 'preview_expired'

        # Delete source via JSON body
        target = (root / 'a.md').resolve().as_posix()
        deleted = await web.client.request('DELETE', '/api/knowledge/sources', json={'source': target})
        assert deleted.status_code == 200 and deleted.json()['source'] == target

        # Deleting missing source returns 404
        missing = await web.client.request('DELETE', '/api/knowledge/sources', json={'source': target})
        assert missing.status_code == 404 and missing.json()['code'] == 'not_found'

        # Invalid directory / exclude returns 400
        bad_dir = await web.client.post('/api/knowledge/previews', json={'directory': str(tmp_path / 'nope')})
        assert bad_dir.status_code == 400
        bad_exc = await web.client.post('/api/knowledge/previews', json={'directory': str(root), 'exclude': ['../x']})
        assert bad_exc.status_code == 400 and bad_exc.json()['code'] == 'invalid_exclude'

        # Store unavailable returns 503 without leaking secret
        store.source_error = MilvusCollectionError('secret-collection-info')
        unavail = await web.client.get('/api/knowledge/sources')
        assert unavail.status_code == 503 and unavail.json()['code'] == 'store_unavailable'
        assert 'secret-collection-info' not in unavail.text


# ---- Frontend static checks -------------------------------------------------------------

def test_frontend_knowledge_panel_static_safety_and_syntax():
    html = (STATIC / 'index.html').read_text(encoding='utf-8')
    js = (STATIC / 'app.js').read_text(encoding='utf-8')
    css = (STATIC / 'app.css').read_text(encoding='utf-8')

    assert 'id="toggle-knowledge"' in html
    assert 'id="knowledge"' in html
    assert 'id="close-knowledge"' in html
    assert '确认后会调用嵌入接口，按块计费。' in html

    for forbidden in ('innerHTML', 'outerHTML', 'eval(', 'localStorage'):
        assert forbidden not in js, forbidden
    cleaned_js = js.replace("'http://www.w3.org/2000/svg'", '')
    for name, text in (('index.html', html), ('app.js', cleaned_js), ('app.css', css)):
        assert 'http://' not in text and 'https://' not in text, name

    assert '删除这个来源的 ${item.chunks} 块，不能撤销。' in js
    assert 'window.confirm(' in js
    assert 'docker compose -f deploy/milvus/compose.yaml start' in js
    assert '请在 .env 里配置 DASHSCOPE_API_KEY' in js
    # Skipped files and blocked sources (D-133)
    for name in ('knowledge-preview-skipped', 'knowledge-preview-skipped-details', 'knowledge-preview-blocked'):
        assert f'id="{name}"' in html and f"$('{name}')" in js
    assert '密钥文件，建议删除' in js and '在禁止读写的目录里，建议删除' in js

    node = shutil.which('node')
    if not node:
        pytest.skip('node is not available on PATH')
    result = subprocess.run([node, '--check', str(STATIC / 'app.js')], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
