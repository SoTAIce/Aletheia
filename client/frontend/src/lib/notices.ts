// Fixed host texts shown with an answer. They must match the backend and the web page:
// app/agent/runtime.py (UNVERIFIED_NOTICE, CUT_SHORT_NOTICES, JSON_ANSWER_NOTICE) and
// app/api/static/app.js. tests/notices.test.ts compares them with runtime.py.

export const UNVERIFIED_NOTICE = '注意：这次改了文件，但最后一次修改之后没有通过的运行，结果未经验证。'
const BUDGET_NOTICE = '注意：这次任务用完了工具调用额度，最后的回答是额度用完后直接给出的，可能没有做完。'
export const CUT_SHORT_NOTICES: Record<string, string> = {
  rounds: BUDGET_NOTICE,
  calls: BUDGET_NOTICE,
  stall: '注意：这次任务反复读同样的内容，宿主让它提前收尾，最后的回答可能没有做完。',
}
export const JSON_ANSWER_NOTICE = '注意：回答是一段 JSON，不是纯文字，可能没有回答你的问题。'
export const CANCELLED_NOTE = '任务已停止。停止前调用过的工具可能已经产生了副作用。'
export const FAILED_NOTE = '任务没有完成，可以换个说法或拆小一点再试。'

export interface Usage {
  model_calls?: number
  total_tokens?: number
  prompt_tokens?: number
  cached_prompt_tokens?: number
  calls_with_cache_report?: number
  seconds?: number
  unverified_changes?: boolean
  cut_short?: string
  json_answer?: boolean
  taint?: { source?: string; asked?: number; denied?: number }
  provider?: { notice?: string }
}

/** The notes under a completed answer, in the web page's order. */
export function answerNotices(status: string, usage: Usage | null | undefined): string[] {
  if (!usage) return []
  const notes: string[] = []
  if (status === 'completed') {
    if (usage.unverified_changes === true) notes.push(UNVERIFIED_NOTICE)
    if (typeof usage.cut_short === 'string' && CUT_SHORT_NOTICES[usage.cut_short]) notes.push(CUT_SHORT_NOTICES[usage.cut_short])
    if (usage.json_answer === true) notes.push(JSON_ANSWER_NOTICE)
  }
  if (usage.provider && typeof usage.provider.notice === 'string') notes.push(usage.provider.notice)
  return notes
}

const INSTRUCTION_REASONS: Record<string, string> = {
  link: '是符号链接或目录联接',
  not_file: '不是普通文件',
  outside: '真实路径不在工作目录内',
  closed: '在禁止读写的目录里',
  too_large: '文件超过大小上限',
  not_utf8: '不是 UTF-8 编码',
  error: '读取失败',
}

export function instructionsNotice(event: Record<string, unknown>): string {
  const file = String(event.file ?? '')
  if (event.status === 'loaded') {
    return `本次任务带了项目说明 ${file}（${Number(event.chars) || 0} 字）` + (event.truncated ? '，超过 8000 字的部分没带上' : '')
  }
  if (event.status === 'unconfirmed') return `这个目录有项目说明 ${file}，还没确认，这次没带上（在输入框上方确认）`
  if (event.status === 'changed') return `项目说明 ${file} 改过了，需要重新确认，这次没带上`
  if (event.status === 'unreadable') {
    return `项目说明 ${file} 读不了（${INSTRUCTION_REASONS[String(event.reason)] ?? '读取失败'}），这次没带上`
  }
  return ''
}

const PERSONA_OPTION_NAMES: Record<string, string> = { mode: '执行模式', write: '写文件', use_memory: '长期记忆', workspace: '工作目录' }

export function personaNotice(event: Record<string, unknown>): string {
  const used = Array.isArray(event.used) ? (event.used as string[]) : []
  const skipped = Array.isArray(event.skipped) ? (event.skipped as string[]) : []
  if (event.persona_id === 'default' && !event.chars && !used.length && !skipped.length) return ''
  let line = `人设：${String(event.name ?? '')}（指令 ${Number(event.chars) || 0} 字）`
  if (used.length) line += '，用了它的默认设置：' + used.map((k) => PERSONA_OPTION_NAMES[k] ?? k).join('、')
  if (skipped.length) line += '；这些默认设置这次用不了：' + skipped.map((k) => PERSONA_OPTION_NAMES[k] ?? k).join('、')
  return line
}

export function commandNotice(event: Record<string, unknown>): string {
  const parts: string[] = []
  if (event.write === false) parts.push('只读')
  if (event.write === true) parts.push('会改文件')
  if (event.mode === 'single') parts.push('普通模式')
  if (event.mode === 'team') parts.push('团队模式')
  return `命令 /${String(event.name ?? '')}` + (parts.length ? '：' + parts.join('，') : '')
}

export const CHANGE_STATUS_LABELS: Record<string, string> = { added: '新增', modified: '修改', deleted: '删除' }
