<script lang="ts">
  // Analysis outputs (D-112): saved through Go; PNG and SVG previewed as images, CSV as a table.
  import { onMount } from 'svelte'
  import { formatBytes, parseCsvPreview } from '../lib/format'
  import { app } from '../lib/state.svelte'

  interface Output { ref: string; name?: string; size?: number; media_type?: string }
  let { outputs, sessionId }: { outputs: unknown[]; sessionId: string } = $props()

  let items = $derived(outputs.filter((o): o is Output => !!o && typeof (o as Output).ref === 'string'))
  let previews = $state<Record<string, { image?: string; rows?: string[][]; error?: string }>>({})

  async function load(item: Output) {
    const path = `/api/sessions/${encodeURIComponent(sessionId)}/outputs/${encodeURIComponent(item.ref)}`
    try {
      const response = await fetch(path, { credentials: 'omit', cache: 'no-store' })
      if (!response.ok) throw new Error('read')
      if (item.media_type === 'text/csv') {
        previews[item.ref] = { rows: parseCsvPreview(await response.text(), 20) }
      } else {
        const blob = await response.blob()
        const dataUrl = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader()
          reader.onload = () => resolve(String(reader.result ?? ''))
          reader.onerror = () => reject(new Error('read'))
          reader.readAsDataURL(blob)
        })
        previews[item.ref] = { image: dataUrl }
      }
    } catch {
      previews[item.ref] = { error: item.media_type === 'text/csv' ? '表格加载失败' : '图片加载失败' }
    }
  }

  onMount(() => {
    for (const item of items) {
      if (item.media_type === 'image/png' || item.media_type === 'image/svg+xml' || item.media_type === 'text/csv') void load(item)
    }
  })
</script>

<div class="outputs">
  {#each items as item (item.ref)}
    {const preview = $derived(previews[item.ref])}
    <div class="output-item">
      <div class="output-head">
        <span class="output-name">{item.name || 'output'}</span>
        <span class="output-meta">{formatBytes(item.size)}</span>
        <button type="button" class="mini-btn" onclick={() => app.saveOutput(item.ref, item.name || 'output')}>保存</button>
      </div>
      {#if preview?.image}
        <img class="output-img" alt={item.name || 'output'} src={preview.image} />
      {:else if preview?.rows}
        {#if preview.rows.length}
          <div class="table-wrap">
            <table>
              <thead><tr>{#each preview.rows[0] as cell, c (c)}<th>{cell}</th>{/each}</tr></thead>
              <tbody>
                {#each preview.rows.slice(1) as row, r (r)}<tr>{#each row as cell, c (c)}<td>{cell}</td>{/each}</tr>{/each}
              </tbody>
            </table>
          </div>
        {:else}<p class="muted">表格为空</p>{/if}
      {:else if preview?.error}
        <p class="muted">{preview.error}</p>
      {/if}
    </div>
  {/each}
</div>
