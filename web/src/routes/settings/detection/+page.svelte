<script lang="ts">
  import { onMount } from "svelte";
  import { Notice } from "#lib/kit/index.js";
  import DecisionCard from "#lib/DecisionCard.svelte";
  import DetectionRulesCard from "#lib/DetectionRulesCard.svelte";
  import TunablesCard from "#lib/TunablesCard.svelte";
  import { DECISIONS, pipeline } from "#lib/pipelineSettings.svelte.js";

  onMount(() => pipeline.load());
</script>

<div class="max-w-5xl space-y-6">
  {#if pipeline.error}
    <Notice tone="err">{pipeline.error}</Notice>
  {/if}
  <DetectionRulesCard />
  {#if pipeline.loaded}
    {#each DECISIONS as decision (decision.id)}
      <DecisionCard {decision} />
    {/each}
    <TunablesCard />
  {/if}
</div>
