"""Detection crops cut from a ring frame as RGB, the NV12 fast path the
embedder uses, one crop per box for an OSNet batch."""

from __future__ import annotations

import logging

import cv2
import numpy as np
from baba_core.frame_ring import PIXEL_FORMAT_NV12, RingFrame

log = logging.getLogger("baba.tracker")

_MIN_BBOX_SIDE_PX = 8


def _crop_nv12_to_rgb(
    nv12: np.ndarray,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    logical_h: int,
    logical_w: int,
) -> np.ndarray | None:
    """Slice an NV12 flat buffer at bbox and return the RGB crop, or
    None if the bbox is too small / out of bounds. Coordinates are
    snapped to even pixels so chroma subsampling stays aligned."""
    x1 = max(0, min(logical_w - 1, x1))
    y1 = max(0, min(logical_h - 1, y1))
    x2 = max(0, min(logical_w, x2))
    y2 = max(0, min(logical_h, y2))
    if x2 - x1 < _MIN_BBOX_SIDE_PX or y2 - y1 < _MIN_BBOX_SIDE_PX:
        return None

    x1 &= ~1
    y1 &= ~1
    if x2 % 2:
        x2 = min(x2 + 1, logical_w)
        if x2 % 2:
            x2 -= 1
    if y2 % 2:
        y2 = min(y2 + 1, logical_h)
        if y2 % 2:
            y2 -= 1
    if x2 - x1 < _MIN_BBOX_SIDE_PX or y2 - y1 < _MIN_BBOX_SIDE_PX:
        return None

    crop_h = y2 - y1
    crop_w = x2 - x1
    y_crop = nv12[y1:y2, x1:x2]
    uv_top = logical_h + y1 // 2
    uv_bottom = logical_h + y2 // 2
    uv_crop = nv12[uv_top:uv_bottom, x1:x2]
    nv12_crop = np.empty((crop_h + crop_h // 2, crop_w), dtype=np.uint8)
    nv12_crop[:crop_h, :] = y_crop
    nv12_crop[crop_h:, :] = uv_crop
    return cv2.cvtColor(nv12_crop, cv2.COLOR_YUV2RGB_NV12)


def _crop_rgb(
    rgb: np.ndarray,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
) -> np.ndarray | None:
    """Same contract as `_crop_nv12_to_rgb` for ingestors that publish
    RGB instead of NV12 (e.g. CPU-only decoder path). No chroma
    alignment concerns."""
    h, w = rgb.shape[:2]
    x1 = max(0, min(w - 1, x1))
    y1 = max(0, min(h - 1, y1))
    x2 = max(0, min(w, x2))
    y2 = max(0, min(h, y2))
    if x2 - x1 < _MIN_BBOX_SIDE_PX or y2 - y1 < _MIN_BBOX_SIDE_PX:
        return None
    return rgb[y1:y2, x1:x2]


def _crop(frame: RingFrame, bbox: tuple[float, float, float, float]) -> np.ndarray | None:
    x1, y1, x2, y2 = (int(v) for v in bbox)
    if frame.pixel_format == PIXEL_FORMAT_NV12:
        return _crop_nv12_to_rgb(frame.pixels, x1, y1, x2, y2, frame.height, frame.width)
    return _crop_rgb(frame.pixels, x1, y1, x2, y2)
