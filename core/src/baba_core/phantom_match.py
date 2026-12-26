"""Matching a box against the static-phantom birth registry, and the rule
that says a spot currently suppresses.

Two callers have to agree exactly, for the same reason `detection_gate` lives
in core: the TRACKER applies this on the hot path to decide what it emits, and
the API applies it to the raw detection feed so the zone editor can grey out a
box the pipeline is already throwing away. If those two drift, the preview
lies about what production does — which is worse than showing nothing, because
the operator then goes hunting for a phantom that was handled a week ago.

The registry itself (accumulating births, banking movers, persistence) stays
in the tracker; that is where the evidence is produced. Only the read side —
"does this box land on a spot, and is that spot suppressing?" — is shared.

Use overlap for person births so unrelated walkers do not poison a spot.
A narrower fragment of an established phantom may still match by foot:
a west lamp changed box width and kept its foot in place for 443 births.

## Why a CONFIDENCE gate

Foot-matching alone would re-break the patio: a real person who sits down, is
briefly occluded, and is reacquired by the tracker is BORN at the chair (not
walking in), banks no mover, and looks identical to furniture — foot in a
fixed spot, zero movers. Position and motion cannot separate "chair where
people really sit" from "lamp that is never a person". Confidence mostly can
(see REAL_SUBJECT_CONF for what it separates today), so the registry never
suppresses a detection at or above `REAL_SUBJECT_CONF`, whatever spot its foot
lands in — a confident person is a person, wherever it stands. This is the same principle that rules out motion gating.
"""

from __future__ import annotations

from typing import Protocol

from baba_core.detection_gate import bbox_iou

__all__ = [
    "DEFAULT_MIN_BIRTHS",
    "DEFAULT_MIN_SPAN_S",
    "REAL_SUBJECT_CONF",
    "foot",
    "match_spot",
    "spot_contains_foot",
    "spot_suppresses",
]

# Fallbacks for a fresh install whose migrations haven't applied yet; the
# live values come from app_settings.tracking_defaults (migration 062).
DEFAULT_MIN_BIRTHS = 20
DEFAULT_MIN_SPAN_S = 86400.0

# A detection at or above this confidence is treated as a real subject and is
# never suppressed by the registry, no matter which spot its foot lands in.
# With the fine-tuned RF-DETR there is no clean gap any more: its false persons
# reach 0.66 and a fifth of real persons score under 0.70. It stays at 0.70
# because under that model no spot has earned suppression at all (most births
# at a mover-less spot: 17 of the 20 needed), so lowering it would protect no
# one and would let the 0.6x false persons through wherever a spot does form.
REAL_SUBJECT_CONF = 0.70


def foot(bbox: tuple[float, float, float, float]) -> tuple[float, float]:
    """Bottom-centre of the box — the subject's ground contact."""
    return ((bbox[0] + bbox[2]) * 0.5, bbox[3])


def spot_contains_foot(
    spot_bbox: tuple[float, float, float, float],
    det_bbox: tuple[float, float, float, float],
) -> bool:
    """Does the detection's foot fall inside the learned spot box?"""
    fx, fy = foot(det_bbox)
    return spot_bbox[0] <= fx <= spot_bbox[2] and spot_bbox[1] <= fy <= spot_bbox[3]


class _Spot(Protocol):
    @property
    def class_name(self) -> str: ...

    @property
    def bbox(self) -> tuple[float, float, float, float]: ...

    @property
    def births(self) -> int: ...

    @property
    def movers(self) -> int: ...


def match_spot[T: _Spot](
    spots: list[T],
    class_name: str,
    bbox: tuple[float, float, float, float],
) -> T | None:
    """Learn a recurring person-shaped box separately from a nearby path.

    A passer-by's feet can land in the same patch as a post. The tracker
    considers a parked box the same spot at half overlap. Other classes
    retain foot matching because a parked car fragments into small pieces.
    """
    best = None
    rank = (0.0, -1)
    for spot in spots:
        if spot.class_name != class_name:
            continue
        if class_name == "person":
            overlap = bbox_iou(spot.bbox, bbox)
            if overlap < 0.5:
                if spot.movers or not spot_contains_foot(spot.bbox, bbox):
                    continue
                # A fragment can be narrower, never taller or wider than the
                # original. A full-size walker must be free to create a spot.
                if (
                    bbox[2] - bbox[0] > spot.bbox[2] - spot.bbox[0]
                    or bbox[3] - bbox[1] > spot.bbox[3] - spot.bbox[1]
                ):
                    continue
        elif spot_contains_foot(spot.bbox, bbox):
            overlap = 1.0
        else:
            continue
        if (overlap, spot.births) > rank:
            best, rank = spot, (overlap, spot.births)
    return best


def spot_suppresses(
    *,
    movers: int,
    births: int,
    span_s: float,
    min_births: int,
    min_span_s: float,
) -> bool:
    """All three conditions. `movers == 0` and the span are what keep a
    motionless PERSON out of this branch — a person who enters from cover and
    freezes can flicker out 20 births with zero movers in two minutes; nobody
    does it for a day. The span is what separates inventory from people."""
    if movers > 0:
        return False
    if births < min_births:
        return False
    return span_s >= min_span_s
