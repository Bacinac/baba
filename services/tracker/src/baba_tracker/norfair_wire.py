"""Between the bus and Norfair: detections in as Norfair detections, tracked
objects out as wire tracks."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import msgspec
import numpy as np
from baba_core.wire import DetectionWire, TrackWire
from norfair.tracker import Detection, TrackedObject

from baba_tracker.motion import MotionTracker
from baba_tracker.phantom_spots import PhantomSpots
from baba_tracker.track_smoothing import BoxHold, ClassStabilizer
from baba_tracker.zone_masks import ZoneMasks

log = logging.getLogger("baba.tracker")

_PERSON_CLASS_ID = 0


# ---------------------------------------------------------------------------
# Per-detection ancillary state. Norfair carries opaque `data` on each
# Detection through to the matched TrackedObject — we use that to pipe
# class_id / class_name / confidence through without parallel arrays.
# ---------------------------------------------------------------------------


class _DetData(msgspec.Struct, frozen=True):
    class_id: int
    class_name: str
    confidence: float
    # True when this detection cleared the per-camera BIRTH threshold. A track
    # is emitted only once it has matched at least one birth_eligible detection
    # (see `_tracked_to_wire`); below-birth detections keep an already-qualified
    # track alive but can't qualify one on their own.
    birth_eligible: bool = True


async def _build_norfair_detections(
    raw_dets: list[DetectionWire],
    rgb_crops: list[np.ndarray | None],
    embed: Callable[[list[np.ndarray]], Awaitable[np.ndarray]] | None,
    class_filter: tuple[int, ...],
) -> tuple[list[Detection], int, dict[str, int]]:
    """Combine raw detections with their RGB crops, run a single
    batched OSNet pass, and emit Norfair Detection objects with their
    embedding pre-attached.

    Class-filtered detections are dropped. A detection whose crop is missing
    is NOT: it is tracked WITHOUT an embedding. Losing the appearance vector
    costs re-ID (`_make_reid_distance` reads a missing embedding as "no
    match", so it simply never revives a dead track) — but the subject is
    still detected, still associated by IoU, and still becomes a track.
    Dropping it instead made a frame-ring stall silently blind the whole
    system: the detector kept publishing people at 0.93 while every one of
    them was discarded here, producing zero tracks and an empty Activity feed
    with not one error in the log (incident 2026-07-25).

    Returns (detections, n_missing_crop, dropped_by_class) so the caller can
    report the degradation loudly instead of swallowing it."""
    kept_idx: list[int] = []
    embed_slots: list[int] = []
    filt_crops: list[np.ndarray] = []
    dropped: dict[str, int] = {}
    for i, det in enumerate(raw_dets):
        if class_filter and det.class_id not in class_filter:
            # The declared allowlist is `detector_global_rules`, which the
            # operator edits in Settings and the detector already applies.
            # This is a SECOND one, frozen in the environment, and it has to
            # be widened by hand whenever the first one is. It dropped
            # silently — the only counterless discard on this path — so a
            # class enabled in the UI simply never became a track and nothing
            # anywhere said why.
            dropped[det.class_name] = dropped.get(det.class_name, 0) + 1
            continue
        slot = len(kept_idx)
        kept_idx.append(i)
        crop = rgb_crops[i]
        if crop is not None:
            embed_slots.append(slot)
            filt_crops.append(crop)

    embeddings = await embed(filt_crops) if embed is not None and filt_crops else None
    emb_by_slot: dict[int, np.ndarray] = {}
    if embeddings is not None:
        for k, slot in enumerate(embed_slots):
            emb_by_slot[slot] = embeddings[k]

    out: list[Detection] = []
    for slot, i in enumerate(kept_idx):
        det = raw_dets[i]
        points = np.array(
            [[det.x1, det.y1], [det.x2, det.y2]],
            dtype=np.float32,
        )
        out.append(
            Detection(
                points=points,
                scores=np.array([det.confidence, det.confidence], dtype=np.float32),
                embedding=emb_by_slot.get(slot),
                data=_DetData(
                    class_id=det.class_id,
                    class_name=det.class_name,
                    confidence=det.confidence,
                    birth_eligible=det.birth_eligible,
                ),
            )
        )
    return out, len(kept_idx) - len(embed_slots), dropped


# COCO vehicle classes. The nano detector boxes one vehicle under two classes
# (car+truck) as readily as one, and a cut-off car split across a full-frame
# box + a tile fragment can carry either label per id — so treat the whole
# group as same-class when deduping tracks. `person` is deliberately NOT here:
# a person in front of a car must never be deduped away.
_VEHICLE_GROUP = frozenset({2, 3, 5, 7})  # car, motorcycle, bus, truck
_TRACK_DEDUP_IOU = 0.6
_TRACK_CONTAIN_FRAC = 0.7


def _dedup_wire_tracks(tracks: list[TrackWire]) -> list[TrackWire]:
    """Suppress an emitted track that heavily overlaps a LARGER same-class (or
    same-vehicle-group) track — one physical object carrying two track ids.

    West's cut-off carport car parks as a full-car box plus, intermittently, a
    corner-fragment box on a second id (live: id=10 grey car + a transient 48%
    fragment). Keep the larger box (the whole object), drop the fragment.

    Overlap-gated so distinct neighbours survive: the red car and the grey car
    beside it measured IoU ~0.07 / 19% containment — nowhere near the 0.6 IoU /
    0.7 containment bar — so both stay. Stateless per frame, mirroring the
    detector's own dedup but at the track layer, where two persistent ids each
    keep their own detection stream alive so the per-frame detector dedup can't
    reach them. The suppressed track stays alive inside Norfair (like the
    birth-qualified gate); it's just invisible downstream this frame."""
    if len(tracks) < 2:
        return tracks
    kept: list[TrackWire] = []
    # Largest first: a fragment is by definition smaller than the whole object,
    # so the whole is always the survivor and `t` is always the ≤ candidate.
    for t in sorted(tracks, key=lambda w: -((w.x2 - w.x1) * (w.y2 - w.y1))):
        area_t = max(0.0, t.x2 - t.x1) * max(0.0, t.y2 - t.y1)
        dup = False
        for k in kept:
            same = t.class_id == k.class_id or (
                t.class_id in _VEHICLE_GROUP and k.class_id in _VEHICLE_GROUP
            )
            if not same:
                continue
            ix = max(0.0, min(t.x2, k.x2) - max(t.x1, k.x1))
            iy = max(0.0, min(t.y2, k.y2) - max(t.y1, k.y1))
            inter = ix * iy
            if inter <= 0.0:
                continue
            area_k = max(0.0, k.x2 - k.x1) * max(0.0, k.y2 - k.y1)
            union = area_t + area_k - inter
            iou = inter / union if union > 0 else 0.0
            contained = inter / area_t if area_t > 0 else 0.0
            if iou >= _TRACK_DEDUP_IOU or contained >= _TRACK_CONTAIN_FRAC:
                dup = True
                break
        if not dup:
            kept.append(t)
    return kept


def _matched_detection(to: TrackedObject) -> tuple[int, Any, _DetData] | None:
    """(track id, Norfair detection, our payload) for a tracked object that
    carries one of our detections; None for anything else."""
    if to.id is None:
        return None
    det = to.last_detection
    if not isinstance(det.data, _DetData):
        return None
    return int(to.id), det, det.data


def _tracked_to_wire(
    tracked_objects: list[TrackedObject],
    motion: MotionTracker,
    classes: ClassStabilizer,
    box_hold: BoxHold,
    ts_ns: int,
    birth_qualified: set[int],
    *,
    slug: str,
    spots: PhantomSpots | None,
    zones: ZoneMasks | None,
    frame_width: int,
    frame_height: int,
    last_matched: dict[int, tuple[int, int]],
    emit_stale_ns: int,
) -> tuple[list[TrackWire], int, dict[int, bool]]:
    """Map Norfair's confirmed `TrackedObject`s to our wire format, plus the
    number of class-stabilizer corrections this tick (telemetry: a flip storm
    is a scene-quality fingerprint). Unconfirmed (initialising) trackers are
    skipped — downstream wants a stable id, and Norfair's
    `initialization_delay` already gates against single-frame flashes.

    Two-threshold gate: `birth_qualified` (mutated in place, per camera) is the
    set of track ids that have matched at least one birth-eligible detection. A
    Norfair object that only ever matched below-birth (maintain-only) detections
    — a low-confidence clutter phantom — is NOT emitted, but keeps living inside
    Norfair so a later high-confidence hit can qualify it. Once qualified, a
    track stays emitted while any detection keeps it alive, however far its
    score decays (seated person, parked car).

    Two spatial gates run on top of it, both needing normalised coords (so a
    zero frame_width — a producer that predates the field — disables them
    rather than silently mis-mapping a polygon onto pixel coords):

    * ignore zones: operator says "never track anything here" (neighbour's
      property). Unconditional and cheap, so it runs first, before any state
      is spent on the track.
    * static-phantom spots: the registry has learned that nothing born at
      these pixels has EVER moved, over hours (see phantom_spots). Applied to
      what we EMIT, not to what we track — `observe()` runs before the gate
      and takes the live `ever_moved`, so a suppressed track that moves is
      emitted from that very tick and clears its spot for good."""
    out: list[TrackWire] = []
    flips = 0
    # track_id → "travelled far enough to be a subject rather than furniture".
    # A lower bar than the wire's `ever_moved`; only the anchor consumes it.
    arrived: dict[int, bool] = {}
    has_dims = frame_width > 0 and frame_height > 0
    now_s = ts_ns / 1e9
    for to in tracked_objects:
        matched = _matched_detection(to)
        if matched is None:
            continue
        tid, det, data = matched
        # Emission staleness: Norfair keeps a lost track alive for the whole
        # association window (patio: 100 s) and returns it COASTING — same
        # stale `last_detection`, Kalman-predicted box. Emitting that
        # published a phantom at the old spot while a new track already
        # followed the subject (observed: 57 s of overlapping double tracks
        # for one patio visit). A fresh match swaps the `last_detection`
        # OBJECT, so its identity is the match signal; past the cutoff the
        # track stays in Norfair (re-association memory, id continuity) but
        # is not emitted — presence beyond it belongs to the appearance
        # anchor, which verifies the pixels instead of trusting a prediction.
        det_key = id(det)
        prev = last_matched.get(tid)
        fresh = prev is None or prev[0] != det_key
        if prev is None or fresh:
            last_matched[tid] = (det_key, ts_ns)
        elif ts_ns - prev[1] > emit_stale_ns:
            continue
        pts = det.points
        x1, y1 = float(pts[0][0]), float(pts[0][1])
        x2, y2 = float(pts[1][0]), float(pts[1][1])
        nbox = (
            (
                x1 / frame_width,
                y1 / frame_height,
                x2 / frame_width,
                y2 / frame_height,
            )
            if has_dims
            else None
        )
        # Operator-declared dead ground: nothing here is ever a subject, so
        # bail before spending class/motion/phantom state on it.
        if nbox is not None and zones is not None and zones.ignored(slug, nbox):
            continue
        if data.birth_eligible:
            birth_qualified.add(tid)
        if tid not in birth_qualified:
            continue  # maintain-only / phantom — invisible downstream
        # Stable class first — the motion tracker's parked-ghost registry
        # keys spots by the majority-vote class so a one-frame class flip
        # can't dodge (or wrongly claim) a ghost match at birth.
        s_class_id, s_class_name = classes.stable(
            tid, data.class_id, data.class_name, data.confidence, ts_ns, fresh=fresh
        )
        if s_class_id != data.class_id:
            flips += 1
        # Only a tick that actually saw the subject may testify about whether
        # it moved. While Norfair coasts it returns the SAME `last_detection`
        # with a predicted box, and feeding those to the state machine filled
        # the stillness history with identical centroids — so a subject that
        # had LEFT read as perfectly still, was promoted to `stationary`, and
        # left a parked ghost at its exit box for the ghost registry's two
        # hours. The comment below says motion.update runs on the live box;
        # `fresh` is what makes that true.
        if fresh:
            m_state, m_since, m_ever_moved, m_arrived = motion.update(
                tid, (x1, y1, x2, y2), s_class_name, ts_ns
            )
        else:
            m_state, m_since, m_ever_moved, m_arrived = motion.peek(tid)
        arrived[tid] = m_arrived
        # Learned static clutter. `observe` both records the evidence and
        # returns the verdict — see its ordering contract. A spot inside a
        # parking zone is EXEMPT: a vehicle that sits in its designated spot
        # for days banks no mover and looks identical to clutter, but the
        # operator drew the zone there precisely because things park (and stay)
        # there. observe() still runs (records the birth + banks movers, so the
        # registry keeps learning and self-heals) — only the suppress verdict
        # is overridden.
        suppressed = (
            nbox is not None
            and spots is not None
            and spots.observe(slug, s_class_name, nbox, tid, m_ever_moved, now_s, data.confidence)
        )
        if suppressed and s_class_id == _PERSON_CLASS_ID and m_arrived:
            suppressed = False
        if suppressed and nbox is not None and zones is not None and zones.in_parking(slug, nbox):
            suppressed = False
        if suppressed:
            continue
        # motion.update ran on the LIVE box (it must see real movement); the
        # hold only rewrites what we EMIT — a parked track keeps its
        # established whole-object box + score instead of a degraded fragment.
        (hx1, hy1, hx2, hy2), h_conf = box_hold.resolve(
            tid, (x1, y1, x2, y2), data.confidence, m_state, ts_ns
        )
        out.append(
            TrackWire(
                track_id=tid,
                x1=hx1,
                y1=hy1,
                x2=hx2,
                y2=hy2,
                class_id=s_class_id,
                class_name=s_class_name,
                confidence=h_conf,
                motion_state=m_state,
                state_since_ns=m_since,
                ever_moved=m_ever_moved,
                first_seen_ns=int(getattr(to, "_baba_first_ns", 0) or 0),
                # Evidence timestamp, not emission timestamp: `last_matched`
                # holds the tick this track last matched a REAL detection, so
                # the coasting frames before the staleness cutoff no longer
                # read as presence downstream.
                last_matched_ns=int(last_matched.get(tid, (0, ts_ns))[1]),
            )
        )
    # Drop qualified ids whose track has died out of Norfair, so the set can't
    # grow unbounded across the process lifetime.
    live_ids = {int(to.id) for to in tracked_objects if to.id is not None}
    birth_qualified &= live_ids
    for dead in [t for t in last_matched if t not in live_ids]:
        del last_matched[dead]
    if spots is not None:
        # Same bound on the registry's per-track bookkeeping. The spots
        # themselves survive — they're the accumulated evidence.
        spots.forget_tracks(slug, live_ids)
    # Collapse one physical object carried on two ids (west's cut-off car:
    # whole-box + corner fragment) to a single emitted box.
    out = _dedup_wire_tracks(out)
    return out, flips, arrived
