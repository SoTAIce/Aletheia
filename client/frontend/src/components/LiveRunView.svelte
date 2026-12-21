<script lang="ts">
  import Steps from './Steps.svelte'
  import ApprovalCard from './ApprovalCard.svelte'
  import type { LiveRun } from '../lib/run'

  let { run }: { run: LiveRun } = $props()
</script>

<div class="agent-part">
  <div class="speaker">
    <span class="avatar agent" aria-hidden="true">A</span>
    <span class="who">Aletheia</span>
    <span class="tag run">进行中</span>
  </div>
  <div class="thinking"><span class="pulse" aria-hidden="true"></span><span>{run.status}</span></div>
  <Steps {run} />
  {#each run.approvals as approval (approval.id)}<ApprovalCard {approval} />{/each}
</div>
