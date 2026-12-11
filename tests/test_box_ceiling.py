"""A box can be too big: the detection gate's ceiling.

A web or a drop on the lens under the IR lamp comes out as one box over half
the frame. `max_box_pct` drops it, measured on the SMALLER relative side, so a
person standing close (full height, still narrow) is not caught with it. The
dropped detection is counted under a reason of its own.
"""

from baba_core.detection_gate import GateRules, classify, size_pct, small_side_pct
from baba_core.rule_resolve import ClassRule, resolve
from baba_detector.rules import DetectionRules, _CameraRule, _GlobalRule
from baba_detector.telemetry import TelemetryAccumulator


def _gate(rules: GateRules, w: float, h: float, *, conf: float = 0.9):
    return classify(
        rules,
        confidence=conf,
        size_pct=size_pct(w, h, 1000, 1000),
        small_side_pct=small_side_pct(w, h, 1000, 1000),
        maintain_conf=None,
    )


def test_a_box_big_both_ways_is_dropped_as_oversize():
    rules = GateRules(enabled=True, min_confidence=0.3, min_box_pct=0.0, max_box_pct=50.0)
    assert _gate(rules, 600, 900) == ("oversize", False)


def test_a_person_filling_the_height_is_still_narrow_and_passes():
    rules = GateRules(enabled=True, min_confidence=0.3, min_box_pct=0.0, max_box_pct=50.0)
    assert _gate(rules, 350, 1000) == (None, True)


def test_a_box_exactly_at_the_ceiling_passes():
    rules = GateRules(enabled=True, min_confidence=0.3, min_box_pct=0.0, max_box_pct=50.0)
    assert _gate(rules, 500, 500) == (None, True)


def test_zero_is_no_ceiling():
    rules = GateRules(enabled=True, min_confidence=0.3, min_box_pct=0.0, max_box_pct=0.0)
    assert _gate(rules, 1000, 1000) == (None, True)


def test_floor_and_ceiling_work_together():
    rules = GateRules(enabled=True, min_confidence=0.3, min_box_pct=5.0, max_box_pct=50.0)
    assert _gate(rules, 20, 30) == ("size", False)
    assert _gate(rules, 200, 300) == (None, True)
    assert _gate(rules, 700, 800) == ("oversize", False)


def test_a_frame_without_a_size_measures_nothing():
    assert small_side_pct(10, 10, 0, 0) == 0.0


def test_the_camera_ceiling_overrides_the_global_and_null_inherits():
    g = ClassRule(True, 0.3, 0.0, 60.0)
    assert resolve(g, None, any_global_rules=True).max_box_pct == 60.0
    assert resolve(g, ClassRule(None, None, None, None), any_global_rules=True).max_box_pct == 60.0
    assert resolve(g, ClassRule(None, None, None, 40.0), any_global_rules=True).max_box_pct == 40.0
    # 0 on the camera switches the global ceiling off for that camera.
    assert resolve(g, ClassRule(None, None, None, 0.0), any_global_rules=True).max_box_pct == 0.0


def test_no_rules_and_no_global_row_carry_no_ceiling():
    assert resolve(None, None, any_global_rules=False).max_box_pct == 0.0
    assert resolve(None, ClassRule(True, 0.1, 0.0, 30.0), any_global_rules=True).enabled is False


def test_the_detector_hands_the_gate_the_resolved_ceiling():
    rules = DetectionRules("postgresql://unused")
    cam = "00000000-0000-0000-0000-000000000001"
    rules._uuid_by_slug = {"west": cam}
    rules._global = {"person": _GlobalRule(True, 0.3, 2.0, 0.0)}
    rules._per_camera = {cam: {"person": _CameraRule(None, None, None, 45.0)}}
    assert rules.effective("west", "person") == GateRules(
        enabled=True, min_confidence=0.3, min_box_pct=2.0, max_box_pct=45.0
    )
    assert rules.effective("gate", "person").max_box_pct == 0.0


def test_an_oversize_drop_is_counted_under_its_own_reason():
    acc = TelemetryAccumulator()
    acc.note_dropped("west", "person", "oversize")
    acc.note_dropped("west", "person", "oversize")
    acc.note_dropped("west", "person", "size")
    (row,) = acc.flush(60.0)
    dropped = row.dropped["person"]
    assert (dropped.oversize, dropped.size, dropped.conf, dropped.disabled) == (2, 1, 0, 0)
