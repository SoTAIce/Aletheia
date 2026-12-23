import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { answerNotices, modeHint } from '../src/lib/notices'

// Run from client/frontend (npm test, check.ps1).
const backendTable = readFileSync(resolve(process.cwd(), '../../app/agent/notices.py'), 'utf-8')
const clientTable = readFileSync(resolve(process.cwd(), 'src/lib/notices.ts'), 'utf-8')

describe('host notices (D-127)', () => {
  it('show the texts the backend sent, in its order', () => {
    const usage = { notices: [{ code: 'json_answer', text: '甲' }, { code: 'provider', text: '乙' }] }
    expect(answerNotices(usage)).toEqual(['甲', '乙'])
  })

  it('skip malformed entries and show nothing without notices', () => {
    expect(answerNotices({ notices: [{ code: 'x' }, { text: '' }, null as never, { text: '丙' }] })).toEqual(['丙'])
    expect(answerNotices({ json_answer: true, unverified_changes: true })).toEqual([])
    expect(answerNotices(null)).toEqual([])
  })

  it('warn before a team writes code nobody can run (D-144)', () => {
    const team = { mode: 'team', write: true }
    expect(modeHint({ sandbox_available: false }, team)).toContain('没有开沙箱')
    expect(modeHint({ sandbox_available: true }, team)).toBe('')
    expect(modeHint({}, team)).toBe('')
    expect(modeHint({ sandbox_available: false }, { ...team, write: false })).toBe('')
    expect(modeHint({ sandbox_available: false }, { ...team, mode: 'auto' })).toBe('')
  })

  it('keep no copy of the backend texts', () => {
    const texts = [...backendTable.matchAll(/'(注意：[^']+)'/g)].map((m) => m[1])
    expect(texts.length).toBeGreaterThan(2)
    for (const text of texts) expect(clientTable).not.toContain(text)
  })
})
