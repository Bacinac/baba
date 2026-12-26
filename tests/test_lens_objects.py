"""Something on the lens is not a subject.

Patio, 21.-23.11.2026: a leaf hanging on a thread in front of the lens was
`person` on every frame for two days and every phantom guard let it through.
Still and defocused is the signature; motion blur on a walker must not count.
"""

import cv2
import numpy as np
from baba_core.wire import TrackWire
from baba_tracker.lens_objects import (
    CLEAR_AFTER_NS,
    JUDGE_SAMPLES,
    SHARPNESS_THRESHOLD,
    LensObjects,
    sharpness,
)

W, H = 1280, 576
LEAF = (128.0, 0.0, 371.0, 268.0)
SECOND = 1_000_000_000
FRAME = object()

_rng = np.random.default_rng(7)
SHARP = _rng.integers(0, 255, (268, 243, 3), dtype=np.uint8)
BLURRED = cv2.GaussianBlur(SHARP, (0, 0), 12)


def _track(tid=1, box=LEAF, motion="parked", cls="person"):
    return TrackWire(
        track_id=tid,
        x1=box[0],
        y1=box[1],
        x2=box[2],
        y2=box[3],
        class_id=0,
        class_name=cls,
        confidence=0.41,
        motion_state=motion,
    )


def _run(lens, image, ticks, *, start=0, motion="parked", tid=1, box=LEAF):
    out = []
    for i in range(ticks):
        out = lens.screen(
            "patio",
            [_track(tid, box, motion)],
            FRAME,
            start + i * SECOND,
            W,
            H,
            lambda _f, _b: image,
        )
    return out


def test_the_fixtures_sit_either_side_of_the_threshold():
    assert sharpness(BLURRED) < SHARPNESS_THRESHOLD < sharpness(SHARP)


def test_a_still_defocused_person_is_withheld_and_remembered():
    lens = LensObjects()
    assert _run(lens, BLURRED, JUDGE_SAMPLES - 1) != []
    assert _run(lens, BLURRED, 2, start=JUDGE_SAMPLES * SECOND) == []
    [box] = lens.obstructions("patio")
    assert box == [LEAF[0] / W, LEAF[1] / H, LEAF[2] / W, LEAF[3] / H]


def test_a_seated_person_in_focus_is_kept():
    lens = LensObjects()
    assert len(_run(lens, SHARP, 3 * JUDGE_SAMPLES)) == 1
    assert lens.obstructions("patio") == []


def test_a_walker_is_never_judged_however_blurred():
    lens = LensObjects()
    assert len(_run(lens, BLURRED, 3 * JUDGE_SAMPLES, motion="active")) == 1
    assert lens.obstructions("patio") == []


def test_a_rebirth_on_the_obstruction_is_withheld_on_its_first_frame():
    lens = LensObjects()
    _run(lens, BLURRED, JUDGE_SAMPLES + 1)
    t = (JUDGE_SAMPLES + 2) * SECOND
    assert (
        lens.screen(
            "patio", [_track(tid=2, motion="active")], FRAME, t, W, H, lambda _f, _b: BLURRED
        )
        == []
    )


def test_a_sharp_subject_on_the_obstruction_spot_is_kept():
    lens = LensObjects()
    _run(lens, BLURRED, JUDGE_SAMPLES + 1)
    t = (JUDGE_SAMPLES + 2) * SECOND
    assert (
        len(
            lens.screen(
                "patio", [_track(tid=2, motion="active")], FRAME, t, W, H, lambda _f, _b: SHARP
            )
        )
        == 1
    )


def test_the_obstruction_clears_once_nothing_is_there():
    lens = LensObjects()
    _run(lens, BLURRED, JUDGE_SAMPLES + 1)
    assert lens.obstructions("patio") != []
    lens.screen(
        "patio",
        [],
        FRAME,
        (JUDGE_SAMPLES + 1) * SECOND + CLEAR_AFTER_NS + SECOND,
        W,
        H,
        lambda _f, _b: None,
    )
    assert lens.obstructions("patio") == []


def test_a_track_that_walks_off_the_obstruction_is_released():
    lens = LensObjects()
    _run(lens, BLURRED, JUDGE_SAMPLES + 1)
    away = (700.0, 200.0, 900.0, 560.0)
    out = lens.screen(
        "patio",
        [_track(box=away, motion="active")],
        FRAME,
        (JUDGE_SAMPLES + 2) * SECOND,
        W,
        H,
        lambda _f, _b: BLURRED,
    )
    assert len(out) == 1


def test_small_boxes_are_not_judged():
    lens = LensObjects()
    small = (600.0, 200.0, 650.0, 300.0)
    assert len(_run(lens, BLURRED, 3 * JUDGE_SAMPLES, box=small)) == 1
