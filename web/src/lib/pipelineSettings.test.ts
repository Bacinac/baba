import { describe, expect, it } from "vitest";
import type { Tunable } from "#lib/api/index.js";
import {
  DECISIONS,
  STRICTNESS_ADVANCED,
  parseTunable,
  unplaced,
} from "#lib/pipelineSettings.svelte.js";

const knob = (name: string): Tunable => ({
  name,
  group: "tracking_defaults",
  value: 1,
  default: 1,
  lo: 0,
  hi: 2,
  help_key: "tun_anchor_hold_dist",
  is_set: false,
});

describe("decisions", () => {
  it("show every setting once", () => {
    const shown = [...DECISIONS.flatMap((d) => [d.main, ...d.advanced]), ...STRICTNESS_ADVANCED];
    const ids = shown.map((k) => (k.kind === "tracking" ? k.key : k.name));
    expect(new Set(ids).size).toBe(ids.length);
  });

  it("leave a knob they do not name to the thresholds card", () => {
    const rows = [knob("anchor_hold_dist"), knob("phantom_min_births"), knob("added_tomorrow")];
    expect(unplaced(rows).map((r) => r.name)).toEqual(["added_tomorrow"]);
  });
});

describe("parseTunable", () => {
  it("reads a number", () => {
    expect(parseTunable(" 0.35 ")).toBe(0.35);
    expect(parseTunable("0")).toBe(0);
  });
  it("takes an emptied box as a return to the deployment value", () => {
    expect(parseTunable("  ")).toBeNull();
  });
  it("refuses what is not a number", () => {
    expect(parseTunable("abc")).toBeUndefined();
  });
});
