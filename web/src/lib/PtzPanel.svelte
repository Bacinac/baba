<script lang="ts">
  // Turning a camera that has a motor. What it can do is asked of the device
  // through the api, so this draws nothing for a camera that cannot turn.
  //
  // A direction runs for as long as it is held: the press starts the motor and
  // the release — wherever on the page it lands — stops it. The api stops a
  // move nobody stopped, so a release that never arrives costs seconds.

  import { onDestroy } from "svelte";
  import {
    ApiError,
    ArmedButton,
    Button,
    Field,
    Heading,
    Icon,
    Notice,
    Tag,
    Toggle,
    toasts,
  } from "#lib/kit/index.js";
  import { t } from "#lib/i18n/index.js";
  import { api, type PtzMove, type PtzState } from "#lib/api/index.js";

  let { cameraId }: { cameraId: string } = $props();

  let ptz = $state<PtzState | null>(null);
  let failure = $state<string | null>(null);
  let busy = $state(false);
  let naming = $state(false);
  let name = $state("");

  async function load(id: string) {
    try {
      const got = await api.getPtz(id);
      if (id !== cameraId) return;
      // The demo answers an unknown read with an empty list.
      ptz = !Array.isArray(got) && (got.pan_tilt || got.zoom) ? got : null;
      failure = null;
    } catch (e) {
      if (id !== cameraId) return;
      ptz = null;
      // 404 is a camera with no motor: nothing to draw and nothing to report.
      failure = e instanceof ApiError && e.status === 404 ? null : (e as Error).message;
    }
  }

  $effect(() => {
    const id = cameraId;
    ptz = null;
    failure = null;
    naming = false;
    void load(id);
  });

  function report(e: unknown) {
    toasts.error((e as Error).message);
  }

  async function run(action: () => Promise<unknown>) {
    if (busy) return;
    busy = true;
    try {
      await action();
    } catch (e) {
      report(e);
    } finally {
      busy = false;
      await load(cameraId);
    }
  }

  let started: Promise<unknown> | null = null;

  function release() {
    window.removeEventListener("pointerup", release);
    window.removeEventListener("pointercancel", release);
    window.removeEventListener("blur", release);
    const pending = started;
    if (!pending) return;
    started = null;
    const id = cameraId;
    // After the start has reached the camera: a stop that overtakes it stops
    // nothing, and the motor then runs until the api's own limit.
    void pending
      .then(() => api.ptzStop(id))
      .catch(report)
      .finally(() => load(id));
  }

  function press(move: PtzMove) {
    if (busy || started) return;
    started = api.ptzMove(cameraId, move);
    window.addEventListener("pointerup", release);
    window.addEventListener("pointercancel", release);
    window.addEventListener("blur", release);
  }

  function keydown(event: KeyboardEvent, move: PtzMove) {
    if (event.repeat || (event.key !== " " && event.key !== "Enter")) return;
    event.preventDefault();
    press(move);
  }

  function keyup(event: KeyboardEvent) {
    if (event.key === " " || event.key === "Enter") release();
  }

  onDestroy(release);

  async function setHome() {
    const saved = await api.ptzSetHome(cameraId);
    if (!saved.guard) toasts.error(t("ptz_guard_refused"));
  }

  async function savePreset() {
    await api.ptzSavePreset(cameraId, name.trim());
    name = "";
    naming = false;
  }
</script>

{#snippet held(move: PtzMove, label: string, icon: string, turn: string)}
  <span
    role="presentation"
    class="inline-flex touch-none select-none"
    onpointerdown={(e) => {
      if (e.button === 0) press(move);
    }}
    onkeydown={(e) => {
      keydown(e, move);
    }}
    onkeyup={keyup}
    oncontextmenu={(e) => {
      e.preventDefault();
    }}
  >
    <Button square {label} title={label} disabled={busy}>
      <span class="inline-flex {turn}"><Icon name={icon} size={18} /></span>
    </Button>
  </span>
{/snippet}

{#if failure}
  <div class="mt-6 max-w-5xl">
    <Heading label={t("ptz_title")} />
    <Notice tone="err">{failure}</Notice>
  </div>
{:else if ptz}
  <div class="mt-6 max-w-5xl">
    <Heading label={t("ptz_title")} />
    <div class="flex flex-wrap items-start gap-x-10 gap-y-6">
      <div class="flex items-center gap-6">
        {#if ptz.pan_tilt}
          <div class="grid w-fit grid-cols-3 gap-1">
            <span></span>
            {@render held("up", t("ptz_up"), "down", "rotate-180")}
            <span></span>
            {@render held("left", t("ptz_left"), "down", "rotate-90")}
            <span></span>
            {@render held("right", t("ptz_right"), "down", "-rotate-90")}
            <span></span>
            {@render held("down", t("ptz_down"), "down", "")}
            <span></span>
          </div>
        {/if}
        {#if ptz.zoom}
          <div class="grid w-fit gap-1">
            {@render held("zoom_in", t("ptz_zoom_in"), "plus", "")}
            {@render held("zoom_out", t("ptz_zoom_out"), "minus", "")}
          </div>
        {/if}
      </div>

      {#if ptz.can_preset}
        <div class="grid gap-3">
          <div class="flex flex-wrap items-center gap-2">
            <Button disabled={busy || !ptz.home} onclick={() => run(() => api.ptzGoHome(cameraId))}>
              {t("ptz_go_home")}
            </Button>
            <ArmedButton tone="quiet" disabled={busy} onconfirm={() => run(setHome)}>
              {t("ptz_set_home")}
            </ArmedButton>
            {#if ptz.away_since}<Tag tone="warn">{t("ptz_away")}</Tag>{/if}
          </div>

          <div class="grid gap-2">
            <span class="text-s text-baba-text-faint">{t("ptz_presets")}</span>
            <div class="flex flex-wrap items-center gap-2">
              {#each ptz.presets as preset (preset.id)}
                <Button
                  size="small"
                  selected={preset.home}
                  disabled={busy}
                  onclick={() => run(() => api.ptzGoto(cameraId, preset.id))}
                >
                  {preset.home ? t("ptz_preset_home") : preset.name}
                </Button>
              {/each}
              {#if !naming}
                <Button size="small" disabled={busy} onclick={() => (naming = true)}>
                  <Icon name="plus" />{t("ptz_preset_new")}
                </Button>
              {/if}
            </div>
            {#if naming}
              <form
                class="flex flex-wrap items-end gap-2"
                onsubmit={(e) => {
                  e.preventDefault();
                  if (name.trim()) void run(savePreset);
                }}
              >
                <Field id="ptz-preset-name" label={t("ptz_preset_name")} bind:value={name} />
                <Button type="submit" tone="primary" disabled={busy || !name.trim()}>
                  {t("ptz_preset_save")}
                </Button>
                <Button disabled={busy} onclick={() => (naming = false)}>
                  {t("ptz_preset_cancel")}
                </Button>
              </form>
            {/if}
          </div>
        </div>
      {/if}

      {#if ptz.tracking !== null}
        {@const tracking = ptz.tracking}
        <div class="flex items-center gap-3">
          <span class="text-m">{t("ptz_tracking")}</span>
          <Toggle
            checked={tracking}
            label={t("ptz_tracking")}
            disabled={busy}
            onclick={() => run(() => api.ptzSetTracking(cameraId, !tracking))}
          />
        </div>
      {/if}
    </div>
  </div>
{/if}
