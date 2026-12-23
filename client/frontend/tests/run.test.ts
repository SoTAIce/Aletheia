import { describe, expect, it } from 'vitest'
import { applyEvent, approvalFrom, newLiveRun } from '../src/lib/run'

describe('applyEvent', () => {
  it('follows route, plan, steps and the final answer', () => {
    const run = newLiveRun('r1')
    expect(applyEvent(run, 'route', { mode: 'single', options: { runner: 'loop' }, read_only: true })).toBeNull()
    expect(run.route).toBe('普通模式（单一循环），只读')
    expect(run.status).toBe('正在执行，不单独规划步骤')
    applyEvent(run, 'plan', { revision: 1, steps: ['读文件', '回答'], step_ids: ['s1', 's2'] })
    expect(run.steps.map((s) => s.state)).toEqual(['active', 'pending'])
    applyEvent(run, 'step', { step_id: 's1', outcome: 'succeeded', seconds: 1.5, tools: [{ tool: 'read_file', success: true }, { tool: 'x', success: false }] })
    expect(run.steps[0]).toMatchObject({ state: 'done', meta: '完成，1.5 秒', tools: [{ name: 'read_file', ok: true }, { name: 'x', ok: false }] })
    expect(run.steps[1].state).toBe('active')
    const finished = applyEvent(run, 'completed', { task_id: 't1', content: '答案', usage: { model_calls: 2 }, changes: [{ path: 'a' }], outputs: [] })
    expect(finished).toMatchObject({ status: 'completed', reply: '答案', task_id: 't1', usage: { model_calls: 2 } })
    expect(run.steps[1].state).toBe('pending')
  })

  it('adds a step for a loop step without a plan', () => {
    const run = newLiveRun('r1')
    applyEvent(run, 'step', { step: 1, outcome: 'failed', seconds: 2, tools: [] })
    expect(run.steps).toHaveLength(1)
    expect(run.steps[0]).toMatchObject({ title: '第 1 步', state: 'fail' })
  })

  it('shows the fixed step names in Chinese and keeps every other name', () => {
    const run = newLiveRun('r1')
    applyEvent(run, 'plan', { revision: 1, steps: ['Deliver the active goal in one agent loop.', 'a', 'constructor'], step_ids: ['1', '2', '3'] })
    expect(run.steps.map((s) => s.title)).toEqual(['在一个循环里完成任务', 'a', 'constructor'])
  })

  it('replans: keeps finished steps and notes the revision', () => {
    const run = newLiveRun('r1')
    applyEvent(run, 'plan', { revision: 1, steps: ['a', 'b'], step_ids: ['1', '2'] })
    applyEvent(run, 'step', { step_id: '1', outcome: 'succeeded', seconds: 1, tools: [] })
    applyEvent(run, 'plan', { revision: 2, steps: ['c'], step_ids: ['3'] })
    expect(run.steps.map((s) => s.title)).toEqual(['a', 'c'])
    expect(run.notes).toEqual(['第 2 次规划'])
  })

  it('blocked, failed and cancelled are final', () => {
    expect(applyEvent(newLiveRun('r'), 'blocked', { task_id: 't', question: '哪一句？' })).toMatchObject({ status: 'blocked', reply: '哪一句？', question: '哪一句？' })
    expect(applyEvent(newLiveRun('r'), 'failed', { code: 'task_failed', message: '没做完' })).toMatchObject({ status: 'failed', message: '没做完' })
    expect(applyEvent(newLiveRun('r'), 'cancelled', {})).toMatchObject({ status: 'cancelled' })
    expect(applyEvent(newLiveRun('r'), 'something_new', {})).toBeNull()
  })

  it('shows persona, instructions, command and unavailable MCP servers', () => {
    const run = newLiveRun('r1')
    applyEvent(run, 'persona', { persona_id: 'p', name: '写手', chars: 12, used: ['mode'], skipped: [] })
    applyEvent(run, 'instructions', { status: 'loaded', file: 'AGENTS.md', chars: 100 })
    applyEvent(run, 'command', { name: 'review', write: false })
    applyEvent(run, 'mcp_server', { result: 'unavailable', server: 'notes', error: 'OSError' })
    expect(run.persona).toBe('人设：写手（指令 12 字），用了它的默认设置：执行模式')
    expect(run.instructions).toBe('本次任务带了项目说明 AGENTS.md（100 字）')
    expect(run.command).toBe('命令 /review：只读')
    expect(run.notes).toEqual(['用户服务 notes 这次没能启动（OSError），它的工具不可用'])
  })

  it('approval cards: asked, then answered', () => {
    const run = newLiveRun('r1')
    applyEvent(run, 'approval_required', {
      approval_id: 'a1', tool: 'write_file', args_summary: { path: 'x.py', content: { chars: 1200 } },
      args_preview: { path: 'x.py', overwrite: false, content: { text: 'print(1)', chars: 8 } },
    })
    expect(run.status).toBe('等待你确认')
    expect(run.approvals[0]).toMatchObject({ id: 'a1', what: '写入文件：x.py，1,200 字符', tainted: false, result: null })
    expect(run.approvals[0].preview.map((p) => p.label)).toEqual(['路径', '覆盖已有文件', '写入内容'])
    applyEvent(run, 'approval_resolved', { approval_id: 'a1', decision: 'deny' })
    expect(run.approvals[0].result).toBe('已拒绝')
  })
})

describe('approvalFrom', () => {
  it('words the outside-content question (D-118)', () => {
    const card = approvalFrom({ approval_id: 'a', tool: 'search_web', reason: 'tainted', source: 'fetch_url', args_preview: { query: 'abc' } })
    expect(card.tainted).toBe(true)
    expect(card.title).toBe('本任务读过外部内容（来自 fetch_url），这次调用会把参数发到本机以外，需要你确认')
    expect(card.what).toBe('调用 search_web')
    expect(card.preview).toEqual([{ label: 'query', text: 'abc', chars: 3, omitted: 0 }])
  })

  it('a permission rule names itself', () => {
    expect(approvalFrom({ approval_id: 'a', tool: 'run_tests', rule: 'tests-ask' }).title).toBe('规则 tests-ask 要求确认')
  })
})
