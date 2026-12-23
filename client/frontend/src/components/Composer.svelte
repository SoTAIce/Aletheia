<script lang="ts">
  import { app, MAX_ATTACHMENTS } from '../lib/state.svelte'
  import { dirName } from '../lib/format'
  import { modeHint } from '../lib/notices'

  let { onDir, onInstructions }: { onDir: () => void; onInstructions: () => void } = $props()

  const MODE_NAMES: Record<string, string> = { single: '普通模式', team: '团队模式', auto: '自动选择' }

  let text = $state('')
  let input: HTMLTextAreaElement
  let fileInput: HTMLInputElement
  let dragging = $state(false)

  let answering = $derived(Boolean(app.waiting))
  let instructionsPending = $derived(app.instructions?.status === 'unconfirmed' || app.instructions?.status === 'changed')
  let placePath = $derived(app.place?.path ?? app.caps?.default_workspace ?? '')

  export function fill(value: string) {
    text = value
    queueMicrotask(() => { autosize(); input?.focus() })
  }

  function autosize() {
    if (!input) return
    input.style.height = 'auto'
    input.style.height = Math.min(input.scrollHeight, 220) + 'px'
  }

  async function submit() {
    if (!text.trim() || app.busy || !app.ready) return
    if (await app.send(text)) {
      text = ''
      queueMicrotask(autosize)
    }
  }

  function onKey(event: KeyboardEvent) {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault()
      void submit()
    }
  }

  function onDrop(event: DragEvent) {
    event.preventDefault()
    dragging = false
    if (event.dataTransfer?.files.length) void app.addFiles(event.dataTransfer.files)
  }

  function onPick() {
    if (fileInput.files?.length) void app.addFiles(fileInput.files)
    fileInput.value = ''
  }
</script>

<div class={['composer', { 'waiting-on': answering, dragging }]}
     role="group" aria-label="输入"
     ondragover={(e) => { e.preventDefault(); dragging = true }}
     ondragleave={() => (dragging = false)}
     ondrop={onDrop}>
  {#if answering}
    <div class="banner waiting">
      <strong>Aletheia 在等你回答：</strong>
      <span>{app.waiting?.question}</span>
    </div>
  {/if}
  {#if instructionsPending}
    <div class="banner">
      <span>{app.instructions?.status === 'changed'
        ? `项目说明 ${app.instructions?.file}（${app.instructions?.chars} 字）内容已更改，需要重新确认，任务不会带上它。`
        : `这个目录有项目说明 ${app.instructions?.file}（${app.instructions?.chars} 字），还没确认，任务不会带上它。`}</span>
      <button type="button" class="link-btn" onclick={onInstructions}>查看并确认</button>
    </div>
  {/if}
  {#if app.attachments.length}
    <div class="attachments">
      {#each app.attachments as item (item.ref)}
        <span class="attachment">
          <span class="name">{item.name}</span>
          <span class="size">{item.chars.toLocaleString('zh-CN')} 字符</span>
          <button type="button" aria-label="移除 {item.name}" onclick={() => app.removeAttachment(item.ref)}>×</button>
        </span>
      {/each}
    </div>
  {/if}
  <textarea bind:this={input} bind:value={text} rows="1" oninput={autosize} onkeydown={onKey}
            disabled={!app.ready || app.busy}
            placeholder={answering ? '在这里回答上面的问题' : '描述你想完成的事情（Enter 发送，Shift+Enter 换行）'}></textarea>
  {#if app.caps && !answering && modeHint(app.caps, app.options)}
    <p class="mode-hint">{modeHint(app.caps, app.options)}</p>
  {/if}
  <div class="composer-bar">
    {#if app.caps}
      <select bind:value={app.options.mode} disabled={answering} title={answering ? '回答问题时沿用原任务的设置' : '执行模式'}>
        {#each ['single', 'team', 'auto'] as mode (mode)}
          <option value={mode} disabled={!app.caps.modes.includes(mode)}>{MODE_NAMES[mode]}{app.caps.modes.includes(mode) ? '' : '（未开启）'}</option>
        {/each}
      </select>
      <button type="button" class="toggle" aria-pressed={app.options.write}
              disabled={answering || !app.caps.write_available}
              title={!app.caps.write_available ? '后端以只读方式启动，写文件不可用' : app.options.write ? '已开启，点一下关闭' : '已关闭，点一下开启'}
              onclick={() => app.setOption('write', !app.options.write)}>写文件</button>
      <button type="button" class="toggle" aria-pressed={app.options.memory}
              disabled={answering || !app.caps.memory_available}
              title={!app.caps.memory_available ? '没有配置长期记忆' : app.options.memory ? '已开启，点一下关闭' : '已关闭，点一下开启'}
              onclick={() => app.setOption('memory', !app.options.memory)}>长期记忆</button>
      {#if app.caps.workspace_available}
        <button type="button" class={['toggle', 'dir', { system: app.place?.confirmed }]} disabled={answering}
                title={(placePath ? `工作目录：${placePath}` : '还没有工作目录，文件工具不可用') + (app.place?.confirmed ? '（在系统盘上，已确认）' : '') + '；点一下更换'}
                onclick={onDir}>📁 {placePath ? dirName(placePath) : '选择工作目录'}</button>
      {/if}
    {/if}
    <button type="button" class="toggle" disabled={answering || app.attachments.length >= MAX_ATTACHMENTS || !app.ready}
            title={answering ? '回答问题时不能附带文件' : '附加文件（也可以直接拖到这里）'}
            onclick={() => fileInput.click()}>附件</button>
    <input bind:this={fileInput} type="file" multiple hidden onchange={onPick} />
    <span class="spacer"></span>
    {#if app.busy}
      <button type="button" class="stop" onclick={() => app.cancel()}>停止</button>
    {:else}
      <button type="button" class="primary" disabled={!app.ready || !text.trim()} onclick={submit}>{answering ? '回答' : '发送'}</button>
    {/if}
  </div>
</div>
