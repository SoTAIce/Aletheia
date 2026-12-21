<script lang="ts">
  // Working directory, system drive question and project instructions, as in the web page (D-074, D-096).
  import { app } from '../lib/state.svelte'

  let { dirOpen = $bindable(false), instructionsOpen = $bindable(false) } = $props()

  let dirDialog: HTMLDialogElement
  let driveDialog: HTMLDialogElement
  let instructionsDialog: HTMLDialogElement
  let path = $state('')
  let dirError = $state('')
  let checking = $state(false)
  let instructionsError = $state('')

  $effect(() => {
    if (dirOpen && !dirDialog.open) {
      path = app.place?.path ?? ''
      dirError = ''
      dirDialog.showModal()
    } else if (!dirOpen && dirDialog.open) dirDialog.close()
  })
  $effect(() => {
    if (app.driveQuestion && !driveDialog.open) driveDialog.showModal()
    else if (!app.driveQuestion && driveDialog.open) driveDialog.close()
  })
  $effect(() => {
    if (instructionsOpen && !instructionsDialog.open) {
      instructionsError = ''
      instructionsDialog.showModal()
    } else if (!instructionsOpen && instructionsDialog.open) instructionsDialog.close()
  })

  async function use(raw: string) {
    checking = true
    dirOpen = false
    const result = await app.useDir(raw)
    checking = false
    if (!result.ok) {
      dirError = result.error ?? ''
      dirOpen = true
    }
  }

  async function browse() {
    const picked = await app.pickDir(path)
    if (picked) {
      path = picked
      await use(picked)
    }
  }

  async function confirmInstructions() {
    const error = await app.confirmInstructions()
    if (error) instructionsError = error
    else instructionsOpen = false
  }
</script>

<dialog bind:this={dirDialog} class="dialog" onclose={() => (dirOpen = false)}>
  <h2>工作目录</h2>
  <p class="muted">文件工具只能读写这个目录里的内容。</p>
  <div class="row">
    <input type="text" bind:value={path} placeholder="例如 D:\work\project" onkeydown={(e) => { if (e.key === 'Enter') void use(path) }} />
    <button type="button" onclick={browse}>浏览…</button>
  </div>
  {#if dirError}<p class="error">{dirError}</p>{/if}
  {#if app.recentDirs.length}
    <p class="muted">最近用过：</p>
    <div class="recent">
      {#each app.recentDirs as dir (dir)}<button type="button" class="link-btn" onclick={() => (path = dir)}>{dir}</button>{/each}
    </div>
  {/if}
  <div class="dialog-actions">
    {#if app.place}<button type="button" class="link-btn" onclick={() => { app.clearDir(); dirOpen = false }}>改回默认</button>{/if}
    <span class="spacer"></span>
    <button type="button" onclick={() => (dirOpen = false)}>取消</button>
    <button type="button" class="primary" disabled={checking} onclick={() => use(path)}>使用这个目录</button>
  </div>
</dialog>

<dialog bind:this={driveDialog} class="dialog" oncancel={(e) => { e.preventDefault(); app.answerSystemDrive(false) }}>
  <h2>这个目录在系统盘（{app.driveQuestion?.drive}）上</h2>
  <p class="path">{app.driveQuestion?.path}</p>
  <p>开启写文件后，智能体可以在这里新建和覆盖文件、在沙盒里运行代码；系统盘上常有系统和程序文件，误改可能影响电脑使用，建议换到其他盘。</p>
  <div class="dialog-actions">
    <span class="spacer"></span>
    <button type="button" class="primary" onclick={() => app.answerSystemDrive(false)}>取消</button>
    <button type="button" onclick={() => app.answerSystemDrive(true)}>仍然使用</button>
  </div>
</dialog>

<dialog bind:this={instructionsDialog} class="dialog wide" onclose={() => (instructionsOpen = false)}>
  <h2>项目说明：{app.instructions?.file}</h2>
  <p class="muted">共 {app.instructions?.chars ?? 0} 字{app.instructions?.status === 'changed' ? '（内容已更改，需重新确认）' : ''}</p>
  <pre class="instructions-text">{app.instructions?.text ?? ''}</pre>
  {#if app.instructions?.truncated}<p class="muted">超过 8000 字的部分已截断，不会发给模型。</p>{/if}
  {#if instructionsError}<p class="error">{instructionsError}</p>{/if}
  <div class="dialog-actions">
    <span class="spacer"></span>
    <button type="button" onclick={() => (instructionsOpen = false)}>取消</button>
    <button type="button" class="primary" onclick={confirmInstructions}>信任并带上</button>
  </div>
</dialog>
