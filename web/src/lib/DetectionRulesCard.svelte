<script lang="ts">
  import { byLabel } from "#lib/order.js";
  import {
    formatNumber,
    Card,
    Hint,
    Notice,
    OpenForm,
    Row,
    Select,
    Toggle,
    toasts,
  } from "#lib/kit/index.js";
  import { t } from "#lib/i18n/index.js";
  import { onMount } from "svelte";
  import { api, type DetectionClass, type GlobalDetectionRule } from "#lib/api/index.js";
  import { classLabel } from "#lib/classLabels.js";
  import KnobRow from "#lib/KnobRow.svelte";
  import { STRICTNESS_ADVANCED } from "#lib/pipelineSettings.svelte.js";

  let classes = $state<DetectionClass[]>([]);
  let rules = $state<GlobalDetectionRule[]>([]);
  let loading = $state(true);
  let error = $state<string | null>(null);
  let savingClass = $state<string | null>(null);
  let pickerValue = $state("");

  async function refresh() {
    loading = true;
    error = null;
    try {
      const [cls, rs] = await Promise.all([
        api.listDetectionClasses(),
        api.listGlobalDetectionRules(),
      ]);
      classes = cls;
      rules = rs;
    } catch (e) {
      error = (e as Error).message;
    } finally {
      loading = false;
    }
  }

  onMount(refresh);

  // Group rules by COCO group for display.  Lookup is by class name; an
  // unknown class (BYOM model with extra labels) falls into "other".
  function groupOf(name: string): string {
    return classes.find((c) => c.name === name)?.group ?? "other";
  }
  function groupLabel(g: string): string {
    if (g === "person") return t("detection_rules_group_person");
    if (g === "vehicle") return t("detection_rules_group_vehicle");
    if (g === "animal") return t("detection_rules_group_animal");
    return t("detection_rules_group_other");
  }
  let grouped = $derived.by(() => {
    const out: Partial<Record<string, GlobalDetectionRule[]>> = {};
    for (const r of rules) {
      const g = groupOf(r.class_name);
      (out[g] ??= []).push(r);
    }
    // Stable order: person → vehicle → animal → other; alphabetical within.
    const order = ["person", "vehicle", "animal", "other"];
    return order
      .map((g) => ({
        group: g,
        label: groupLabel(g),
        items: byLabel(out[g] ?? [], (r) => classLabel(r.class_name)),
      }))
      .filter((g) => g.items.length);
  });

  let unconfigured = $derived(
    byLabel(
      classes.filter((c) => !rules.some((r) => r.class_name === c.name)),
      (c) => classLabel(c.name),
    ),
  );

  async function save(rule: GlobalDetectionRule, patch: Partial<GlobalDetectionRule>) {
    const next = { ...rule, ...patch };
    savingClass = rule.class_name;
    try {
      const saved = await api.putGlobalDetectionRule(rule.class_name, {
        min_confidence: next.min_confidence,
        enabled: next.enabled,
        min_box_pct: next.min_box_pct,
        max_box_pct: next.max_box_pct,
      });
      rules = rules.map((r) => (r.class_name === saved.class_name ? saved : r));
    } catch (e) {
      toasts.error((e as Error).message);
    } finally {
      savingClass = null;
    }
  }

  async function removeRule(rule: GlobalDetectionRule) {
    savingClass = rule.class_name;
    try {
      await api.deleteGlobalDetectionRule(rule.class_name);
      rules = rules.filter((r) => r.class_name !== rule.class_name);
    } catch (e) {
      toasts.error((e as Error).message);
    } finally {
      savingClass = null;
    }
  }

  function draft(rule: GlobalDetectionRule, patch: Partial<GlobalDetectionRule>) {
    rules = rules.map((x) => (x.class_name === rule.class_name ? { ...x, ...patch } : x));
  }

  function percent(v: number): string {
    return `${formatNumber(v, { minimumFractionDigits: 1, maximumFractionDigits: 1 })}%`;
  }

  async function addClass() {
    if (!pickerValue) return;
    const name = pickerValue;
    pickerValue = "";
    try {
      // Sensible defaults: 0.25 for person-like, 0.30 for vehicles,
      // 0.40 for animals, 0.35 for others.
      const g = classes.find((c) => c.name === name)?.group ?? "other";
      const defaultConf =
        g === "person" ? 0.25 : g === "vehicle" ? 0.3 : g === "animal" ? 0.4 : 0.35;
      const saved = await api.putGlobalDetectionRule(name, {
        min_confidence: defaultConf,
        enabled: true,
        min_box_pct: 0,
        max_box_pct: 0,
      });
      rules = [...rules, saved];
    } catch (e) {
      toasts.error((e as Error).message);
    }
  }
</script>

<Card title={t("detection_rules_title")}>
  {#if error}
    <Notice tone="err">{error}</Notice>
  {/if}
  {#if !loading}
    <div class="space-y-4">
      {#each grouped as section (section.group)}
        <div>
          <h4 class="mb-1 text-s uppercase tracking-wide text-baba-text-faint">
            {section.label}
          </h4>
          {#each section.items as r (r.class_name)}
            {@const label = classLabel(r.class_name)}
            <Row
              name={label}
              menu={[
                {
                  label: t("detection_rules_remove"),
                  danger: true,
                  disabled: savingClass === r.class_name,
                  onpick: () => void removeRule(r),
                },
              ]}
            >
              {#snippet value()}
                <input
                  type="range"
                  class="w-16 md:w-48"
                  aria-label="{label}: {t('detection_rules_min_conf')}"
                  title={t("detection_rules_min_conf")}
                  min="0"
                  max="1"
                  step="0.05"
                  value={r.min_confidence}
                  oninput={(e) => {
                    draft(r, { min_confidence: e.currentTarget.valueAsNumber });
                  }}
                  onchange={() => save(r, { min_confidence: r.min_confidence })}
                />
                <span class="w-9 text-right tabular-nums text-baba-text-faint">
                  {formatNumber(r.min_confidence, {
                    minimumFractionDigits: 2,
                    maximumFractionDigits: 2,
                  })}
                </span>
                <Toggle
                  size="small"
                  checked={r.enabled}
                  label="{label}: {t('detection_rules_enabled')}"
                  title={t("detection_rules_enabled")}
                  onclick={() => save(r, { enabled: !r.enabled })}
                />
              {/snippet}
              <Row name={t("detection_rules_min_size")}>
                {#snippet value()}
                  <input
                    type="range"
                    class="w-24 md:w-48"
                    aria-label="{label}: {t('detection_rules_min_size')}"
                    min="0"
                    max="50"
                    step="0.5"
                    value={r.min_box_pct}
                    oninput={(e) => {
                      draft(r, { min_box_pct: e.currentTarget.valueAsNumber });
                    }}
                    onchange={() => save(r, { min_box_pct: r.min_box_pct })}
                  />
                  <span class="w-12 text-right tabular-nums text-baba-text-faint">
                    {percent(r.min_box_pct)}
                  </span>
                  <Hint text={t("detection_rules_min_size_help")} />
                {/snippet}
              </Row>
              <Row name={t("detection_rules_max_size")}>
                {#snippet value()}
                  <input
                    type="range"
                    class="w-24 md:w-48"
                    aria-label="{label}: {t('detection_rules_max_size')}"
                    min="0"
                    max="100"
                    step="1"
                    value={r.max_box_pct}
                    oninput={(e) => {
                      draft(r, { max_box_pct: e.currentTarget.valueAsNumber });
                    }}
                    onchange={() => save(r, { max_box_pct: r.max_box_pct })}
                  />
                  <span class="w-12 text-right tabular-nums text-baba-text-faint">
                    {percent(r.max_box_pct)}
                  </span>
                {/snippet}
              </Row>
            </Row>
          {/each}
        </div>
      {/each}
    </div>

    <div class="mt-3">
      <OpenForm
        label={t("detection_rules_add")}
        saveLabel={t("detection_rules_add")}
        dirty={pickerValue !== ""}
        onsave={addClass}
        oncancel={() => (pickerValue = "")}
      >
        <Select
          bind:value={pickerValue}
          label={t("detection_rules_pick_class")}
          placeholder={t("detection_rules_pick_class")}
          options={unconfigured.map((c) => ({
            value: c.name,
            label: classLabel(c.name),
            group: groupLabel(c.group),
          }))}
        />
      </OpenForm>
    </div>

    <Row name={t("detection_advanced")}>
      {#each STRICTNESS_ADVANCED as knob (knob.name)}
        <KnobRow {knob} />
      {/each}
    </Row>
  {/if}
</Card>
