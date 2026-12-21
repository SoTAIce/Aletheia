import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { answerNotices, CUT_SHORT_NOTICES, JSON_ANSWER_NOTICE, UNVERIFIED_NOTICE } from '../src/lib/notices'

// Run from client/frontend (npm test, check.ps1).
const runtime = readFileSync(resolve(process.cwd(), '../../app/agent/runtime.py'), 'utf-8')

describe('host notices', () => {
  it('use the same text as app/agent/runtime.py', () => {
    for (const text of [UNVERIFIED_NOTICE, JSON_ANSWER_NOTICE, ...Object.values(CUT_SHORT_NOTICES)]) {
      expect(runtime).toContain(text)
    }
  })

  it('appear only for a completed answer with the flag, provider notice always', () => {
    const usage = { unverified_changes: true, cut_short: 'stall', json_answer: true, provider: { notice: '换模型了' } }
    expect(answerNotices('completed', usage)).toEqual([UNVERIFIED_NOTICE, CUT_SHORT_NOTICES.stall, JSON_ANSWER_NOTICE, '换模型了'])
    expect(answerNotices('failed', usage)).toEqual(['换模型了'])
    expect(answerNotices('completed', { cut_short: 'odd' })).toEqual([])
    expect(answerNotices('completed', null)).toEqual([])
  })
})
