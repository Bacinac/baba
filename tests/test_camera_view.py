"""A camera that looks somewhere else is told apart from one under another light.

South, 4.12.2026: rebooted, ran its pan/tilt self-test and faced a bush for six
days with a sharp picture and every frame arriving. The view is compared cell
by cell with what the camera has learned; light, a van and a blind picture must
not read as a turn.
"""

import cv2
import numpy as np
from baba_core.frame_ring import PIXEL_FORMAT_NV12, PIXEL_FORMAT_RGB, RingFrame
from baba_tracker.camera_view import (
    CHECK_EVERY_NS,
    LEARNING_NS,
    MAX_REFERENCES,
    MOVED_AFTER_NS,
    RETURNED_AFTER_NS,
    CameraViews,
    Reference,
    luma,
    signature,
)

W, H = 1280, 720
MINUTE = 60_000_000_000
T0 = 1_765_000_000 * 1_000_000_000


def _scene(seed: int) -> np.ndarray:
    """A yard of its own: walls, posts and ground laid out by the seed."""
    rng = np.random.default_rng(seed)
    y = np.full((H, W), 120, dtype=np.uint8)
    for _ in range(40):
        x0, y0 = int(rng.integers(0, W - 80)), int(rng.integers(0, H - 60))
        w, h = int(rng.integers(60, 420)), int(rng.integers(40, 300))
        cv2.rectangle(y, (x0, y0), (x0 + w, y0 + h), int(rng.integers(20, 235)), -1)
    return y


YARD, BUSH = _scene(1), _scene(2)
# IR turns the same edges dark-on-light into light-on-dark, at a third the contrast.
YARD_AT_NIGHT = (90 - (YARD.astype(np.float32) - 120) * 0.3).astype(np.uint8)
VAN = YARD.copy()
VAN[:, W // 2 :] = BUSH[:, W // 2 :]
FOG = np.full((H, W), 140, dtype=np.uint8)


def _settled(*looks: np.ndarray) -> tuple[CameraViews, int]:
    """A camera whose learning day is over, knowing these looks of its view."""
    views = CameraViews()
    learned = T0 - 2 * LEARNING_NS
    views.load(
        "south", [Reference(learned + i, learned + i, signature(y)) for i, y in enumerate(looks)]
    )
    return views, T0


def _watch(views: CameraViews, y: np.ndarray, start: int, span: int) -> int:
    ts = start
    while ts < start + span:
        assert views.due("south", ts)
        views.observe("south", y, ts)
        ts += CHECK_EVERY_NS
    return ts


def test_the_first_look_is_the_reference():
    views = CameraViews()
    views.load("south", [])
    assert views.verdict("south") is None
    learned = views.observe("south", YARD, T0)
    assert learned.added is not None and views.verdict("south") == 0
    assert not views.due("south", T0 + CHECK_EVERY_NS - 1)


def test_a_blind_first_look_is_not_a_reference():
    views = CameraViews()
    views.load("south", [])
    assert views.observe("south", FOG, T0).added is None
    assert views.verdict("south") is None


def test_the_same_view_under_ir_is_the_same_view():
    views, t = _settled(YARD)
    _watch(views, YARD_AT_NIGHT, t, 3 * MOVED_AFTER_NS)
    assert views.verdict("south") == 0


def test_a_turned_camera_is_reported_once_it_stayed_away_and_dated_to_the_turn():
    views, t = _settled(YARD, YARD_AT_NIGHT)
    t = _watch(views, YARD, t, MINUTE)
    turned = t
    t = _watch(views, BUSH, t, MOVED_AFTER_NS)
    assert views.verdict("south") == 0, "ten minutes are not over until the eleventh sample"
    _watch(views, BUSH, t, MINUTE)
    assert views.verdict("south") == turned


def test_a_camera_that_follows_someone_and_comes_back_is_not_reported():
    views, t = _settled(YARD)
    for _ in range(4):
        t = _watch(views, BUSH, t, MOVED_AFTER_NS - MINUTE)
        t = _watch(views, YARD, t, MINUTE)
    assert views.verdict("south") == 0


def test_it_is_back_once_the_view_agrees_for_half_a_minute():
    views, t = _settled(YARD)
    t = _watch(views, BUSH, t, MOVED_AFTER_NS + MINUTE)
    assert views.verdict("south")
    t = _watch(views, YARD, t, RETURNED_AFTER_NS)
    assert views.verdict("south"), "one glance at the old view is not a return"
    _watch(views, YARD, t, CHECK_EVERY_NS)
    assert views.verdict("south") == 0


def test_a_van_over_half_the_picture_is_not_a_turn():
    views, t = _settled(YARD)
    _watch(views, VAN, t, 3 * MOVED_AFTER_NS)
    assert views.verdict("south") == 0


def test_a_blind_picture_has_no_say():
    views, t = _settled(YARD)
    t = _watch(views, YARD, t, MINUTE)
    _watch(views, FOG, t, 3 * MOVED_AFTER_NS)
    assert views.verdict("south") == 0


def test_in_its_first_day_a_look_that_holds_is_learned_instead_of_reported():
    views = CameraViews()
    views.load("south", [])
    views.observe("south", YARD, T0)
    t = T0 + CHECK_EVERY_NS
    learned = []
    while t < T0 + 2 * MOVED_AFTER_NS:
        learned.append(views.observe("south", BUSH, t).added)
        t += CHECK_EVERY_NS
    assert sum(a is not None for a in learned) == 1
    assert views.verdict("south") == 0
    # Both are home now, and after the first day a third look is not.
    t = _watch(views, YARD, T0 + LEARNING_NS, MINUTE)
    t = _watch(views, BUSH, t, MINUTE)
    assert views.verdict("south") == 0
    _watch(views, _scene(3), t, MOVED_AFTER_NS + MINUTE)
    assert views.verdict("south") == t


def test_a_look_that_does_not_hold_is_not_learned_in_the_first_day():
    views = CameraViews()
    views.load("south", [])
    views.observe("south", YARD, T0)
    t = T0 + CHECK_EVERY_NS
    for seed in range(3, 9):
        t = _watch(views, _scene(seed), t, MOVED_AFTER_NS - MINUTE)
    assert len(views.matched("south")) == 1


def test_a_move_on_purpose_is_never_judged_and_leaves_no_verdict():
    views, t = _settled(YARD)
    t = _watch(views, BUSH, t, MOVED_AFTER_NS - MINUTE)
    views.stand_down("south")
    assert views.verdict("south") is None
    t = _watch(views, BUSH, t, MOVED_AFTER_NS - MINUTE)
    assert views.verdict("south") is None, "the minutes before the order do not count"
    _watch(views, YARD, t, CHECK_EVERY_NS)
    assert views.verdict("south") == 0


def test_a_new_home_forgets_the_old_view_and_learns_the_new():
    views, t = _settled(YARD)
    t = _watch(views, BUSH, t, MOVED_AFTER_NS + MINUTE)
    assert views.verdict("south")
    old = views.new_home("south", t)
    assert len(old) == 1 and views.matched("south") == {} and views.verdict("south") is None
    assert views.new_home("south", t) == []
    assert views.observe("south", BUSH, t).added is not None
    assert views.verdict("south") == 0


def test_a_full_bank_gives_up_the_look_matched_longest_ago_never_the_first():
    views = CameraViews()
    views.load("south", [])
    first = views.observe("south", _scene(100), T0).added
    t = T0
    dropped = []
    for seed in range(101, 101 + MAX_REFERENCES + 2):
        for _ in range(MOVED_AFTER_NS // CHECK_EVERY_NS + 1):
            t += CHECK_EVERY_NS
            dropped += views.observe("south", _scene(seed), t).dropped
    kept = views.matched("south")
    assert len(kept) == MAX_REFERENCES and first.learned_ns in kept
    assert len(dropped) == 3 and first.learned_ns not in dropped


def test_the_luma_of_either_ring_format():
    nv12 = np.vstack([YARD, np.full((H // 2, W), 128, dtype=np.uint8)])
    assert np.array_equal(luma(RingFrame(1, 0, nv12, PIXEL_FORMAT_NV12, W, H)), YARD)
    rgb = np.dstack([YARD] * 3)
    assert np.array_equal(luma(RingFrame(1, 0, rgb, PIXEL_FORMAT_RGB, W, H)), YARD)
