import { describe, expect, it } from 'vitest'
import { renderMarkdown, svgSource } from '../src/lib/markdown'

function dom(html: string): HTMLElement {
  const box = document.createElement('div')
  box.innerHTML = html
  return box
}

describe('renderMarkdown', () => {
  it('keeps ordinary markdown', () => {
    const box = dom(renderMarkdown('# 标题\n\n**粗** *斜* `code`\n\n- a\n- b\n\n> 引用'))
    expect(box.querySelector('h1')?.textContent).toBe('标题')
    expect(box.querySelector('strong')?.textContent).toBe('粗')
    expect(box.querySelectorAll('li')).toHaveLength(2)
    expect(box.querySelector('blockquote')).not.toBeNull()
  })

  it('shows raw HTML as text, never as markup', () => {
    const html = renderMarkdown('<script>alert(1)</script><img src=x onerror=alert(1)><b onclick="x()">b</b>')
    const box = dom(html)
    expect(box.querySelector('script, img, b')).toBeNull()
    expect(box.textContent).toContain('<script>alert(1)</script>')
    expect(html).not.toMatch(/<script|<img|<b /i)
    for (const node of box.querySelectorAll('*')) expect([...node.attributes].map((a) => a.name)).toEqual([])
  })

  it('keeps only http and https links, marked for the system browser', () => {
    const box = dom(renderMarkdown('[a](https://example.org/x) [b](javascript:alert(1)) [c](file:///C:/x) [d](data:text/html,x) [e](/relative)'))
    const links = [...box.querySelectorAll('a')]
    const withHref = links.filter((a) => a.hasAttribute('href'))
    expect(withHref.map((a) => a.getAttribute('href'))).toEqual(['https://example.org/x'])
    expect(withHref[0].getAttribute('data-action')).toBe('open-link')
    expect(withHref[0].getAttribute('rel')).toBe('noopener noreferrer')
    for (const a of links) expect(a.getAttribute('href') ?? '').not.toMatch(/javascript:|file:|data:/i)
  })

  it('drops images except the SVG pictures it makes itself', () => {
    const box = dom(renderMarkdown('![x](https://example.org/a.png) ![y](data:image/png;base64,AAAA)'))
    expect(box.querySelector('img')).toBeNull()
  })

  it('highlights code blocks and adds a copy button', () => {
    const box = dom(renderMarkdown('```python\ndef f():\n    return "<b>"\n```'))
    const block = box.querySelector('.codeblock')!
    expect(block.querySelector('.codeblock-head span')?.textContent).toBe('python')
    expect(block.querySelector('button')?.getAttribute('data-action')).toBe('copy-code')
    expect(block.querySelector('code')?.textContent).toBe('def f():\n    return "<b>"')
    expect(block.querySelector('code b')).toBeNull()
    expect(block.querySelector('.hljs-keyword')).not.toBeNull()
  })

  it('escapes an unknown language label and its code', () => {
    const box = dom(renderMarkdown('```<img src=x onerror=1>\n<i>x</i>\n```'))
    expect(box.querySelector('img, i')).toBeNull()
    expect(box.querySelector('code')?.textContent).toBe('<i>x</i>')
  })

  it('shows an SVG block as an image from a data URL', () => {
    const box = dom(renderMarkdown('```svg\n<svg viewBox="0 0 10 10"><script>alert(1)</script><circle r="4"/></svg>\n```'))
    const img = box.querySelector('figure img')!
    expect(img.getAttribute('src')).toMatch(/^data:image\/svg\+xml;charset=utf-8,/)
    expect(decodeURIComponent(img.getAttribute('src')!)).toContain('xmlns="http://www.w3.org/2000/svg"')
    expect(box.querySelector('script')).toBeNull()
    expect(box.querySelector('[data-action="toggle-code"]')).not.toBeNull()
  })

  it('keeps table alignment and nothing else from style', () => {
    const box = dom(renderMarkdown('| a | b |\n|:-:|--:|\n| 1 | 2 |'))
    expect(box.querySelector('th')?.getAttribute('style')).toBe('text-align:center')
    expect(box.querySelectorAll('[style]').length).toBeGreaterThan(0)
    for (const node of box.querySelectorAll('[style]')) expect(node.getAttribute('style')).toMatch(/^text-align:/)
  })
})

describe('svgSource', () => {
  it('adds the namespace and refuses non-SVG or huge input', () => {
    expect(svgSource('<svg><g/></svg>')).toBe('<svg xmlns="http://www.w3.org/2000/svg"><g/></svg>')
    expect(svgSource('<div></div>')).toBeNull()
    expect(svgSource('<svg>' + 'x'.repeat(500_001) + '</svg>')).toBeNull()
  })
})
