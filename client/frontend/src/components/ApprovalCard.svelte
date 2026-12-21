<script lang="ts">
  // A side-effect tool call waiting for the user (D-061; D-118 for outside content). Previews are text.
  import type { Approval } from '../lib/run'
  import { app } from '../lib/state.svelte'

  let { approval }: { approval: Approval } = $props()
  let sending = $state(false)
  let expanded = $state<Record<number, boolean>>({})

  function short(text: string): string {
    const points = Array.from(text).slice(0, 800).join('')
    let lines = 0
    for (const match of points.matchAll(/\r\n|\r|\n/g)) {
      if (++lines === 12) return points.slice(0, match.index)
    }
    return points
  }

  async function answer(decision: string) {
    sending = true
    const ok = await app.answerApproval(approval.id, decision)
    if (!ok) sending = false
  }
</script>

<div class={['approval', { answered: approval.result !== null }]}>
  <div class="approval-title">{approval.title}</div>
  <div class="approval-what">{approval.what}</div>
  {#each approval.preview as item, i (i)}
    {const cut = $derived(short(item.text))}
    <div class="approval-label">{item.label}</div>
    <pre class="approval-preview">{expanded[i] ? item.text + (item.omitted ? `\n还有 ${item.omitted.toLocaleString('zh-CN')} 字符未显示` : '') : cut}</pre>
    {#if cut !== item.text || item.omitted}
      <button type="button" class="link-btn" onclick={() => (expanded[i] = !expanded[i])}>
        {expanded[i] ? '收起' : `展开全部（共 ${item.chars.toLocaleString('zh-CN')} 字符）`}
      </button>
    {/if}
  {/each}
  <div class="approval-actions">
    {#if approval.result !== null}
      <span class="approval-result">{approval.result}</span>
    {:else}
      <button type="button" class="primary" disabled={sending} onclick={() => answer('allow')}>允许</button>
      <button type="button" disabled={sending} onclick={() => answer('deny')}>拒绝</button>
      <button type="button" class="link-btn" disabled={sending} onclick={() => answer('allow_all')}>
        {approval.tainted ? '本任务都允许对外发送' : '本次运行都允许'}
      </button>
    {/if}
  </div>
</div>
