// A live run as data: each event from the backend updates a LiveRun (applyEvent), and a final event
// turns it into a finished turn. Pure functions, so the rules are tested without a window
// (tests/run.test.ts). The texts follow LiveView in app/api/static/app.js.

import { commandNotice, instructionsNotice, personaNotice, type Usage } from './notices'

export type StepState = 'pending' | 'active' | 'done' | 'fail' | 'ask'

export interface LiveStep {
  id: string | null
  title: string
  state: StepState
  meta: string
  tools: { name: string; ok: boolean }[]
}

export interface Approval {
  id: string
  tool: string
  title: string
  what: string
  tainted: boolean
  preview: { label: string; text: string; chars: number; omitted: number }[]
  result: string | null
}

export interface LiveRun {
  runId: string
  status: string
  route: string
  persona: string
  instructions: string
  command: string
  notes: string[]
  steps: LiveStep[]
  approvals: Approval[]
}

export interface FinishedTurn {
  status: 'completed' | 'blocked' | 'failed' | 'cancelled'
  reply: string
  task_id: string | null
  message: string | null
  usage: Usage | null
  changes: unknown[]
  outputs: unknown[]
  question: string | null
}

export const FINAL_EVENTS = ['completed', 'blocked', 'failed', 'cancelled'] as const

const OUTCOME: Record<string, [StepState, string]> = {
  succeeded: ['done', '完成'], failed: ['fail', '失败'], timeout: ['fail', '超时'], blocked: ['ask', '需要你回答'],
}
// The fixed step names of app/agent/agent_loop.py (LOOP_STEP, TEAM_STEP), as shown (D-143).
const STEP_TITLES = new Map([
  ['Deliver the active goal in one agent loop.', '在一个循环里完成任务'],
  ['Deliver the active goal as one team task: the Team Lead delegates and verifies the work.',
   '团队协作完成任务，由负责人分派和核对'],
])
const APPROVAL_ACTIONS: Record<string, string> = {
  write_file: '写入文件', edit_file: '修改文件', run_python: '运行 Python 代码', run_tests: '运行测试',
}
export const APPROVAL_RESULTS: Record<string, string> = {
  allow: '已允许', allow_all: '已允许（本次运行都允许）', deny: '已拒绝', timeout: '没有及时回答，已拒绝',
}

export function newLiveRun(runId: string): LiveRun {
  return { runId, status: '正在理解你的需求', route: '', persona: '', instructions: '', command: '', notes: [],
           steps: [], approvals: [] }
}

function activateNext(run: LiveRun): void {
  for (const step of run.steps) if (step.state === 'active') step.state = 'pending'
  const next = run.steps.find((s) => s.state === 'pending')
  if (next) next.state = 'active'
}

function previewText(value: unknown): { text: string; chars: number; omitted: number } {
  if (value && typeof value === 'object' && typeof (value as { text?: unknown }).text === 'string') {
    const v = value as { text: string; chars?: number; omitted_chars?: number }
    return { text: v.text, chars: typeof v.chars === 'number' ? v.chars : Array.from(v.text).length,
             omitted: typeof v.omitted_chars === 'number' ? v.omitted_chars : 0 }
  }
  const text = typeof value === 'string' ? value : JSON.stringify(value) ?? ''
  return { text, chars: Array.from(text).length, omitted: 0 }
}

export function approvalFrom(event: Record<string, unknown>): Approval {
  const tool = String(event.tool ?? '')
  const args = (event.args_summary ?? {}) as Record<string, unknown>
  const details: string[] = []
  if (typeof args.path === 'string') details.push(args.path)
  const size = (args.content as { chars?: unknown } | undefined)?.chars
  if (typeof size === 'number') details.push(`${size.toLocaleString('zh-CN')} 字符`)
  const action = APPROVAL_ACTIONS[tool] ?? `调用 ${tool}`
  const tainted = event.reason === 'tainted'
  const title = tainted
    ? `本任务读过外部内容（来自 ${String(event.source ?? '未知')}），这次调用会把参数发到本机以外，需要你确认`
    : event.rule ? `规则 ${String(event.rule)} 要求确认` : '这一步要执行有副作用的操作，需要你确认'
  const preview: Approval['preview'] = []
  const raw = event.args_preview
  if (raw && typeof raw === 'object') {
    const p = raw as Record<string, unknown>
    const show = (label: string, value: unknown) => preview.push({ label, ...previewText(value) })
    if ('path' in p) show('路径', p.path)
    if (tool === 'write_file') {
      if ('overwrite' in p) show('覆盖已有文件', p.overwrite === true ? '是' : '否')
      if ('content' in p) show('写入内容', p.content)
    } else if (tool === 'edit_file') {
      if ('old' in p) show('替换前', p.old)
      if ('new' in p) show('替换后', p.new)
      if ('replace_all' in p) show('全部替换', p.replace_all === true ? '是' : '否')
    } else if (tool === 'run_python') {
      if ('args' in p) {
        const a = p.args as { items?: unknown } | undefined
        show('参数', Array.isArray(a?.items) ? a!.items : a)
      }
    } else if (tool !== 'run_tests') {
      for (const [key, value] of Object.entries(p)) if (key !== 'path') show(key, value)
    }
  }
  return { id: String(event.approval_id ?? ''), tool, title, what: details.length ? `${action}：${details.join('，')}` : action,
           tainted, preview, result: null }
}

/** Apply one event. Returns the finished turn for a final event, otherwise null. */
export function applyEvent(run: LiveRun, type: string, event: Record<string, unknown>): FinishedTurn | null {
  switch (type) {
    case 'persona':
      run.persona = personaNotice(event)
      return null
    case 'instructions':
      run.instructions = instructionsNotice(event)
      return null
    case 'command':
      run.command = commandNotice(event)
      return null
    case 'route': {
      const options = (event.options ?? {}) as { runner?: string }
      const loop = event.mode !== 'team' && options.runner === 'loop'
      run.route = (event.mode === 'team' ? '团队模式' : '普通模式' + (loop ? '（单一循环）' : '（按计划）'))
        + (event.read_only ? '，只读' : '')
      run.status = loop ? '正在执行，不单独规划步骤' : '正在规划步骤'
      return null
    }
    case 'plan': {
      const titles = Array.isArray(event.steps) ? (event.steps as unknown[]).map((s) => STEP_TITLES.get(String(s)) ?? String(s)) : []
      const ids = Array.isArray(event.step_ids) ? (event.step_ids as unknown[]) : []
      if (Number(event.revision) > 1) {
        run.steps = run.steps.filter((s) => s.state === 'done' || s.state === 'fail')
        run.notes.push(`第 ${Number(event.revision)} 次规划`)
      }
      titles.forEach((title, n) => run.steps.push({ id: ids[n] == null ? null : String(ids[n]), title, state: 'pending', meta: '', tools: [] }))
      run.status = `共 ${titles.length} 步，正在执行`
      activateNext(run)
      return null
    }
    case 'step': {
      let step = run.steps.find((s) => s.id !== null && s.id === event.step_id) ?? run.steps.find((s) => s.state === 'active')
      if (!step) {
        step = { id: event.step_id == null ? null : String(event.step_id), title: `第 ${Number(event.step) || run.steps.length + 1} 步`,
                 state: 'pending', meta: '', tools: [] }
        run.steps.push(step)
      }
      const outcome = String(event.outcome ?? '')
      const [state, text] = OUTCOME[outcome] ?? ['fail', outcome]
      step.state = state
      step.meta = `${text}，${String(event.seconds ?? '')} 秒`
      const tools = Array.isArray(event.tools) ? (event.tools as { tool?: unknown; success?: unknown }[]) : []
      step.tools = tools.map((t) => ({ name: String(t.tool ?? ''), ok: t.success === true }))
      if (outcome === 'succeeded') activateNext(run)
      return null
    }
    case 'approval_required':
      run.approvals.push(approvalFrom(event))
      run.status = '等待你确认'
      return null
    case 'approval_resolved': {
      const card = run.approvals.find((a) => a.id === event.approval_id)
      if (card) {
        const decision = String(event.decision ?? '')
        card.result = card.tainted && decision === 'allow_all' ? '已允许（本任务都允许对外发送）' : APPROVAL_RESULTS[decision] ?? decision
      }
      run.status = '正在执行'
      return null
    }
    case 'mcp_server':
      if (event.result === 'unavailable') {
        run.notes.push(`用户服务 ${String(event.server ?? '')} 这次没能启动（${String(event.error ?? 'Error')}），它的工具不可用`)
      }
      return null
    default:
      if (!(FINAL_EVENTS as readonly string[]).includes(type)) return null
      for (const step of run.steps) if (step.state === 'active') step.state = 'pending'
      return {
        status: type as FinishedTurn['status'],
        reply: String(event.content ?? event.question ?? ''),
        task_id: typeof event.task_id === 'string' ? event.task_id : null,
        message: typeof event.message === 'string' ? event.message : null,
        usage: event.usage && typeof event.usage === 'object' ? (event.usage as Usage) : null,
        changes: Array.isArray(event.changes) ? event.changes : [],
        outputs: Array.isArray(event.outputs) ? event.outputs : [],
        question: typeof event.question === 'string' ? event.question : null,
      }
  }
}
