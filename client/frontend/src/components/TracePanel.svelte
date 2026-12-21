<script lang="ts">
  // A finished task's run record (trace-001, D-073), read from its audit files.
  import { api } from '../lib/api'
  import { number, secondsText } from '../lib/format'

  interface Span { kind: string; label: string; status: string; start?: number; seconds?: number; attrs?: Record<string, unknown>; children?: Span[] }
  interface Run { seconds?: number; complete?: boolean; paired_by_order?: boolean; totals?: Record<string, number>; spans?: Span[] }

  let { sessionId, taskId }: { sessionId: string; taskId: string } = $props()

  const SPAN_TEXT: Record<string, string> = { task: '任务', route: '路由', plan: '规划', step: '步骤', member: '成员', model: '模型', tool: '工具', todo: '清单', citation: '引用' }
  const SPAN_STATUS: Record<string, string> = { failed: '失败', error: '出错', denied: '被拒绝', unfinished: '未结束', blocked: '等待回答' }

  let runs = $state<Run[] | null>(null)
  let error = $state('')

  $effect(() => {
    api<{ runs: Run[] }>(`/api/sessions/${encodeURIComponent(sessionId)}/tasks/${encodeURIComponent(taskId)}/trace`)
      .then((data) => { runs = data.runs })
      .catch((e) => { error = e instanceof Error ? e.message : '读取执行记录失败。' })
  })

  function head(span: Span): string {
    const a = span.attrs ?? {}
    if (span.kind === 'plan') return a.revision ? `规划 第 ${a.revision} 版` : '规划'
    if (span.kind === 'route') return '选择执行方式'
    if (span.kind === 'todo') return `清单 ${a.items || 0} 项（完成 ${a.done || 0}）`
    if (span.kind === 'task') return `任务 ${String(span.label).slice(0, 8)}`
    return `${SPAN_TEXT[span.kind] ?? span.kind} ${span.label}`
  }

  function detail(span: Span): string {
    const a = (span.attrs ?? {}) as Record<string, any>
    const parts: string[] = []
    if (span.kind === 'model') {
      if (a.prompt_tokens != null) parts.push(`输入 ${number(a.prompt_tokens)}`)
      if (a.completion_tokens != null) parts.push(`输出 ${number(a.completion_tokens)}`)
      if (a.cached_tokens) parts.push(`缓存 ${number(a.cached_tokens)}`)
      if (a.tool_calls) parts.push(`请求工具 ${a.tool_calls}`)
      if (a.provider_calls > 1) parts.push(`请求 ${a.provider_calls} 次`)
      if (a.response_model) parts.push(`服务商模型 ${a.response_model}`)
    }
    if (span.kind === 'tool') {
      if (span.status === 'ok' && a.chars != null) parts.push(`${number(a.chars)} 字符`)
      for (const [key, value] of Object.entries(a.args_summary ?? {})) {
        if (value === null || typeof value !== 'object') parts.push(`${key}=${value}`)
      }
    }
    if (span.kind === 'step' && a.runner) parts.push(`执行方式 ${a.runner}`)
    if (SPAN_STATUS[span.status]) parts.push(SPAN_STATUS[span.status])
    if (a.denied_by) parts.push(`由 ${a.denied_by}`)
    if (a.error) parts.push(`错误类型 ${a.error}`)
    return parts.join(' · ')
  }

  function flat(spans: Span[] | undefined, depth = 0, out: [Span, number][] = []): [Span, number][] {
    for (const span of spans ?? []) {
      out.push([span, depth])
      flat(span.children, depth + 1, out)
    }
    return out
  }

  function bars(run: Run) {
    const rows = flat(run.spans)
    let first = Infinity
    let last = 0
    for (const [span] of rows) {
      first = Math.min(first, span.start || 0)
      last = Math.max(last, (span.start || 0) + (span.seconds || 0))
    }
    const range = Math.max(last - first, 0.001)
    return rows.map(([span, depth]) => ({
      span, depth,
      left: Math.min(Math.max(((span.start || 0) - first) / range * 100, 0), 100),
      width: Math.max((span.seconds || 0) / range * 100, 0.5),
    }))
  }
</script>

<div class="run-trace">
  {#if error}
    <p class="note">{error}</p>
  {:else if !runs}
    <p class="muted">正在读取执行记录……</p>
  {:else}
    {#each runs as run, index (index)}
      {const t = $derived(run.totals ?? {})}
      <section>
        {#if runs.length > 1}<h4>第 {index + 1} 次运行</h4>{/if}
        <p class="trace-totals">{[secondsText(run.seconds), `模型调用 ${t.model_calls || 0} 次`, `工具调用 ${t.tool_calls || 0} 次`,
          `输入 ${number(t.prompt_tokens)}`, `输出 ${number(t.completion_tokens)}`, `缓存命中 ${number(t.cached_tokens)}`].join(' · ')}</p>
        {#if !run.complete}<p class="trace-warning">记录不完整：有调用没有结束记录、事件超过上限被丢弃，或运行没有正常结束。</p>{/if}
        {#if run.paired_by_order}<p class="trace-warning">这是旧版记录，没有调用之间的关系，按出现顺序平铺显示。</p>{/if}
        <ol class="trace-rows">
          {#each bars(run) as row, r (r)}
            <li class="trace-row kind-{row.span.kind} status-{row.span.status}">
              <div class="trace-name" style:padding-left="{row.depth * 14}px">
                <span class="trace-head">{head(row.span)}</span>
                {#if detail(row.span)}<span class="trace-detail">{detail(row.span)}</span>{/if}
              </div>
              <span class="trace-time">{row.span.status === 'unfinished' ? '未结束' : secondsText(row.span.seconds)}</span>
              <div class="trace-lane"><span class="trace-bar" style:left="{row.left}%" style:width="{row.width}%"></span></div>
            </li>
          {/each}
        </ol>
      </section>
    {/each}
  {/if}
</div>
