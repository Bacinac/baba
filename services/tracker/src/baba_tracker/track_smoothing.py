"""What a track reports while its detections flicker: a class that holds
through the detector's flips and a box that holds while the object rests."""

from __future__ import annotations

from typing import Any

from baba_core import PERSON_CLASS_ID

from baba_tracker.motion import MOTION_ACTIVE


class ClassStabilizer:
    """Confidence-weighted majority vote over a track's class history.

    Small detectors flip classes on odd viewpoints while the track itself
    survives (association is IoU+ReID, not class): a carport car reads as
    `motorcycle` one frame and `dog` the next, Lumi the dog reads as `cat`.
    The vote spans ALL classes — cross-group flips (car→dog) are exactly as
    much jitter as in-group ones — so downstream consumers (events, DIDA
    object_class, per-class rules, UI) see the majority label, AND the object
    never disappears the way a raised per-class threshold would make it (the
    flipped detection is usually the ONLY one covering the object).

    The single exception is `person`: a person detection is reported
    IMMEDIATELY, majority or not — a "car" that turns out to be a person is
    an alert, not jitter to smooth, and seconds of voting latency there are
    seconds of missed presence. (Symmetrically, person votes are excluded
    from the majority pick, so a track that momentarily read as person
    doesn't get sticky-labelled person once the flip passes.)

    Votes are capped (renormalized at ~300 confidence-weight ≈ a few minutes
    at 2 fps) so a genuinely new long-term occupant of the same track id can
    win the vote instead of fighting hours of accumulated history."""

    _GC_GRACE_MS = 60_000
    _VOTE_CAP = 300.0

    def __init__(self) -> None:
        self._tracks: dict[int, dict[str, Any]] = {}

    def stable(
        self,
        track_id: int,
        class_id: int,
        class_name: str,
        confidence: float,
        ts_ns: int,
        *,
        fresh: bool = True,
    ) -> tuple[int, str]:
        st: dict[str, Any] | None = self._tracks.get(track_id)
        if st is None:
            st = {"votes": {}, "names": {}, "last_ns": ts_ns}
            self._tracks[track_id] = st
        st["last_ns"] = ts_ns
        if fresh or class_id not in st["votes"]:
            st["votes"][class_id] = st["votes"].get(class_id, 0.0) + confidence
        st["names"][class_id] = class_name
        total = sum(st["votes"].values())
        if total > self._VOTE_CAP:
            scale = self._VOTE_CAP / total
            for k in st["votes"]:
                st["votes"][k] *= scale
        if class_id == PERSON_CLASS_ID:
            return class_id, class_name
        candidates = {k: v for k, v in st["votes"].items() if k != PERSON_CLASS_ID}
        best = max(candidates, key=candidates.__getitem__)
        return best, st["names"][best]

    def gc(self, ts_ns: int) -> None:
        cutoff = ts_ns - self._GC_GRACE_MS * 1_000_000
        stale = [tid for tid, st in self._tracks.items() if st["last_ns"] < cutoff]
        for tid in stale:
            del self._tracks[tid]


class BoxHold:
    """Latches a stationary/parked track's emitted bbox + confidence to the
    strongest detection seen at its resting spot, instead of following the
    per-frame detection down as a nano detector fragments a static object.

    Motive (west's cut-off carport car): the car arrives in motion, gets a
    clean whole-car box at high confidence, births a track — then parks, and on
    a 3.55:1 letterbox the per-frame detection collapses to a low-conf corner
    fragment every other frame. The box shrinks and the score flickers even
    though nothing physically changed. A normally-framed camera (the red car)
    never sees this because its parked detection stays a full box — same
    tracker, the difference is purely the detector's per-frame quality.

    The track already KNOWS the object is parked (MotionTracker) and a parked
    object doesn't change shape, so the emitted box/score should hold at the
    best value observed AT that rest position, not chase the fragment:

    - `active` (moving): follow the live detection (the box must track real
      motion) and hold nothing — dropped so the next rest re-captures at the
      NEW spot, never a stale one.
    - `stationary`/`parked`: keep a high-water (box, conf) — the best-confidence
      detection at this spot. A parked object stays put, so every detection is
      at the same place and "best confidence" is unambiguously the fullest,
      cleanest box; the intermittent good frame (west alternates 78%↔36%) sets
      the hold and the fragments can't pull it back down.

    General, not west-specific: every parked car and standing person on every
    camera gets a stable box/score. Touches nothing in the detector — the
    architectural answer to detection jitter instead of threshold tuning."""

    _GC_GRACE_MS = 60_000

    def __init__(self) -> None:
        self._tracks: dict[int, dict[str, Any]] = {}

    def resolve(
        self,
        track_id: int,
        bbox: tuple[float, float, float, float],
        confidence: float,
        motion_state: str,
        ts_ns: int,
    ) -> tuple[tuple[float, float, float, float], float]:
        """The (bbox, confidence) to EMIT: live while active, the held
        high-water while stationary/parked."""
        if motion_state == MOTION_ACTIVE:
            self._tracks.pop(track_id, None)
            return bbox, confidence
        st: dict[str, Any] | None = self._tracks.get(track_id)
        if st is None or confidence > st["conf"]:
            st = {"bbox": bbox, "conf": confidence}
            self._tracks[track_id] = st
        st["last_ns"] = ts_ns
        return st["bbox"], st["conf"]

    def gc(self, ts_ns: int) -> None:
        cutoff = ts_ns - self._GC_GRACE_MS * 1_000_000
        stale = [tid for tid, st in self._tracks.items() if st["last_ns"] < cutoff]
        for tid in stale:
            del self._tracks[tid]
