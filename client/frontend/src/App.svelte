<script lang="ts">
  // The main window (docs/desktop_client_plan.md section 5, M1): sessions, conversation, input.
  import { onMount } from 'svelte'
  import { Events } from '@wailsio/runtime'
  import { ClientService, Probe } from '../bindings/aletheia/client'
  import * as ClientEvents from '../bindings/events'
  import Sidebar from './components/Sidebar.svelte'
  import Conversation from './components/Conversation.svelte'
  import Composer from './components/Composer.svelte'
  import Dialogs from './components/Dialogs.svelte'
  import { app } from './lib/state.svelte'
  import { runProbe } from './lib/probe'

  const STATE_TEXT: Record<string, string> = {
    starting: '后端正在启动……', failed: '后端没能启动', exited: '后端已退出',
  }

  let composer: Composer
  let dirOpen = $state(false)
  let instructionsOpen = $state(false)

  onMount(() => {
    const off = Events.On(ClientEvents.BackendStatus, (event) => app.setBackend(event.data.state, event.data.message))
    ClientService.Status().then((status) => app.setBackend(status.state, status.message))
    Probe.Enabled().then((enabled) => { if (enabled) void runProbe() })
    return off
  })
</script>

<div class="layout">
  <Sidebar />
  <main class="main">
    {#if !app.ready}
      <div class="backend-state" data-state={app.backend}>
        <p>{STATE_TEXT[app.backend] ?? app.backend}</p>
        {#if app.backendMessage}<p class="muted">{app.backendMessage}</p>{/if}
      </div>
    {/if}
    <Conversation onExample={(text) => composer.fill(text)} />
    <Composer bind:this={composer} onDir={() => (dirOpen = true)} onInstructions={() => (instructionsOpen = true)} />
  </main>
</div>
<Dialogs bind:dirOpen bind:instructionsOpen />
{#if app.toastText}<div class="toast" role="status">{app.toastText}</div>{/if}
