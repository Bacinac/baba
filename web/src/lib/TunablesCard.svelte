<script lang="ts">
  // The catalogue's thresholds that no decision on the page shows, generated
  // from what the api returns: a knob added in `baba_core.tunables` gets a row
  // here with no change to this file.
  import { Card } from "#lib/kit/index.js";
  import { t, type MessageKey } from "#lib/i18n/index.js";
  import KnobRow from "#lib/KnobRow.svelte";
  import { pipeline, unplaced } from "#lib/pipelineSettings.svelte.js";

  let groups = $derived([...Map.groupBy(unplaced(pipeline.tunables), (r) => r.group)]);
</script>

{#if groups.length}
  <Card title={t("tun_title")} collapsible>
    <div class="space-y-5">
      {#each groups as [group, items] (group)}
        <div>
          <h4 class="mb-1 text-s uppercase tracking-wide text-baba-text-faint">
            {t(`tun_group_${group}` as MessageKey)}
          </h4>
          <div class="flex flex-col gap-3">
            {#each items as item (item.name)}
              <KnobRow knob={{ kind: "tunable", name: item.name }} />
            {/each}
          </div>
        </div>
      {/each}
    </div>
  </Card>
{/if}
