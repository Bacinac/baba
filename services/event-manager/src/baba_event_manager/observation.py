"""What one tracker wire adds to a track's record: its opening, its continuation and its tally."""

from __future__ import annotations

import logging
from uuid import uuid4

from baba_core.wire import TracksMessage, TrackWire

from baba_event_manager._state import TrackState

log = logging.getLogger("baba.event-manager")

# How far a track's start may be back-dated to the tracker's first sighting of
# the underlying object (TrackWire.first_seen_ns). Covers a real entrance
# (birth gate + idle-fps ramp-up: a few seconds) with room to spare, while
# refusing to inherit the whole life of an object that lingered unqualified —
# that would invent a visit that never happened.
_FIRST_SEEN_BACKDATE_MAX_NS = 30 * 1_000_000_000


def travel_px(rec: TrackState) -> float:
    dx = rec.max_cx - rec.min_cx
    dy = rec.max_cy - rec.min_cy
    return (dx * dx + dy * dy) ** 0.5


def travel_ratio(rec: TrackState) -> float:
    """How far the bbox centre travelled, in units of the object's own size."""
    # Normalise by the object's bbox diagonal, NOT the frame edge. Frame-
    # fraction is resolution-dependent the wrong way: on a 320px downscaled
    # cam (shed/backyard) a parked car's ~25px bbox jitter is ~8% of the
    # frame (> any sane frame threshold → never suppressed → endless clips),
    # yet it's a small fraction of the car. Object-relative travel is
    # resolution- AND distance-independent: parked car ≈ 0.1-0.3× its size,
    # a car that drives through moves many car-lengths.
    bw = rec.last_bbox[2] - rec.last_bbox[0]
    bh = rec.last_bbox[3] - rec.last_bbox[1]
    return travel_px(rec) / max(1.0, (bw * bw + bh * bh) ** 0.5)


def note_observation(rec: TrackState, msg: TracksMessage, t: TrackWire) -> None:
    # Liveness keeps advancing (finalize timeout); EVIDENCE only when the
    # subject was actually seen — see TrackState.
    rec.last_seen_ns = msg.timestamp_ns
    rec.last_evidence_ns = max(rec.last_evidence_ns, t.last_matched_ns or msg.timestamp_ns)
    if votes_on_class(msg, t):
        rec.n_observations += 1
    rec.max_confidence = max(rec.max_confidence, t.confidence)
    rec.last_bbox = (t.x1, t.y1, t.x2, t.y2)
    cx = (t.x1 + t.x2) / 2.0
    cy = (t.y1 + t.y2) / 2.0
    rec.min_cx = min(rec.min_cx, cx)
    rec.max_cx = max(rec.max_cx, cx)
    rec.min_cy = min(rec.min_cy, cy)
    rec.max_cy = max(rec.max_cy, cy)


def votes_on_class(msg: TracksMessage, t: TrackWire) -> bool:
    # Only a detection matched on THIS frame says what the subject is. A hold
    # wire repeats the held class every tick, and a coasting track repeats its
    # last label for up to the emission staleness cutoff; counted, either one
    # outvotes the detector on exactly the long, seated visits where it flips.
    return not t.held and (t.last_matched_ns or msg.timestamp_ns) == msg.timestamp_ns


def continued_record(
    cam: dict[int, TrackState], msg: TracksMessage, t: TrackWire
) -> TrackState | None:
    """This track's record, with the visit it continues folded in.

    The appearance hold watched this spot and matched the new arrival
    against the subject it was holding: same person, new id. Everything
    that makes a visit continuous rides along — the same db_track_id and
    first_seen_ns (so it stays ONE visit rather than two touching ones),
    the zone enter/dwell state (so a heating zone never sees an exit), the
    observation count and the identity. Without this the join had to be
    rediscovered downstream through global_id re-ID, which is precisely
    what fails on someone sitting with their back to the camera.
    """
    rec = cam.get(t.track_id)
    if not t.continues_track_id or t.continues_track_id == t.track_id:
        return rec
    prev = cam.pop(t.continues_track_id, None)
    if prev is None or prev is rec:
        return rec
    if rec is None:
        how = "one presence, visit carries on"
    else:
        # LATE handover: the successor had to live ~2 s before it could
        # take the baton (mayfly filter), so by the time the continuation
        # arrives it already opened a young record of its own.
        prev.absorb(rec)
        how = "young record folded into the visit"
    cam[t.track_id] = prev
    prev.previous_ids.add(t.continues_track_id)
    log.info(
        "track %s continues %s on %s — %s",
        t.track_id,
        t.continues_track_id,
        msg.camera_id,
        how,
    )
    return prev


def open_record(msg: TracksMessage, t: TrackWire) -> TrackState:
    first_motion = t.motion_state or "active"
    # A visit starts when the SUBJECT appeared, not when the tracker
    # finally confirmed them: the birth gate needs consecutive confident
    # frames while the camera ramps up from idle fps, so the confirmed
    # moment is seconds into a real entrance. The tracker back-dates it to
    # the earliest detection of this object (wire.first_seen_ns), which is
    # what the Activity clip anchors on — no fixed pre-roll guess. Bounded:
    # an object can sit UNQUALIFIED for a long time (a low-confidence
    # phantom that only later earns a confident hit), and inheriting that
    # whole span would invent a visit that never happened.
    first_ns = msg.timestamp_ns
    if t.first_seen_ns and 0 < msg.timestamp_ns - t.first_seen_ns <= _FIRST_SEEN_BACKDATE_MAX_NS:
        first_ns = t.first_seen_ns
    cx = (t.x1 + t.x2) / 2.0
    cy = (t.y1 + t.y2) / 2.0
    return TrackState(
        first_seen_ns=first_ns,
        last_seen_ns=msg.timestamp_ns,
        last_evidence_ns=t.last_matched_ns or msg.timestamp_ns,
        class_id=t.class_id,
        class_name=t.class_name,
        max_confidence=t.confidence,
        n_observations=int(votes_on_class(msg, t)),
        last_bbox=(t.x1, t.y1, t.x2, t.y2),
        min_cx=cx,
        max_cx=cx,
        min_cy=cy,
        max_cy=cy,
        db_track_id=uuid4(),
        # Diff baseline is the first OBSERVED state, not a hardcoded
        # "active" — a track born parked (tracker birth-suppression on
        # static-clutter phantoms) never transitioned, so it must not emit
        # object_parked.
        last_motion_state=first_motion,
        # ever_moved carries provenance through the tracker's ghost chain:
        # a seated person's flicker respawn is born parked yet still
        # zone-eligible, so presence (DIDA radio-on-patio) survives track
        # churn. A phantom respawn has ever_moved=False and stays silent.
        ever_active=first_motion == "active" or t.ever_moved,
        epoch=msg.epoch,
    )
