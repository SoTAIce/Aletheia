// The window's state and what the user can do with it. Follows the web page's rules
// (app/api/static/app.js): same requests, same options, same workspace checks. Nothing is stored in
// the page between launches; settings that should persist come with the settings panel (M2).

import { Clipboard } from '@wailsio/runtime'
import { NativeService } from '../../bindings/aletheia/client'
import { api, ApiError, followRun } from './api'
import { newId } from './format'
import type { Usage } from './notices'
import { applyEvent, newLiveRun, type FinishedTurn, type LiveRun } from './run'

export interface Session {
  session_id: string
  last_message?: string
  updated_at?: string
}

export interface SearchResult {
  session_id: string
  turn_id?: string
  created_at?: string
  snippet?: string
  status?: string
  persona_name?: string
}

export interface Turn {
  turn_id?: string
  user: string
  status: string
  reply?: string
  created_at?: string
  finished_at?: string
  task_id?: string | null
  resumable?: boolean
  usage?: Usage | null
  changes?: unknown[]
  outputs?: unknown[]
  message?: string | null
}

export interface Caps {
  modes: string[]
  default_mode: string
  runners: string[]
  default_runner: string
  write_available: boolean
  write_default: boolean
  memory_available: boolean
  memory_default: boolean
  sandbox_available?: boolean
  workspace_available?: boolean
  default_workspace?: string | null
  system_drive?: string
}

export interface Options {
  mode: string
  runner: string
  write: boolean
  memory: boolean
}

export interface Place {
  path: string
  confirmed: boolean
}

export interface Attachment {
  ref: string
  name: string
  chars: number
  notes?: string[]
}

export interface Instructions {
  status: string
  file?: string
  chars?: number
  text?: string
  truncated?: boolean
  digest?: string
}

export interface WorkspaceCheck {
  path: string
  problem?: string | null
  message?: string
  system_drive?: boolean
}

export const MAX_ATTACHMENTS = 5
const MAX_ATTACHMENT_CHARS = 1_000_000
const MAX_ATTACHMENT_FILE_BYTES = 20 * 1024 * 1024
const EXTRACTED_ATTACHMENT_RE = /\.(pdf|docx|html|htm)$/i

class AppState {
  backend = $state('starting')
  backendMessage = $state('')
  ready = $state(false)

  sessions = $state<Session[]>([])
  filter = $state('')
  search = $state<{ query: string; results: SearchResult[]; truncated: boolean } | null>(null)

  session = $state<string | null>(null)
  turns = $state<Turn[]>([])
  /** The live run of the last turn, while it runs. */
  live = $state<LiveRun | null>(null)
  /** What a run showed while running (steps, approvals), kept under its finished turn. */
  traces = $state<Record<number, LiveRun>>({})
  waiting = $state<{ task_id: string; question: string } | null>(null)
  busy = $state(false)
  highlight = $state<string | null>(null)

  caps = $state<Caps | null>(null)
  options = $state<Options>({ mode: 'single', runner: 'loop', write: false, memory: false })
  place = $state<Place | null>(null)
  attachments = $state<Attachment[]>([])
  instructionsOn = $state(false)
  instructions = $state<Instructions | null>(null)
  longtermMemory = $state(false)

  /** Set while the system-drive question is open; answered by confirmSystemDrive. */
  driveQuestion = $state<{ path: string; drive: string; resolve: (yes: boolean) => void } | null>(null)

  toastText = $state('')
  private toastTimer: ReturnType<typeof setTimeout> | null = null
  private places = new Map<string, Place>()
  recentDirs = $state<string[]>([])
  private stopFollowing: (() => void) | null = null

  // ---- messages -------------------------------------------------------------------------

  toast(text: string): void {
    this.toastText = text
    if (this.toastTimer) clearTimeout(this.toastTimer)
    if (text) this.toastTimer = setTimeout(() => { this.toastText = '' }, 6000)
  }

  private report(error: unknown): void {
    this.toast(error instanceof Error ? error.message : '操作失败。')
  }

  // ---- backend ----------------------------------------------------------------------------

  setBackend(state: string, message: string): void {
    this.backend = state
    this.backendMessage = message
    const wasReady = this.ready
    this.ready = state === 'ready'
    if (this.ready && !wasReady) void this.start()
  }

  private async start(): Promise<void> {
    try {
      if (!this.session) this.newSession()
      await this.refreshHealth()
      void this.checkInstructions()   // now that the backend said whether project instructions are on
      await this.loadSessions()
    } catch (error) {
      this.report(error)
    }
  }

  async refreshHealth(): Promise<void> {
    const health = await api<Record<string, unknown>>('/api/health')
    this.longtermMemory = Boolean(health.longterm_memory)
    this.instructionsOn = Boolean(health.project_instructions)
    const caps = health.options as Caps | undefined
    if (!caps || !Array.isArray(caps.modes)) {
      this.caps = null
      return
    }
    const first = this.caps === null
    this.caps = caps
    if (first) {
      this.options = {
        mode: caps.modes.includes(caps.default_mode) ? caps.default_mode : caps.modes[0],
        runner: caps.runners?.includes(caps.default_runner) ? caps.default_runner : (caps.runners?.[0] ?? 'loop'),
        // Off at every launch, even when the backend offers writes (plan section 4: read-only by
        // default); the user turns it on per message. The web page starts from write_default.
        write: false,
        memory: caps.memory_available ? Boolean(caps.memory_default) : false,
      }
    }
  }

  // ---- sessions ---------------------------------------------------------------------------

  async loadSessions(): Promise<void> {
    const { sessions } = await api<{ sessions: Session[] }>('/api/sessions?limit=200')
    this.sessions = sessions
  }

  async runSearch(query: string): Promise<void> {
    const q = query.trim()
    if (!q) {
      this.search = null
      return
    }
    try {
      const data = await api<{ results?: SearchResult[]; truncated?: boolean }>(
        '/api/search?q=' + encodeURIComponent(q) + '&limit=20')
      this.search = { query: q, results: Array.isArray(data.results) ? data.results : [], truncated: Boolean(data.truncated) }
    } catch (error) {
      this.report(error)
    }
  }

  clearSearch(): void {
    this.filter = ''
    this.search = null
  }

  private resetConversation(): void {
    this.stopFollowing?.()
    this.stopFollowing = null
    this.live = null
    this.traces = {}
    this.waiting = null
    this.busy = false
    this.attachments = []
    this.toast('')
  }

  async openSession(sessionId: string, turnId?: string): Promise<void> {
    if (this.busy && this.session === sessionId) return
    this.resetConversation()
    this.session = sessionId
    this.place = this.places.get(sessionId) ?? null
    this.turns = []
    try {
      await this.loadTurns()
    } catch (error) {
      this.report(error)
    }
    this.highlight = turnId ?? null
    void this.checkInstructions()
  }

  newSession(): void {
    this.resetConversation()
    this.session = newId('client-')
    this.turns = []
    this.place = null
    void this.checkInstructions()
  }

  async loadTurns(): Promise<void> {
    const session = this.session
    if (!session) return
    const { turns } = await api<{ turns: Turn[] }>(`/api/sessions/${encodeURIComponent(session)}/turns?limit=100`)
    // The user may have switched sessions or sent a message while this was loading: then it is stale.
    if (this.session !== session || this.busy) return
    this.turns = turns
    const last = turns[turns.length - 1]
    this.waiting = null
    if (last && last.status === 'blocked') {
      if (last.resumable && last.task_id) this.waiting = { task_id: last.task_id, question: last.reply ?? '' }
      else this.toast('上面的问题已经不能接着回答了（服务重启过），请重新提问。')
    }
  }

  // ---- options and the working directory -------------------------------------------------

  setOption<K extends keyof Options>(key: K, value: Options[K]): void {
    this.options = { ...this.options, [key]: value }
  }

  /** The path of a directory the user typed or picked; true when it is now the working directory. */
  async useDir(raw: string): Promise<{ ok: boolean; error?: string }> {
    const path = raw.trim()
    if (!path) return { ok: false, error: '请填写目录路径。' }
    let check: WorkspaceCheck
    try {
      check = await api<WorkspaceCheck>('/api/workspace/check', { method: 'POST', body: { path } })
    } catch (error) {
      return { ok: false, error: error instanceof Error ? error.message : '检查失败。' }
    }
    if (check.problem) return { ok: false, error: check.message || '不能使用这个目录。' }
    if (check.system_drive && !(await this.confirmSystemDrive(check.path))) {
      this.toast('没有更换工作目录。')
      return { ok: true }
    }
    this.place = { path: check.path, confirmed: Boolean(check.system_drive) }
    this.recentDirs = [check.path, ...this.recentDirs.filter((p) => p !== check.path)].slice(0, 5)
    if (this.session && this.turns.length) this.places.set(this.session, this.place)
    await this.checkInstructions()
    return { ok: true }
  }

  async pickDir(initial: string): Promise<string> {
    try {
      return await NativeService.PickDirectory(initial || this.place?.path || this.caps?.default_workspace || '')
    } catch {
      this.toast('没能打开选择目录的窗口。')
      return ''
    }
  }

  clearDir(): void {
    this.place = null
    if (this.session) this.places.delete(this.session)
    void this.checkInstructions()
  }

  private confirmSystemDrive(path: string): Promise<boolean> {
    return new Promise((resolve) => {
      this.driveQuestion = { path, drive: this.caps?.system_drive || 'C:', resolve }
    })
  }

  answerSystemDrive(yes: boolean): void {
    const question = this.driveQuestion
    this.driveQuestion = null
    question?.resolve(yes)
  }

  async checkInstructions(): Promise<void> {
    if (!this.instructionsOn) {
      this.instructions = null
      return
    }
    const params = new URLSearchParams()
    if (this.place) {
      params.set('workspace', this.place.path)
      if (this.place.confirmed) params.set('workspace_confirmed', 'true')
    }
    const query = params.toString() ? '?' + params.toString() : ''
    try {
      this.instructions = await api<Instructions>('/api/instructions' + query)
    } catch {
      this.instructions = null
    }
  }

  async confirmInstructions(): Promise<string | null> {
    const info = this.instructions
    if (!info?.digest) return null
    try {
      this.instructions = await api<Instructions>('/api/instructions/confirm', {
        method: 'POST',
        body: { workspace: this.place?.path ?? null, workspace_confirmed: Boolean(this.place?.confirmed), digest: info.digest },
      })
      this.toast(`已信任项目说明 ${info.file ?? ''}，下个任务起生效。`)
      return null
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) void this.checkInstructions()
      return error instanceof Error ? error.message : '确认失败。'
    }
  }

  // ---- attachments ------------------------------------------------------------------------

  async addFiles(files: FileList | File[]): Promise<void> {
    if (this.waiting) {
      this.toast('回答问题时不能附带文件，请在新消息里附带。')
      return
    }
    if (!this.session) this.session = newId('client-')
    const base = `/api/sessions/${encodeURIComponent(this.session)}/attachments`
    for (const file of Array.from(files)) {
      if (this.attachments.length >= MAX_ATTACHMENTS) {
        this.toast(`一条消息最多附带 ${MAX_ATTACHMENTS} 个文件。`)
        break
      }
      try {
        if (EXTRACTED_ATTACHMENT_RE.test(file.name)) {
          if (file.size > MAX_ATTACHMENT_FILE_BYTES) { this.toast(`${file.name} 太大了。`); continue }
          const data = bytesToBase64(await file.arrayBuffer())
          const stored = await api<Attachment>(base + '/file', { method: 'POST', body: { name: file.name, data } })
          this.attachments = [...this.attachments, stored]
          if (stored.notes?.length) this.toast(stored.notes[0])
          continue
        }
        if (file.size > MAX_ATTACHMENT_CHARS * 4) { this.toast(`${file.name} 太大了。`); continue }
        const text = await file.text()
        if (!text || text.includes('\u0000') || text.includes('\ufffd')) {
          this.toast(`${file.name} 不是 UTF-8 编码的文本文件；除了 PDF、Word（.docx）和网页（.html），目前只能附带这类文件。`)
          continue
        }
        if (text.length > MAX_ATTACHMENT_CHARS) {
          this.toast(`${file.name} 超过 ${MAX_ATTACHMENT_CHARS.toLocaleString('zh-CN')} 字符。`)
          continue
        }
        const stored = await api<Attachment>(base, { method: 'POST', body: { name: file.name, content: text } })
        this.attachments = [...this.attachments, stored]
      } catch (error) {
        this.report(error)
      }
    }
  }

  removeAttachment(ref: string): void {
    this.attachments = this.attachments.filter((a) => a.ref !== ref)
  }

  // ---- runs ---------------------------------------------------------------------------------

  async send(text: string): Promise<boolean> {
    const content = text.trim()
    if (!content || this.busy) return false
    if (!this.session) this.session = newId('client-')
    const body: Record<string, unknown> = { content, request_id: newId('') }
    if (this.waiting) body.resume_task_id = this.waiting.task_id   // a resumed task keeps its options
    else if (this.caps) {
      const options: Record<string, unknown> = { ...this.options }
      if (this.caps.workspace_available && this.place) {
        options.workspace = this.place.path
        if (this.place.confirmed) options.workspace_confirmed = true   // the server checks again (D-074)
      }
      body.options = options
    }
    const attached = this.waiting ? [] : this.attachments.map((a) => a.ref)
    if (attached.length) body.attachments = attached
    this.busy = true
    this.toast('')
    const index = this.turns.length
    this.turns = [...this.turns, { user: content, status: 'running', created_at: new Date().toISOString() }]
    let runId: string
    try {
      ({ run_id: runId } = await api<{ run_id: string }>(`/api/sessions/${encodeURIComponent(this.session)}/messages`,
                                                         { method: 'POST', body }))
    } catch (error) {
      this.turns = this.turns.slice(0, index)
      this.busy = false
      if (error instanceof ApiError && error.code === 'task_not_resumable') this.waiting = null
      this.report(error)
      return false
    }
    if (this.place) this.places.set(this.session, this.place)
    if (attached.length) this.attachments = []
    this.waiting = null
    this.live = newLiveRun(runId)
    this.follow(runId, index, 0, 0)
    return true
  }

  private follow(runId: string, index: number, lastId: number, failures: number): void {
    const session = this.session
    let last = lastId
    let done = false
    this.stopFollowing = followRun(runId, lastId, {
      onEvent: (event) => {
        const live = this.live
        if (done || this.session !== session || !live || live.runId !== runId) return
        last = Math.max(last, event.id)
        if (event.type === 'route') void this.loadSessions().catch(() => {})   // the turn is archived by now
        const finished = applyEvent(live, event.type, event.data)
        if (finished) {
          done = true
          this.finish(index, finished)
        }
      },
      onEnd: (error) => {
        if (done || this.session !== session || this.live?.runId !== runId) return
        if (error === 'status 404') {
          this.endRun()
          this.toast('这次运行已经过期。')
          return
        }
        if (failures >= 5) {
          this.endRun()
          this.toast('和后端的连接断了，重新打开这个会话可以看到最新结果。')
          return
        }
        setTimeout(() => {
          if (this.live?.runId === runId) this.follow(runId, index, last, failures + 1)
        }, 1000 * (failures + 1))
      },
    })
  }

  private finish(index: number, finished: FinishedTurn): void {
    const turn = this.turns[index]
    if (turn) {
      this.turns[index] = {
        ...turn,
        status: finished.status,
        reply: finished.reply,
        task_id: finished.task_id,
        usage: finished.usage,
        changes: finished.changes,
        outputs: finished.outputs,
        message: finished.message,
        finished_at: new Date().toISOString(),
      }
    }
    if (this.live && (this.live.steps.length || this.live.approvals.length || this.live.notes.length)) {
      this.traces = { ...this.traces, [index]: this.live }
    }
    if (finished.status === 'blocked' && finished.task_id) {
      this.waiting = { task_id: finished.task_id, question: finished.question ?? finished.reply }
    }
    this.endRun()
  }

  private endRun(): void {
    this.stopFollowing = null
    this.live = null
    this.busy = false
    void this.loadSessions().catch(() => {})
  }

  async cancel(): Promise<void> {
    const runId = this.live?.runId
    if (!runId) return
    try {
      await api(`/api/runs/${encodeURIComponent(runId)}/cancel`, { method: 'POST' })
    } catch (error) {
      this.report(error)
    }
  }

  async answerApproval(approvalId: string, decision: string): Promise<boolean> {
    const runId = this.live?.runId
    if (!runId) return false
    try {
      await api(`/api/runs/${encodeURIComponent(runId)}/approvals`, { method: 'POST', body: { approval_id: approvalId, decision } })
      return true
    } catch (error) {
      this.report(error)
      return false
    }
  }

  // ---- native helpers ---------------------------------------------------------------------

  async copy(text: string): Promise<boolean> {
    try {
      await Clipboard.SetText(text)
      return true
    } catch {
      this.toast('无法写入剪贴板。')
      return false
    }
  }

  openLink(href: string): void {
    NativeService.OpenLink(href).catch(() => this.toast('只能打开 http 或 https 链接。'))
  }

  async saveOutput(ref: string, name: string): Promise<void> {
    if (!this.session) return
    try {
      const path = await NativeService.SaveOutput(this.session, ref, name)
      if (path) this.toast(`已保存到 ${path}`)
    } catch {
      this.toast('保存失败。')
    }
  }
}

export function bytesToBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer)
  let binary = ''
  for (let i = 0; i < bytes.length; i += 32768) binary += String.fromCharCode(...bytes.subarray(i, i + 32768))
  return btoa(binary)
}

export const app = new AppState()
