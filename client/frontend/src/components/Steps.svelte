<script lang="ts">
  import type { LiveRun } from '../lib/run'

  let { run }: { run: LiveRun } = $props()
  const MARK: Record<string, string> = { done: '✓', fail: '✕', ask: '?', active: '•', pending: '' }
</script>

{#if run.persona}<p class="route">{run.persona}</p>{/if}
{#if run.instructions}<p class="route">{run.instructions}</p>{/if}
{#if run.command}<p class="route">{run.command}</p>{/if}
{#if run.route}<p class="route">{run.route}</p>{/if}
{#if run.steps.length || run.notes.length}
  <ol class="steps">
    {#each run.steps as step, i (i)}
      <li class="step {step.state}">
        <span class="step-mark" aria-hidden="true">{MARK[step.state]}</span>
        <div class="step-body">
          <div class="step-title">{step.title}</div>
          {#if step.meta || step.tools.length}
            <div class="step-meta">
              {#if step.meta}<span>{step.meta}</span>{/if}
              {#each step.tools as tool, t (t)}
                <span class={['tool', { bad: !tool.ok }]}>{tool.name}{tool.ok ? '' : '（失败）'}</span>
              {/each}
            </div>
          {/if}
        </div>
      </li>
    {/each}
    {#each run.notes as note, n (n)}<li class="route">{note}</li>{/each}
  </ol>
{/if}
