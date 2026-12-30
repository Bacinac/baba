"""Zone visits of a track: which zones admit it, and the enter, dwell and exit each visit tells."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from baba_core.event_kinds import EventKind
from baba_core.events import TrackEvent
from baba_core.wire import TracksMessage, TrackWire

from baba_event_manager._gating import (
    _ZONE_CLASS_REJECTED,
    _effective_motion_gate,
    _motion_gate_allows,
    _zone_class_rule,
)
from baba_event_manager._state import TrackState

if TYPE_CHECKING:
    from baba_event_manager.zones import ZonesResolver

log = logging.getLogger("baba.event-manager")


def zone_gate_verdict(
    touched_zone: bool, enter_fired: bool, came_to_rest: bool, is_person: bool
) -> str | None:
    """Which zone gate hides this track — "off-zone", "sub-dwell", or neither.

    Zones are how the operator declares what they care about, so a track that
    touched none of them is theirs to keep out of the timeline. `min_dwell_ms`
    is the narrower claim: it filters what PASSED THROUGH a zone, and a vehicle
    that came to rest did not pass through. Without that exception a car cannot
    park within sight of the camera it parks under — the zone rules that carry
    a dwell are `moving_only`, so the clock runs only while the car is still
    driving, and it stops seconds after entering.

    A person passes BOTH gates, for the same reason they already passed the
    motion gate: these thresholds are aimed at vehicles and at traffic clipping
    a corner of the frame, and a person on the property is the event this
    system exists for. Measured over thirty days on the gate camera, which
    watches a gap nobody stands in: of 143 people it followed and never
    recorded, 49 crossed a polygon too briefly for the five-second dwell and 94
    never touched one at all — so gating people on zones recorded one visitor
    in six. Letting both go costs 3.5 rows a day across all seven cameras, and
    the tool for "this part of the frame is not mine" remains the `ignore`
    zone, which the detector applies before any of this.
    """
    if is_person:
        return None
    if not touched_zone:
        return "off-zone"
    if not enter_fired and not came_to_rest:
        return "sub-dwell"
    return None


def admitting_zones(
    zones: ZonesResolver, msg: TracksMessage, t: TrackWire
) -> tuple[frozenset[Any], dict[Any, int], dict[Any, int]]:
    """The zones this track is inside and each one's rules let fire, with
    the per-zone dwell and cooldown overrides of those that did.

    Point-in-polygon on the bbox *bottom-centre* (y2) instead of the
    geometric centre — for ground-plane zones like "parking" or "doorway"
    the bottom edge is the foot position, which is what the operator
    actually drew against in the snapshot. The midpoint would trigger
    "entered the parking" while the person is just walking past with their
    head crossing the line. Raw membership is then filtered by the
    per-zone class allowlist, min_confidence and min_area_pct (layer 3 of
    the detection-rules tower); zones with no class_rules pass every
    class.
    """
    fw, fh = float(msg.frame_width), float(msg.frame_height)
    raw = zones.inside(msg.camera_id, (t.x1 + t.x2) / 2.0 / fw, t.y2 / fh)
    bbox_area_pct = ((t.x2 - t.x1) * (t.y2 - t.y1)) / (fw * fh)
    admitted: set[Any] = set()
    dwell_ms: dict[Any, int] = {}
    cooldown_s: dict[Any, int] = {}
    for zid in raw:
        zmeta = zones.zone_meta(msg.camera_id, zid)
        rule = _zone_class_rule(zmeta, t.class_name)
        if rule is _ZONE_CLASS_REJECTED:
            continue
        # Motion gate: a Parking/Entry/Interest zone is not supposed to
        # fire events for stationary objects (parked-car bbox jitter is the
        # canonical case). Per-class rule beats the zone-kind default;
        # "moving_only" suppresses while the tracker reports the subject as
        # stationary or parked. Without gating, membership is purely a
        # geometric containment check and a static bbox whose centre
        # wobbles across the polygon edge generates an endless enter/exit
        # stream.
        gate = _effective_motion_gate(zmeta, rule)
        if not _motion_gate_allows(gate, t.motion_state, t.class_name):
            continue
        if rule is not None:
            # Say WHICH gate rejected and by how much. Twice now a whole
            # class of subject has gone missing from Activity and the only
            # clue was "off-zone" — the numbers were reachable but never
            # written down, so both hunts were guesswork against live data.
            if rule.min_confidence is not None and t.confidence < rule.min_confidence:
                log.debug(
                    "zone reject cam=%s tid=%s class=%s zone=%s min_confidence %.3f < %.3f",
                    msg.camera_id,
                    t.track_id,
                    t.class_name,
                    zid,
                    t.confidence,
                    rule.min_confidence,
                )
                continue
            if rule.min_area_pct is not None and bbox_area_pct < rule.min_area_pct:
                log.debug(
                    "zone reject cam=%s tid=%s class=%s zone=%s min_area_pct %.5f < %.5f",
                    msg.camera_id,
                    t.track_id,
                    t.class_name,
                    zid,
                    bbox_area_pct,
                    rule.min_area_pct,
                )
                continue
            if rule.min_dwell_ms is not None:
                dwell_ms[zid] = rule.min_dwell_ms
            if rule.cooldown_s is not None:
                cooldown_s[zid] = rule.cooldown_s
        admitted.add(zid)
    return frozenset(admitted), dwell_ms, cooldown_s


def open_zone_exits(local_tid: int, rec: TrackState) -> list[TrackEvent]:
    """zone_exit for every zone the track was still inside when we lost
    sight of it — but only where the matching zone_enter was emitted. A
    track that never cleared a zone's min_dwell_ms produced no enter, and
    an exit without one would be a phantom with nothing to anchor it."""
    exits: list[TrackEvent] = []
    for zid in rec.inside_zones:
        entered_as = rec.enter_emitted.get(zid)
        if entered_as is not None:
            exits.append(
                TrackEvent(
                    "zone_exit",
                    local_tid,
                    rec.db_track_id,
                    entered_as[0],
                    entered_as[1],
                    rec.last_bbox,
                    zid,
                )
            )
    return exits


def leave_all_zones(rec: TrackState) -> None:
    rec.inside_zones.clear()
    rec.dwell_emitted.clear()
    rec.enter_emitted.clear()
    rec.enter_muted.clear()


class ZoneVisits:
    def __init__(self) -> None:
        # Per-zone cooldown bookkeeping: maps (zone_id, class_name) to the
        # wall-clock ns of the last visit told. A visit that begins inside
        # `cooldown_s` of it is dropped whole, enter, dwell and exit —
        # prevents flooding the timeline when multiple tracks enter the same
        # area in quick succession (e.g. group of people crossing a doorway).
        self._last_told_ns: dict[tuple[Any, str], int] = {}

    def _cooldown_ok(
        self,
        zone_id: Any,
        class_name: str,
        cooldown_s: int,
        now_ns: int,
    ) -> bool:
        """Return True if a visit of this class to the zone may be told now,
        and record `now_ns` as the last one told. The cooldown is asked once
        per visit, at its enter: the exit and the dwell follow what the enter
        got. `cooldown_s == 0` short-circuits — no cooldown, always pass."""
        if cooldown_s <= 0:
            return True
        key = (zone_id, class_name)
        last = self._last_told_ns.get(key, 0)
        window_ns = cooldown_s * 1_000_000_000
        if now_ns - last < window_ns:
            return False
        self._last_told_ns[key] = now_ns
        return True

    def note(
        self,
        zones: ZonesResolver,
        msg: TracksMessage,
        t: TrackWire,
        rec: TrackState,
        pending: list[TrackEvent],
        dwell_threshold_ms: int,
    ) -> None:
        current, dwell_ms, cooldown_s = admitting_zones(zones, msg, t)

        def told(kind: EventKind, zid: Any, cls: tuple[int, str]) -> None:
            pending.append(
                TrackEvent(kind, t.track_id, rec.db_track_id, cls[0], cls[1], rec.last_bbox, zid)
            )

        previous = frozenset(rec.inside_zones)
        # An entry only records entry_ns; `zone_enter` waits for the dwell gate
        # below. An exit fires only when the matching `zone_enter` did, and
        # under the class that enter carried: a track that left before its
        # dwell threshold never produced an enter, one whose enter the cooldown
        # held back produced none either, and a track the detector renamed
        # mid-visit (person to cat) would otherwise file a cat leaving a zone
        # no cat entered. Measured before this held: 1460 exits to 926 enters
        # in a week.
        for entered in current - previous:
            rec.inside_zones[entered] = msg.timestamp_ns
            rec.touched_zone = True
        for exited in previous - current:
            rec.inside_zones.pop(exited, None)
            rec.dwell_emitted.discard(exited)
            rec.enter_muted.discard(exited)
            entered_as = rec.enter_emitted.pop(exited, None)
            if entered_as is not None:
                told("zone_exit", exited, entered_as)

        # Deferred zone_enter: fires once the track has been inside the zone
        # continuously for its `min_dwell_ms`, which filters the typical CCTV
        # pollution of motorcycles / pedestrians zipping through a zone for
        # <1 s. Without a rule the gate is open and entry fires on the same
        # observation. The cooldown is asked here and nowhere else: a visit it
        # holds back stays untold to its end.
        for zid, entry_ns in rec.inside_zones.items():
            if zid in rec.enter_emitted or zid in rec.enter_muted:
                continue
            gate_ms = dwell_ms.get(zid, 0)
            if gate_ms > 0 and (msg.timestamp_ns - entry_ns) < gate_ms * 1_000_000:
                continue
            rec.ever_enter_fired = True
            if self._cooldown_ok(zid, t.class_name, cooldown_s.get(zid, 0), msg.timestamp_ns):
                rec.enter_emitted[zid] = (t.class_id, t.class_name)
                told("zone_enter", zid, rec.enter_emitted[zid])
            else:
                rec.enter_muted.add(zid)

        # Long-stay (zone_dwell): the track has been inside the zone for the
        # GLOBAL dwell threshold (default 30 s), the "loiter" indicator. Not
        # when the zone's own min_dwell_ms already covers it — then zone_enter
        # IS the long stay and a second event is redundant — nor when the
        # global threshold is off.
        global_ms = dwell_threshold_ms
        for zid, entry_ns in rec.inside_zones.items():
            if zid in rec.dwell_emitted or zid not in rec.enter_emitted:
                continue
            if global_ms <= 0 or dwell_ms.get(zid, 0) >= global_ms:
                continue
            if msg.timestamp_ns - entry_ns < global_ms * 1_000_000:
                continue
            rec.dwell_emitted.add(zid)
            told("zone_dwell", zid, rec.enter_emitted[zid])
