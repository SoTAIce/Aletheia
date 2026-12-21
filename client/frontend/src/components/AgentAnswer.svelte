<script lang="ts">
  // A finished turn's answer, the same pieces as agentPart in app/api/static/app.js.
  import Markdown from './Markdown.svelte'
  import Changes from './Changes.svelte'
  import Outputs from './Outputs.svelte'
  import Steps from './Steps.svelte'
  import ApprovalCard from './ApprovalCard.svelte'
  import TracePanel from './TracePanel.svelte'
  import { answerNotices, CANCELLED_NOTE, FAILED_NOTE } from '../lib/notices'
  import { secondsText, timeText } from '../lib/format'
  import type { LiveRun } from '../lib/run'
  import { app, type Turn } from '../lib/state.svelte'

  let { turn, trace = null, sessionId }: { turn: Turn; trace?: LiveRun | null; sessionId: string } = $props()

  const TAG: Record<string, [string, string]> = {
    completed: ['done', '已完成'], blocked: ['ask', '等待你回答'], failed: ['fail', '未完成'], cancelled: ['', '已停止'],
  }

  let usage = $derived(turn.usage ?? null)
  let notes = $derived(answerNotices(turn.status, usage))
  let changes = $derived(Array.isArray(turn.changes) ? turn.changes : [])
  let outputs = $derived(Array.isArray(turn.outputs) ? turn.outputs : [])
  let showTrace = $state(false)
  let copied = $state(false)
  let cache = $derived(usage && usage.calls_with_cache_report && usage.prompt_tokens
    ? Math.floor((usage.cached_prompt_tokens || 0) * 100 / usage.prompt_tokens) : null)

  async function copyReply() {
    if (await app.copy(turn.reply ?? '')) {
      copied = true
      setTimeout(() => { copied = false }, 1500)
    }
  }
</script>

<div class="agent-part">
  <div class="speaker">
    <span class="avatar agent" aria-hidden="true">A</span>
    <span class="who">Aletheia</span>
    {#if turn.finished_at}<span class="when">{timeText(turn.finished_at, false)}</span>{/if}
    {#if TAG[turn.status]}<span class="tag {TAG[turn.status][0]}">{TAG[turn.status][1]}</span>{/if}
  </div>
  <div class={['reply', { blocked: turn.status === 'blocked' }]}>
    {#if turn.status === 'completed' || turn.status === 'blocked'}
      <Markdown text={turn.reply ?? ''} />
    {:else if turn.status === 'cancelled'}
      <p class="note">{CANCELLED_NOTE}</p>
    {:else}
      <p class="note">{turn.message || FAILED_NOTE}</p>
    {/if}
  </div>
  {#if (turn.status === 'completed' || turn.status === 'failed') && changes.length}<Changes {changes} />{/if}
  {#if turn.status === 'completed' && outputs.length}<Outputs {outputs} {sessionId} />{/if}
  <div class="reply-foot">
    {#if usage && usage.model_calls}
      <span class="stat">模型调用 {usage.model_calls} 次</span>
      <span class="stat">令牌 {(usage.total_tokens || 0).toLocaleString('zh-CN')}</span>
      <span class="stat">{secondsText(Number(usage.seconds) || 0)}</span>
      {#if cache !== null}<span class="stat" title="输入令牌 {usage.prompt_tokens}，其中 {usage.cached_prompt_tokens || 0} 命中服务商缓存">命中缓存 {cache}%</span>{/if}
      {#if usage.taint && typeof usage.taint === 'object'}
        <span class="stat" title="来自 {String(usage.taint.source || '未知')}；之后对外发送数据问了 {Number(usage.taint.asked) || 0} 次、拒绝 {Number(usage.taint.denied) || 0} 次">读过外部内容</span>
      {/if}
    {/if}
    {#if turn.status === 'completed'}
      <button type="button" class="mini-btn" onclick={copyReply}>{copied ? '已复制' : '复制回复'}</button>
    {/if}
    {#if turn.task_id}
      <button type="button" class="mini-btn" aria-expanded={showTrace} onclick={() => (showTrace = !showTrace)}>执行记录</button>
    {/if}
  </div>
  {#each notes as note, i (i)}<p class="note">{note}</p>{/each}
  {#if showTrace && turn.task_id}<TracePanel {sessionId} taskId={turn.task_id} />{/if}
  {#if trace && (trace.steps.length || trace.approvals.length || trace.notes.length)}
    {const done = $derived(trace.steps.filter((s) => s.state === 'done').length)}
    <details class="trace" open={turn.status === 'failed'}>
      <summary>执行过程{trace.steps.length ? `，${done}/${trace.steps.length} 步完成` : ''}</summary>
      <Steps run={trace} />
      {#each trace.approvals as approval (approval.id)}<ApprovalCard {approval} />{/each}
    </details>
  {/if}
</div>
