"""Knowledge base builds skip secret files and closed folders (D-133): real splitter, fake store."""

import os
from pathlib import Path
import subprocess

from langchain_core.documents import Document
from loguru import logger
import pytest

from app.config import config
from app.knowledge.__main__ import build_parser, run
from app.services import vector_index_service as index_module
from app.services.document_splitter_service import DocumentSplitterService
from app.services.knowledge_builder import KnowledgeBuilder, KnowledgeError
from app.services.vector_index_service import VectorIndexService
from app.services.workspace import WorkspacePolicy

SECRETS = ('.aws/sso/cache/token.json', '.docker/config.json', '.env.local.json', '.env.txt',
           '.kube/readme.md', '.ssh/notes.txt', 'credentials.json', 'sub/Credentials.JSON')
MARK = 'PRIVATE-CONTENT'


class Store:
    def __init__(self, sources=()):
        self.docs = {source: 3 for source in sources}
        self.texts, self.deleted, self.touched = [], [], 0

    def replace_source(self, source: str, documents: list[Document]) -> int:
        self.touched += 1
        self.docs[source] = len(documents)
        self.texts += [document.page_content for document in documents]
        return len(documents)

    def source_counts(self):
        self.touched += 1
        return dict(self.docs)

    def list_sources(self):
        self.touched += 1
        return set(self.docs)

    def delete_by_source(self, source: str) -> int:
        self.deleted.append(source)
        return self.docs.pop(source, 0)

    def close(self):
        pass


@pytest.fixture
def root(tmp_path):
    root = tmp_path / 'docs'
    for name in SECRETS:
        write(root / name, f'{{"k": "{MARK}"}}' if name.lower().endswith('json') else MARK)
    write(root / 'a.md', '# 标题\n\n正文。')
    write(root / 'sub' / 'b.txt', '第二篇。')
    return root.resolve()


@pytest.fixture
def closed(root, monkeypatch):
    """A user-closed folder and the project's data directory, both inside the indexed folder."""
    write(root / 'private' / 'diary.md', MARK)
    write(root / 'private' / 'credentials.json', f'{{"k": "{MARK}"}}')
    write(root / 'project' / 'data' / 'conversations' / 'turn.json', f'{{"k": "{MARK}"}}')
    monkeypatch.setattr(config, 'workspace_deny_dirs', str(root / 'private'))
    monkeypatch.setattr('app.config.PROJECT_ROOT', root / 'project')
    return root


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def junction(link: Path, target: Path) -> None:
    if os.name != 'nt':
        link.symlink_to(target, target_is_directory=True)
        return
    if subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)], capture_output=True).returncode:
        pytest.skip('cannot create a junction here')


def make_service(store):
    return VectorIndexService(splitter=DocumentSplitterService(), store_manager=store)


def command(root, *flags, store):
    lines = []
    code = run(build_parser().parse_args([str(root), *flags]), service=make_service(store), out=lines.append)
    return code, '\n'.join(lines)


def build(root, how, store):
    if how == 'command':
        assert command(root, '--confirm', store=store)[0] == 0
    elif how == 'web':
        builder = KnowledgeBuilder(index_service=make_service(store), policy=WorkspacePolicy.from_config())
        assert builder.execute(builder.start_build(builder.preview(root)['preview_id']))['phase'] == 'completed'
    else:
        assert make_service(store).index_directory(str(root)).success


def names(root, store):
    return sorted(Path(source).relative_to(root).as_posix() for source in store.docs)


@pytest.mark.parametrize('how', ['command', 'web', 'index_directory'])
def test_every_build_skips_secret_files(root, how):
    store = Store()
    build(root, how, store)
    assert names(root, store) == ['a.md', 'sub/b.txt']
    assert not any(MARK in text for text in store.texts)


@pytest.mark.parametrize('how', ['command', 'web', 'index_directory'])
def test_every_build_skips_closed_folders_and_project_data(closed, how):
    store = Store()
    build(closed, how, store)
    assert names(closed, store) == ['a.md', 'sub/b.txt']


def test_a_folder_inside_a_secret_directory_is_skipped_whole(root):
    store = Store()
    code, text = command(root / '.ssh', '--confirm', store=store)
    assert code == 0 and store.docs == {}
    assert '按密钥名单跳过了 1 个文件' in text and 'notes.txt' in text and '没有找到可以建库的文件' in text


@pytest.mark.parametrize('target', ['.ssh', 'private'])
def test_links_into_secret_or_closed_folders_are_skipped(closed, target):
    junction(closed / 'plain', closed / target)
    store = Store()
    build(closed, 'command', store)
    assert names(closed, store) == ['a.md', 'sub/b.txt']


@pytest.mark.parametrize('name', ['credentials.json', '.ssh/notes.txt', 'private/diary.md',
                                  'project/data/conversations/turn.json'])
def test_a_single_blocked_file_is_refused_before_it_is_read(closed, name, monkeypatch):
    store = Store()
    monkeypatch.setattr(Path, 'read_text', lambda *a, **k: pytest.fail('the file was read'))
    for call in (make_service(store).index_single_file, make_service(store).count_chunks,
                 make_service(store).count_chunks_with_notes):
        with pytest.raises(Exception) as info:
            call(closed / name)
        assert '不能入库' in str(info.value) and MARK not in str(info.value)
    assert store.touched == 0


def test_a_folder_swapped_for_a_link_after_the_preview_is_refused(root):
    write(root / 'zeta' / 'notes.txt', '普通笔记')
    store = Store()
    builder = KnowledgeBuilder(index_service=make_service(store))
    preview = builder.preview(root)
    (root / 'zeta' / 'notes.txt').unlink()
    (root / 'zeta').rmdir()
    junction(root / 'zeta', root / '.ssh')
    result = builder.execute(builder.start_build(preview['preview_id']))
    assert result['failed'] == 1 and result['done'] == 2
    assert result['failures'] == [{'path': 'zeta/notes.txt',
                                   'reason': '读取或切块失败：这个文件在密钥名单里，不能入库。'}]
    assert names(root, store) == ['a.md', 'sub/b.txt']


@pytest.mark.parametrize('flags', [(), ('--confirm',)])
def test_the_command_reports_counts_and_names_without_content(closed, flags):
    logs = []
    sink = logger.add(lambda message: logs.append(str(message)))
    try:
        code, text = command(closed, *flags, store=Store())
    finally:
        logger.remove(sink)
    assert code == 0
    line = next(line for line in text.splitlines() if '按密钥名单跳过了' in line)
    assert '跳过了 8 个文件' in line and all(name in line for name in SECRETS)
    assert '跳过了 3 个在禁止读写的目录里的文件' in text
    assert 'diary.md' not in text and 'turn.json' not in text and 'private' not in text
    assert '--prune' in text                      # how to find chunks an older build stored
    assert MARK not in text and not any(MARK in entry or 'credentials' in entry for entry in logs)


def test_the_command_shows_at_most_twenty_names(tmp_path):
    for number in range(23):
        write(tmp_path / f'd{number:02}' / 'credentials.json', '{}')
    _, text = command(tmp_path, store=Store())
    line = next(line for line in text.splitlines() if '按密钥名单跳过了' in line)
    assert '23 个文件' in line and line.count('credentials.json') == 20 and '等 23 个' in line


def test_nothing_is_reported_when_nothing_is_skipped(tmp_path):
    write(tmp_path / 'a.md', '正文')
    write(tmp_path / 'id_rsa', MARK)               # not a knowledge file anyway
    write(tmp_path / '.git' / 'credentials.json', '{}')
    write(tmp_path / 'old' / 'credentials.json', '{}')
    _, text = command(tmp_path, '--exclude', 'old', store=Store())
    assert '跳过了' not in text and '按相对路径排除了 0 个文件' in text


def test_the_preview_counts_both_kinds_and_what_is_already_stored(closed):
    old = [(closed / name).as_posix() for name in ('credentials.json', 'private/diary.md', 'a.md')]
    store = Store([*old, '/elsewhere/.ssh/x.md'])
    builder = KnowledgeBuilder(index_service=make_service(store), policy=WorkspacePolicy.from_config())
    preview = builder.preview(closed)
    assert preview['file_count'] == 2
    assert preview['secret_skipped'] == sorted(SECRETS) and preview['secret_skipped_count'] == 8
    assert preview['closed_skipped_count'] == 3
    assert preview['blocked_existing_count'] == 2 and preview['prune_count'] == 0
    assert MARK not in str(preview) and 'diary' not in str(preview)


def test_the_builders_own_policy_decides_what_is_closed(root):
    write(root / 'other' / 'x.md', '正文')
    builder = KnowledgeBuilder(index_service=make_service(Store()), policy=WorkspacePolicy(deny=(root / 'other',)))
    preview = builder.preview(root)
    assert preview['closed_skipped_count'] == 1 and preview['file_count'] == 2


def test_prune_removes_what_an_older_build_stored(closed):
    old = {(closed / name).as_posix() for name in ('credentials.json', '.ssh/notes.txt', 'private/diary.md')}
    store = Store([*old, '/elsewhere/credentials.json'])
    _, text = command(closed, '--prune', store=store)
    assert '将清理：credentials.json' in text and store.deleted == []
    command(closed, '--confirm', '--prune', store=store)
    assert set(store.deleted) == old and '/elsewhere/credentials.json' in store.docs


def test_the_source_list_marks_blocked_sources(closed):
    inside = (closed / 'private' / 'diary.md').as_posix()
    store = Store(['/x/.ssh/n.md', '/x/a.md', inside])
    items = KnowledgeBuilder(index_service=make_service(store)).sources()['sources']
    assert {item['source']: item.get('blocked') for item in items} == {
        '/x/.ssh/n.md': 'secret', '/x/a.md': None, inside: 'closed'}
    assert all('blocked' not in item for item in items if item['source'] == '/x/a.md')


@pytest.mark.parametrize('folder', ['private', 'project/data', 'project/data/conversations'])
def test_a_closed_root_is_refused(closed, folder):
    store = Store()
    code, text = command(closed / folder, '--confirm', '--prune', store=store)
    assert code == 2 and '禁止读写' in text and store.touched == 0
    with pytest.raises(KnowledgeError) as info:
        KnowledgeBuilder(index_service=make_service(store), policy=WorkspacePolicy.from_config()).preview(
            closed / folder)
    assert info.value.code == 'closed'


def test_the_shared_secret_list_is_the_one_in_use(root, monkeypatch):
    monkeypatch.setattr(index_module, 'is_secret_path', lambda parts: parts[-1] == 'a.md')
    found = [path.relative_to(root).as_posix() for path in VectorIndexService.supported_files(root)]
    assert 'a.md' not in found and 'credentials.json' in found


def test_is_closed_covers_both_kinds_and_only_their_contents(tmp_path):
    policy = WorkspacePolicy(deny=(tmp_path / 'a',), protected=(tmp_path / 'b',))
    assert policy.is_closed(tmp_path / 'a') and policy.is_closed(tmp_path / 'b' / 'c' / 'd.md')
    assert policy.is_closed(tmp_path / 'x', tmp_path / 'a' / 'y')
    assert not policy.is_closed(tmp_path / 'ab') and not policy.is_closed(tmp_path)
