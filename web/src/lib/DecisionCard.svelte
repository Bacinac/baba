<script lang="ts">
  import { Card, Row } from "#lib/kit/index.js";
  import { t } from "#lib/i18n/index.js";
  import KnobRow from "#lib/KnobRow.svelte";
  import type { Decision } from "#lib/pipelineSettings.svelte.js";

  let { decision }: { decision: Decision } = $props();
</script>

<Card title={t(decision.title)}>
  <KnobRow knob={decision.main} />
  <Row name={t("detection_advanced")}>
    {#each decision.advanced as knob (knob.kind === "tracking" ? knob.key : knob.name)}
      <KnobRow {knob} />
    {/each}
  </Row>
</Card>
