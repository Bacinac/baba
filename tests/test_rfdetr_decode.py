"""What the RF-DETR decode keeps of a stretched frame's queries."""

import numpy as np
import pytest
from baba_core import COCO_CLASSES
from baba_detector.postprocess import PostprocessContext, RFDetrPostprocessor

W, H = 1280, 720
CTX = PostprocessContext(
    original_width=W, original_height=H, letterbox_scale=1.0, letterbox_pad=(0, 0), input_size=384
)


def _decode(*queries):
    boxes = np.zeros((1, len(queries), 4), np.float32)
    logits = np.full((1, len(queries), 91), -10.0, np.float32)
    for i, (col91, score, box) in enumerate(queries):
        boxes[0, i] = box
        logits[0, i, col91] = np.log(score / (1 - score))
    return RFDetrPostprocessor().decode([boxes, logits], CTX, 0.25, list(COCO_CLASSES))


def test_a_subject_filling_the_frame_is_kept():
    dets = _decode((1, 0.89, (0.45, 0.5, 0.58, 0.95)), (3, 0.72, (0.5, 0.5, 0.59, 0.95)))
    assert [(d.class_name, round(d.confidence, 2)) for d in dets] == [
        ("person", 0.89),
        ("car", 0.72),
    ]
    assert all(d.bbox.width * d.bbox.height / (W * H) > 0.5 for d in dets)


def test_a_box_is_mapped_back_by_the_stretch_alone():
    (d,) = _decode((3, 0.9, (0.5, 0.5, 0.2, 0.4)))
    assert (d.bbox.x1, d.bbox.y1, d.bbox.x2, d.bbox.y2) == pytest.approx(
        (512, 216, 768, 504), abs=1e-3
    )
