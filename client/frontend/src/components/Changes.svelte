<script lang="ts">
  // The task's changes in the working directory (D-114).
  import { CHANGE_STATUS_LABELS } from '../lib/notices'

  interface Change { path: string | null; status?: string; added?: number; deleted?: number; preexisting?: boolean; more?: number }
  let { changes }: { changes: unknown[] } = $props()
  let items = $derived(changes.filter((c): c is Change => !!c && typeof c === 'object'))
  let total = $derived(items.reduce((n, c) => n + (c.path === null && typeof c.more === 'number' ? c.more : typeof c.path === 'string' ? 1 : 0), 0))
</script>

<details class="changes">
  <summary>任务期间工作目录里的改动（{total} 个文件）</summary>
  <ul>
    {#each items as item, i (i)}
      {#if item.path === null && typeof item.more === 'number'}
        <li class="muted">还有 {item.more} 个文件没有列出</li>
      {:else if typeof item.path === 'string'}
        <li class="change">
          <span class="change-status {item.status ?? ''}">{CHANGE_STATUS_LABELS[item.status ?? ''] ?? item.status ?? ''}</span>
          <span class="change-path">{item.path}</span>
          <span class="change-stats">{typeof item.added === 'number' && typeof item.deleted === 'number' ? `+${item.added} -${item.deleted}` : '二进制'}</span>
          {#if item.preexisting}<span class="muted">任务前已有改动</span>{/if}
        </li>
      {/if}
    {/each}
  </ul>
</details>
