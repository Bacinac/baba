"""The teacher whose boxes stand in for ground truth: RF-DETR-L on the full
frame plus square tiles at native resolution.

A wide camera squashed to one square loses the small and the distant subjects
the student is meant to keep, so the teacher also sees square tiles cut at
full resolution (overlapping by at least 40 %). A box cut by a tile edge that
is not a frame edge is dropped, since the neighbouring tile sees it whole;
class-wise NMS then merges what full frame and tiles both found.
"""

import math

THRESHOLD = 0.5
NMS_IOU = 0.5
EDGE_PX = 4


def iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def views(w: int, h: int):
    """(x0, y0, width, height, is_tile) for the full frame and its square tiles."""
    side = min(w, h)
    yield 0, 0, w, h, False
    n = max(1, math.ceil((max(w, h) - side) / (side * 0.6)) + 1)
    for i in range(n):
        off = 0 if n == 1 else round(i * (max(w, h) - side) / (n - 1))
        x0, y0 = (off, 0) if w >= h else (0, off)
        yield x0, y0, side, side, True


def cut_by_tile_edge(box, x0, y0, tw, th, w, h) -> bool:
    x1, y1, x2, y2 = box
    return (
        (x1 < EDGE_PX and x0 > 0)
        or (x2 > tw - EDGE_PX and x0 + tw < w)
        or (y1 < EDGE_PX and y0 > 0)
        or (y2 > th - EDGE_PX and y0 + th < h)
    )


def nms(boxes: list[list[float]]) -> list[list[float]]:
    """boxes: [class_id, score, x1, y1, x2, y2]; class-wise."""
    keep: list[list[float]] = []
    for b in sorted(boxes, key=lambda b: -b[1]):
        if all(k[0] != b[0] or iou(k[2:], b[2:]) < NMS_IOU for k in keep):
            keep.append(b)
    return keep


class Teacher:
    def __init__(self) -> None:
        from rfdetr import RFDETRLarge  # pyright: ignore[reportMissingImports] — installed only in the detector_finetune image

        self.model = RFDETRLarge()

    def boxes(self, img) -> list[list[float]]:
        """[COCO class id, score, x1, y1, x2, y2] in pixels of `img` (PIL RGB)."""
        import torch  # pyright: ignore[reportMissingImports] — installed only in the detector_finetune image

        w, h = img.size
        vs = list(views(w, h))
        crops = [img.crop((x0, y0, x0 + tw, y0 + th)) for x0, y0, tw, th, _ in vs]
        with torch.inference_mode():
            dets = self.model.predict(crops, threshold=THRESHOLD)
        out = []
        for (x0, y0, tw, th, tile), d in zip(vs, dets, strict=True):
            for box, c, s in zip(d.xyxy, d.class_id, d.confidence, strict=True):
                if tile and cut_by_tile_edge(box, x0, y0, tw, th, w, h):
                    continue
                x1, y1, x2, y2 = (float(v) for v in box)
                out.append([int(c), float(s), x0 + x1, y0 + y1, x0 + x2, y0 + y2])
        return nms(out)
