"""Something on the lens is not a subject.

A leaf or a spider hanging on its thread centimetres in front of the patio
lens (21.-23.11.2026, two different objects in a week) was called `person` on
every frame for two days: tracks of 17-35 min, presence on an empty terrace.
None of the phantom guards could see it. It never re-births (the phantom
registry needs re-births), it swings on the wind (a mover can never be
suppressed), it sits inside the zones, and its motion is that of a person
seated for an hour, which is exactly what the pipeline must keep.

What gives it away is optics. The lens cannot focus that close, so the object
is a defocused blob, while everything a fisheye sees in the scene is in focus.
Blur alone does not separate: a WALKING person is motion-blurred just as much.
Still AND blurred does: a subject that holds still has no motion blur, so its
remaining blur is defocus.

Measured on patio crops (`crop_path` = the exact box at analysis resolution,
same pixels this module reads), normalised gradient energy (`sharpness`):
lens objects 1.38-2.29 (n=47, day and night IR), seated people 6.28-12.16
(n=7, night included), walking people down to 2.0 (motion blur, never still).

Once a still track is confirmed as a lens object, its box is remembered for
the camera: a re-birth there is screened on its FIRST frame, so the object is
not re-announced each time the detector loses and re-finds it. The box is the
fact consumers alert on: "something is on the lens of this camera".
"""

from __future__ import annotations

import logging
import statistics
from collections import deque
from dataclasses import dataclass, field

import cv2
import numpy as np
from baba_core.frame_ring import RingFrame
from baba_core.wire import TrackWire

log = logging.getLogger(__name__)

# Midway (geometrically) between the sharpest lens object and the blurriest
# still person measured, with margin on both sides.
SHARPNESS_THRESHOLD = 3.0
# Defocus is only readable at native resolution or below: an upsampled box is
# blurry by interpolation. Lens objects are huge by nature (220-380 px tall at
# 1280x576), a subject that small is far away and in focus anyway.
MIN_BOX_PX = 160
# Still samples a track needs before it is judged, and the span they must
# cover — one frame of a subject turning in a chair is not a verdict.
JUDGE_SAMPLES = 8
JUDGE_SPAN_NS = 5_000_000_000
# A remembered obstruction catches a re-birth that overlaps it this much.
REBIRTH_IOU = 0.5
# No detection on the obstruction for this long = it is gone.
CLEAR_AFTER_NS = 600_000_000_000
_CLASSES = frozenset({"person", "cat", "dog"})
_NORM_HEIGHT = 160


def sharpness(rgb: np.ndarray) -> float:
    """Gradient energy over intensity variance at a fixed height — invariant
    to exposure and contrast, which swing several-fold between day and IR."""
    g = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    h, w = g.shape
    g = cv2.resize(g, (max(8, round(w * _NORM_HEIGHT / h)), _NORM_HEIGHT), interpolation=cv2.INTER_AREA)
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1)
    return float(np.mean(gx * gx + gy * gy) / (g.var() + 1e-6))


def _iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


@dataclass
class _Obstruction:
    box: tuple[float, float, float, float]
    since_ns: int
    seen_ns: int


@dataclass
class _Camera:
    samples: dict[int, deque[tuple[int, float]]] = field(default_factory=dict)
    lens_tracks: set[int] = field(default_factory=set)
    obstructions: list[_Obstruction] = field(default_factory=list)


class LensObjects:
    def __init__(self) -> None:
        self._cams: dict[str, _Camera] = {}

    def obstructions(self, slug: str) -> list[list[float]]:
        cam = self._cams.get(slug)
        return [list(o.box) for o in cam.obstructions] if cam else []

    def forget_tracks(self, slug: str) -> None:
        cam = self._cams.get(slug)
        if cam is not None:
            cam.samples.clear()
            cam.lens_tracks.clear()

    def forget_camera(self, slug: str) -> None:
        self._cams.pop(slug, None)

    def screen(
        self,
        slug: str,
        tracks: list[TrackWire],
        frame: RingFrame | None,
        ts_ns: int,
        frame_w: int,
        frame_h: int,
        crop,
    ) -> list[TrackWire]:
        """This tick's tracks without the ones that are on the lens."""
        cam = self._cams.setdefault(slug, _Camera())
        live = {t.track_id for t in tracks}
        for tid in [k for k in cam.samples if k not in live]:
            del cam.samples[tid]
        cam.lens_tracks &= live
        out: list[TrackWire] = []
        for t in tracks:
            if self._on_lens(slug, cam, t, frame, ts_ns, frame_w, frame_h, crop):
                continue
            out.append(t)
        self._expire(slug, cam, ts_ns)
        return out

    def _on_lens(
        self, slug: str, cam: _Camera, t: TrackWire, frame: RingFrame | None,
        ts_ns: int, frame_w: int, frame_h: int, crop,
    ) -> bool:
        if t.class_name not in _CLASSES or t.y2 - t.y1 < MIN_BOX_PX or frame_w <= 0 or frame_h <= 0:
            return False
        nbox = (t.x1 / frame_w, t.y1 / frame_h, t.x2 / frame_w, t.y2 / frame_h)
        known = next((o for o in cam.obstructions if _iou(nbox, o.box) >= REBIRTH_IOU), None)
        was_lens = t.track_id in cam.lens_tracks
        if was_lens and known is None:
            # A lens object never leaves its spot; whatever walked away was not one.
            cam.lens_tracks.discard(t.track_id)
            log.warning("lens object released: camera=%s track=%d left the obstruction", slug, t.track_id)
            return False
        still = t.motion_state != "active"
        if not (was_lens or known or still) or frame is None:
            return was_lens
        c = crop(frame, (t.x1, t.y1, t.x2, t.y2))
        if c is None or c.size == 0:
            return was_lens
        s = sharpness(c)
        q = cam.samples.setdefault(t.track_id, deque(maxlen=JUDGE_SAMPLES))
        q.append((ts_ns, s))
        med = statistics.median(v for _, v in q)
        if was_lens:
            if len(q) == JUDGE_SAMPLES and med >= SHARPNESS_THRESHOLD:
                cam.lens_tracks.discard(t.track_id)
                log.warning(
                    "lens object released: camera=%s track=%d sharpness=%.2f — in focus after all",
                    slug, t.track_id, med,
                )
                return False
            known.seen_ns = ts_ns
            return True
        if known is not None and s < SHARPNESS_THRESHOLD:
            cam.lens_tracks.add(t.track_id)
            known.seen_ns = ts_ns
            return True
        if not still or len(q) < JUDGE_SAMPLES or q[-1][0] - q[0][0] < JUDGE_SPAN_NS:
            return False
        if med >= SHARPNESS_THRESHOLD:
            return False
        cam.lens_tracks.add(t.track_id)
        if known is not None:
            known.seen_ns = ts_ns
            return True
        cam.obstructions.append(_Obstruction(nbox, ts_ns, ts_ns))
        log.warning(
            "lens object: camera=%s track=%d class=%s box=[%.3f,%.3f,%.3f,%.3f] "
            "sharpness=%.2f < %.1f — something is on the lens, not in the scene",
            slug, t.track_id, t.class_name, *nbox, med, SHARPNESS_THRESHOLD,
        )
        return True

    def _expire(self, slug: str, cam: _Camera, ts_ns: int) -> None:
        keep = []
        for o in cam.obstructions:
            if ts_ns - o.seen_ns > CLEAR_AFTER_NS:
                log.warning(
                    "lens clear: camera=%s box=[%.3f,%.3f,%.3f,%.3f] — nothing there for %d s",
                    slug, *o.box, CLEAR_AFTER_NS // 1_000_000_000,
                )
            else:
                keep.append(o)
        cam.obstructions = keep
