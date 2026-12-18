"""The detection gate: whether a raw model detection is published at all,
and whether it may BIRTH a new track.

This lives in core rather than in the detector because two callers have to
agree exactly. The live detector runs it on every frame. The incident replay
runs it again, offline, over a recorded trace of the same raw detections — once
with the thresholds in force and once with the ones the AI proposes — so the
operator can see what the change WOULD have done before deciding.

A replay that drifts from the live gate is worse than no replay: it argues
confidently for a change that then behaves differently in production. One
function, two callers, no second implementation to keep in step.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["GateRules", "bbox_iou", "classify", "size_pct", "small_side_pct"]


@dataclass(frozen=True, slots=True)
class GateRules:
    """Resolved thresholds for one (camera, class) pair — global floor with
    the per-camera override already folded in."""

    enabled: bool
    min_confidence: float
    min_box_pct: float
    max_box_pct: float


def bbox_iou(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    iw = ix2 - ix1
    ih = iy2 - iy1
    if iw <= 0.0 or ih <= 0.0:
        return 0.0
    inter = iw * ih
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    denom = area_a + area_b - inter
    return inter / denom if denom > 0.0 else 0.0


def size_pct(box_width: float, box_height: float, frame_width: int, frame_height: int) -> float:
    """Detection size as % of frame — the LARGER relative dimension. A distant
    person is narrow but tall and still measures tall, so taking the max is
    what makes a single number usable as a floor."""
    if frame_width <= 0 or frame_height <= 0:
        return 0.0
    return 100.0 * max(box_width / frame_width, box_height / frame_height)


def small_side_pct(
    box_width: float, box_height: float, frame_width: int, frame_height: int
) -> float:
    """Detection size as % of frame — the SMALLER relative dimension, the
    measure of the ceiling. A person close to the camera fills the frame's
    height and stays narrow; a web or a drop on the lens is big both ways, so
    only the smaller side tells them apart."""
    if frame_width <= 0 or frame_height <= 0:
        return 0.0
    return 100.0 * min(box_width / frame_width, box_height / frame_height)


def classify(
    rules: GateRules,
    *,
    confidence: float,
    size_pct: float,
    small_side_pct: float,
    maintain_conf: float | None,
) -> tuple[str | None, bool]:
    """`(drop_reason | None, birth_eligible)` for one detection.

    Two-threshold tracking: publish down to the MAINTAIN floor (the lower of
    the per-camera `maintain_conf` and the per-camera birth threshold) so the
    tracker can keep an existing track alive on a score that decayed below
    birth — a seated person, a parked car. `birth_eligible` marks the ones that
    ALSO cleared the birth threshold and so may spawn a NEW track.

    `maintain_conf` is the camera's own value; there is no global fallback.
    None means the camera map hasn't loaded yet → floor = birth (strict, no
    maintain-only window) until the per-camera value lands.
    """
    if not rules.enabled:
        return "disabled", False
    if rules.min_box_pct > 0 and size_pct < rules.min_box_pct:
        return "size", False
    if rules.max_box_pct > 0 and small_side_pct > rules.max_box_pct:
        return "oversize", False
    floor = (
        rules.min_confidence
        if maintain_conf is None
        else min(maintain_conf, rules.min_confidence)
    )
    if confidence < floor:
        return "conf", False
    return None, confidence >= rules.min_confidence
