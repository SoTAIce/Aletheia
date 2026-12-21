// The page's only way to the backend (docs/desktop_client_plan.md section 4):
// - ordinary requests go to the relative path /api/..., where the Go side adds the access token;
// - run events come over the Wails event bus (RunStreams in stream.go), because the asset server on
//   Windows cannot stream.
// The page never holds the token.

import { Events } from '@wailsio/runtime'
import { RunStreams } from '../../bindings/aletheia/client'
import * as ClientEvents from '../../bindings/events'

export class ApiError extends Error {
  constructor(readonly status: number, readonly code: string, message: string) {
    super(message)
  }
}

type Body = Record<string, unknown> | unknown[]

export interface ApiOptions {
  method?: string
  body?: Body
}

/** JSON request to the backend. Errors carry the backend's own {code, message}; the page shows the
 * message as text. Network failures become code "network". */
export async function api<T = unknown>(path: string, options: ApiOptions = {}): Promise<T> {
  if (!path.startsWith('/api/')) throw new Error('api path must start with /api/')
  const init: RequestInit = { method: options.method ?? 'GET', credentials: 'omit', cache: 'no-store' }
  if (options.body !== undefined) {
    init.headers = { 'Content-Type': 'application/json' }
    init.body = JSON.stringify(options.body)
  }
  let response: Response
  try {
    response = await fetch(path, init)
  } catch {
    throw new ApiError(0, 'network', '连不上后端，请确认它还在运行。')
  }
  const text = await response.text()
  let data: unknown = null
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = null
    }
  }
  if (!response.ok) {
    const record = (data && typeof data === 'object' ? data : {}) as { code?: unknown; message?: unknown }
    const message = typeof record.message === 'string' && record.message ? record.message : `请求失败（${response.status}）。`
    throw new ApiError(response.status, typeof record.code === 'string' ? record.code : 'http_error', message)
  }
  return data as T
}

export interface RunEvent {
  id: number
  type: string
  data: Record<string, unknown>
}

export interface FollowHandlers {
  onEvent(event: RunEvent): void
  /** error is empty when the backend closed the stream. */
  onEnd(error: string): void
}

/** Follow a run's events after lastEventId; returns a function that stops following. */
export function followRun(runId: string, lastEventId: number, handlers: FollowHandlers): () => void {
  let stopped = false
  const offEvent = Events.On(ClientEvents.RunEvent, (event) => {
    const value = event.data
    if (stopped || !value || value.run_id !== runId) return
    let data: Record<string, unknown> = {}
    try {
      const parsed = JSON.parse(value.data)
      if (parsed && typeof parsed === 'object') data = parsed
    } catch {
      return
    }
    handlers.onEvent({ id: value.id, type: value.type, data })
  })
  const offEnd = Events.On(ClientEvents.RunEnd, (event) => {
    const value = event.data
    if (stopped || !value || value.run_id !== runId) return
    cleanup()
    handlers.onEnd(value.error)
  })
  function cleanup() {
    stopped = true
    offEvent()
    offEnd()
  }
  RunStreams.Follow(runId, lastEventId).catch(() => {
    if (stopped) return
    cleanup()
    handlers.onEnd('follow failed')
  })
  return () => {
    if (stopped) return
    cleanup()
    void RunStreams.Stop(runId)
  }
}
