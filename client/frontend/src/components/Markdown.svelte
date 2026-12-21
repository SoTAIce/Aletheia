<script lang="ts">
  import { markdown } from '../lib/markdown'
  import { app } from '../lib/state.svelte'

  let { text }: { text: string } = $props()
  const handlers = { openLink: (href: string) => app.openLink(href), copy: (code: string) => app.copy(code) }
</script>

<div class="md" {@attach markdown(text, handlers)}></div>
