'use strict';
// Aletheia web page (D-047; editorial restyle D-049). Talks only to this server's /api. Every
// model, tool or user text is put on the page as text nodes, never parsed as HTML.

const TOKEN_KEY = 'aletheia-token';
const RUN_KEY = 'aletheia-runs';          // session id -> run id still being followed
const OPTIONS_KEY = 'aletheia-options';   // this tab's choice of mode, runner, writes and memory
const PLACES_KEY = 'aletheia-workspaces';  // session id -> {path, confirmed}: its working directory (D-074)
const RECENT_KEY = 'aletheia-recent-dirs'; // directories used in this tab, newest first
const NOTIFY_KEY = 'aletheia-notify';      // whether this tab sends browser notifications (D-108)
const MAX_ATTACHMENTS = 5;
const MAX_ATTACHMENT_CHARS = 1000000;
const MAX_ATTACHMENT_FILE_BYTES = 20 * 1024 * 1024;
const EXTRACTED_ATTACHMENT_RE = /\.(pdf|docx|html|htm)$/i;
const SVG_NS = 'http://www.w3.org/2000/svg';   // a namespace name, not a resource that is loaded
const TAG = {completed: ['done', '已完成'], blocked: ['ask', '等待你回答'], failed: ['fail', '未完成'],
             cancelled: ['', '已停止'], running: ['run', '进行中']};
const OUTCOME = {succeeded: ['done', 'i-check', '完成'], failed: ['fail', 'i-x', '失败'],
                 timeout: ['fail', 'i-clock', '超时'], blocked: ['ask', 'i-question', '需要你回答']};
// The fixed step names of app/agent/agent_loop.py (LOOP_STEP, TEAM_STEP), as shown (D-143).
const STEP_TITLES = new Map([
  ['Deliver the active goal in one agent loop.', '在一个循环里完成任务'],
  ['Deliver the active goal as one team task: the Team Lead delegates and verifies the work.',
   '团队协作完成任务，由负责人分派和核对'],
]);
// What a side-effect tool call is about to do, for the approval card (D-061).
const APPROVAL_ACTIONS = {write_file: '写入文件', edit_file: '修改文件', run_python: '运行 Python 代码', run_tests: '运行测试'};
const APPROVAL_RESULTS = {allow: '已允许', allow_all: '已允许（本次运行都允许）', deny: '已拒绝',
                          timeout: '没有及时回答，已拒绝'};
// Fixed run notification copy (D-108); never include model output or session data.
const RUN_NOTICES = {
  completed: ['任务完成', '（完成）'],
  blocked: ['任务停下来等你回答一个问题', '（等你回答）'],
  failed: ['任务失败', '（失败）'],
  approval_required: ['有一步操作等你确认', '（等你确认）'],
};

function approvalText(event) {
  const args = event.args_summary || {};
  const action = APPROVAL_ACTIONS[event.tool] || `调用 ${event.tool}`;
  const details = [];
  if (typeof args.path === 'string') details.push(args.path);
  const size = args.content?.chars;
  if (typeof size === 'number') details.push(`${size.toLocaleString('zh-CN')} 字符`);
  return details.length ? `${action}：${details.join('，')}` : action;
}

// Preview text stays in text nodes, including code, paths and command-line arguments.
function approvalPreviewText(parent, text, chars, omittedChars = 0) {
  const points = Array.from(text);
  const shortened = points.slice(0, 800).join('');
  let lines = 0, cut = shortened.length;
  for (const match of shortened.matchAll(/\r\n|\r|\n/g)) {
    if (++lines === 12) { cut = match.index; break; }
  }
  const collapsed = shortened.slice(0, cut);
  const box = el('pre', 'approval-preview', collapsed);
  parent.append(box);
  if (collapsed === text && !omittedChars) return;
  const count = (n) => (typeof n === 'number' ? n : 0).toLocaleString('zh-CN');
  const label = '展开全部（共 ' + count(chars) + ' 字符）';
  const toggle = el('button', 'link-btn approval-toggle', label);
  toggle.type = 'button';
  toggle.setAttribute('aria-expanded', 'false');
  let expanded = false;
  toggle.addEventListener('click', () => {
    expanded = !expanded;
    box.textContent = expanded ? text + (omittedChars ? '\n还有 ' + count(omittedChars) + ' 字符未显示' : '') : collapsed;
    box.classList.toggle('expanded', expanded);
    toggle.textContent = expanded ? '收起' : label;
    toggle.setAttribute('aria-expanded', String(expanded));
  });
  parent.append(toggle);
}

function appendApprovalPreview(card, event) {
  const preview = event.args_preview;
  if (!preview || typeof preview !== 'object') return;
  const section = el('div', 'approval-details');
  const show = (label, value) => {
    section.append(el('div', 'approval-label', label));
    if (value && typeof value.text === 'string') {
      approvalPreviewText(section, value.text, value.chars, value.omitted_chars);
    } else {
      const text = typeof value === 'string' ? value : JSON.stringify(value);
      approvalPreviewText(section, text ?? '', Array.from(text ?? '').length);
    }
  };
  if (Object.hasOwn(preview, 'path')) show('路径', preview.path);
  if (event.tool === 'write_file') {
    if (Object.hasOwn(preview, 'overwrite')) show('覆盖已有文件', preview.overwrite === true ? '是' : '否');
    if (Object.hasOwn(preview, 'content')) show('写入内容', preview.content);
  } else if (event.tool === 'edit_file') {   // D-087
    if (Object.hasOwn(preview, 'old')) show('替换前', preview.old);
    if (Object.hasOwn(preview, 'new')) show('替换后', preview.new);
    if (Object.hasOwn(preview, 'replace_all')) show('全部替换', preview.replace_all === true ? '是' : '否');
  } else if (event.tool === 'run_python') {
    if (Object.hasOwn(preview, 'args')) {
      const args = preview.args;
      show('参数', Array.isArray(args?.items) ? args.items : args);
      if (args?.omitted_items || args?.omitted_chars) {
        section.append(el('div', 'muted', '参数预览省略 ' + (args.omitted_items || 0) + ' 项、' + (args.omitted_chars || 0) + ' 字符'));
      }
    }
  } else if (event.tool !== 'run_tests') {
    for (const [key, value] of Object.entries(preview)) if (key !== 'path') show(key, value);
  }
  if (section.childNodes.length) card.append(section);
}

const EXAMPLES = [
  '读取 README.md，用三句话概括这个项目是做什么的',
  '解释 app/agent/runtime.py 里一个任务是怎样被规划和执行的',
  '写一个 Python 函数，判断字符串是否为回文，并给出三个例子',
  '帮我翻译一句话（它会先问你是哪一句）',
];

const $ = (id) => document.getElementById(id);
const state = {token: '', session: null, sessions: [], turns: [], waiting: null, run: null,
               search: null,                  // D-109: {query, results, truncated} when showing search results
               caps: null, options: null,    // caps: health.options; options: what the next run asks for
               place: null, attachments: [], // place: chosen working directory; attachments: uploaded files
               instructionsOn: false, instructions: null,            // D-096: project instructions
               personasOn: false, persona: null, personaList: [],   // docs/persona_plan.md
               commands: [], menuIndex: 0,                           // docs/personal_commands_plan.md
               schedules: [],                                       // D-139: scheduled tasks and how they ended
               knowledgeOn: false, knowledgeWrites: false,          // D-110: knowledge management
               knowledgeSources: null,                              // null: not read yet
               knowledgeTruncated: false, knowledgeTotal: 0,
               knowledgePreview: null, knowledgePoll: null};

// ---- small helpers --------------------------------------------------------------------

function storage() { try { return window.sessionStorage; } catch (e) { return null; } }
function saved(key, fallback) {
  try { const v = storage()?.getItem(key); return v === null || v === undefined ? fallback : JSON.parse(v); }
  catch (e) { return fallback; }
}
function save(key, value) { try { storage()?.setItem(key, JSON.stringify(value)); } catch (e) { /* unavailable */ } }

function newId(prefix) {
  if (window.crypto && crypto.randomUUID) return prefix + crypto.randomUUID();
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return prefix + Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}
function icon(name) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  const use = document.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', '#' + name);
  svg.append(use);
  return svg;
}
function tag(status) {
  const [tone, text] = TAG[status] || ['', status];
  return el('span', 'tag ' + tone, text);
}

function timeText(iso, withDate = true) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return '';
  return d.toLocaleString('zh-CN', withDate ? {month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit'}
                                             : {hour: '2-digit', minute: '2-digit'});
}
function dayGroup(iso) {
  const d = new Date(iso), now = new Date();
  const start = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const days = Math.round((start(now) - start(d)) / 86400000);
  return days <= 0 ? '今天' : days === 1 ? '昨天' : days < 7 ? '最近 7 天' : '更早';
}
function firstLine(text, max = 60) { return String(text || '').split('\n')[0].slice(0, max); }
function narrow() { return window.matchMedia('(max-width: 860px)').matches; }

let toastTimer = null;
function toast(text) {
  clearTimeout(toastTimer);
  $('toast').textContent = text || '';
  $('toast').hidden = !text;
  if (text) toastTimer = setTimeout(() => { $('toast').hidden = true; }, 7000);
}

// ---- run notifications (D-108) --------------------------------------------------------

const BASE_TITLE = document.title || 'Aletheia';
const NOTIFY_TITLE = '任务完成、等你回答、失败或等你确认时通知（只在页面不在前台时）';
const NOTIFY_UNAVAILABLE = '这个地址不能用浏览器通知，可以用 127.0.0.1 打开；页面不在前台时标签页标题仍会提示';
let activeNotice = null;

function notifyAvailable() {
  return typeof Notification !== 'undefined' && Boolean(window.isSecureContext);
}

function notifyEnabled() {
  return notifyAvailable() && saved(NOTIFY_KEY, false) === true && Notification.permission === 'granted';
}

function renderNotifyButton() {
  const button = $('toggle-notify');
  if (!button) return;
  const available = notifyAvailable();
  const on = notifyEnabled();
  button.disabled = !available;
  button.classList.toggle('on', on);
  button.setAttribute('aria-pressed', String(on));
  button.title = available ? NOTIFY_TITLE : NOTIFY_UNAVAILABLE;
}

function closeActiveNotice() {
  if (!activeNotice) return;
  try { activeNotice.close(); } catch (e) { /* ignore */ }
  activeNotice = null;
}

function notifyRun(kind, runId) {
  const entry = RUN_NOTICES[kind];
  if (!entry || document.visibilityState === 'visible') return;
  const [body, prefix] = entry;
  document.title = prefix + BASE_TITLE;
  if (!notifyEnabled()) return;
  try {
    const notice = new Notification('Aletheia', {body, tag: 'aletheia-run-' + (runId || '')});
    notice.onclick = () => { window.focus(); notice.close(); };
    activeNotice = notice;
  } catch (e) { /* some browsers disallow page-level Notification */ }
}

async function toggleNotify() {
  if (!notifyAvailable()) return;
  if (notifyEnabled()) {
    save(NOTIFY_KEY, false);
    renderNotifyButton();
    return;
  }
  let permission = Notification.permission;
  if (permission === 'default') {
    try { permission = await Notification.requestPermission(); } catch (e) { permission = 'denied'; }
  }
  if (permission === 'granted') {
    save(NOTIFY_KEY, true);
  } else {
    save(NOTIFY_KEY, false);
    if (permission === 'denied') toast('浏览器拒绝了通知，可以在浏览器的网站设置里重新允许。');
  }
  renderNotifyButton();
}

// ---- API ------------------------------------------------------------------------------

class ApiError extends Error {
  constructor(status, code, message) { super(message); this.status = status; this.code = code; }
}

async function api(path, options = {}) {
  const headers = {...(options.headers || {})};
  if (state.token) headers.Authorization = 'Bearer ' + state.token;
  if (options.body !== undefined) headers['Content-Type'] = 'application/json';
  let response;
  try {
    response = await fetch(path, {...options, headers,
                                  body: options.body === undefined ? undefined : JSON.stringify(options.body)});
  } catch (e) {
    throw new ApiError(0, 'network', '连不上服务，请确认后端还在运行。');
  }
  if (response.status === 401) {
    showLogin(state.token ? '令牌不对或已失效，请重新输入。' : '');
    throw new ApiError(401, 'unauthorized', '需要访问令牌。');
  }
  if (options.stream) return response;
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiError(response.status, data.code || 'http_error', data.message || '请求失败。');
  return data;
}

// ---- reply formatting (text nodes only) -----------------------------------------------

const INLINE = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|\[([^\]\n]+)\]\((\S+?)\)|(?<![\w*])\*([^*\s][^*\n]*?)\*(?![\w*])/g;
const INLINE_CITE = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|\[([^\]\n]+)\]\((\S+?)\)|(?<![\w*])\*([^*\s][^*\n]*?)\*(?![\w*])|\[ref:(\d+(?:\s*,\s*\d+)*)\]/g;

function inline(text, citeCtx = null) {
  const frag = document.createDocumentFragment();
  let last = 0;
  const pattern = citeCtx ? INLINE_CITE : INLINE;
  for (const m of text.matchAll(pattern)) {
    if (m.index > last) frag.append(text.slice(last, m.index));
    if (m[1]) frag.append(el('code', '', m[1].slice(1, -1)));
    else if (m[2]) frag.append(el('strong', '', m[2].slice(2, -2)));
    else if (m[5]) frag.append(el('em', '', m[5]));
    else if (m[6]) {
      const refs = m[6].split(',').map((s) => Number.parseInt(s.trim(), 10)).filter((n) => !Number.isNaN(n));
      for (const n of refs) {
        const valid = citeCtx.byRef.has(n);
        const btn = el('button', 'cite-btn' + (valid ? '' : ' invalid'), `[ref:${n}]`);
        btn.type = 'button';
        btn.setAttribute('aria-expanded', 'false');
        btn.title = valid ? '点击查看来源片段' : '这个编号不在本次检索结果里';
        btn.addEventListener('click', () => citeCtx.toggle(n, btn));
        frag.append(btn);
      }
    } else if (/^https?:\/\/[^\s<>"']+$/i.test(m[4])) {
      const a = el('a', '', m[3]);
      a.href = m[4];
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      frag.append(a);
    } else frag.append(m[0]);
    last = m.index + m[0].length;
  }
  if (last < text.length) frag.append(text.slice(last));
  return frag;
}

function buildCitationCard(ref, entry, onClose) {
  const card = el('div', 'cite-card' + (entry ? '' : ' invalid'));
  const head = el('div', 'cite-card-head');
  const title = el('span', 'cite-card-title');
  if (entry) {
    const name = entry.file_name || entry.source || '';
    const heading = entry.heading_path || '';
    const loc = name && heading ? `${name} > ${heading}` : (name || heading);
    let lines = '';
    if (typeof entry.start_line === 'number' && typeof entry.end_line === 'number') {
      lines = `（第 ${entry.start_line}～${entry.end_line} 行）`;
    } else if (typeof entry.start_line === 'number') {
      lines = `（第 ${entry.start_line} 行）`;
    }
    title.textContent = `[ref:${ref}] ${loc}${lines}`.trim();
  } else {
    title.textContent = `[ref:${ref}]`;
  }
  const close = el('button', 'mini-btn', '关闭');
  close.type = 'button';
  close.addEventListener('click', onClose);
  head.append(title, close);
  card.append(head);
  if (entry) {
    if (entry.snippet) card.append(el('pre', 'cite-snippet', entry.snippet));
    card.append(el('p', 'cite-disclaimer', '只核对了编号存在，没有核对内容是否支持这句话'));
  } else {
    card.append(el('p', 'cite-invalid-msg', '这个编号不在本次检索结果里'));
  }
  return card;
}

function copyButton(getText, label = '复制') {
  const button = el('button', 'mini-btn');
  button.type = 'button';
  button.append(icon('i-copy'), document.createTextNode(label));
  button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(getText());
      button.lastChild.textContent = '已复制';
      setTimeout(() => { button.lastChild.textContent = label; }, 1500);
    } catch (e) { toast('无法写入剪贴板。'); }
  });
  return button;
}

function codeBlock(code, label) {
  const block = el('div', 'codeblock');
  const head = el('div', 'codeblock-head');
  head.append(el('span', '', label || 'code'), copyButton(() => code));
  const pre = el('pre');
  pre.append(el('code', '', code));
  block.append(head, pre);
  return block;
}

// SVG from the model is shown only through <img>: an image document runs no scripts and loads
// nothing external, so markup in it cannot reach this page. It is never parsed into this page;
// a malformed one fails to load and the figure falls back to the code. <img> needs the
// namespace, so a missing one is added.
const SVG_LIMIT = 500000;
function svgSource(code) {
  const start = code.search(/<svg[\s>]/i), end = code.toLowerCase().lastIndexOf('</svg>');
  if (start < 0 || end < start || code.length > SVG_LIMIT) return null;
  const svg = code.slice(start, end + 6);
  return /^<svg[^>]*\sxmlns\s*=/i.test(svg) ? svg : svg.replace(/^<svg/i, `<svg xmlns="${SVG_NS}"`);
}

function svgFigure(code) {
  const svg = svgSource(code);
  if (!svg) return codeBlock(code, 'svg');
  const figure = el('figure', 'svg-figure');
  const frame = el('div', 'svg-frame');
  const img = document.createElement('img');
  img.alt = 'SVG 图片';
  img.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
  frame.append(img);
  const bar = el('figcaption', 'svg-bar');
  const toggle = el('button', 'mini-btn', '查看代码');
  toggle.type = 'button';
  const source = codeBlock(svg, 'svg');
  source.hidden = true;
  toggle.addEventListener('click', () => {
    source.hidden = !source.hidden;
    toggle.textContent = source.hidden ? '查看代码' : '收起代码';
  });
  const download = el('button', 'mini-btn', '下载');
  download.type = 'button';
  download.addEventListener('click', () => {
    const url = URL.createObjectURL(new Blob([svg], { type: 'image/svg+xml' }));
    const a = document.createElement('a');
    a.href = url; a.download = 'aletheia.svg';
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  bar.append(el('span', '', 'SVG 图片'), toggle, copyButton(() => svg, '复制代码'), download);
  figure.append(frame, bar, source);
  img.addEventListener('error', () => {
    // not a valid SVG: show what the model wrote, as code
    const fallback = el('div');
    fallback.append(el('p', 'muted', '这段 SVG 无法显示成图片，下面是原始代码。'), codeBlock(code, 'svg'));
    figure.replaceWith(fallback);
  });
  return figure;
}

function renderMarkdown(text, citeCtx = null) {
  const root = el('div', 'md');
  const lines = String(text || '').replace(/\r\n/g, '\n').split('\n');
  let i = 0, para = [], list = null;
  const flush = () => {
    if (para.length) { const p = el('p'); p.append(inline(para.join('\n'), citeCtx)); root.append(p); para = []; }
    list = null;
  };
  while (i < lines.length) {
    const line = lines[i];
    const fence = line.match(/^\s*```\s*([\w+-]*)\s*$/);
    if (fence) {
      flush();
      const body = [];
      i += 1;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) { body.push(lines[i]); i += 1; }
      i += 1;
      const code = body.join('\n');
      const lang = fence[1].toLowerCase();
      const looksSvg = /^\s*(<\?xml[^>]*>\s*)?(<!--[\s\S]*?-->\s*)*<svg[\s>]/i.test(code);
      root.append(looksSvg && ['', 'svg', 'xml', 'html'].includes(lang) ? svgFigure(code) : codeBlock(code, fence[1]));
      continue;
    }
    if (/^\s*(<\?xml[^>]*>\s*)?<svg[\s>]/i.test(line)) {
      // a bare SVG outside a code fence: take everything up to the closing tag
      const body = [];
      let j = i;
      while (j < lines.length) { body.push(lines[j]); if (/<\/svg>/i.test(lines[j])) break; j += 1; }
      if (j < lines.length) {
        flush();
        root.append(svgFigure(body.join('\n')));
        i = j + 1;
        continue;
      }
    }
    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    const bullet = line.match(/^\s*[-*+]\s+(.+)$/);
    const number = line.match(/^\s*\d+[.)]\s+(.+)$/);
    const quote = line.match(/^>\s?(.*)$/);
    if (heading) {
      flush();
      const h = el('h' + Math.min(5, heading[1].length + 2));
      h.append(inline(heading[2], citeCtx));
      root.append(h);
    } else if (bullet || number) {
      if (para.length) flush();
      const kind = bullet ? 'ul' : 'ol';
      if (!list || list.tagName.toLowerCase() !== kind) { list = el(kind); root.append(list); }
      const li = el('li');
      li.append(inline((bullet || number)[1], citeCtx));
      list.append(li);
    } else if (quote) {
      flush();
      const q = el('blockquote');
      q.append(inline(quote[1], citeCtx));
      root.append(q);
    } else if (!line.trim()) {
      flush();
    } else {
      list = null;
      para.push(line);
    }
    i += 1;
  }
  flush();
  return root;
}

// ---- sign-in --------------------------------------------------------------------------

function showLogin(message) {
  state.token = '';
  try { storage()?.removeItem(TOKEN_KEY); } catch (e) { /* ignore */ }
  $('app').hidden = true;
  $('login').hidden = false;
  $('login-error').textContent = message || '';
  $('login-error').hidden = !message;
  $('login-token').focus();
}

$('login-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  state.token = $('login-token').value.trim();
  $('login-token').value = '';
  try {
    await start();
    save(TOKEN_KEY, state.token);
  } catch (e) {
    if (e.status !== 401) showLogin(e.message);
  }
});

// ---- status ---------------------------------------------------------------------------

const COMPRESSION_LABELS = {on: '开启', off: '关闭', unavailable: '不可用'};

async function refreshHealth() {
  const health = await api('/api/health');
  $('status-write').textContent = health.write_enabled ? '开启' : '关闭';
  $('dot-write').className = 'dot' + (health.write_enabled ? ' warn' : '');
  $('status-memory').textContent = health.longterm_memory ? '可用' : '未开启';
  $('dot-memory').className = 'dot' + (health.longterm_memory ? ' on' : '');
  const compression = health.history_compression || 'off';
  $('status-compression').textContent = COMPRESSION_LABELS[compression] || '关闭';
  $('dot-compression').className = 'dot' + (compression === 'on' ? ' on' : (compression === 'unavailable' ? ' warn' : ''));
  $('status-runs').textContent = String(health.active_runs);
  $('dot-runs').className = 'dot' + (health.active_runs ? ' busy' : '');
  state.schedules = Array.isArray(health.schedules) ? health.schedules : [];
  renderSchedules();
  $('toggle-memory').hidden = !health.longterm_memory;
  state.longtermMemory = Boolean(health.longterm_memory);
  state.knowledgeOn = Boolean(health.knowledge);
  $('toggle-knowledge').hidden = !state.knowledgeOn;
  state.personasOn = Boolean(health.personas);
  state.instructionsOn = Boolean(health.project_instructions);
  $('toggle-persona').hidden = !state.personasOn;
  $('toggle-commands').hidden = !state.personasOn;
  $('persona-option').hidden = !state.personasOn;
  applyCaps(health.options);
  return health;
}

// ---- per-run options (mode, writes, long-term memory) ------------------------------------

const MODE_NAMES = {single: '普通模式', team: '团队模式', auto: '自动选择'};

function applyCaps(caps) {
  // An older server without per-run options keeps the controls hidden.
  if (!caps || !Array.isArray(caps.modes)) { state.caps = null; $('run-options').hidden = true; $('mode-hint').hidden = true; return; }
  // A server from before D-065 offers no runner choice: never send one. Since D-076 the only runner is the loop.
  const runnerSupported = Array.isArray(caps.runners) && caps.runners.length > 0;
  const runners = runnerSupported ? caps.runners : ['loop'];
  caps = {...caps, runners, runner_supported: runnerSupported,
          default_runner: runners.includes(caps.default_runner) ? caps.default_runner : runners[0]};
  const first = !state.caps;
  state.caps = caps;
  if (first) {
    const kept = saved(OPTIONS_KEY, {}) || {};
    state.options = {
      mode: caps.modes.includes(kept.mode) ? kept.mode : caps.default_mode,
      runner: caps.runners.includes(kept.runner) ? kept.runner : caps.default_runner,
      write: caps.write_available ? (typeof kept.write === 'boolean' ? kept.write : Boolean(caps.write_default)) : false,
      memory: caps.memory_available ? (typeof kept.memory === 'boolean' ? kept.memory : Boolean(caps.memory_default)) : false,
    };
  }
  if (!caps.runners.includes(state.options.runner)) state.options.runner = caps.default_runner;
  for (const option of $('opt-mode').options) {
    option.disabled = !caps.modes.includes(option.value);
    option.textContent = MODE_NAMES[option.value] + (option.disabled ? '（未开启）' : '');
  }
  $('run-options').hidden = false;
  $('opt-dir').hidden = !caps.workspace_available;
  $('attach-btn').hidden = false;
  renderOptions();
}

// D-144: shown before a team writes code that nobody can run; '' when there is nothing to say. An older
// server does not say whether it has the sandbox.
function modeHint(caps, opts) {
  return opts.mode === 'team' && opts.write && caps.sandbox_available === false
    ? '没有开沙箱，团队写的代码不会被运行' : '';
}

function renderOptions() {
  if (!state.caps) return;
  const caps = state.caps, opts = state.options, answering = Boolean(state.waiting);
  $('opt-mode').value = opts.mode;
  $('opt-runner').value = opts.runner;
  $('runner-option').hidden = caps.runners.length === 1;
  $('opt-runner').disabled = answering || opts.mode === 'team';
  $('runner-option').title = answering ? '回答问题时沿用原任务的设置'
    : opts.mode === 'team' ? '团队模式使用自己的执行方式'
    : '按计划：先列步骤再逐步执行；单一循环：模型边做边决定，调用更少';
  for (const [id, key, available, off] of [
    ['opt-write', 'write', caps.write_available, '启动服务时没有指定可写目录，写文件不可用'],
    ['opt-memory', 'memory', caps.memory_available, '服务没有配置长期记忆'],
  ]) {
    const button = $(id);
    button.setAttribute('aria-pressed', String(Boolean(opts[key])));
    button.disabled = answering || !available;
    button.title = answering ? '回答问题时沿用原任务的设置' : !available ? off
      : opts[key] ? '已开启，点一下关闭' : '已关闭，点一下开启';
  }
  renderPlace();
  $('attach-btn').disabled = answering || state.attachments.length >= MAX_ATTACHMENTS;
  $('attach-btn').title = answering ? '回答问题时不能附带文件' : '附加文本文件（也可以直接拖到输入框）';
  $('mode-hint').textContent = answering ? '' : modeHint(caps, opts);
  $('mode-hint').hidden = !$('mode-hint').textContent;
  $('opt-mode').disabled = answering;
  $('opt-persona').disabled = answering;
  $('persona-option').title = answering ? '回答问题时沿用原任务的人设' : '这个会话用的个性化人设';
  $('opt-mode').parentElement.title = answering ? '回答问题时沿用原任务的设置'
    : '普通：一个执行者按计划逐步完成；团队：负责人把任务委派给执行者；自动：每个新任务先判断用哪种';
}

function setOption(key, value) {
  state.options[key] = value;
  save(OPTIONS_KEY, state.options);
  renderOptions();
}

// ---- sessions -------------------------------------------------------------------------

async function loadSessions() {
  const {sessions} = await api('/api/sessions?limit=200');
  state.sessions = sessions;
  renderSessions();
  return sessions;
}

function renderSessions() {
  if (state.search !== null) { renderSearchResults(); return; }
  // Typing filters the loaded list by its last message; Enter searches every archived turn (D-109).
  const term = $('session-search').value.trim().toLowerCase();
  const list = $('session-list');
  list.replaceChildren();
  const shown = state.sessions.filter((s) => !term || (s.last_message || '').toLowerCase().includes(term));
  let group = null;
  for (const s of shown) {
    const name = dayGroup(s.updated_at);
    if (name !== group) { group = name; list.append(el('div', 'session-group', name)); }
    const button = el('button', 'session-item' + (s.session_id === state.session ? ' active' : ''));
    button.type = 'button';
    const meta = el('span', 'time', timeText(s.updated_at));
    if (typeof s.session_id === 'string' && s.session_id.startsWith('schedule-')) {
      const row = el('span', 'session-meta');
      row.append(el('span', 'tag schedule-tag', '定时'), meta);
      button.append(el('span', 'title', firstLine(s.last_message, 80) || '（空会话）'), row);
    } else {
      button.append(el('span', 'title', firstLine(s.last_message, 80) || '（空会话）'), meta);
    }
    button.addEventListener('click', () => openSession(s.session_id));
    list.append(button);
  }
  if (!shown.length) list.append(el('p', 'side-empty', term ? '没有匹配的会话。按回车搜索全部历史。' : '还没有会话。发一条消息，它就会出现在这里。'));
}

function renderSearchResults() {
  const list = $('session-list');
  list.replaceChildren();
  const found = state.search;
  if (!found || !found.results.length) {
    list.append(el('p', 'side-empty', '没有找到'));
  } else {
    for (const item of found.results) {
      const button = el('button', 'session-item search-result' + (item.session_id === state.session ? ' active' : ''));
      button.type = 'button';
      const meta = el('span', 'session-meta search-meta');
      meta.append(el('span', 'time', timeText(item.created_at)));
      if (item.persona_name) meta.append(el('span', 'tag', item.persona_name));
      if (item.status) meta.append(tag(item.status));
      button.append(meta, el('span', 'search-snippet', item.snippet || ''));
      button.addEventListener('click', () => openSearchResult(item.session_id, item.turn_id));
      list.append(button);
    }
  }
  if (found && found.truncated) {
    list.append(el('p', 'side-empty', '只搜了最近的一部分会话'));
  }
}

async function runSessionSearch() {
  const q = $('session-search').value.trim();
  if (!q) { clearSessionSearch(); return; }
  try {
    const data = await api('/api/search?q=' + encodeURIComponent(q) + '&limit=20');
    state.search = {query: q, results: Array.isArray(data.results) ? data.results : [], truncated: Boolean(data.truncated)};
    renderSearchResults();
  } catch (e) {
    if (e.status !== 401) toast(e.message);
  }
}

function clearSessionSearch() {
  $('session-search').value = '';
  state.search = null;
  renderSessions();
}

async function openSearchResult(sessionId, turnId) {
  await openSession(sessionId);
  if (!turnId) return;
  for (const node of $('conversation').querySelectorAll('.turn')) {
    if (node.dataset.turnId === turnId) {
      node.scrollIntoView({behavior: 'smooth', block: 'center'});
      node.classList.add('turn-highlight');
      setTimeout(() => node.classList.remove('turn-highlight'), 2000);
      break;
    }
  }
}

async function openSession(sessionId) {
  state.session = sessionId;
  state.run = null;
  state.place = (saved(PLACES_KEY, {}) || {})[sessionId] || null;
  clearAttachments();
  closePanels();
  toast('');
  renderSessions();
  await loadTurns();
  await loadPersonas().catch((e) => toast(e.message));
  checkInstructions().catch(() => {});
  const runId = saved(RUN_KEY, {})[sessionId];
  setBusy(false);
  if (runId) resumeFollowing(runId);
  $('input').focus();
}

function newSession() {
  state.session = newId('web-');
  state.run = null;
  state.turns = [];
  state.place = null;
  clearAttachments();
  renderOptions();
  closePanels();
  toast('');
  renderSessions();
  renderTurns();
  setBusy(false);
  loadPersonas().catch((e) => toast(e.message));
  checkInstructions().catch(() => {});
  $('input').focus();
}

// ---- personas (docs/persona_plan.md) ----------------------------------------------------

const PERSONA_OPTION_NAMES = {mode: '执行模式', write: '写文件', use_memory: '长期记忆', workspace: '工作目录'};
const SEPARATE_HINT = '前面的对话还在这个会话里；想完全分开，可以新建会话。';

function personaNotice(event) {
  const used = event.used || [], skipped = event.skipped || [];
  if (event.persona_id === 'default' && !event.chars && !used.length && !skipped.length) return '';
  let line = `人设：${event.name}（指令 ${event.chars || 0} 字）`;
  if (used.length) line += '，用了它的默认设置：' + used.map((k) => PERSONA_OPTION_NAMES[k] || k).join('、');
  if (skipped.length) line += '；这些默认设置这次用不了：' + skipped.map((k) => PERSONA_OPTION_NAMES[k] || k).join('、');
  return line;
}

async function loadPersonas() {
  if (!state.personasOn) return;
  const query = state.session ? '?session_id=' + encodeURIComponent(state.session) : '';
  const {personas, current} = await api('/api/personas' + query);
  state.personaList = personas;
  const chosen = personas.find((p) => p.persona_id === current && !p.problem)
    || personas.find((p) => p.persona_id === 'default');
  usePersona(chosen || null);
  await loadCommands();
}

function usePersona(view) {
  // The persona's defaults fill this page's choices; the user can still change them per message.
  state.persona = view;
  const opts = state.options, caps = state.caps, set = (view && view.options) || {};
  if (opts && caps) {
    if (set.mode && caps.modes.includes(set.mode)) opts.mode = set.mode;
    if (typeof set.write === 'boolean') opts.write = caps.write_available ? set.write : false;
    if (typeof set.use_memory === 'boolean') opts.memory = caps.memory_available ? set.use_memory : false;
  }
  renderPersonaSelect();
  renderOptions();
}

function renderPersonaSelect() {
  const select = $('opt-persona');
  select.replaceChildren();
  for (const p of state.personaList) {
    const option = el('option', '', p.problem ? `（${p.persona_id}，文件有问题）` : p.name);
    option.value = p.persona_id;
    option.disabled = Boolean(p.problem);
    select.append(option);
  }
  if (state.persona) select.value = state.persona.persona_id;
}

async function switchPersona(personaId) {
  if (!state.session) state.session = newId('web-');
  const view = await api(`/api/sessions/${encodeURIComponent(state.session)}/persona`,
                         {method: 'PUT', body: {persona_id: personaId}});
  await loadPersonas();
  toast(`已切换到「${view.name}」，下个任务起生效。` + (state.waiting ? '等待回答的任务仍用原来的人设。' : '')
        + (state.turns.length ? SEPARATE_HINT : ''));
}

async function createPersona(name) {
  const view = await api('/api/personas', {method: 'POST', body: {name}});
  await switchPersona(view.persona_id);
  return view;
}

async function personaCommand(text) {
  if (!state.personasOn) { toast('个性化人设没有开启。'); return; }
  const head = text.split(/\s/, 1)[0];
  const rest = text.slice(head.length).trim();
  const done = () => { $('input').value = ''; autosize(); };
  try {
    if (head === '/btw') {
      const id = state.persona ? state.persona.persona_id : 'default';
      const undo = rest === 'undo';
      const view = await api(`/api/personas/${encodeURIComponent(id)}/btw`,
                             {method: 'POST', body: undo ? {undo: true} : {text: rest}});
      done();
      await loadPersonas();
      toast(undo ? `已撤掉上一次 /btw，「${view.name}」的指令现在 ${view.chars} 字。`
                 : `已加到「${view.name}」的指令里，共 ${view.chars} 字，下个任务起生效。`);
      return;
    }
    const sub = rest.split(/\s/, 1)[0];
    const arg = rest.slice(sub.length).trim();
    if (!rest || ['show', 'set', 'rename', 'delete'].includes(sub)) {
      done();
      await openPersonaPanel();
      if (!rest) toast('人设：' + state.personaList.filter((p) => !p.problem).map((p) => p.name).join('、'));
      return;
    }
    if (sub === 'new') {
      const view = await createPersona(arg);
      done();
      toast(`已新建人设「${view.name}」，这个会话下个任务起用它。用 /btw 加指令。`);
      return;
    }
    const wanted = rest.toLowerCase();
    const found = state.personaList.find((p) => !p.problem && (p.name.toLowerCase() === wanted || p.persona_id === rest));
    if (!found) { toast(`没有叫「${rest}」的人设。输入 /persona 查看现有的人设。`); return; }
    done();
    if (state.persona && found.persona_id === state.persona.persona_id) { toast(`这个会话已经在用「${found.name}」。`); return; }
    await switchPersona(found.persona_id);
  } catch (e) { toast(e.message); }
}

async function openPersonaPanel() {
  closePanels();
  $('persona').hidden = false;
  $('toggle-persona').classList.add('on');
  if (narrow()) $('scrim').hidden = false;
  await loadPersonas();
  await fillPersonaForm();
}

async function fillPersonaForm() {
  $('persona-error').hidden = true;
  if (!state.persona) return;
  const view = await api(`/api/personas/${encodeURIComponent(state.persona.persona_id)}`);
  const isDefault = view.persona_id === 'default';
  $('persona-name').value = view.name;
  $('persona-name').disabled = isDefault;
  $('persona-name').title = isDefault ? '“默认”人设不能改名' : '';
  $('persona-text').value = view.instructions || '';
  $('persona-count').textContent = `${(view.instructions || '').length}/4000 字`;
  const o = view.options || {};
  $('persona-mode').value = o.mode || '';
  $('persona-write').value = typeof o.write === 'boolean' ? String(o.write) : '';
  $('persona-memory').value = typeof o.use_memory === 'boolean' ? String(o.use_memory) : '';
  $('persona-workspace').value = o.workspace || '';
  $('persona-delete').disabled = isDefault;
}

function personaFormBody() {
  const pick = (id) => { const v = $(id).value; return v === '' ? null : v === 'true' ? true : v === 'false' ? false : v; };
  const body = {instructions: $('persona-text').value,
                options: {mode: pick('persona-mode'), write: pick('persona-write'), use_memory: pick('persona-memory'),
                          workspace: $('persona-workspace').value.trim() || null}};
  if (!$('persona-name').disabled) body.name = $('persona-name').value;
  return body;
}

function personaError(message) {
  $('persona-error').textContent = message;
  $('persona-error').hidden = !message;
}

// ---- personal commands (docs/personal_commands_plan.md) --------------------------------

const COMMAND_SHAPE = /^\/([a-z][a-z0-9-]{0,19})(\s|$)/;

function commandNotice(event) {
  const parts = [];
  if (event.write === false) parts.push('只读');
  if (event.write === true) parts.push('会改文件');
  if (event.mode === 'single') parts.push('普通模式');
  if (event.mode === 'team') parts.push('团队模式');
  return `命令 /${event.name}` + (parts.length ? '：' + parts.join('，') : '');
}

async function loadCommands() {
  // The session's persona's commands, for the suggestions and the panel.
  if (!state.personasOn || !state.persona) { state.commands = []; return; }
  const {commands} = await api(`/api/personas/${encodeURIComponent(state.persona.persona_id)}/commands`);
  state.commands = commands;
  if (!$('commands').hidden) await renderCommandPanel();
}

function commandMatches() {
  const text = $('input').value;
  if (!state.personasOn || state.waiting || !/^\/[a-z0-9-]*$/.test(text)) return [];
  const typed = text.slice(1);
  return state.commands.filter((c) => !c.problem && c.name.startsWith(typed));
}

function renderCommandMenu() {
  // No match: the menu stays closed, which is the hint that there is no such command.
  const menu = $('command-menu'), matches = commandMatches();
  menu.replaceChildren();
  menu.hidden = !matches.length;
  if (!matches.length) return;
  state.menuIndex = Math.min(state.menuIndex, matches.length - 1);
  matches.forEach((c, n) => {
    const item = el('button', 'command-item' + (n === state.menuIndex ? ' on' : ''));
    item.type = 'button';
    item.setAttribute('role', 'option');
    item.append(el('b', '', '/' + c.name), el('span', '', c.description));
    item.title = c.usage;
    item.addEventListener('mousedown', (event) => { event.preventDefault(); completeCommand(c); });
    menu.append(item);
  });
}

function completeCommand(command) {
  $('input').value = '/' + command.name + (command.args === 'none' ? '' : ' ');
  state.menuIndex = 0;
  renderCommandMenu();
  autosize();
  $('input').focus();
}

function menuKey(event) {
  // Arrows move, Tab completes, Enter completes a partly typed name; returns whether it was used.
  const matches = commandMatches();
  if ($('command-menu').hidden || !matches.length) return false;
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    const step = event.key === 'ArrowDown' ? 1 : -1;
    state.menuIndex = (state.menuIndex + step + matches.length) % matches.length;
    renderCommandMenu();
    return true;
  }
  const chosen = matches[state.menuIndex];
  if (event.key === 'Tab' || (event.key === 'Enter' && !event.shiftKey && $('input').value !== '/' + chosen.name)) {
    completeCommand(chosen);
    return true;
  }
  if (event.key === 'Escape') { $('command-menu').hidden = true; return true; }
  return false;
}

function commandPath(name) {
  return `/api/personas/${encodeURIComponent(state.persona.persona_id)}/commands`
    + (name ? '/' + encodeURIComponent(name) : '');
}

async function openCommandsPanel() {
  closePanels();
  $('commands').hidden = false;
  $('toggle-commands').classList.add('on');
  if (narrow()) $('scrim').hidden = false;
  await loadPersonas();
  await renderCommandPanel();
}

async function renderCommandPanel(wanted) {
  commandError('');
  const select = $('command-pick'), keep = wanted || select.value;
  select.replaceChildren();
  for (const c of state.commands) {
    const option = el('option', '', c.problem ? `/${c.name}（文件有问题）` : `/${c.name}  ${c.description}`);
    option.value = c.name;
    select.append(option);
  }
  if (state.persona) $('commands-intro').textContent = `「${state.persona.name}」的命令。每个人设有自己的一套，在输入框里输入 / 可以看到并补全。`;
  const empty = !state.commands.length;
  if (empty) select.append(el('option', '', '（这个人设还没有命令）'));
  for (const id of ['command-description', 'command-usage', 'command-args', 'command-mode', 'command-write',
                    'command-template', 'command-delete', 'command-save']) $(id).disabled = empty;
  if (empty) { $('command-reset').hidden = true; return; }
  select.value = state.commands.some((c) => c.name === keep) ? keep : state.commands[0].name;
  await fillCommandForm(select.value);
}

async function fillCommandForm(name) {
  commandError('');
  const entry = state.commands.find((c) => c.name === name);
  $('command-reset').hidden = !(entry && entry.preset);
  let view;
  try { view = await api(commandPath(name)); } catch (e) {
    for (const id of ['command-description', 'command-usage', 'command-template']) $(id).value = '';
    commandError(e.message);
    return;
  }
  $('command-description').value = view.description;
  $('command-usage').value = view.own_usage || '';
  $('command-args').value = view.args;
  $('command-mode').value = view.mode || '';
  $('command-write').value = typeof view.write === 'boolean' ? String(view.write) : '';
  $('command-template').value = view.template;
  $('command-count').textContent = `${view.template.length}/4000 字`;
}

function commandFormBody() {
  const write = $('command-write').value;
  return {description: $('command-description').value, usage: $('command-usage').value.trim() || null,
          args: $('command-args').value, mode: $('command-mode').value || null,
          write: write === '' ? null : write === 'true', template: $('command-template').value};
}

function commandError(message) {
  $('command-error').textContent = message;
  $('command-error').hidden = !message;
}

// ---- working directory (workspace-001, D-074) ------------------------------------------

function dirName(path) {
  const parts = String(path || '').split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : String(path || '');
}

function renderPlace() {
  const button = $('opt-dir');
  if (!state.caps || !state.caps.workspace_available) return;
  const path = state.place ? state.place.path : state.caps.default_workspace;
  $('opt-dir-text').textContent = path ? dirName(path) : '选择工作目录';
  const onSystem = Boolean(state.place && state.place.confirmed);
  button.classList.toggle('system', onSystem);
  button.disabled = Boolean(state.waiting);
  button.title = state.waiting ? '回答问题时沿用原任务的工作目录'
    : (path ? `工作目录：${path}` : '还没有工作目录，文件工具不可用') + (onSystem ? '（在系统盘上，已确认）' : '') + '；点一下更换';
}

function recentDirs() { const list = saved(RECENT_KEY, []); return Array.isArray(list) ? list.slice(0, 5) : []; }

function openDirDialog() {
  const dialog = $('dir-dialog');
  $('dir-input').value = state.place ? state.place.path : '';
  $('dir-error').hidden = true;
  const recent = $('dir-recent');
  recent.replaceChildren();
  for (const path of recentDirs()) {
    const item = el('button', '', path);
    item.type = 'button';
    item.addEventListener('click', () => { $('dir-input').value = path; $('dir-input').focus(); });
    recent.append(item);
  }
  $('dir-default').hidden = !state.place;
  const browse = $('dir-browse');
  browse.hidden = !state.caps.folder_picker;
  browse.disabled = false;
  browse.textContent = '浏览…';
  dialog.showModal();
  (state.caps.folder_picker ? browse : $('dir-input')).focus();
}

async function pickDir() {
  // The server opens the system's own folder window on this machine (loopback only).
  const browse = $('dir-browse');
  const error = $('dir-error');
  error.hidden = true;
  browse.disabled = true;
  browse.textContent = '请在弹出的窗口里选择…';
  let check;
  try {
    const initial = $('dir-input').value.trim() || (state.place ? state.place.path : state.caps.default_workspace) || null;
    check = await api('/api/workspace/pick', {method: 'POST', body: initial ? {initial} : {}});
  } catch (e) {
    if (e.status !== 401) { error.textContent = e.message; error.hidden = false; }
    return;
  } finally {
    browse.disabled = false;
    browse.textContent = '浏览…';
  }
  if (!check.path) return;                    // the window was closed without choosing
  $('dir-input').value = check.path;
  await applyDir(check);
}

function confirmSystemDrive(path) {
  // Resolves true only when the person presses "仍然使用"; Esc or 取消 is a no.
  return new Promise((resolve) => {
    const dialog = $('drive-dialog');
    $('drive-title').textContent = `这个目录在系统盘（${state.caps.system_drive || 'C:'}）上`;
    $('drive-path').textContent = path;
    const done = (answer) => {
      $('drive-confirm').removeEventListener('click', yes);
      $('drive-cancel').removeEventListener('click', no);
      dialog.removeEventListener('cancel', no);
      if (dialog.open) dialog.close();
      resolve(answer);
    };
    const yes = () => done(true);
    const no = (event) => { if (event) event.preventDefault(); done(false); };
    $('drive-confirm').addEventListener('click', yes);
    $('drive-cancel').addEventListener('click', no);
    dialog.addEventListener('cancel', no);
    dialog.showModal();
    $('drive-cancel').focus();      // the safe answer has the focus
  });
}

async function useDir(raw) {
  const error = $('dir-error');
  error.hidden = true;
  if (!raw.trim()) { error.textContent = '请填写目录路径。'; error.hidden = false; return; }
  let check;
  try {
    check = await api('/api/workspace/check', {method: 'POST', body: {path: raw.trim()}});
  } catch (e) {
    if (e.status === 401) return;
    error.textContent = e.message; error.hidden = false; return;
  }
  await applyDir(check);
}

async function applyDir(check) {
  const error = $('dir-error');
  if (check.problem) { error.textContent = check.message || '不能使用这个目录。'; error.hidden = false; return; }
  if (check.system_drive) {
    $('dir-dialog').close();
    if (!(await confirmSystemDrive(check.path))) { toast('没有更换工作目录。'); return; }
  }
  state.place = {path: check.path, confirmed: Boolean(check.system_drive)};
  save(RECENT_KEY, [check.path, ...recentDirs().filter((p) => p !== check.path)].slice(0, 5));
  if (state.session && state.turns.length) {
    save(PLACES_KEY, {...(saved(PLACES_KEY, {}) || {}), [state.session]: state.place});
  }
  if ($('dir-dialog').open) $('dir-dialog').close();
  renderOptions();
  toast('');
  await checkInstructions();
}

// ---- project instructions (D-096, docs/project_instructions_plan.md) -------------------

const INSTRUCTION_REASONS = {
  link: '是符号链接或目录联接',
  not_file: '不是普通文件',
  outside: '真实路径不在工作目录内',
  closed: '在禁止读写的目录里',
  too_large: '文件超过大小上限',
  not_utf8: '不是 UTF-8 编码',
  error: '读取失败',
};

function instructionsNotice(event) {
  const file = event.file || '';
  if (event.status === 'loaded') {
    return `本次任务带了项目说明 ${file}（${event.chars || 0} 字）`
      + (event.truncated ? '，超过 8000 字的部分没带上' : '');
  }
  if (event.status === 'unconfirmed') {
    return `这个目录有项目说明 ${file}，还没确认，这次没带上（在输入框上方确认）`;
  }
  if (event.status === 'changed') {
    return `项目说明 ${file} 改过了，需要重新确认，这次没带上`;
  }
  if (event.status === 'unreadable') {
    const reason = INSTRUCTION_REASONS[event.reason] || '读取失败';
    return `项目说明 ${file} 读不了（${reason}），这次没带上`;
  }
  return '';
}

function renderInstructionsBanner() {
  const banner = $('instructions-banner');
  const info = state.instructions;
  if (!info || (info.status !== 'unconfirmed' && info.status !== 'changed')) {
    banner.hidden = true;
    return;
  }
  const text = info.status === 'changed'
    ? `项目说明 ${info.file}（${info.chars} 字）内容已更改，需要重新确认，任务不会带上它。`
    : `这个目录有项目说明 ${info.file}（${info.chars} 字），还没确认，任务不会带上它。`;
  $('instructions-banner-text').textContent = text;
  banner.hidden = false;
}

async function checkInstructions() {
  if (!state.instructionsOn) {
    state.instructions = null;
    renderInstructionsBanner();
    return;
  }
  const params = new URLSearchParams();
  if (state.place && state.place.path) {
    params.set('workspace', state.place.path);
    if (state.place.confirmed) params.set('workspace_confirmed', 'true');
  }
  const query = params.toString() ? '?' + params.toString() : '';
  try {
    state.instructions = await api('/api/instructions' + query);
  } catch (e) {
    if (e.status === 401) return;
    state.instructions = null;
  }
  renderInstructionsBanner();
}

function openInstructionsDialog() {
  const info = state.instructions;
  if (!info || (info.status !== 'unconfirmed' && info.status !== 'changed')) return;
  const dialog = $('instructions-dialog');
  $('instructions-title').textContent = `项目说明：${info.file}`;
  $('instructions-meta').textContent = `共 ${info.chars} 字` + (info.status === 'changed' ? '（内容已更改，需重新确认）' : '');
  $('instructions-text').textContent = info.text || '';
  $('instructions-truncated').textContent = '超过 8000 字的部分已截断，不会发给模型。';
  $('instructions-truncated').hidden = !info.truncated;
  $('instructions-error').hidden = true;
  $('instructions-confirm').disabled = false;
  dialog.showModal();
  $('instructions-cancel').focus();   // safe default focus
}

async function confirmInstructions() {
  const info = state.instructions;
  if (!info || !info.digest) return;
  const error = $('instructions-error');
  error.hidden = true;
  $('instructions-confirm').disabled = true;
  try {
    const body = {
      workspace: state.place ? state.place.path : null,
      workspace_confirmed: Boolean(state.place && state.place.confirmed),
      digest: info.digest,
    };
    const updated = await api('/api/instructions/confirm', {method: 'POST', body});
    state.instructions = updated;
    renderInstructionsBanner();
    $('instructions-dialog').close();
    toast(`已信任项目说明 ${info.file}，下个任务起生效。`);
  } catch (e) {
    if (e.status === 401) return;
    error.textContent = e.message;
    error.hidden = false;
    $('instructions-confirm').disabled = false;
    if (e.status === 409) checkInstructions().catch(() => {});
  }
}

// ---- attachments: text files dropped into the message box (workspace-001) --------------

function clearAttachments() { state.attachments = []; renderAttachments(); }

function renderAttachments() {
  const box = $('attachments');
  box.replaceChildren();
  for (const item of state.attachments) {
    const chip = el('span', 'attachment');
    chip.append(el('span', 'name', item.name), el('span', 'size', `${item.chars.toLocaleString('zh-CN')} 字符`));
    const remove = el('button');
    remove.type = 'button';
    remove.setAttribute('aria-label', `移除 ${item.name}`);
    remove.append(icon('i-close'));
    remove.addEventListener('click', () => { state.attachments = state.attachments.filter((a) => a !== item); renderAttachments(); });
    chip.append(remove);
    box.append(chip);
  }
  box.hidden = !state.attachments.length;
  if (state.caps) $('attach-btn').disabled = Boolean(state.waiting) || state.attachments.length >= MAX_ATTACHMENTS;
}

function bytesToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  const chunk = 32768;
  let binary = '';
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

async function addFiles(files) {
  if (state.waiting) { toast('回答问题时不能附带文件，请在新消息里附带。'); return; }
  for (const file of files) {
    if (state.attachments.length >= MAX_ATTACHMENTS) { toast(`一条消息最多附带 ${MAX_ATTACHMENTS} 个文件。`); break; }
    if (EXTRACTED_ATTACHMENT_RE.test(file.name)) {
      if (file.size > MAX_ATTACHMENT_FILE_BYTES) { toast(`${file.name} 太大了。`); continue; }
      let buffer;
      try { buffer = await file.arrayBuffer(); } catch (e) { toast(`读不了 ${file.name}。`); continue; }
      const data = bytesToBase64(buffer);
      if (!state.session) state.session = newId('web-');
      try {
        const stored = await api(`/api/sessions/${encodeURIComponent(state.session)}/attachments/file`,
                                 {method: 'POST', body: {name: file.name, data}});
        state.attachments.push(stored);
        renderAttachments();
        if (Array.isArray(stored.notes) && stored.notes.length) toast(stored.notes[0]);
      } catch (e) {
        if (e.status !== 401) toast(e.message);
      }
      continue;
    }
    if (file.size > MAX_ATTACHMENT_CHARS * 4) { toast(`${file.name} 太大了。`); continue; }
    let text;
    try { text = await file.text(); } catch (e) { toast(`读不了 ${file.name}。`); continue; }
    if (!text || text.includes('\u0000') || text.includes('\ufffd')) {
      toast(`${file.name} 不是 UTF-8 编码的文本文件；除了 PDF、Word（.docx）和网页（.html），目前只能附带这类文件。`); continue;
    }
    if (text.length > MAX_ATTACHMENT_CHARS) { toast(`${file.name} 超过 ${MAX_ATTACHMENT_CHARS.toLocaleString('zh-CN')} 字符。`); continue; }
    if (!state.session) state.session = newId('web-');
    try {
      const stored = await api(`/api/sessions/${encodeURIComponent(state.session)}/attachments`,
                               {method: 'POST', body: {name: file.name, content: text}});
      state.attachments.push(stored);
      renderAttachments();
    } catch (e) {
      if (e.status !== 401) toast(e.message);
    }
  }
}

// ---- conversation as a document -------------------------------------------------------

async function loadTurns() {
  const {turns} = await api(`/api/sessions/${encodeURIComponent(state.session)}/turns?limit=100`);
  state.turns = turns;
  renderTurns();
}

function article() { return $('conversation').querySelector('.article'); }
function turnsBox() { return $('conversation').querySelector('.turns'); }

function welcome() {
  const box = el('div', 'article welcome');
  box.append(el('h1', 'display', '欢迎使用 Aletheia'),
             el('p', '', 'Aletheia 会先把你的目标拆成几个步骤，再逐步完成；需要的时候会读取文件、查找资料。信息不够时，它会停下来问你，回答之后同一个任务接着做。'),
             el('p', '', '可以从这些例子开始：'));
  const list = el('ul', 'coral-list');
  for (const text of EXAMPLES) {
    const item = el('li');
    const button = el('button', '', text);
    button.type = 'button';
    button.addEventListener('click', () => {
      $('input').value = text.replace(/（.*）$/, '');
      autosize();
      $('input').focus();
    });
    item.append(button);
    list.append(item);
  }
  box.append(list, el('hr', 'rule'),
             el('p', 'muted', '每个任务的执行过程会列在回复下面：计划了哪几步、每一步用了哪些工具、花了多久。'));
  return box;
}

function documentFrame() {
  const box = el('div', 'article');
  const title = el('h1', 'display', firstLine(state.turns[0]?.user) || '新会话');
  title.id = 'doc-title';
  const byline = el('p', 'byline');
  byline.id = 'doc-byline';
  box.append(title, byline, el('hr', 'rule'), el('div', 'turns'));
  return box;
}

function renderByline() {
  const byline = $('doc-byline');
  if (!byline) return;
  const turns = state.turns;
  const last = turns[turns.length - 1];
  byline.textContent = last ? `${turns.length} 轮对话 · 最近更新 ${timeText(last.finished_at || last.created_at)}` : '';
}

function renderTurns() {
  const conversation = $('conversation');
  conversation.replaceChildren();
  state.waiting = null;
  if (!state.turns.length) {
    conversation.append(welcome());
  } else {
    conversation.append(documentFrame());
    renderByline();
    state.turns.forEach((turn, n) => {
      const box = turnBlock(turn.user, turn.created_at, n, turn.turn_id);
      // D-124: an archived turn carries a reduced usage (counts, host flags, provider notice).
      if (turn.status !== 'received') box.append(agentPart(turn, turn.usage ? {usage: turn.usage} : {}));
      turnsBox().append(box);
    });
    const last = state.turns[state.turns.length - 1];
    if (last.status === 'blocked') {
      if (last.resumable) state.waiting = {task_id: last.task_id, question: last.reply};
      else toast('上面的问题已经不能接着回答了（服务重启过），请重新提问。');
    }
  }
  renderOutline();
  updateComposer();
  conversation.scrollTop = conversation.scrollHeight;
}

function speaker(name, kind, iso, status) {
  const row = el('div', 'speaker');
  const avatar = el('span', 'avatar ' + kind, kind === 'agent' ? '' : '你');
  if (kind === 'agent') avatar.append(icon('i-logo'));
  avatar.setAttribute('aria-hidden', 'true');
  row.append(avatar, el('span', 'who' + (kind === 'agent' ? ' agent' : ''), name));
  if (iso) row.append(el('span', '', timeText(iso, false)));
  if (status) row.append(tag(status));
  return row;
}

function turnBlock(text, iso, index, turnId) {
  const box = el('section', 'turn');
  box.id = 'turn-' + index;
  if (turnId) box.dataset.turnId = turnId;
  const card = el('div', 'user-card');
  card.append(speaker('你', 'user', iso), el('p', 'question-text', text));
  box.append(card);
  return box;
}

// ---- analysis outputs (D-112) ---------------------------------------------------------

function formatBytes(size) {
  const n = typeof size === 'number' && size >= 0 ? size : 0;
  if (n < 1024) return `${n} B`;
  if (n < 1048576) return `${Math.max(1, Math.round(n / 1024))} KB`;
  return `${(n / 1048576).toFixed(1)} MB`;
}

function parseCsvPreview(text, maxRows = 20) {
  const rows = [];
  let row = [];
  let field = '';
  let inQuotes = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (inQuotes) {
      if (ch === '"') {
        if (text[i + 1] === '"') { field += '"'; i += 1; }
        else inQuotes = false;
      } else {
        field += ch;
      }
    } else if (ch === '"') {
      inQuotes = true;
    } else if (ch === ',') {
      row.push(field);
      field = '';
    } else if (ch === '\r' || ch === '\n') {
      if (ch === '\r' && text[i + 1] === '\n') i += 1;
      row.push(field);
      field = '';
      if (row.some((cell) => cell !== '')) rows.push(row);
      row = [];
      if (rows.length >= maxRows) return rows;
    } else {
      field += ch;
    }
  }
  if (field !== '' || row.length) {
    row.push(field);
    if (row.some((cell) => cell !== '')) rows.push(row);
  }
  return rows.slice(0, maxRows);
}

async function fetchOutputResponse(sessionId, ref) {
  const path = `/api/sessions/${encodeURIComponent(sessionId)}/outputs/${encodeURIComponent(ref)}`;
  const response = await api(path, {stream: true});
  if (!response.ok) throw new ApiError(response.status, 'http_error', '读取文件失败。');
  return response;
}

function renderOutputs(outputs, sessionId) {
  const box = el('div', 'outputs-box');
  for (const item of outputs) {
    if (!item || typeof item.ref !== 'string') continue;
    const name = typeof item.name === 'string' && item.name ? item.name : 'output';
    const mediaType = typeof item.media_type === 'string' ? item.media_type : '';
    const card = el('div', 'output-item');
    const head = el('div', 'output-head');
    const info = el('div', 'output-info');
    info.append(el('span', 'output-name', name), el('span', 'output-meta', formatBytes(item.size)));
    const download = el('button', 'mini-btn', '下载');
    download.type = 'button';
    download.addEventListener('click', async () => {
      download.disabled = true;
      try {
        const response = await fetchOutputResponse(sessionId, item.ref);
        const blob = await response.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = name;
        document.body.append(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      } catch (e) {
        if (e.status !== 401) toast('下载失败。');
      } finally {
        download.disabled = false;
      }
    });
    head.append(info, download);
    card.append(head);

    if (mediaType === 'image/png' || mediaType === 'image/svg+xml') {
      const preview = el('div', 'output-preview');
      preview.append(el('p', 'muted', '正在加载图片…'));
      card.append(preview);
      fetchOutputResponse(sessionId, item.ref)
        .then((res) => res.blob())
        .then((blob) => new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || ''));
          reader.onerror = () => reject(new Error('read_failed'));
          reader.readAsDataURL(blob);
        }))
        .then((dataUrl) => {
          const img = document.createElement('img');
          img.className = 'output-img';
          img.alt = name;
          img.addEventListener('error', () => {
            preview.replaceChildren(el('p', 'muted', '图片加载失败'));
          });
          img.src = dataUrl;
          preview.replaceChildren(img);
        })
        .catch(() => {
          preview.replaceChildren(el('p', 'muted', '图片加载失败'));
        });
    } else if (mediaType === 'text/csv') {
      const preview = el('div', 'output-preview');
      preview.append(el('p', 'muted', '正在加载表格…'));
      card.append(preview);
      fetchOutputResponse(sessionId, item.ref)
        .then((res) => res.text())
        .then((text) => {
          const rows = parseCsvPreview(text, 20);
          if (!rows.length) {
            preview.replaceChildren(el('p', 'muted', '表格为空'));
            return;
          }
          const wrap = el('div', 'output-table-wrap');
          const table = el('table', 'output-table');
          const thead = el('thead');
          const headRow = el('tr');
          for (const cell of rows[0]) headRow.append(el('th', '', cell));
          thead.append(headRow);
          table.append(thead);
          if (rows.length > 1) {
            const tbody = el('tbody');
            for (const cols of rows.slice(1)) {
              const tr = el('tr');
              for (const cell of cols) tr.append(el('td', '', cell));
              tbody.append(tr);
            }
            table.append(tbody);
          }
          wrap.append(table);
          preview.replaceChildren(wrap);
        })
        .catch(() => {
          preview.replaceChildren(el('p', 'muted', '表格加载失败'));
        });
    }
    box.append(card);
  }
  return box;
}

// ---- memory suggestions (D-113) -------------------------------------------------------

function renderMemorySuggestions(suggestions, sessionId, turnId) {
  const box = el('div', 'suggestions-box');
  box.append(el('div', 'suggestions-title', '建议记住'));
  for (const item of suggestions) {
    const row = el('div', 'suggestion-item');
    const main = el('div', 'suggestion-main');
    const contentEl = el('div', 'suggestion-content', item.content || '');
    main.append(contentEl);
    if (item.why) main.append(el('div', 'suggestion-why', item.why));
    row.append(main);

    const statusText = (decision) => (decision === 'accepted' ? '已记住' : '已忽略');
    if (item.decision === 'accepted' || item.decision === 'dismissed') {
      row.append(el('span', 'suggestion-status', statusText(item.decision)));
      box.append(row);
      continue;
    }

    const actions = el('div', 'suggestion-actions');
    const keepBtn = el('button', 'mini-btn', '记住');
    keepBtn.type = 'button';
    const editBtn = el('button', 'mini-btn', '改一下再记');
    editBtn.type = 'button';
    const skipBtn = el('button', 'mini-btn', '不用');
    skipBtn.type = 'button';
    actions.append(keepBtn, editBtn, skipBtn);
    row.append(actions);

    const editWrap = el('div', 'suggestion-edit');
    editWrap.hidden = true;
    const area = el('textarea', '');
    area.rows = 2;
    area.maxLength = 2000;
    area.value = item.content || '';
    const editActions = el('div', 'suggestion-edit-actions');
    const saveBtn = el('button', 'mini-btn', '保存');
    saveBtn.type = 'button';
    const cancelBtn = el('button', 'mini-btn', '取消');
    cancelBtn.type = 'button';
    editActions.append(saveBtn, cancelBtn);
    editWrap.append(area, editActions);
    row.append(editWrap);

    const setBusy = (busy) => {
      for (const b of [keepBtn, editBtn, skipBtn, saveBtn, cancelBtn]) b.disabled = busy;
      area.disabled = busy;
    };

    const submit = async (action, editedContent) => {
      setBusy(true);
      const body = editedContent !== undefined ? {action, content: editedContent} : {action};
      const path = `/api/sessions/${encodeURIComponent(sessionId)}/turns/${encodeURIComponent(turnId)}`
        + `/memory-suggestions/${encodeURIComponent(String(item.index))}`;
      try {
        const res = await api(path, {method: 'POST', body});
        if (editedContent !== undefined) contentEl.textContent = editedContent.trim();
        actions.remove();
        editWrap.remove();
        row.append(el('span', 'suggestion-status', statusText(res.decision || (action === 'accept' ? 'accepted' : 'dismissed'))));
        if (action === 'accept' && $('memory') && !$('memory').hidden) {
          loadMemories().catch((e) => toast(e.message));
        }
      } catch (e) {
        setBusy(false);
        toast(e.message);
      }
    };

    keepBtn.addEventListener('click', () => submit('accept'));
    skipBtn.addEventListener('click', () => submit('dismiss'));
    editBtn.addEventListener('click', () => {
      area.value = contentEl.textContent || item.content || '';
      editWrap.hidden = false;
      area.focus();
    });
    cancelBtn.addEventListener('click', () => {
      editWrap.hidden = true;
    });
    saveBtn.addEventListener('click', () => {
      const next = area.value.trim();
      if (!next) { toast('记忆内容不能为空。'); return; }
      submit('accept', next);
    });

    box.append(row);
  }
  return box;
}

// ---- workspace change report (D-114) --------------------------------------------------

const CHANGE_STATUS_LABELS = {added: '新增', modified: '修改', deleted: '删除'};

function renderChanges(changes) {
  const box = el('details', 'changes-box');
  let fileCount = 0;
  let moreCount = 0;
  for (const item of changes) {
    if (!item || typeof item !== 'object') continue;
    if (item.path === null && typeof item.more === 'number') {
      moreCount += item.more;
    } else if (typeof item.path === 'string') {
      fileCount += 1;
    }
  }
  const total = fileCount + moreCount;
  box.append(el('summary', 'changes-summary', `任务期间工作目录里的改动（${total} 个文件）`));
  const list = el('ul', 'changes-list');
  for (const item of changes) {
    if (!item || typeof item !== 'object') continue;
    if (item.path === null && typeof item.more === 'number') {
      list.append(el('li', 'change-more', `还有 ${item.more} 个文件没有列出`));
      continue;
    }
    if (typeof item.path !== 'string') continue;
    const row = el('li', 'change-item');
    const status = typeof item.status === 'string' ? item.status : '';
    row.append(
      el('span', 'change-status ' + status, CHANGE_STATUS_LABELS[status] || status),
      el('span', 'change-path', item.path),
    );
    const hasNumbers = typeof item.added === 'number' && typeof item.deleted === 'number';
    const statsText = hasNumbers ? `+${item.added} -${item.deleted}` : '二进制';
    row.append(el('span', 'change-stats', statsText));
    if (item.preexisting) {
      row.append(el('span', 'change-preexisting', '任务前已有改动'));
    }
    list.append(row);
  }
  box.append(list);
  return box;
}

// turn: {status, reply, finished_at, outputs, memory_suggestions, changes, usage (D-124)}; extra: {message, usage, trace, citations, citationProblems, outputs, memorySuggestions, changes}
function agentPart(turn, extra = {}) {
  const part = el('div', 'agent-part');
  part.append(speaker('Aletheia', 'agent', turn.finished_at, turn.status));
  const reply = el('div', 'reply' + (turn.status === 'blocked' ? ' blocked' : ''));
  const citations = Array.isArray(extra.citations) ? extra.citations : [];
  const citationProblems = Array.isArray(extra.citationProblems) ? extra.citationProblems : [];
  let citeCardHost = null;
  let citeCtx = null;
  if (turn.status === 'completed' && (citations.length || citationProblems.length)) {
    const byRef = new Map();
    for (const c of citations) {
      if (c && typeof c.ref === 'number') byRef.set(c.ref, c);
    }
    citeCardHost = el('div', 'cite-card-host');
    citeCardHost.hidden = true;
    let activeRef = null;
    let activeBtn = null;
    citeCtx = {
      byRef,
      toggle(ref, btn) {
        if (activeRef === ref && !citeCardHost.hidden) {
          citeCardHost.hidden = true;
          citeCardHost.replaceChildren();
          if (activeBtn) activeBtn.setAttribute('aria-expanded', 'false');
          activeRef = null;
          activeBtn = null;
          return;
        }
        if (activeBtn) activeBtn.setAttribute('aria-expanded', 'false');
        activeRef = ref;
        activeBtn = btn;
        btn.setAttribute('aria-expanded', 'true');
        citeCardHost.replaceChildren(buildCitationCard(ref, byRef.get(ref) || null, () => {
          citeCardHost.hidden = true;
          citeCardHost.replaceChildren();
          btn.setAttribute('aria-expanded', 'false');
          activeRef = null;
          activeBtn = null;
        }));
        citeCardHost.hidden = false;
      },
    };
  }
  if (turn.status === 'completed' || turn.status === 'blocked') {
    reply.append(renderMarkdown(turn.reply, citeCtx));
  } else if (turn.status === 'cancelled') {
    reply.append(el('p', 'note', '任务已停止。停止前调用过的工具可能已经产生了副作用。'));
  } else {
    // An archived failure reply is the host's English diagnostic; show the Chinese explanation.
    reply.append(el('p', 'note', extra.message || '任务没有完成，可以换个说法或拆小一点再试。'));
  }
  part.append(reply);
  if (citeCardHost) part.append(citeCardHost);
  if (turn.status === 'completed' && citationProblems.length) {
    const bad = citationProblems.map((n) => `[${n}]`).join('、');
    part.append(el('p', 'note cite-warning', `提示：答案里的引用 ${bad} 不在本次检索结果里（只核对了编号是否存在）`));
  }
  const changes = Array.isArray(extra.changes) ? extra.changes : (Array.isArray(turn.changes) ? turn.changes : []);
  if ((turn.status === 'completed' || turn.status === 'failed') && changes.length) {
    part.append(renderChanges(changes));
  }
  const outputs = Array.isArray(extra.outputs) ? extra.outputs : (Array.isArray(turn.outputs) ? turn.outputs : []);
  if (turn.status === 'completed' && outputs.length && state.session) {
    part.append(renderOutputs(outputs, state.session));
  }
  const suggestions = Array.isArray(extra.memorySuggestions)
    ? extra.memorySuggestions
    : (Array.isArray(turn.memory_suggestions) ? turn.memory_suggestions : []);
  if (turn.status === 'completed' && state.longtermMemory && suggestions.length && state.session && turn.turn_id) {
    part.append(renderMemorySuggestions(suggestions, state.session, turn.turn_id));
  }
  const usage = extra.usage;
  if (turn.status === 'completed' || (usage && usage.model_calls)) {
    const foot = el('div', 'reply-foot');
    if (usage && usage.model_calls) {
      for (const [name, text] of [['i-logo', `模型调用 ${usage.model_calls} 次`],
                                  ['i-copy', `令牌 ${(usage.total_tokens || 0).toLocaleString('zh-CN')}`],
                                  ['i-clock', secondsText(Number(usage.seconds) || 0)]]) {   // D-124: one decimal
        const stat = el('span', 'stat');
        stat.append(icon(name), document.createTextNode(text));
        foot.append(stat);
      }
      // D-054: shown only when the provider reports cache hits; "not reported" is not "0".
      if (usage.calls_with_cache_report && usage.prompt_tokens) {
        const cached = usage.cached_prompt_tokens || 0;
        const stat = el('span', 'stat', `命中缓存 ${Math.floor(cached * 100 / usage.prompt_tokens)}%`);
        stat.title = `输入令牌 ${usage.prompt_tokens.toLocaleString('zh-CN')}，其中 ${cached.toLocaleString('zh-CN')} 命中服务商缓存`;
        foot.append(stat);
      }
      // D-118: shown only when the task read outside content.
      if (usage.taint && typeof usage.taint === 'object') {
        const t = usage.taint;
        const stat = el('span', 'stat', '读过外部内容');
        stat.title = `来自 ${String(t.source || '未知')}；之后对外发送数据问了 ${Number(t.asked) || 0} 次、拒绝 ${Number(t.denied) || 0} 次`;
        foot.append(stat);
      }
    }
    if (turn.status === 'completed') foot.append(copyButton(() => turn.reply || '', '复制回复'));
    part.append(foot);
    // D-127: the host's notes (unverified changes, budget, JSON answer, provider), texts written by the
    // backend (app/agent/notices.py); the page only shows them.
    if (usage && Array.isArray(usage.notices)) {
      for (const item of usage.notices) {
        if (item && typeof item.text === 'string' && item.text) part.append(el('p', 'note', item.text));
      }
    }
  }
  if (turn.task_id && ['completed', 'blocked', 'failed', 'cancelled'].includes(turn.status)) {
    let foot = part.querySelector('.reply-foot');
    if (!foot) { foot = el('div', 'reply-foot'); part.append(foot); }
    foot.append(traceButton(part, turn.task_id));
  }
  if (extra.trace) part.append(extra.trace);
  return part;
}

// ---- run record: the trace of a finished task, from its audit files (trace-001, D-073) ----

const SPAN_TEXT = {task: '任务', route: '路由', plan: '规划', step: '步骤', member: '成员', model: '模型',
                   tool: '工具', todo: '清单', citation: '引用'};
const SPAN_STATUS = {failed: '失败', error: '出错', denied: '被拒绝', unfinished: '未结束', blocked: '等待回答'};

function number(n) { return (n || 0).toLocaleString('zh-CN'); }
function secondsText(s) { return typeof s !== 'number' ? '—' : `${s < 1 ? s.toFixed(2) : s.toFixed(1)} 秒`; }

function traceButton(part, taskId) {
  const button = el('button', 'mini-btn');
  button.type = 'button';
  button.append(icon('i-clock'), document.createTextNode('执行记录'));
  button.setAttribute('aria-expanded', 'false');
  let panel = null;
  button.addEventListener('click', async () => {
    if (panel) {
      panel.hidden = !panel.hidden;
      button.setAttribute('aria-expanded', String(!panel.hidden));
      return;
    }
    button.disabled = true;
    try {
      const {runs} = await api(`/api/sessions/${encodeURIComponent(state.session)}/tasks/${encodeURIComponent(taskId)}/trace`);
      panel = tracePanel(runs);
    } catch (e) {
      if (e.status === 401) return;
      panel = el('div', 'run-trace');
      panel.append(el('p', 'note', e.message || '读取执行记录失败。'));
    } finally {
      button.disabled = false;
    }
    part.querySelector('.reply-foot').after(panel);
    button.setAttribute('aria-expanded', 'true');
  });
  return button;
}

function spanHead(span) {
  const a = span.attrs || {};
  if (span.kind === 'plan') return a.revision ? `规划 第 ${a.revision} 版` : '规划';
  if (span.kind === 'route') return '选择执行方式';
  if (span.kind === 'todo') return `清单 ${a.items || 0} 项（完成 ${a.done || 0}）`;
  if (span.kind === 'task') return `任务 ${String(span.label).slice(0, 8)}`;
  return `${SPAN_TEXT[span.kind] || span.kind} ${span.label}`;
}

function spanDetail(span) {
  const a = span.attrs || {};
  const parts = [];
  if (span.kind === 'model') {
    if (a.prompt_tokens != null) parts.push(`输入 ${number(a.prompt_tokens)}`);
    if (a.completion_tokens != null) parts.push(`输出 ${number(a.completion_tokens)}`);
    if (a.cached_tokens) parts.push(`缓存 ${number(a.cached_tokens)}`);
    if (a.tool_calls) parts.push(`请求工具 ${a.tool_calls}`);
    if (a.provider_calls > 1) parts.push(`请求 ${a.provider_calls} 次`);
    if (a.response_model) parts.push(`服务商模型 ${a.response_model}`);
  }
  if (span.kind === 'tool') {
    if (span.status === 'ok' && a.chars != null) parts.push(`${number(a.chars)} 字符`);
    for (const [key, value] of Object.entries(a.args_summary || {})) {
      if (value === null || typeof value !== 'object') parts.push(`${key}=${value}`);
    }
  }
  if (span.kind === 'step' && a.runner) parts.push(`执行方式 ${a.runner}`);
  if (SPAN_STATUS[span.status]) parts.push(SPAN_STATUS[span.status]);
  if (a.denied_by) parts.push(`由 ${a.denied_by}`);
  if (a.error) parts.push(`错误类型 ${a.error}`);
  return parts.join(' · ');
}

function flatSpans(spans, depth = 0, out = []) {
  for (const span of spans || []) {
    out.push([span, depth]);
    flatSpans(span.children, depth + 1, out);
  }
  return out;
}

function tracePanel(runs) {
  const box = el('div', 'run-trace');
  runs.forEach((run, index) => {
    const section = el('section', 'trace-run');
    if (runs.length > 1) section.append(el('h4', '', `第 ${index + 1} 次运行`));
    const t = run.totals || {};
    section.append(el('p', 'trace-totals',
      [secondsText(run.seconds), `模型调用 ${t.model_calls || 0} 次`, `工具调用 ${t.tool_calls || 0} 次`,
       `输入 ${number(t.prompt_tokens)}`, `输出 ${number(t.completion_tokens)}`, `缓存命中 ${number(t.cached_tokens)}`].join(' · ')));
    if (!run.complete) section.append(el('p', 'trace-warning', '记录不完整：有调用没有结束记录、事件超过上限被丢弃，或运行没有正常结束。'));
    if (run.paired_by_order) section.append(el('p', 'trace-warning', '这是旧版记录，没有调用之间的关系，按出现顺序平铺显示。'));
    const rows = flatSpans(run.spans);
    // The bars share one time axis: from the first span's start to the last span's end.
    let first = Infinity, last = 0;
    for (const [span] of rows) {
      first = Math.min(first, span.start || 0);
      last = Math.max(last, (span.start || 0) + (span.seconds || 0));
    }
    const range = Math.max(last - first, 0.001);
    const list = el('ol', 'trace-rows');
    for (const [span, depth] of rows) {
      const row = el('li', `trace-row kind-${span.kind} status-${span.status}`);
      const name = el('div', 'trace-name');
      name.style.setProperty('--depth', String(depth));
      name.append(el('span', 'trace-head', spanHead(span)));
      const detail = spanDetail(span);
      if (detail) name.append(el('span', 'trace-detail', detail));
      const time = el('span', 'trace-time', span.status === 'unfinished' ? '未结束' : secondsText(span.seconds));
      const lane = el('div', 'trace-lane');
      const bar = el('span', 'trace-bar');
      const left = ((span.start || 0) - first) / range * 100;
      bar.style.setProperty('left', `${Math.min(Math.max(left, 0), 100)}%`);
      bar.style.setProperty('width', `${Math.max((span.seconds || 0) / range * 100, 0.5)}%`);
      lane.append(bar);
      row.append(name, time, lane);
      list.append(row);
    }
    section.append(list);
    box.append(section);
  });
  return box;
}

function renderOutline() {
  const list = $('outline-list');
  list.replaceChildren();
  if (!state.turns.length) { list.append(el('p', 'outline-empty', '还没有内容')); return; }
  state.turns.forEach((turn, n) => {
    const button = el('button', '', firstLine(turn.user, 40));
    button.type = 'button';
    button.title = turn.user;
    button.addEventListener('click', () => $('turn-' + n)?.scrollIntoView({behavior: 'smooth', block: 'start'}));
    list.append(button);
  });
  markOutline();
}

function markOutline() {
  const container = $('conversation');
  const buttons = $('outline-list').querySelectorAll('button');
  const top = container.getBoundingClientRect().top;
  const sections = container.querySelectorAll('.turn');
  let current = 0;
  sections.forEach((section, n) => {
    if (section.getBoundingClientRect().top - top <= 120) current = n;
  });
  if (container.scrollTop + container.clientHeight >= container.scrollHeight - 4) current = sections.length - 1;
  buttons.forEach((b, n) => b.classList.toggle('current', n === current));
}
$('conversation').addEventListener('scroll', markOutline, {passive: true});

function updateComposer() {
  const waiting = state.waiting;
  $('composer').classList.toggle('waiting-on', Boolean(waiting));
  $('waiting-banner').hidden = !waiting;
  $('waiting-question').textContent = waiting ? waiting.question || '' : '';
  $('input').placeholder = waiting ? '在这里回答上面的问题'
    : '描述你想完成的事情' + (state.personasOn ? '；输入 / 查看个人命令' : '');
  renderOptions();
}

function setBusy(busy) {
  $('send').disabled = busy;
  $('input').disabled = busy;
  $('cancel').hidden = !busy;
  $('cancel').disabled = false;
  $('run-chip').hidden = !busy;
}

function autosize() {
  const input = $('input');
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 220) + 'px';
}

// ---- live runs ------------------------------------------------------------------------

class LiveView {
  constructor(turnBox) {
    this.turn = turnBox;
    this.part = el('div', 'agent-part');
    this.part.append(speaker('Aletheia', 'agent', null, 'running'));
    this.status = el('div', 'thinking');
    this.status.append(el('span', 'pulse'), el('span', '', '正在理解你的需求'));
    this.route = el('p', 'route');
    this.persona = el('p', 'route');
    this.persona.hidden = true;
    this.instructions = el('p', 'route');
    this.instructions.hidden = true;
    this.command = el('p', 'route');
    this.command.hidden = true;
    this.steps = el('ol', 'steps');
    this.steps.hidden = true;
    this.items = new Map();       // step_id -> step item
    this.approvals = new Map();   // approval_id -> card (D-061)
    this.runId = null;
    this.order = [];
    this.part.append(this.status, this.persona, this.instructions, this.command, this.route, this.steps);
    turnBox.append(this.part);
  }

  say(text) { this.status.lastChild.textContent = text; }

  item(title, stepId) {
    const li = el('li', 'step pending');
    const body = el('div', 'step-body');
    body.append(el('div', 'step-title', title), el('div', 'step-meta'));
    li.append(el('span', 'step-mark'), body);
    this.steps.append(li);
    this.steps.hidden = false;
    if (stepId) this.items.set(stepId, li);
    this.order.push(li);
    return li;
  }

  activateNext() {
    for (const li of this.order) li.classList.remove('active');
    const next = this.order.find((li) => li.classList.contains('pending'));
    if (next) { next.classList.remove('pending'); next.classList.add('active'); }
  }

  show(event) {
    switch (event.type) {
      case 'persona': {
        this.persona.textContent = personaNotice(event);
        this.persona.hidden = !this.persona.textContent;
        break;
      }
      case 'instructions': {
        this.instructions.textContent = instructionsNotice(event);
        this.instructions.hidden = !this.instructions.textContent;
        break;
      }
      case 'command': {
        this.command.textContent = commandNotice(event);
        this.command.hidden = false;
        break;
      }
      case 'route': {
        const loop = event.mode !== 'team' && event.options?.runner === 'loop';
        this.route.textContent = (event.mode === 'team' ? '团队模式'
          : '普通模式' + (loop ? '（单一循环）' : '（按计划）'))
          + (event.read_only ? '，只读' : '');
        this.say(loop ? '正在执行，不单独规划步骤' : '正在规划步骤');   // the loop makes no planning call
        break;
      }
      case 'plan': {
        if (event.revision > 1) {
          for (const li of this.order) if (!li.classList.contains('done') && !li.classList.contains('fail')) li.remove();
          this.order = this.order.filter((li) => li.isConnected);
          this.steps.append(el('li', 'route', `第 ${event.revision} 次规划`));
        }
        const ids = event.step_ids || [];
        event.steps.forEach((title, n) => this.item(STEP_TITLES.get(title) || title, ids[n]));
        this.say(`共 ${event.steps.length} 步，正在执行`);
        this.activateNext();
        break;
      }
      case 'step': {
        const li = this.items.get(event.step_id) || this.order.find((x) => x.classList.contains('active'))
                   || this.item(`第 ${event.step} 步`);
        const [tone, name, text] = OUTCOME[event.outcome] || ['fail', 'i-x', event.outcome];
        li.className = 'step ' + tone;
        li.querySelector('.step-mark').replaceChildren(icon(name));
        const meta = li.querySelector('.step-meta');
        meta.replaceChildren(el('span', '', `${text}，${event.seconds} 秒`));
        for (const t of event.tools) meta.append(el('span', 'tool' + (t.success ? '' : ' bad'), t.tool + (t.success ? '' : '（失败）')));
        if (event.outcome === 'succeeded') this.activateNext();
        break;
      }
      case 'approval_required':
        this.askApproval(event);
        this.say('等待你确认');
        notifyRun('approval_required', this.runId);
        break;
      case 'approval_resolved': {
        const card = this.approvals.get(event.approval_id);
        if (card) {
          card.classList.add('answered');
          const label = card.dataset.tainted && event.decision === 'allow_all'
            ? '已允许（本任务都允许对外发送）' : APPROVAL_RESULTS[event.decision] || event.decision;
          card.querySelector('.approval-actions').replaceChildren(el('span', 'approval-result', label));
        }
        this.say('正在执行');
        break;
      }
      case 'mcp_server': {
        if (event.result === 'unavailable') {
          this.steps.append(el('li', 'route',
            `用户服务 ${event.server} 这次没能启动（${event.error || 'Error'}），它的工具不可用`));
          this.steps.hidden = false;
        }
        break;
      }
      default:
        return this.finish(event);
    }
    scrollToEnd();
    return false;
  }

  askApproval(event) {
    const card = el('div', 'approval');
    // D-118: asked because the task read outside content; the source is a host tool name.
    const tainted = event.reason === 'tainted';
    if (tainted) card.dataset.tainted = 'true';
    const title = tainted ? `本任务读过外部内容（来自 ${String(event.source || '未知')}），这次调用会把参数发到本机以外，需要你确认`
      : event.rule ? `规则 ${event.rule} 要求确认` : '这一步要执行有副作用的操作，需要你确认';
    card.append(el('div', 'approval-title', title),
                el('div', 'approval-what', approvalText(event)));
    appendApprovalPreview(card, event);
    const actions = el('div', 'approval-actions');
    const choices = [['allow', '允许', 'pill pill-sm'], ['deny', '拒绝', 'ghost-btn'],
                     ['allow_all', tainted ? '本任务都允许对外发送' : '本次运行都允许', 'link-btn']];
    for (const [decision, label, cls] of choices) {
      const button = el('button', cls, label);
      button.type = 'button';
      button.addEventListener('click', async () => {
        for (const b of actions.querySelectorAll('button')) b.disabled = true;
        try {
          await api(`/api/runs/${encodeURIComponent(this.runId)}/approvals`,
                    {method: 'POST', body: {approval_id: event.approval_id, decision}});
        } catch (e) {
          for (const b of actions.querySelectorAll('button')) b.disabled = false;
          toast(e.message);
        }
      });
      actions.append(button);
    }
    card.append(actions);
    this.approvals.set(event.approval_id, card);
    this.part.append(card);
  }

  finish(event) {
    if (!['completed', 'blocked', 'failed', 'cancelled'].includes(event.type)) return false;
    for (const li of this.order) li.classList.remove('active');
    let trace = null;
    if (this.order.length) {
      trace = el('details', 'trace');
      const done = this.order.filter((li) => li.classList.contains('done')).length;
      trace.append(el('summary', '', `执行过程，${done}/${this.order.length} 步完成`));
      if (this.persona.textContent) trace.append(this.persona);
      if (this.command.textContent) trace.append(this.command);
      if (this.route.textContent) trace.append(this.route);
      trace.append(this.steps);
      for (const card of this.approvals.values()) trace.append(card);   // what the user decided (D-061)
      trace.open = event.type === 'failed';
    }
    const turn = {status: event.type, reply: event.content || event.question || '', finished_at: new Date().toISOString(),
                  task_id: event.task_id, turn_id: this.runId ? `request:${this.runId}` : null};
    this.part.replaceWith(agentPart(turn, {message: event.message, usage: event.usage, trace,
                                           citations: event.citations, citationProblems: event.citation_problems,
                                           changes: event.changes,
                                           outputs: event.outputs,
                                           memorySuggestions: event.memory_suggestions}));
    if (event.type === 'blocked') { state.waiting = {task_id: event.task_id, question: event.question}; updateComposer(); }
    scrollToEnd();
    notifyRun(event.type, this.runId);
    return true;
  }
}

function scrollToEnd() { const c = $('conversation'); c.scrollTop = c.scrollHeight; }

function rememberRun(runId) {
  const runs = saved(RUN_KEY, {});
  if (runId) runs[state.session] = runId; else delete runs[state.session];
  save(RUN_KEY, runs);
}

function appendTurn(text) {
  if (!turnsBox()) {
    $('conversation').replaceChildren(documentFrame());
    $('doc-title').textContent = firstLine(text) || '新会话';
  }
  const box = turnBlock(text, new Date().toISOString(), state.turns.length);
  turnsBox().append(box);
  scrollToEnd();
  return box;
}

async function send(text, command) {
  const body = {content: text, request_id: newId('')};
  if (command && !state.waiting) body.command = command;              // docs/personal_commands_plan.md
  if (state.waiting) body.resume_task_id = state.waiting.task_id;      // a resumed task keeps its options
  else if (state.caps && state.options) {
    body.options = {...state.options};
    if (!state.caps.runner_supported) delete body.options.runner;   // an older server refuses unknown fields
    if (state.caps.workspace_available && state.place) {
      body.options.workspace = state.place.path;
      if (state.place.confirmed) body.options.workspace_confirmed = true;   // the server checks again (D-074)
    }
  }
  const attached = state.waiting ? [] : state.attachments.map((a) => a.ref);
  if (attached.length) body.attachments = attached;
  if (!state.session) state.session = newId('web-');
  setBusy(true);
  toast('');
  const box = appendTurn(text);
  try {
    const {run_id} = await api(`/api/sessions/${encodeURIComponent(state.session)}/messages`, {method: 'POST', body});
    if (state.place) save(PLACES_KEY, {...(saved(PLACES_KEY, {}) || {}), [state.session]: state.place});
    if (attached.length) clearAttachments();
    $('input').value = '';
    autosize();
    state.turns.push({user: text, status: 'received', created_at: new Date().toISOString()});
    renderByline();
    renderOutline();
    state.waiting = null;
    updateComposer();
    rememberRun(run_id);
    refreshHealth().catch(() => {});
    await follow(run_id, new LiveView(box));
  } catch (e) {
    setBusy(false);
    box.remove();
    if (!state.turns.length) renderTurns();
    if (e.code === 'task_not_resumable') { state.waiting = null; updateComposer(); }
    toast(e.message);
  }
}

async function resumeFollowing(runId) {
  try {
    const snapshot = await api(`/api/runs/${encodeURIComponent(runId)}`);
    if (snapshot.status !== 'running') { rememberRun(null); return; }
    setBusy(true);
    const last = turnsBox()?.lastElementChild || appendTurn('');
    await follow(runId, new LiveView(last));
  } catch (e) {
    rememberRun(null);
  }
}

async function follow(runId, view) {
  state.run = runId;
  view.runId = runId;
  let lastId = 0, failures = 0;
  while (state.run === runId) {
    try {
      const headers = lastId ? {'Last-Event-ID': String(lastId)} : {};
      const response = await api(`/api/runs/${encodeURIComponent(runId)}/events`, {headers, stream: true});
      if (!response.ok) throw new ApiError(response.status, 'http_error', '读取进度失败。');
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      for (;;) {
        const {value, done} = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, {stream: true});
        let cut;
        while ((cut = buffer.indexOf('\n\n')) >= 0) {
          const block = buffer.slice(0, cut);
          buffer = buffer.slice(cut + 2);
          const data = block.split('\n').filter((l) => l.startsWith('data: ')).map((l) => l.slice(6)).join('\n');
          if (!data) continue;
          const event = JSON.parse(data);
          lastId = event.id;
          // The turn is archived before routing, so the session list can show it now.
          if (event.type === 'route') loadSessions().catch(() => {});
          if (view.show(event)) { finish(runId); return; }
        }
      }
      failures = 0;
    } catch (e) {
      if (e.status === 401 || e.status === 404) { finish(runId); if (e.status === 404) toast('这次运行已经过期。'); return; }
      failures += 1;
      if (failures > 5) { finish(runId); toast('和服务的连接断了，刷新页面可以看到最新结果。'); return; }
      await new Promise((r) => setTimeout(r, 1000 * failures));
    }
  }
}

function finish(runId) {
  if (state.run === runId) state.run = null;
  rememberRun(null);
  setBusy(false);
  api(`/api/sessions/${encodeURIComponent(state.session)}/turns?limit=100`)
    .then(({turns}) => { state.turns = turns; renderByline(); }).catch(() => {});
  loadSessions().catch(() => {});
  refreshHealth().catch(() => {});
  $('input').focus();
}

// ---- panels and keys ------------------------------------------------------------------

function closePanels() {
  $('sessions').classList.remove('open');
  $('schedules').hidden = true;
  $('toggle-schedules').classList.remove('on');
  $('memory').hidden = true;
  $('toggle-memory').classList.remove('on');
  $('knowledge').hidden = true;
  $('toggle-knowledge').classList.remove('on');
  stopKnowledgePoll();
  $('persona').hidden = true;
  $('toggle-persona').classList.remove('on');
  $('commands').hidden = true;
  $('toggle-commands').classList.remove('on');
  $('scrim').hidden = true;
}
$('open-sessions').addEventListener('click', () => {
  closePanels();
  $('sessions').classList.add('open');
  $('scrim').hidden = false;
});
$('close-sessions').addEventListener('click', closePanels);
$('scrim').addEventListener('click', closePanels);
$('toggle-memory').addEventListener('click', () => {
  const opening = $('memory').hidden;
  closePanels();
  if (!opening) return;
  $('memory').hidden = false;
  $('toggle-memory').classList.add('on');
  if (narrow()) $('scrim').hidden = false;
  loadMemories().catch((e) => toast(e.message));
});
$('close-memory').addEventListener('click', closePanels);
$('session-search').addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.isComposing) {
    event.preventDefault();
    runSessionSearch();
  } else if (event.key === 'Escape') {
    event.preventDefault();
    event.stopPropagation();
    clearSessionSearch();
  }
});
$('session-search').addEventListener('input', () => {
  state.search = null;    // editing the words leaves the full-text results
  renderSessions();
});
$('new-session').addEventListener('click', newSession);
$('opt-mode').addEventListener('change', (e) => setOption('mode', e.target.value));
$('opt-runner').addEventListener('change', (e) => setOption('runner', e.target.value));
$('opt-write').addEventListener('click', () => setOption('write', !state.options.write));
$('opt-memory').addEventListener('click', () => setOption('memory', !state.options.memory));
$('opt-dir').addEventListener('click', openDirDialog);
$('dir-form').addEventListener('submit', (event) => { event.preventDefault(); useDir($('dir-input').value); });
$('dir-cancel').addEventListener('click', () => $('dir-dialog').close());
$('dir-browse').addEventListener('click', pickDir);
$('dir-default').addEventListener('click', () => {
  state.place = null;
  if (state.session) {
    const places = saved(PLACES_KEY, {}) || {};
    delete places[state.session];
    save(PLACES_KEY, places);
  }
  $('dir-dialog').close();
  renderOptions();
  checkInstructions().catch(() => {});
});
$('instructions-review').addEventListener('click', openInstructionsDialog);
$('instructions-cancel').addEventListener('click', () => $('instructions-dialog').close());
$('instructions-confirm').addEventListener('click', confirmInstructions);
$('attach-btn').addEventListener('click', () => $('attach-input').click());
$('attach-input').addEventListener('change', (event) => {
  const files = [...event.target.files];
  event.target.value = '';
  addFiles(files);
});
{
  const composer = $('composer');
  let depth = 0;
  const hasFiles = (event) => [...(event.dataTransfer?.types || [])].includes('Files');
  composer.addEventListener('dragenter', (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    depth += 1;
    composer.classList.add('dropping');
    $('drop-hint').hidden = false;
  });
  composer.addEventListener('dragover', (event) => { if (hasFiles(event)) event.preventDefault(); });
  const leave = () => { depth = 0; composer.classList.remove('dropping'); $('drop-hint').hidden = true; };
  composer.addEventListener('dragleave', () => { depth -= 1; if (depth <= 0) leave(); });
  composer.addEventListener('drop', (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    leave();
    addFiles([...event.dataTransfer.files]);
  });
}
document.addEventListener('keydown', (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    if (narrow()) $('open-sessions').click();
    $('session-search').focus();
  } else if (event.key === 'Escape') closePanels();
});

$('composer').addEventListener('submit', (event) => {
  event.preventDefault();
  const text = $('input').value.trim();
  // /persona and /btw change the persona and are never sent as a task (docs/persona_plan.md).
  if (/^\/(persona|btw)(\s|$)/.test(text)) { personaCommand(text); return; }
  // One of the persona's commands goes with its name; anything else is an ordinary message.
  const shape = text.match(COMMAND_SHAPE);
  const command = shape && state.commands.some((c) => c.name === shape[1]) ? shape[1] : null;
  if (command && state.waiting) { toast('有任务在等你回答：先回答它，再运行命令。'); return; }
  $('command-menu').hidden = true;
  if (text && !state.run) send(text, command);
});
$('toggle-commands').addEventListener('click', () => {
  if (!$('commands').hidden) { closePanels(); return; }
  openCommandsPanel().catch((e) => toast(e.message));
});
$('close-commands').addEventListener('click', closePanels);
$('command-pick').addEventListener('change', (event) => { fillCommandForm(event.target.value); });
$('command-template').addEventListener('input', () => {
  $('command-count').textContent = `${$('command-template').value.length}/4000 字`;
});
$('command-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const name = $('command-pick').value;
  if (!state.persona || !state.commands.some((c) => c.name === name)) return;
  try {
    await api(commandPath(name), {method: 'PUT', body: commandFormBody()});
    await loadCommands();
    await renderCommandPanel(name);
    toast(`已保存 /${name}，下次运行时生效。`);
  } catch (e) { commandError(e.message); }
});
$('command-new').addEventListener('click', async () => {
  if (!state.persona) return;
  const typed = window.prompt('新命令的名字（小写字母开头，只能有小写字母、数字和 -）：');
  const name = (typed || '').trim().replace(/^\//, '');
  if (!name) return;
  try {
    await api(commandPath(), {method: 'POST', body: {name}});
    await loadCommands();
    await renderCommandPanel(name);
  } catch (e) { commandError(e.message); }
});
$('command-delete').addEventListener('click', async () => {
  const name = $('command-pick').value, entry = state.commands.find((c) => c.name === name);
  if (!state.persona || !entry) return;
  const lost = entry.preset ? '预置命令删了以后，新建一个同名命令再点“恢复预置”就能找回。' : '删了找不回来。';
  if (!window.confirm(`删除「${state.persona.name}」的命令 /${name}？${lost}`)) return;
  try {
    await api(commandPath(name), {method: 'DELETE'});
    await loadCommands();
    await renderCommandPanel();
  } catch (e) { commandError(e.message); }
});
$('command-reset').addEventListener('click', async () => {
  const name = $('command-pick').value;
  if (!state.persona || !window.confirm(`把 /${name} 恢复成预置的样子？你对它的修改会丢掉。`)) return;
  try {
    await api(commandPath(name) + '/reset', {method: 'POST'});
    await loadCommands();
    await renderCommandPanel(name);
    toast(`已把 /${name} 恢复成预置的样子。`);
  } catch (e) { commandError(e.message); }
});
$('toggle-persona').addEventListener('click', () => {
  if (!$('persona').hidden) { closePanels(); return; }
  openPersonaPanel().catch((e) => toast(e.message));
});
$('close-persona').addEventListener('click', closePanels);
$('opt-persona').addEventListener('change', (event) => {
  switchPersona(event.target.value).catch((e) => { toast(e.message); renderPersonaSelect(); });
});
$('persona-text').addEventListener('input', () => {
  $('persona-count').textContent = `${$('persona-text').value.length}/4000 字`;
});
$('persona-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  if (!state.persona) return;
  try {
    const view = await api(`/api/personas/${encodeURIComponent(state.persona.persona_id)}`,
                           {method: 'PUT', body: personaFormBody()});
    personaError('');
    await loadPersonas();
    await fillPersonaForm();
    toast(`已保存「${view.name}」，下个任务起生效。`);
  } catch (e) { personaError(e.message); }
});
$('persona-new').addEventListener('click', async () => {
  const name = window.prompt('新人设的名字（最多 40 字）：');
  if (!name || !name.trim()) return;
  try { await createPersona(name.trim()); await fillPersonaForm(); personaError(''); }
  catch (e) { personaError(e.message); }
});
$('persona-delete').addEventListener('click', async () => {
  if (!state.persona || state.persona.persona_id === 'default') return;
  let count = null, commands = 0;
  try {
    const detail = await api(`/api/personas/${encodeURIComponent(state.persona.persona_id)}`);
    count = detail.memories;
    commands = detail.commands || 0;
  } catch (e) { personaError(e.message); return; }
  const gone = [count ? `${count} 条记忆` : '', commands ? `${commands} 个命令` : ''].filter(Boolean).join('和 ');
  const lost = gone ? `它的 ${gone}会一起删除，删了找不回来。` : '';
  if (!window.confirm(`删除人设「${state.persona.name}」？${lost}用它的会话会回到“默认”。`)) return;
  try {
    await api(`/api/personas/${encodeURIComponent(state.persona.persona_id)}`, {method: 'DELETE'});
    await loadPersonas();
    await fillPersonaForm();
    personaError('');
  } catch (e) { personaError(e.message); }
});
$('input').addEventListener('keydown', (event) => {
  if (!event.isComposing && menuKey(event)) { event.preventDefault(); event.stopPropagation(); return; }
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $('composer').requestSubmit();
  }
});
$('input').addEventListener('input', () => { autosize(); state.menuIndex = 0; renderCommandMenu(); });
$('input').addEventListener('blur', () => { $('command-menu').hidden = true; });
$('cancel').addEventListener('click', async () => {
  if (!state.run) return;
  $('cancel').disabled = true;
  try { await api(`/api/runs/${encodeURIComponent(state.run)}/cancel`, {method: 'POST'}); }
  catch (e) { toast(e.message); $('cancel').disabled = false; }
});

// ---- long-term memory -----------------------------------------------------------------

function renderMemoryOwner() {
  // Only a persona other than the default one has memories of its own.
  const own = state.personasOn && state.persona && state.persona.persona_id !== 'default';
  $('memory-own-row').hidden = !own;
  if (own) $('memory-own-text').textContent = `只给「${state.persona.name}」`;
}

async function loadMemories() {
  renderMemoryOwner();
  const {memories} = await api('/api/memories?limit=100');
  const list = $('memory-list');
  list.replaceChildren();
  for (const m of memories) {
    const item = el('li', 'memory-item');
    const meta = el('div', 'meta');
    const remove = el('button', 'mini-btn', '删除');
    remove.type = 'button';
    remove.addEventListener('click', async () => {
      try { await api(`/api/memories/${encodeURIComponent(m.memory_id)}`, {method: 'DELETE'}); await loadMemories(); }
      catch (e) { toast(e.message); }
    });
    meta.append(el('span', '', m.category === 'fact' ? '事实' : m.category));
    if ('persona_id' in m) {   // personas on: whom it belongs to (docs/persona_memory_plan.md)
      meta.append(el('span', '', m.persona_id ? (m.persona_name || '已删除的人设') : '公共'));
    }
    meta.append(el('span', '', timeText(m.created_at)), remove);
    item.append(el('p', '', m.content), meta);
    list.append(item);
  }
  $('memory-empty').hidden = memories.length > 0;
  $('memory-count').textContent = memories.length ? ` 共 ${memories.length} 条。` : '';
}

$('memory-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const content = $('memory-input').value.trim();
  if (!content) return;
  const body = {content};
  if (state.personasOn && state.session) {
    body.session_id = state.session;
    body.shared = !$('memory-own').checked;
  }
  try {
    await api('/api/memories', {method: 'POST', body});
    $('memory-input').value = '';
    await loadMemories();
  } catch (e) { toast(e.message); }
});

// ---- scheduled tasks (D-139) -----------------------------------------------------------

const SCHEDULE_STATUS = {never: ['还没跑过', ''], running: ['运行中', 'run'], completed: ['完成', 'done'],
                         failed: ['失败', 'fail'], skipped: ['跳过', 'ask'], cancelled: ['已取消', ''],
                         interrupted: ['中断', 'ask']};

function renderSchedules() {
  const items = state.schedules;
  const paused = items.filter((item) => item.paused_at).length;
  const failed = items.filter((item) => !item.paused_at && item.last_status === 'failed').length;
  $('toggle-schedules').hidden = items.length === 0;
  $('status-schedules').textContent = `${items.length} 个` + (failed ? `，${failed} 个失败` : '')
    + (paused ? `，${paused} 个已暂停` : '');
  $('dot-schedules').className = 'dot ' + (failed || paused ? 'warn' : 'on');
  if ($('schedules').hidden) return;
  const list = $('schedules-list');
  list.replaceChildren();
  for (const item of items) list.append(scheduleRow(item));
}

function scheduleRow(item) {
  const [label, tone] = SCHEDULE_STATUS[item.last_status] || [item.last_status, ''];
  const row = el('li', 'memory-item schedule-item');
  const head = el('div', 'schedule-head');
  head.append(el('b', '', item.name), el('span', 'tag' + (tone ? ' ' + tone : ''), label));
  if (item.paused_at) head.append(el('span', 'tag ask', '已暂停'));
  row.append(head);
  if (item.last_planned_at) row.append(el('p', 'schedule-line', `上次：${timeText(item.last_planned_at)}`));
  row.append(el('p', 'schedule-line', item.paused_at ? `下次：不会运行（${timeText(item.paused_at)} 起暂停）`
    : `下次：${timeText(item.next_run)}`));
  if (item.failures) row.append(el('p', 'schedule-line', `连续失败：${item.failures} 次`));
  if (item.last_reason) row.append(el('p', 'schedule-line', `原因：${item.last_reason}`));
  for (const text of item.last_notices || []) row.append(el('p', 'schedule-line', text));
  const actions = el('div', 'schedule-actions');
  if (item.last_planned_at) {
    const open = el('button', 'mini-btn', '打开会话');
    open.type = 'button';
    open.addEventListener('click', () => openSession(`schedule-${item.name}`).catch((e) => toast(e.message)));
    actions.append(open);
  }
  if (item.paused_at) {
    const resume = el('button', 'ghost-btn', '恢复');
    resume.type = 'button';
    resume.addEventListener('click', () => resumeSchedule(item.name, resume));
    actions.append(resume);
  }
  if (actions.childElementCount) row.append(actions);
  return row;
}

function schedulesError(message) {
  $('schedules-error').textContent = message || '';
  $('schedules-error').hidden = !message;
}

async function resumeSchedule(name, button) {
  schedulesError('');
  button.disabled = true;
  try {
    await api(`/api/schedules/${encodeURIComponent(name)}/resume`, {method: 'POST'});
    await refreshHealth();
  } catch (e) {
    button.disabled = false;
    schedulesError(e.message);
  }
}

async function openSchedulesPanel() {
  const opening = $('schedules').hidden;
  closePanels();
  if (!opening) return;
  $('schedules').hidden = false;
  $('toggle-schedules').classList.add('on');
  if (narrow()) $('scrim').hidden = false;
  schedulesError('');
  renderSchedules();
  try {
    await refreshHealth();
  } catch (e) {
    schedulesError(e.message);
  }
}

$('toggle-schedules').addEventListener('click', openSchedulesPanel);
$('close-schedules').addEventListener('click', closePanels);

// ---- knowledge base management (D-110) ------------------------------------------------

const KNOWLEDGE_PHASES = {
  running: '建库进行中',
  completed: '建库已完成',
  cancelled: '建库已取消',
  stopped: '建库已提前停止',
  failed: '建库失败',
};

function stopKnowledgePoll() {
  if (state.knowledgePoll) {
    clearInterval(state.knowledgePoll);
    state.knowledgePoll = null;
  }
}

function knowledgeError(message) {
  $('knowledge-error').textContent = message || '';
  $('knowledge-error').hidden = !message;
}

async function openKnowledgePanel() {
  const opening = $('knowledge').hidden;
  closePanels();
  if (!opening) return;
  $('knowledge').hidden = false;
  $('toggle-knowledge').classList.add('on');
  if (narrow()) $('scrim').hidden = false;
  $('knowledge-pick').hidden = !(state.caps && state.caps.folder_picker);
  await Promise.allSettled([loadKnowledgeStatus(), loadKnowledgeSources(), loadKnowledgeBuild()]);
}

async function loadKnowledgeStatus() {
  const box = $('knowledge-status');
  const hints = $('knowledge-hints');
  hints.replaceChildren();
  hints.hidden = true;
  try {
    const info = await api('/api/knowledge/status');
    state.knowledgeWrites = Boolean(info.writes);
    box.replaceChildren();
    box.append(
      el('div', '', `Milvus：${info.milvus ? '已连接' : '未连接'} · 嵌入密钥：${info.embedding_key ? '已配置' : '未配置'}`),
      el('div', '', `检索方式：${info.retrieval_mode || '—'} · 支持：${(info.extensions || []).join(' ')}`),
    );
    if (!info.milvus) {
      hints.append(el('p', 'knowledge-hint', '知识库服务（Milvus）没开：docker compose -f deploy/milvus/compose.yaml start'));
    }
    if (!info.embedding_key) {
      hints.append(el('p', 'knowledge-hint', '请在 .env 里配置 DASHSCOPE_API_KEY'));
    }
    hints.hidden = hints.childNodes.length === 0;
    $('knowledge-readonly-note').hidden = state.knowledgeWrites;
    $('knowledge-build-wrap').hidden = !state.knowledgeWrites;
    $('knowledge-pick').hidden = !(state.knowledgeWrites && state.caps && state.caps.folder_picker);
    renderKnowledgeSources();
  } catch (e) {
    if (e.status === 401) return;
    box.textContent = e.message;
  }
}

async function loadKnowledgeSources() {
  const err = $('knowledge-sources-error');
  err.hidden = true;
  renderKnowledgeSources();
  try {
    const data = await api('/api/knowledge/sources');
    state.knowledgeSources = Array.isArray(data.sources) ? data.sources : [];
    state.knowledgeTotal = data.total || state.knowledgeSources.length;
    state.knowledgeTruncated = Boolean(data.truncated);
    renderKnowledgeSources();
  } catch (e) {
    if (e.status === 401) return;
    state.knowledgeSources = null;
    state.knowledgeTotal = 0;
    state.knowledgeTruncated = false;
    err.textContent = e.message;
    err.hidden = false;    // before rendering, so the list does not also claim to be empty
    renderKnowledgeSources();
  }
}

function renderKnowledgeSources() {
  const term = $('knowledge-filter').value.trim().toLowerCase();
  const list = $('knowledge-sources-list');
  list.replaceChildren();
  const shown = (state.knowledgeSources || []).filter((item) => !term || item.source.toLowerCase().includes(term));
  for (const item of shown) {
    const li = el('li', 'memory-item');
    li.append(el('p', 'source-path', item.source));
    const meta = el('div', 'meta');
    meta.append(el('span', '', `${item.chunks} 块`));
    if (item.blocked) {
      meta.append(el('span', 'knowledge-blocked', item.blocked === 'secret'
        ? '密钥文件，建议删除' : '在禁止读写的目录里，建议删除'));
    }
    if (state.knowledgeWrites) {
      const del = el('button', 'mini-btn', '删除');
      del.type = 'button';
      del.addEventListener('click', () => deleteKnowledgeSource(item));
      meta.append(del);
    }
    li.append(meta);
    list.append(li);
  }
  const count = state.knowledgeTotal;
  $('knowledge-sources-count').textContent = count
    ? `共 ${count} 个${state.knowledgeTruncated ? '（仅显示前 2000 个）' : ''}` : '';
  $('knowledge-sources-empty').hidden = shown.length > 0 || !$('knowledge-sources-error').hidden;
  $('knowledge-sources-empty').textContent = !state.knowledgeSources ? '正在读取来源…'
    : term ? '没有匹配的来源。' : '知识库里还没有来源。';
}

async function deleteKnowledgeSource(item) {
  if (!window.confirm(`删除这个来源的 ${item.chunks} 块，不能撤销。`)) return;
  try {
    await api('/api/knowledge/sources', {method: 'DELETE', body: {source: item.source}});
    await loadKnowledgeSources();
  } catch (e) {
    if (e.status !== 401) toast(e.message);
  }
}

function renderKnowledgePreview(preview) {
  state.knowledgePreview = preview;
  const box = $('knowledge-preview');
  if (!preview) { box.hidden = true; return; }
  const added = preview.files.filter((f) => f.action === 'add').length;
  const replaced = preview.files.filter((f) => f.action === 'replace').length;
  let summary = `${preview.file_count} 个文件、${preview.total_chunks} 块、约 ${preview.total_chars.toLocaleString('zh-CN')} 字`;
  if (preview.sources_known) {
    summary += `、新增 ${added} 个、替换 ${replaced} 个、清理 ${preview.prune_count} 个来源`;
  }
  if (preview.failed) summary += `、${preview.failed} 个无法切块`;
  // Left out by name or folder alone, never read (D-133).
  const secrets = preview.secret_skipped_count || 0;
  if (secrets) summary += `；按名单跳过 ${secrets} 个密钥文件`;
  if (preview.closed_skipped_count) summary += `；跳过 ${preview.closed_skipped_count} 个在禁止读写的目录里的文件`;
  $('knowledge-preview-summary').textContent = summary;
  const skippedList = $('knowledge-preview-skipped');
  skippedList.replaceChildren();
  for (const path of preview.secret_skipped || []) skippedList.append(el('li', '', path));
  if (secrets > skippedList.childNodes.length) skippedList.append(el('li', '', `……共 ${secrets} 个`));
  $('knowledge-preview-skipped-details').hidden = !secrets;
  $('knowledge-preview-skipped-details').open = false;
  const blocked = $('knowledge-preview-blocked');
  const stored = preview.blocked_existing_count || 0;
  blocked.textContent = stored
    ? `知识库里已有 ${stored} 个来源属于现在会跳过的文件，` + ($('knowledge-prune').checked
      ? '确认后会清理。' : '勾选“清理过时来源”再预演一次就能清理。')
      + '清理只删知识库里的块；内容以前已经发给嵌入接口，真的密钥请更换。' : '';
  blocked.hidden = !stored;

  const note = $('knowledge-preview-note');
  if (!preview.sources_known) {
    note.textContent = `未能读取现有来源（${preview.prune_error || 'Milvus 不可用'}），无法区分新增与替换，也不能清理。`;
    note.hidden = false;
  } else if (preview.file_count > preview.files.length) {
    note.textContent = `清单仅显示前 ${preview.files.length} 个文件，确认后会处理全部 ${preview.file_count} 个。`;
    note.hidden = false;
  } else {
    note.hidden = true;
  }

  const fileList = $('knowledge-preview-files');
  fileList.replaceChildren();
  for (const f of preview.files) {
    const label = f.error ? `失败：${f.error}`
      : `${f.chunks} 块${f.action === 'add' ? '（新增）' : f.action === 'replace' ? '（替换）' : ''}`;
    const notes = Array.isArray(f.notes) && f.notes.length ? `（${f.notes.join(' ')}）` : '';
    fileList.append(el('li', '', `${f.path} — ${label}${notes}`));
  }
  $('knowledge-preview-details').open = false;

  const pruneDetails = $('knowledge-preview-prune-details');
  const pruneList = $('knowledge-preview-prune');
  pruneList.replaceChildren();
  if (preview.prune && preview.prune.length) {
    for (const p of preview.prune) pruneList.append(el('li', '', `${p.source} — ${p.chunks} 块`));
    pruneDetails.hidden = false;
  } else {
    pruneDetails.hidden = true;
  }
  box.hidden = false;
}

function renderKnowledgeBuild(build) {
  const box = $('knowledge-progress');
  if (!build) { box.hidden = true; return; }
  const running = build.phase === 'running';
  const total = build.total || 0;
  const pct = total ? Math.min(100, Math.round((build.index / total) * 100)) : (running ? 0 : 100);
  $('knowledge-bar-fill').style.width = `${pct}%`;
  const phaseLabel = KNOWLEDGE_PHASES[build.phase] || build.phase;
  let text = `${phaseLabel}：${build.index}/${total} 个文件，成功 ${build.done}（${build.chunks} 块），失败 ${build.failed}`;
  if (build.current) text += ` · 当前：${build.current}`;
  if (build.pruned || build.prune_failed) {
    text += ` · 清理 ${build.pruned} 个（${build.pruned_chunks} 块）`;
    if (build.prune_failed) text += `，清理失败 ${build.prune_failed}`;
  } else if (build.prune_skipped) {
    text += ' · 已跳过清理';
  }
  $('knowledge-progress-text').textContent = text;
  $('knowledge-cancel-btn').hidden = !running;
  $('knowledge-cancel-btn').disabled = false;

  const hint = $('knowledge-progress-hint');
  hint.textContent = build.stop_hint || '';
  hint.hidden = !build.stop_hint;

  const failList = $('knowledge-progress-failures');
  failList.replaceChildren();
  for (const item of build.failures || []) {
    failList.append(el('li', '', `${item.path}（${item.reason}）`));
  }
  failList.hidden = failList.childNodes.length === 0;
  box.hidden = false;
}

async function loadKnowledgeBuild() {
  try {
    const data = await api('/api/knowledge/builds/current');
    renderKnowledgeBuild(data.build);
    if (data.build && data.build.phase === 'running') startKnowledgePoll();
    else stopKnowledgePoll();
  } catch (e) { /* ignore when disabled */ }
}

function startKnowledgePoll() {
  stopKnowledgePoll();
  state.knowledgePoll = setInterval(async () => {
    try {
      const data = await api('/api/knowledge/builds/current');
      renderKnowledgeBuild(data.build);
      if (!data.build || data.build.phase !== 'running') {
        stopKnowledgePoll();
        await loadKnowledgeSources();
      }
    } catch (e) {
      stopKnowledgePoll();
    }
  }, 1000);
}

$('toggle-knowledge').addEventListener('click', () => {
  openKnowledgePanel().catch((e) => toast(e.message));
});
$('close-knowledge').addEventListener('click', closePanels);
$('knowledge-refresh').addEventListener('click', () => {
  Promise.allSettled([loadKnowledgeStatus(), loadKnowledgeSources()]);
});
$('knowledge-filter').addEventListener('input', renderKnowledgeSources);
$('knowledge-pick').addEventListener('click', async () => {
  const btn = $('knowledge-pick');
  knowledgeError('');
  btn.disabled = true;
  btn.textContent = '请在弹出的窗口里选择…';
  try {
    const initial = $('knowledge-dir').value.trim() || null;
    const check = await api('/api/workspace/pick', {method: 'POST', body: initial ? {initial} : {}});
    if (check.path) $('knowledge-dir').value = check.path;
  } catch (e) {
    if (e.status !== 401) knowledgeError(e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = '选择目录';
  }
});
$('knowledge-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  knowledgeError('');
  const directory = $('knowledge-dir').value.trim();
  if (!directory) { knowledgeError('请填写目录路径。'); return; }
  const exclude = $('knowledge-exclude').value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  const prune = $('knowledge-prune').checked;
  const btn = $('knowledge-preview-btn');
  // A new preview replaces the old one, so a failed one cannot leave a stale "confirm" behind.
  state.knowledgePreview = null;
  $('knowledge-preview').hidden = true;
  btn.disabled = true;
  btn.textContent = '预演中…';
  try {
    const preview = await api('/api/knowledge/previews', {method: 'POST', body: {directory, exclude, prune}});
    renderKnowledgePreview(preview);
  } catch (e) {
    if (e.status !== 401) knowledgeError(e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = '预演';
  }
});
$('knowledge-confirm-btn').addEventListener('click', async () => {
  const preview = state.knowledgePreview;
  if (!preview) return;
  const msg = `确认写入 ${preview.file_count} 个文件（共 ${preview.total_chunks} 块）？确认后会调用嵌入接口，按块计费。`;
  if (!window.confirm(msg)) return;
  knowledgeError('');
  const btn = $('knowledge-confirm-btn');
  btn.disabled = true;
  try {
    const build = await api('/api/knowledge/builds', {method: 'POST', body: {preview_id: preview.preview_id}});
    renderKnowledgePreview(null);
    renderKnowledgeBuild(build);
    if (build.phase === 'running') startKnowledgePoll();
    else await loadKnowledgeSources();
  } catch (e) {
    if (e.status !== 401) knowledgeError(e.message);
  } finally {
    btn.disabled = false;
  }
});
$('knowledge-cancel-btn').addEventListener('click', async () => {
  $('knowledge-cancel-btn').disabled = true;
  try {
    const data = await api('/api/knowledge/builds/current/cancel', {method: 'POST'});
    if (data.build) renderKnowledgeBuild(data.build);
  } catch (e) {
    if (e.status !== 401) knowledgeError(e.message);
    $('knowledge-cancel-btn').disabled = false;
  }
});

// ---- start ----------------------------------------------------------------------------

async function start() {
  await refreshHealth();
  $('login').hidden = true;
  $('app').hidden = false;
  const sessions = await loadSessions();
  if (sessions.length) await openSession(sessions[0].session_id);
  else newSession();
}

$('toggle-notify').addEventListener('click', toggleNotify);
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') {
    document.title = BASE_TITLE;
    closeActiveNotice();
    // Scheduled tasks end while nobody is looking (D-139).
    if (!$('app').hidden && state.schedules.length) refreshHealth().catch(() => {});
  }
});

state.token = saved(TOKEN_KEY, '');
renderNotifyButton();
start().catch((e) => { if (e.status !== 401) showLogin(e.message); });
