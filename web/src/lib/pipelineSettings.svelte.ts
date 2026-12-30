// The settings the Detection page shows as a few decisions: which stored value
// answers each one, and which values stand behind it. Every knob stays the
// value the pipeline reads — nothing here derives one from another — so a
// decision is only a place on the page, never a second meaning.
import { api, type TrackingDefaults, type Tunable } from "#lib/api/index.js";
import type { MessageKey } from "#lib/i18n/index.js";
import { toasts } from "#lib/kit/index.js";

export interface TrackingKnob {
  kind: "tracking";
  key: keyof TrackingDefaults;
  label: MessageKey;
  hint: MessageKey;
  min: number;
  max: number;
  step: number;
  unit: "percent" | "seconds";
}
export interface TunableKnob {
  kind: "tunable";
  name: string;
}
export type Knob = TrackingKnob | TunableKnob;

export interface Decision {
  id: string;
  title: MessageKey;
  main: Knob;
  advanced: Knob[];
}

const tunable = (name: string): TunableKnob => ({ kind: "tunable", name });

const STILLNESS_RATIO: TrackingKnob = {
  kind: "tracking",
  key: "stillness_ratio",
  label: "camera_stillness_ratio",
  hint: "camera_stillness_ratio_hint",
  min: 0.05,
  max: 0.3,
  step: 0.01,
  unit: "percent",
};
const PARK_SECONDS: TrackingKnob = {
  kind: "tracking",
  key: "park_seconds",
  label: "camera_park_seconds",
  hint: "camera_park_seconds_hint",
  min: 15,
  max: 300,
  step: 5,
  unit: "seconds",
};
const LOST_SECONDS: TrackingKnob = {
  kind: "tracking",
  key: "lost_seconds",
  label: "camera_lost_seconds",
  hint: "camera_lost_seconds_hint",
  min: 5,
  max: 120,
  step: 5,
  unit: "seconds",
};
const REID_LOST_SECONDS: TrackingKnob = {
  kind: "tracking",
  key: "reid_lost_seconds",
  label: "camera_reid_lost_seconds",
  hint: "camera_reid_lost_seconds_hint",
  min: 0,
  max: 300,
  step: 10,
  unit: "seconds",
};

export const DECISIONS: Decision[] = [
  {
    id: "stillness",
    title: "detection_decision_stillness",
    main: STILLNESS_RATIO,
    advanced: [PARK_SECONDS, tunable("static_window_ms"), tunable("static_move_min_px")],
  },
  {
    id: "presence",
    title: "detection_decision_presence",
    main: LOST_SECONDS,
    advanced: [REID_LOST_SECONDS, tunable("reid_distance_threshold"), tunable("emit_stale_s")],
  },
  {
    id: "anchor",
    title: "detection_decision_anchor",
    main: tunable("anchor_hold_dist"),
    advanced: [
      tunable("anchor_miss_limit"),
      tunable("anchor_check_interval_s"),
      tunable("anchor_max_age_h"),
      tunable("anchor_max_age_nonperson_h"),
      tunable("anchor_corroboration_min"),
    ],
  },
];

/** What stands behind the per-class confidence floors. */
export const STRICTNESS_ADVANCED: TunableKnob[] = [
  tunable("phantom_min_births"),
  tunable("phantom_min_span_s"),
  tunable("phantom_real_subject_conf"),
];

const PLACED = new Set(
  [...DECISIONS.flatMap((d) => [d.main, ...d.advanced]), ...STRICTNESS_ADVANCED]
    .filter((k) => k.kind === "tunable")
    .map((k) => k.name),
);

/** The catalogue's knobs no decision shows, so one added on the server still
 *  gets a row with no change here. */
export function unplaced(rows: Tunable[]): Tunable[] {
  return rows.filter((r) => !PLACED.has(r.name));
}

/** What a typed value asks for: a number, `null` for an emptied box (back to
 *  the deployment value), `undefined` for what is not a number. */
export function parseTunable(raw: string): number | null | undefined {
  const trimmed = raw.trim();
  if (trimmed === "") return null;
  const n = Number(trimmed);
  return Number.isFinite(n) ? n : undefined;
}

class PipelineSettings {
  tunables = $state<Tunable[]>([]);
  tracking = $state<TrackingDefaults | null>(null);
  loaded = $state(false);
  saving = $state(false);
  error = $state<string | null>(null);

  async load() {
    this.error = null;
    try {
      [this.tunables, this.tracking] = await Promise.all([
        api.listTunables(),
        api.getTrackingDefaults(),
      ]);
    } catch (e) {
      this.error = (e as Error).message;
    } finally {
      this.loaded = true;
    }
  }

  tunable(name: string): Tunable | undefined {
    return this.tunables.find((r) => r.name === name);
  }

  // The route replaces the whole object, so the stored values ride along.
  async setTracking(patch: Partial<TrackingDefaults>) {
    const stored = this.tracking;
    if (!stored) return;
    await this.send(async () => {
      this.tracking = await api.putTrackingDefaults({ ...stored, ...patch });
    });
  }

  async setTunable(name: string, value: number | null) {
    await this.send(async () => {
      this.tunables = await api.putTunables({ [name]: value });
    });
  }

  private async send(work: () => Promise<void>) {
    this.saving = true;
    try {
      await work();
    } catch (e) {
      toasts.error((e as Error).message);
    } finally {
      this.saving = false;
    }
  }
}

export const pipeline = new PipelineSettings();
