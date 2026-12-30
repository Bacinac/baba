"""Norfair association: one tracker per camera, matched by IoU and revived
by OSNet appearance."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import numpy as np
from baba_core.embed import OSNetOnnxBackend
from baba_core.pipeline_settings import Settings
from norfair.distances import VectorizedDistance
from norfair.tracker import Detection, TrackedObject, Tracker

from baba_tracker.config import TrackerConfig

log = logging.getLogger("baba.tracker")

# Base for the tracker generation stamped on every TracksMessage. Captured once
# at import so it differs across process restarts; per-camera Norfair
# recreations add to it (see PerCameraTrackers.epoch).
_PROC_EPOCH = time.time_ns()


def _last_track_embedding(t) -> np.ndarray | None:
    """Most-recent OSNet embedding a Norfair tracked object carries. Norfair
    keeps `past_detections` per-tracker and the latest detection might lag an
    embedding (e.g. a freshly-spawned tracker before its first successful
    inference call). Shared by the ReID distance callback and the appearance
    anchor (anchor_hold.py) — one definition of "this track's appearance"."""
    d = t.last_detection
    if d is not None and getattr(d, "embedding", None) is not None:
        return d.embedding
    for past in reversed(getattr(t, "past_detections", []) or []):
        if getattr(past, "embedding", None) is not None:
            return past.embedding
    return None


def _make_reid_distance(threshold_of):
    """Build a Norfair ReID callback that compares L2-normalised appearance
    vectors via cosine distance. Missing embedding on either side returns a
    value ABOVE `threshold` so Norfair reads it as "no match".

    The no-match value is derived from the threshold rather than hardcoded:
    it used to return a flat 1.0, which only happened to work because the
    default threshold is 0.30. Raise `BABA_TRACKER_REID_DISTANCE_THRESHOLD` to
    1.0 or beyond — a legitimate thing to try when loosening re-ID — and every
    embedding-less pair would have silently MERGED instead of being rejected,
    exactly inverting the guard.

    `threshold_of` is read at CALL time rather than captured. It used to be a
    number taken once when the Norfair instance was built, and the instance is
    rebuilt only when `lost_seconds` or `reid_lost_seconds` changes — which
    resets every track on that camera. So editing this threshold in the UI did
    nothing at all until an unrelated knob was nudged, and then it landed
    retroactively along with a track reset nobody asked for."""

    def reid_distance(matched_not_init, unmatched_tracker) -> float:
        no_match = max(1.0, threshold_of()) + 1.0
        a = _last_track_embedding(unmatched_tracker)
        b = _last_track_embedding(matched_not_init)
        if a is None or b is None:
            return no_match
        # Both are L2-normalised by OSNetOnnxBackend.embed, so cosine
        # distance reduces to 1 - dot product.
        return float(1.0 - np.dot(a, b))

    return reid_distance


def _iou_distance(candidates: np.ndarray, objects: np.ndarray) -> np.ndarray:
    """Primary association metric: 1 - IoU between every detection's bbox
    and every track's estimate, each raveled as [x1, y1, x2, y2]."""
    c = candidates[:, None, :]
    o = objects[None, :, :]
    inter = np.clip(
        np.minimum(c[..., 2], o[..., 2]) - np.maximum(c[..., 0], o[..., 0]), 0.0, None
    ) * np.clip(np.minimum(c[..., 3], o[..., 3]) - np.maximum(c[..., 1], o[..., 1]), 0.0, None)
    area_c = np.clip(c[..., 2] - c[..., 0], 0.0, None) * np.clip(c[..., 3] - c[..., 1], 0.0, None)
    area_o = np.clip(o[..., 2] - o[..., 0], 0.0, None) * np.clip(o[..., 3] - o[..., 1], 0.0, None)
    iou = np.divide(inter, area_c + area_o - inter, out=np.zeros_like(inter), where=inter > 0.0)
    return 1.0 - iou


_IOU = VectorizedDistance(_iou_distance)


def _norfair_tracker(**kwargs: Any) -> Tracker:
    t = Tracker(distance_function="iou", **kwargs)
    # Norfair's constructor takes a metric by name or a per-pair callable.
    # Its own "iou" divides 0 by 0 for a pair with no area between them, and
    # a NaN in the matrix raises out of `update`; ours scores it no overlap.
    t.distance_function = _IOU  # pyright: ignore[reportAttributeAccessIssue] — norfair types the attribute as its constructor argument; it holds a Distance
    return t


class PerCameraTrackers:
    """Per-camera Norfair instance, lazily created. The state machine
    parameters are baked into the closure so swapping `cfg` between
    cameras is a no-op (we only ever construct one trackers object)."""

    def __init__(
        self,
        cfg: TrackerConfig,
        reid: OSNetOnnxBackend | None,
        tunables: Settings,
        on_rebuild: Callable[[str], None],
    ) -> None:
        self._cfg = cfg
        self._reid = reid
        self._tunables = tunables
        # Told when a camera's Norfair instance is replaced and its track ids
        # therefore start again.
        self._on_rebuild = on_rebuild
        # Per-camera Norfair generation counter. Bumped on every (re)creation;
        # the emitted epoch is _PROC_EPOCH + this, so it is unique per (process,
        # camera, generation) and strictly increases across process restarts.
        self._epoch_seq: dict[str, int] = {}
        self._trackers: dict[str, Tracker] = {}
        # (lost_seconds, reid_lost_seconds) each instance was built with —
        # these are baked into Norfair's counters at construction, so a
        # settings change recreates the camera's tracker (one-time track
        # reset, acceptable for a rare operator calibration action).
        self._applied: dict[str, tuple[float, float]] = {}

    def get(self, camera_id: str, lost_seconds: float, reid_lost_seconds: float) -> Tracker:
        t = self._trackers.get(camera_id)
        applied = self._applied.get(camera_id)
        if t is not None and applied != (lost_seconds, reid_lost_seconds):
            log.info(
                "tracker windows changed for camera=%s (lost=%ss reid=%ss) — "
                "recreating Norfair instance (tracks reset once)",
                camera_id,
                lost_seconds,
                reid_lost_seconds,
            )
            self._trackers.pop(camera_id, None)
            t = None
            rebuilt = True
        else:
            rebuilt = False
        if t is None:
            kwargs: dict[str, Any] = {
                # IoU distance space: 1.0 = no overlap, 0.0 = perfect.
                # 0.7 lets us accept overlaps as low as 30% IoU as a
                # tentative match, which matches the per-frame bbox
                # wobble we see from RT-DETR on stationary subjects.
                "distance_threshold": 0.7,
                # Set per update by `_advance`, which is the only place that
                # knows what one real observation is worth in nominal frames.
                # This value is a floor for the first call and nothing more.
                "initialization_delay": 0,
                # Seconds → nominal frames. Wall-clock correctness at any
                # actual per-camera rate comes from `_advance` replaying
                # skipped nominal ticks, not from this constant.
                "hit_counter_max": max(1, round(lost_seconds * self._cfg.frame_rate)),
                "past_detections_length": 5,
            }
            if self._reid is not None:
                reid_threshold = self._tunables.f("reid_distance_threshold")
                kwargs["reid_distance_function"] = _make_reid_distance(
                    lambda: self._tunables.f("reid_distance_threshold")
                )
                # Norfair's own copy is refreshed per update in `_advance`;
                # this is only its starting value.
                kwargs["reid_distance_threshold"] = reid_threshold
                kwargs["reid_hit_counter_max"] = max(
                    1, round(reid_lost_seconds * self._cfg.frame_rate)
                )
            t = _norfair_tracker(**kwargs)
            # New Norfair instance → track ids restart at 1; bump the camera's
            # generation so downstream can tell the reused ids apart.
            self._epoch_seq[camera_id] = self._epoch_seq.get(camera_id, -1) + 1
            if rebuilt:
                # A fresh Tracker allocates a fresh object factory, so the
                # next track on this camera is id 1 again — while every map
                # keyed by the old ids still holds their entries. The new
                # id 1 then inherits the previous id 1's motion history, its
                # class votes, its held box and its birth qualification.
                self._on_rebuild(camera_id)
            self._trackers[camera_id] = t
            self._applied[camera_id] = (lost_seconds, reid_lost_seconds)
            log.info(
                "created Norfair tracker for camera=%s (reid=%s, lost=%ss, reid_lost=%ss)",
                camera_id,
                "on" if self._reid is not None else "off",
                lost_seconds,
                reid_lost_seconds,
            )
        return t

    def epoch(self, camera_id: str) -> int:
        """Current tracker generation for a camera, unique per (process, camera,
        generation) and strictly increasing across restarts."""
        return _PROC_EPOCH + self._epoch_seq.get(camera_id, 0)

    def __len__(self) -> int:
        return len(self._trackers)

    def drop(self, camera_id: str) -> bool:
        """Forget a camera's Norfair tracker (e.g. camera disabled/removed).
        Recreated lazily on the next detection. Returns True if one existed."""
        self._applied.pop(camera_id, None)
        return self._trackers.pop(camera_id, None) is not None


def _advance(
    tracker: Tracker,
    detections: list[Detection],
    dt_s: float,
    frame_rate: int,
    reid_threshold: float | None = None,
) -> list[TrackedObject]:
    """Advance a Norfair tracker by `dt_s` seconds of wall time, then feed it
    this tick's detections.

    Norfair's counters are frame-based and its `period` argument only scales
    the GAIN side (hit() adds 2×period) — `tracker_step()` decays counters by
    exactly 1 per update() call regardless of period. With adaptive per-camera
    rates (cameras.idle_fps) that would make a lost track at 1 fps survive
    15× longer in wall time than the same track at 15 fps. So we make decay
    time-correct by REPLAYING the skipped nominal ticks as empty updates:
    each replay decays counters by 1 and advances the Kalman predict, exactly
    as if the detector had run on those frames and seen nothing. The real
    frame then lands with period=p so a continuously-seen track still nets
    +p per tick (gain 2p − p decay) and saturates, while a vanished one nets
    −p and dies after `lost_track_seconds` regardless of the current rate.

    The replay burst is capped at 3 s of nominal ticks: a longer gap is a
    camera/pipeline outage, and letting tracks linger slightly past such a
    gap is preferable to an unbounded replay loop."""
    p = round(dt_s * frame_rate)
    p = max(1, min(p, frame_rate * 3))
    # One real observation must not be enough to earn an id.
    #
    # Norfair gives a newborn `hit_counter = period` and calls it initializing
    # while that is <= `initialization_delay`. The delay used to be a constant
    # in REAL frames (frame_rate // 5 = 3) while the counter is in the NOMINAL
    # frames this function replays: a camera at 2 fps hands over p = 8, so
    # `8 <= 3` was false at every birth and no object was ever initializing.
    #
    # Two things followed. A single detection acquired an id immediately —
    # shed recorded 4057 births in a day on an empty yard. And Norfair only
    # offers INITIALIZING objects to its re-identification stage, so
    # `reid_distance_function`, `reid_distance_threshold` and
    # `reid_lost_seconds` — all wired, all exposed in the UI — could never
    # fire: a subject that walked behind the shed came back as a new id.
    #
    # p is what one real observation is worth right now, so a newborn is
    # initializing and a second observation clears it. It follows the actual
    # rate, including when adaptive fps changes it underneath.
    tracker.initialization_delay = p
    if reid_threshold is not None:
        # Live, for the same reason: Norfair keeps its own copy of the
        # threshold and the instance holding it is rebuilt only by a change
        # that resets every track on the camera.
        tracker.reid_distance_threshold = reid_threshold
    for _ in range(p - 1):
        tracker.update(None, period=1)
    out = tracker.update(detections=detections, period=p)
    # Norfair sizes a newborn's life at exactly `period` and assumes the next
    # observation arrives after that many decays. Under the replay above the
    # next real frame costs p_next decays, so a newborn born on a short
    # interval (the first frame after a restart is worth p = 1) is already
    # below zero when its second observation lands: dead, never initialised,
    # and — because Norfair offers every dead object to re-identification —
    # the target every later newborn of the same standing car merges INTO.
    # `merge` restores `initial_period * 2` = 2, which dies again next tick,
    # and the loop never emits. Measured on west after the 08:56 deploy of
    # 15.09: 13 minutes with two cars in plain view and zero tracks, the
    # departing car acquired only at the far gate, where its look had finally
    # drifted past the re-ID threshold.
    #
    # The dip also arms `reid_hit_counter` on a track that is matched every
    # tick, and Norfair drops such a track when that countdown runs out —
    # a continuously seen car died every `reid_lost_seconds` and came back as
    # a new id. So whatever was seen on this frame is alive: it carries at
    # least one nominal second of life and no re-identification countdown.
    seen = {id(d) for d in detections}
    for o in tracker.tracked_objects:
        if id(o.last_detection) in seen:
            o.hit_counter = max(o.hit_counter, frame_rate)
            o.reid_hit_counter = None
    return out
