<script lang="ts">
  // Sessions: filter the loaded list by typing; Enter searches every archived turn (D-109).
  import { app } from '../lib/state.svelte'
  import { dayGroup, firstLine, timeText } from '../lib/format'

  const STATUS: Record<string, string> = { completed: '已完成', blocked: '等待你回答', failed: '未完成', cancelled: '已停止' }

  let shown = $derived.by(() => {
    const term = app.filter.trim().toLowerCase()
    return app.sessions.filter((s) => !term || (s.last_message ?? '').toLowerCase().includes(term))
  })

  function groupOf(index: number): string | null {
    const name = dayGroup(shown[index].updated_at ?? '')
    return index === 0 || dayGroup(shown[index - 1].updated_at ?? '') !== name ? name : null
  }

  function onKey(event: KeyboardEvent) {
    if (event.key === 'Enter') void app.runSearch(app.filter)
    if (event.key === 'Escape') app.clearSearch()
  }
</script>

<aside class="sidebar">
  <button type="button" class="new-session" onclick={() => app.newSession()} disabled={!app.ready}>＋ 新会话</button>
  <input class="search" type="search" placeholder="搜索会话（回车搜索全部历史）" bind:value={app.filter}
         onkeydown={onKey} oninput={() => { if (!app.filter) app.search = null }} />
  <nav class="session-list" aria-label="会话">
    {#if app.search}
      <div class="session-group">搜索：{app.search.query}</div>
      {#each app.search.results as item (item.session_id + (item.turn_id ?? ''))}
        <button type="button" class={['session-item', { active: item.session_id === app.session }]}
                onclick={() => app.openSession(item.session_id, item.turn_id)}>
          <span class="meta">{timeText(item.created_at)}{#if item.status} · {STATUS[item.status] ?? item.status}{/if}</span>
          <span class="snippet">{item.snippet ?? ''}</span>
        </button>
      {:else}
        <p class="empty">没有找到</p>
      {/each}
      {#if app.search.truncated}<p class="empty">只搜了最近的一部分会话</p>{/if}
    {:else}
      {#each shown as session, index (session.session_id)}
        {const group = $derived(groupOf(index))}
        {#if group}<div class="session-group">{group}</div>{/if}
        <button type="button" class={['session-item', { active: session.session_id === app.session }]}
                onclick={() => app.openSession(session.session_id)}>
          <span class="title">
            {#if session.session_id.startsWith('schedule-')}<span class="tag">定时</span>{/if}
            {firstLine(session.last_message, 80) || '（空会话）'}
          </span>
          <span class="meta">{timeText(session.updated_at)}</span>
        </button>
      {:else}
        <p class="empty">{app.filter ? '没有匹配的会话。按回车搜索全部历史。' : '还没有会话。发一条消息，它就会出现在这里。'}</p>
      {/each}
    {/if}
  </nav>
</aside>
