// The only place in the client that produces HTML (docs/desktop_client_plan.md section 6).
//
// Model text is rendered by markdown-it with raw HTML turned off, then cleaned by DOMPurify against
// a fixed list of tags and attributes. Links keep only http and https targets and are opened by Go in
// the system browser (the click is handled by the page, see linkTarget). Images are kept only as the
// data: SVG pictures made here; an SVG shown through <img> runs no scripts and loads nothing.
// client/check.ps1 refuses innerHTML or {@html} anywhere else.

import MarkdownIt from 'markdown-it'
import DOMPurify from 'dompurify'
import hljs from 'highlight.js/lib/core'
import bash from 'highlight.js/lib/languages/bash'
import css from 'highlight.js/lib/languages/css'
import diff from 'highlight.js/lib/languages/diff'
import go from 'highlight.js/lib/languages/go'
import java from 'highlight.js/lib/languages/java'
import javascript from 'highlight.js/lib/languages/javascript'
import json from 'highlight.js/lib/languages/json'
import markdownLang from 'highlight.js/lib/languages/markdown'
import plaintext from 'highlight.js/lib/languages/plaintext'
import powershell from 'highlight.js/lib/languages/powershell'
import python from 'highlight.js/lib/languages/python'
import rust from 'highlight.js/lib/languages/rust'
import sql from 'highlight.js/lib/languages/sql'
import typescript from 'highlight.js/lib/languages/typescript'
import xml from 'highlight.js/lib/languages/xml'
import yaml from 'highlight.js/lib/languages/yaml'
import c from 'highlight.js/lib/languages/c'
import cpp from 'highlight.js/lib/languages/cpp'

for (const [name, language] of Object.entries({
  bash, css, diff, go, java, javascript, json, markdown: markdownLang, plaintext, powershell, python, rust, sql,
  typescript, xml, yaml, c, cpp,
})) {
  hljs.registerLanguage(name, language)
}

const SVG_LIMIT = 500_000
const SVG_NS = 'http://www.w3.org/2000/svg'

function escapeHtml(text: string): string {
  return text.replace(/[&<>"']/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch]!)
}

/** The SVG in a code block, with the namespace <img> needs; null when it is not one. */
export function svgSource(code: string): string | null {
  const start = code.search(/<svg[\s>]/i)
  const end = code.toLowerCase().lastIndexOf('</svg>')
  if (start < 0 || end < start || code.length > SVG_LIMIT) return null
  const svg = code.slice(start, end + 6)
  return /^<svg[^>]*\sxmlns\s*=/i.test(svg) ? svg : svg.replace(/^<svg/i, `<svg xmlns="${SVG_NS}"`)
}

function codeBlock(code: string, language: string): string {
  const known = language && hljs.getLanguage(language) ? language : ''
  const body = known ? hljs.highlight(code, { language: known, ignoreIllegals: true }).value : escapeHtml(code)
  const label = escapeHtml(language || 'code')
  return `<div class="codeblock"><div class="codeblock-head"><span>${label}</span>`
    + `<button type="button" class="mini-btn" data-action="copy-code">复制</button></div>`
    + `<pre><code class="hljs">${body}</code></pre></div>`
}

function svgFigure(code: string): string | null {
  const svg = svgSource(code)
  if (!svg) return null
  const src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg)
  return `<figure class="svg-figure"><div class="svg-frame"><img alt="SVG 图片" src="${escapeHtml(src)}"></div>`
    + `<figcaption class="svg-bar"><span>SVG 图片</span>`
    + `<button type="button" class="mini-btn" data-action="toggle-code">查看代码</button></figcaption>`
    + `<div class="svg-code" hidden>${codeBlock(svg, 'svg')}</div></figure>`
}

const md = new MarkdownIt({ html: false, linkify: true, breaks: false, typographer: false })

md.renderer.rules.fence = (tokens, idx) => {
  const token = tokens[idx]
  const language = token.info.trim().split(/\s+/)[0]?.toLowerCase() ?? ''
  const code = token.content.replace(/\n$/, '')
  const looksSvg = /^\s*(<\?xml[^>]*>\s*)?(<!--[\s\S]*?-->\s*)*<svg[\s>]/i.test(code)
  if (looksSvg && ['', 'svg', 'xml', 'html'].includes(language)) {
    const figure = svgFigure(code)
    if (figure) return figure
  }
  return codeBlock(code, language)
}
md.renderer.rules.code_block = (tokens, idx) => codeBlock(tokens[idx].content.replace(/\n$/, ''), '')

// [ref:N] markers stay text in M1; citation cards come with the knowledge panel (plan section 12).

const ALLOWED_TAGS = [
  'p', 'br', 'hr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'strong', 'em', 'del', 's', 'code', 'pre', 'blockquote',
  'ul', 'ol', 'li', 'a', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'span', 'div', 'button', 'figure',
  'figcaption', 'img',
]
const ALLOWED_ATTR = ['href', 'title', 'class', 'type', 'data-action', 'alt', 'src', 'hidden', 'start', 'align', 'style']

let hooked = false
function hook(): void {
  if (hooked) return
  hooked = true
  DOMPurify.addHook('uponSanitizeAttribute', (node, data) => {
    // The buttons this file makes; data-* is otherwise not kept.
    if (data.attrName === 'data-action') {
      data.forceKeepAttr = node.nodeName === 'BUTTON' && (data.attrValue === 'copy-code' || data.attrValue === 'toggle-code')
      if (!data.forceKeepAttr) data.keepAttr = false
    }
    // style only for table cell alignment from markdown-it
    if (data.attrName === 'style') {
      const ok = (node.nodeName === 'TH' || node.nodeName === 'TD') && /^text-align:(left|right|center)$/.test(data.attrValue)
      if (!ok) data.keepAttr = false
    }
  })
  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    if (node.nodeName === 'A') {
      const href = node.getAttribute('href') ?? ''
      if (/^https?:\/\//i.test(href)) {
        node.setAttribute('rel', 'noopener noreferrer')
        node.setAttribute('data-action', 'open-link')
      } else {
        node.removeAttribute('href')
      }
    }
    if (node.nodeName === 'IMG') {
      const src = node.getAttribute('src') ?? ''
      if (!src.startsWith('data:image/svg+xml')) node.remove()
    }
    if (node.nodeName === 'BUTTON') {
      const action = node.getAttribute('data-action')
      if (action !== 'copy-code' && action !== 'toggle-code') node.remove()
    }
  })
}

/** Model or user text as cleaned HTML. */
export function renderMarkdown(text: string): string {
  hook()
  const html = md.render(String(text ?? ''))
  return DOMPurify.sanitize(html, {
    ALLOWED_TAGS,
    ALLOWED_ATTR,
    ALLOW_DATA_ATTR: false,
    ADD_ATTR: ['rel', 'data-action'],
    ALLOWED_URI_REGEXP: /^(?:https?:|data:image\/svg\+xml)/i,
  })
}

export interface MarkdownHandlers {
  openLink(href: string): void
  copy(text: string): Promise<boolean> | boolean
}

/** Svelte attachment: render text into the node and handle its links and buttons. Re-runs when
 * the text changes. */
export function markdown(text: string, handlers: MarkdownHandlers) {
  return (node: HTMLElement) => {
    node.innerHTML = renderMarkdown(text)
    const click = (event: MouseEvent) => {
      const target = (event.target as Element | null)?.closest('[data-action]')
      if (!target || !node.contains(target)) return
      const action = target.getAttribute('data-action')
      if (action === 'open-link') {
        event.preventDefault()
        const href = target.getAttribute('href')
        if (href) handlers.openLink(href)
      } else if (action === 'copy-code') {
        const code = target.closest('.codeblock')?.querySelector('pre code')?.textContent ?? ''
        void Promise.resolve(handlers.copy(code)).then((ok) => {
          target.textContent = ok ? '已复制' : '复制失败'
          setTimeout(() => { target.textContent = '复制' }, 1500)
        })
      } else if (action === 'toggle-code') {
        const source = target.closest('figure')?.querySelector('.svg-code') as HTMLElement | null
        if (source) {
          source.hidden = !source.hidden
          target.textContent = source.hidden ? '查看代码' : '收起代码'
        }
      }
    }
    node.addEventListener('click', click)
    return () => node.removeEventListener('click', click)
  }
}
