"""Three findings of the live verification (D-143, docs/live_findings_plan.md); no external services."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.agent.agent_loop import LOOP_STEP, TEAM_STEP
from app.tools.filesystem.server import create_server

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / 'app' / 'api' / 'static' / 'app.js'
RUN_TS = ROOT / 'client' / 'frontend' / 'src' / 'lib' / 'run.ts'


# ---- 1. protected files are not "missing" -----------------------------------------------

async def _listing(root):
    server = create_server(root)
    tool = next(t for t in await server.list_tools() if t.name == 'list_directory')
    return tool.description, await server.call_tool('list_directory', {'path': '.'})


async def test_the_listing_tool_says_protected_files_are_never_listed(tmp_path):
    (tmp_path / 'a.txt').write_text('a', encoding='utf-8')
    without = await _listing(tmp_path)
    (tmp_path / '.env').write_text('KEY=1', encoding='utf-8')
    with_secret = await _listing(tmp_path)

    words = ' '.join(without[0].split())
    assert 'never listed, whether or not they exist' in words
    assert 'do not say it is missing' in words and 'protected' in words
    # Neither the description nor the result tells whether the file is there (D-131).
    assert with_secret == without


# ---- 2 and 3. the web page ---------------------------------------------------------------

def _node(script):
    node = shutil.which('node')
    if not node:
        pytest.skip('node is not available on PATH')
    done = subprocess.run([node, '-e', script], capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _function(js, name):
    return re.search(r'^(?:async )?function ' + name + r'\(.*?^}', js, re.M | re.S)[0]


# Every element is one plain object; the source functions are the ones of app.js.
_PANEL = '''
const nodes = {};
const node = () => ({value: '', textContent: '', hidden: false, items: [],
  append(...x) { this.items.push(...x); }, replaceChildren(...x) { this.items = x; }, addEventListener() {}});
const $ = (id) => nodes[id] ||= node();
const el = node;
const state = {%s};
$('knowledge-sources-error').hidden = true;
let answer;
const api = () => new Promise((resolve, reject) => { answer = {resolve, reject}; });
const deleteKnowledgeSource = () => {};
%s
const shown = () => $('knowledge-sources-empty').hidden ? null : $('knowledge-sources-empty').textContent;
(async () => {
  const seen = {};
  const load = async (key, end) => {
    const done = loadKnowledgeSources();
    const opened = shown();
    renderKnowledgeSources();                       // the status answers first and renders the list
    seen[key + ' reading'] = opened === shown() ? opened : [opened, shown()];
    end();
    await done;
    seen[key] = [shown(), $('knowledge-sources-error').hidden, $('knowledge-sources-list').items.length];
  };
  await load('failed', () => answer.reject(Object.assign(new Error('down'), {status: 503})));
  await load('empty', () => answer.resolve({sources: [], total: 0}));
  await load('two', () => answer.resolve({sources: [{source: 'a.md', chunks: 1}, {source: 'b.md', chunks: 2}]}));
  $('knowledge-filter').value = 'zzz';
  renderKnowledgeSources();
  seen.filtered = shown();
  console.log(JSON.stringify(seen));
})();
'''


def test_the_knowledge_panel_does_not_call_an_unread_list_empty():
    js = APP_JS.read_text(encoding='utf-8')
    first = re.search(r'knowledgeSources: [^,]+,', js)[0]
    seen = _node(_PANEL % (first, _function(js, 'loadKnowledgeSources') + _function(js, 'renderKnowledgeSources')))
    reading = '正在读取来源…'
    assert seen == {
        'failed reading': reading, 'failed': [None, False, 0],
        'empty reading': reading, 'empty': ['知识库里还没有来源。', True, 0],      # also after a failure
        'two reading': '知识库里还没有来源。', 'two': [None, True, 2],            # the last known answer stays
        'filtered': '没有匹配的来源。'}


def test_the_fixed_step_names_are_shown_in_chinese():
    js, ts = (path.read_text(encoding='utf-8') for path in (APP_JS, RUN_TS))
    tables = [re.search(r'const STEP_TITLES = (new Map\(.*?^\]\))', source, re.M | re.S)[1] for source in (js, ts)]
    web, client = (_node(f'console.log(JSON.stringify(Object.fromEntries({table})))') for table in tables)
    assert set(web) == {LOOP_STEP, TEAM_STEP}                        # a changed step name must be added here
    assert all(re.search('[\u4e00-\u9fff]', title) for title in web.values())
    assert client == web
    assert 'this.item(STEP_TITLES.get(title) || title, ids[n])' in js     # other step names stay as they are
