# Settings → Detection

## How the page is built

- `web/src/lib/pipelineSettings.svelte.ts` is the one map of which stored value
  stands in which decision card (`DECISIONS`, `STRICTNESS_ADVANCED`). A decision
  is a place on the page: its main knob and its Advanced knobs are each the
  value the pipeline reads. Nothing is computed from a unified slider, so no
  mapping can drift from the stored values.
- A catalogue knob (`baba_core.tunables`) the map does not name falls into the
  folded "Pipeline thresholds" card under its API group, so a knob added on the
  server gets a row with no web change.
- `PUT /tunables` is a partial merge and `null` clears a knob back to the
  deployment value, so each threshold saves alone on entry: an emptied box or
  the row menu's Reset sends `null`, and emptying an inherited box sends
  nothing. `PUT /settings/tracking` replaces the whole object, so the stored
  values ride along with each slider release.
- A threshold that is not set shows the deployment value as the box's
  placeholder; the Reset menu item carries that number while a value is set.

## What the page does not show

- Idle frame rate (`idle_fps`, `target_fps`) and `maintain_conf` exist only per
  camera, on the camera's page; there is no global route for them.
- The per-camera rules (`CameraDetectionRulesCard`) draw the rule widgets in a
  hand-built grid, while the global rule row is a kit `Row`.
- On a phone the kit `Row` cuts a long threshold name to one line.

## Walking the page in a browser without a backend

The demo fixtures hold no `/tunables` or `/settings/tracking`, so the page is
walked on `vite dev` with a Playwright fake of the API.

- Copy `web/` into the `deps` target image of `web/Dockerfile` and start
  `BABA_GO2RTC_API_PASSWORD=x npx vite dev --host 0.0.0.0`.
- Join `mcr.microsoft.com/playwright` to it with `--network container:<web>`
  and open `127.0.0.1:5173`; `localhost` resolves to `::1` and is refused.
- Route the fake by a regex anchored on the origin
  (`^http://127.0.0.1:5173/api/`). The glob `**/api/**` also catches vite's
  module requests under `/src/lib/api/`, and the page answers 500.
- Keep the script and screenshots under `.git/<name>` on the project disk and
  remove them afterwards; the session scratchpad is invisible to Docker.
