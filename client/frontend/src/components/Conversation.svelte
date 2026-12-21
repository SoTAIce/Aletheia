<script lang="ts">
  import { tick } from 'svelte'
  import AgentAnswer from './AgentAnswer.svelte'
  import LiveRunView from './LiveRunView.svelte'
  import { app } from '../lib/state.svelte'
  import { firstLine, timeText } from '../lib/format'

  let { onExample }: { onExample: (text: string) => void } = $props()

  const EXAMPLES = [
    '读取 README.md，用三句话概括这个项目是做什么的',
    '解释 app/agent/runtime.py 里一个任务是怎样被规划和执行的',
    '写一个 Python 函数，判断字符串是否为回文，并给出三个例子',
    '帮我翻译一句话（它会先问你是哪一句）',
  ]

  let box: HTMLElement
  let last = $derived(app.turns[app.turns.length - 1])

  // Keep the newest content in view while a run is going or a session opens.
  $effect(() => {
    void app.turns.length
    void app.live?.steps.length
    void app.live?.approvals.length
    void app.live?.status
    void tick().then(() => {
      if (app.highlight) return
      if (box) box.scrollTop = box.scrollHeight
    })
  })

  // Scroll a search result's turn into view once.
  $effect(() => {
    const wanted = app.highlight
    if (!wanted || !app.turns.length) return
    void tick().then(() => {
      const node = box?.querySelector(`[data-turn-id="${CSS.escape(wanted)}"]`)
      node?.scrollIntoView({ block: 'center' })
      node?.classList.add('turn-highlight')
      setTimeout(() => node?.classList.remove('turn-highlight'), 2000)
      app.highlight = null
    })
  })
</script>

<div class="conversation" bind:this={box}>
  {#if !app.turns.length}
    <div class="article welcome">
      <h1>欢迎使用 Aletheia</h1>
      <p>Aletheia 会把你的目标拆开逐步完成；需要的时候会读取文件、查找资料。信息不够时，它会停下来问你，回答之后同一个任务接着做。</p>
      <p>可以从这些例子开始：</p>
      <ul class="examples">
        {#each EXAMPLES as text (text)}
          <li><button type="button" onclick={() => onExample(text.replace(/（.*）$/, ''))}>{text}</button></li>
        {/each}
      </ul>
    </div>
  {:else}
    <div class="article">
      <h1 class="doc-title">{firstLine(app.turns[0]?.user) || '新会话'}</h1>
      {#if last}<p class="byline">{app.turns.length} 轮对话 · 最近更新 {timeText(last.finished_at || last.created_at)}</p>{/if}
      <hr />
      {#each app.turns as turn, index (index)}
        <section class="turn" data-turn-id={turn.turn_id ?? ''}>
          <div class="user-card">
            <div class="speaker">
              <span class="avatar user" aria-hidden="true">你</span>
              <span class="who">你</span>
              {#if turn.created_at}<span class="when">{timeText(turn.created_at, false)}</span>{/if}
            </div>
            <p class="question-text">{turn.user}</p>
          </div>
          {#if turn.status === 'running'}
            {#if app.live && index === app.turns.length - 1}<LiveRunView run={app.live} />{/if}
          {:else if turn.status !== 'received'}
            <AgentAnswer {turn} trace={app.traces[index] ?? null} sessionId={app.session ?? ''} />
          {/if}
        </section>
      {/each}
    </div>
  {/if}
</div>
