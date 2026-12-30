<script lang="ts">
  // One pipeline setting on one line. A tracking default is a slider that
  // saves on release; a catalogue threshold is a box whose empty state means
  // the deployment value applies, shown as its placeholder.
  import { formatNumber, Hint, Input, Row, toasts } from "#lib/kit/index.js";
  import { t, type MessageKey } from "#lib/i18n/index.js";
  import { parseTunable, pipeline, type Knob } from "#lib/pipelineSettings.svelte.js";

  let { knob }: { knob: Knob } = $props();

  let drag = $state<number | null>(null);
  let row = $derived(knob.kind === "tunable" ? pipeline.tunable(knob.name) : undefined);

  // Thresholds run from 0.05 to 2 592 000 in the same list: two decimals keep
  // 0.05 and print a whole number whole.
  function num(v: number): string {
    return formatNumber(v, { maximumFractionDigits: 2 });
  }

  let name = $derived.by(() => {
    if (knob.kind === "tracking") return t(knob.label);
    if (!row) return knob.name;
    // A knob the catalogue names before its translation exists shows its raw
    // name rather than a blank row.
    const word = t(row.help_key as MessageKey);
    return word === row.help_key ? row.name : word;
  });

  let hint = $derived(knob.kind === "tracking" ? t(knob.hint) : "");

  let menu = $derived(
    row?.is_set
      ? [
          {
            label: `${t("tun_reset")} · ${num(row.default)}`,
            onpick: () => void pipeline.setTunable(row.name, null),
          },
        ]
      : undefined,
  );

  function typed(raw: string) {
    if (!row) return;
    const value = parseTunable(raw);
    if (value === undefined) {
      toasts.error(t("tun_err_not_a_number"));
      return;
    }
    if (value === null && !row.is_set) return;
    void pipeline.setTunable(row.name, value);
  }
</script>

{#if knob.kind === "tracking" && pipeline.tracking}
  {@const shown = drag ?? pipeline.tracking[knob.key]}
  <Row {name}>
    {#snippet value()}
      <input
        type="range"
        class="w-28 md:w-48"
        aria-label={name}
        min={knob.min}
        max={knob.max}
        step={knob.step}
        value={shown}
        disabled={pipeline.saving}
        oninput={(e) => (drag = e.currentTarget.valueAsNumber)}
        onchange={async (e) => {
          await pipeline.setTracking({ [knob.key]: e.currentTarget.valueAsNumber });
          drag = null;
        }}
      />
      <span class="w-10 text-right tabular-nums text-baba-text-faint">
        {knob.unit === "percent" ? `${Math.round(shown * 100)}%` : `${shown}s`}
      </span>
      <Hint text={hint} />
    {/snippet}
  </Row>
{:else if row}
  <Row {name} {menu}>
    {#snippet value()}
      <Input
        type="number"
        label={name}
        chars={10}
        min={row.lo}
        max={row.hi}
        step="any"
        placeholder={num(row.default)}
        value={row.is_set ? row.value : ""}
        disabled={pipeline.saving}
        onchange={typed}
      />
    {/snippet}
  </Row>
{/if}
