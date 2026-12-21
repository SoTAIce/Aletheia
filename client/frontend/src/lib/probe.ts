// Self-test, run only in the probe build (probe_on.go): checks the /api forwarding and that run events
// arrive one by one (M0), then drives the real window through one scripted conversation (M1): send,
// approve, read the rendered answer. Reports to Go, which writes the result and quits.

import { Probe } from '../../bindings/aletheia/client'
import { api, ApiError, followRun } from './api'
import { app } from './state.svelte'

async function until<T>(read: () => T | null | undefined | false, ms = 15000): Promise<T> {
  const start = performance.now()
  for (;;) {
    const value = read()
    if (value) return value
    if (performance.now() - start > ms) throw new Error('timed out')
    await new Promise((r) => setTimeout(r, 50))
  }
}

async function transport(result: Record<string, unknown>): Promise<void> {
  result.health = await api('/api/health').then(() => 'ok')
  const echo = await fetch('/api/echo', {
    method: 'POST', body: JSON.stringify({ text: '你好，世界' }),
    headers: { Authorization: 'Bearer page-supplied', 'Content-Type': 'application/json' },
  })
  result.echo = await echo.json()
  try {
    await api('/api/runs/probe/events')
    result.events_via_proxy = 'not refused'
  } catch (error) {
    result.events_via_proxy = error instanceof ApiError ? error.status : 'error'
  }
  result.csp = document.querySelector('meta[http-equiv="Content-Security-Policy"]') !== null
  const start = performance.now()
  const arrivals: number[] = []
  result.end = await new Promise<string>((resolve) => {
    followRun('probe', 0, {
      onEvent: () => arrivals.push(Math.round(performance.now() - start)),
      onEnd: (error) => resolve(error),
    })
  })
  result.arrivals_ms = arrivals
  const resumed: number[] = []
  await new Promise<void>((resolve) => {
    followRun('probe', 4, { onEvent: (event) => resumed.push(event.id), onEnd: () => resolve() })
  })
  result.resumed_ids = resumed
}

async function conversation(result: Record<string, unknown>): Promise<void> {
  await until(() => app.ready && app.caps && app.session)
  result.welcome = Boolean(document.querySelector('.welcome'))
  const sent = await app.send('探针：读一下 note.txt')
  result.sent = sent
  const allow = await until(() => document.querySelector<HTMLButtonElement>('.approval button.primary'))
  result.approval_title = document.querySelector('.approval-title')?.textContent
  result.approval_preview = document.querySelector('.approval-preview')?.textContent
  result.live_steps = document.querySelectorAll('.steps .step').length
  allow.click()
  const answer = await until(() => document.querySelector('.agent-part .md .codeblock') && document.querySelector('.agent-part .md'))
  const md = answer as HTMLElement
  result.answer = {
    heading: md.querySelector('h2')?.textContent,
    code: md.querySelector('.codeblock code')?.textContent,
    highlighted: Boolean(md.querySelector('.codeblock .hljs-built_in, .codeblock .hljs-string')),
    copy_button: Boolean(md.querySelector('[data-action="copy-code"]')),
    link: md.querySelector('a')?.getAttribute('data-action'),
    table_cells: md.querySelectorAll('td').length,
    script_elements: document.querySelectorAll('.md script').length,
    script_ran: (window as unknown as { bad?: number }).bad === 1,
    script_shown_as_text: md.textContent?.includes('<script>window.bad=1</script>') ?? false,
  }
  result.notes = [...document.querySelectorAll('.agent-part .note')].map((n) => n.textContent)
  result.json_notice = (result.notes as string[]).includes(PROBE_JSON_NOTICE)
  result.stats = [...document.querySelectorAll('.reply-foot .stat')].map((n) => n.textContent)
  result.changes = document.querySelector('.changes summary')?.textContent
  result.trace_summary = document.querySelector('.trace summary')?.textContent
  result.approval_result = document.querySelector('.trace .approval-result')?.textContent
  result.busy_after = app.busy
}

// Live probe: the real backend, read only. Opens the newest session that has turns and checks that
// its history renders.
async function history(result: Record<string, unknown>): Promise<void> {
  await until(() => app.ready && app.caps, 120000)
  await until(() => app.sessions.length > 0 || null, 10000).catch(() => null)
  result.sessions = app.sessions.length
  result.sidebar_items = document.querySelectorAll('.session-item').length
  result.caps = { modes: app.caps?.modes, write: app.caps?.write_available, workspace: app.caps?.workspace_available }
  const first = app.sessions[0]
  if (!first) return
  await app.openSession(first.session_id)
  await until(() => document.querySelectorAll('.turn').length === app.turns.length && app.turns.length > 0 || null, 10000).catch(() => null)
  result.turns = app.turns.length
  result.rendered_turns = document.querySelectorAll('.turn').length
  result.rendered_answers = document.querySelectorAll('.turn .agent-part').length
  result.statuses = app.turns.map((t) => t.status)
  result.with_usage = app.turns.filter((t) => t.usage).length
  result.stat_rows = document.querySelectorAll('.reply-foot .stat').length
}

// Live run (only with ALETHEIA_CLIENT_PROBE_SEND): one message in a new session through the real
// window; any approval card is answered "deny" so nothing is changed. Records what the page showed.
async function liveRun(result: Record<string, unknown>, message: string): Promise<void> {
  const calls: string[] = []
  const t0 = performance.now()
  const mark = (text: string) => calls.push(`${Math.round(performance.now() - t0)} ${text}`)
  result.calls = calls
  const { Events } = await import('@wailsio/runtime')
  Events.On('run:event', (e: { data: { type: string; id: number; run_id: string } }) => mark(`event ${e.data.run_id} ${e.data.id} ${e.data.type}`))
  Events.On('run:end', (e: { data: { error: string; run_id: string } }) => mark(`end ${e.data.run_id} ${e.data.error}`))
  app.newSession()
  await until(() => !app.busy && app.session)
  const dir = await Probe.Directory()
  if (dir) {
    result.dir = await app.useDir(dir)
    result.place = app.place
  }
  const started = performance.now()
  result.live_sent = await app.send(message)
  result.session = app.session
  const seen = new Set<string>()
  const statuses: string[] = []
  const denied: string[] = []
  let maxSteps = 0
  while (app.busy) {
    if (performance.now() - started > 540000) { result.live_timeout = true; break }
    const status = document.querySelector('.thinking span:last-child')?.textContent
    if (status && !seen.has(status)) { seen.add(status); statuses.push(status) }
    maxSteps = Math.max(maxSteps, document.querySelectorAll('.steps .step').length)
    const deny = document.querySelector<HTMLButtonElement>('.approval:not(.answered) .approval-actions button:nth-child(2)')
    if (deny && !deny.disabled) {
      denied.push(document.querySelector('.approval:not(.answered) .approval-what')?.textContent ?? '')
      deny.click()
    }
    await new Promise((r) => setTimeout(r, 100))
  }
  const turn = app.turns[app.turns.length - 1]
  const part = document.querySelectorAll('.turn .agent-part')
  const last = part[part.length - 1] as HTMLElement | undefined
  result.live = {
    seconds: Math.round((performance.now() - started) / 100) / 10,
    statuses, max_live_steps: maxSteps, denied,
    status: turn?.status,
    reply_chars: (turn?.reply ?? '').length,
    reply_start: (turn?.reply ?? '').slice(0, 300),
    rendered_blocks: last?.querySelectorAll('.md > *').length ?? 0,
    stats: last ? [...last.querySelectorAll('.reply-foot .stat')].map((n) => n.textContent) : [],
    notes: last ? [...last.querySelectorAll('.note')].map((n) => n.textContent) : [],
    trace: last?.querySelector('.trace summary')?.textContent ?? null,
    usage: turn?.usage ? { model_calls: turn.usage.model_calls, total_tokens: turn.usage.total_tokens,
                            json_answer: turn.usage.json_answer ?? false, provider: turn.usage.provider ?? null,
                            notices: turn.usage.notices ?? [] } : null,
    toast: app.toastText,
  }
}

// The note text the fake backend sends in probe_on.go; the page must show it as given (D-127).
const PROBE_JSON_NOTICE = '（探针）后端写好的提示文字'

let started = false

export async function runProbe(): Promise<void> {
  if (started) return   // once per window, even if the page mounts again
  started = true
  const result: Record<string, unknown> = {}
  try {
    if (await Probe.Live()) {
      await history(result)
      const message = await Probe.Message()
      if (message) await liveRun(result, message)
      await Probe.Report(JSON.stringify(result))
      return
    }
    await transport(result)
    await conversation(result)
  } catch (error) {
    result.error = error instanceof Error ? error.message : String(error)
  }
  await Probe.Report(JSON.stringify(result))
}
