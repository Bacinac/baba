"""Judge detector candidates on the held-out frames against the teacher.

    ref    teacher boxes for every held-out frame (GPU image, once per frame set)
    cmp    run candidates at live geometry, print TP/FP/FN per camera and class
    sweep  the same counts over a range of thresholds, from the saved predictions

    python bench.py ref   /w/eval/frames /w/eval/ref.json
    python bench.py cmp   /w/eval/frames /w/eval/ref.json '{"live": {"*": "/w/live.onnx"},
                          "ft": {"*": "/w/export/rf-detr-nano-ft-384.onnx"}}' /w/eval/preds.json
    python bench.py sweep /w/eval/ref.json /w/eval/preds.json

A spec maps a label to {camera or "*": model}. Candidates run on onnxruntime's
CPU, or with OV_DEVICE=GPU on OpenVINO at f16 (inside the detector:intel image
with --device /dev/dri --group-add <render gid>), which is how fp16 drift on
the Arc is ruled out. The teacher's boxes are pseudo ground truth: a student
trained on the same teacher is judged kindly, so person false positives were
also checked by eye before a model went live.
"""

import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import cast

import numpy as np
from PIL import Image

MEAN = np.array([0.485, 0.456, 0.406], np.float32)
STD = np.array([0.229, 0.224, 0.225], np.float32)
VALID91 = [i for i in range(1, 91) if i not in (12, 26, 29, 30, 45, 66, 68, 69, 71, 83)]
GROUP = {1: "person", 3: "vehicle", 6: "vehicle", 8: "vehicle"}
THRESHOLD = {"person": 0.40, "vehicle": 0.40}
SWEEP = (0.25, 0.3, 0.35, 0.4, 0.5, 0.6)
MATCH_IOU = 0.4
# The frame the detector sees: the ingestor's max edge per camera.
LIVE_MAX_EDGE = {"west": 1920}
DEFAULT_MAX_EDGE = 1280


class Model:
    def __init__(self, path: str) -> None:
        device = os.environ.get("OV_DEVICE")
        if device:
            import openvino as ov

            core = ov.Core()
            net = core.read_model(path)
            shape = net.inputs[0].get_partial_shape()
            self.h, self.w = shape[2].get_length(), shape[3].get_length()
            compiled = core.compile_model(net, device, {"INFERENCE_PRECISION_HINT": "f16"})
            self.run_raw = lambda x: list(compiled(x).values())
        else:
            import onnxruntime as ort

            so = ort.SessionOptions()
            so.intra_op_num_threads = 6
            sess = ort.InferenceSession(path, so, providers=["CPUExecutionProvider"])
            inp = sess.get_inputs()[0]
            self.h, self.w = inp.shape[2], inp.shape[3]
            self.run_raw = lambda x: cast("list[np.ndarray]", sess.run(None, {inp.name: x}))

    def boxes(self, img: Image.Image) -> list[list]:
        a = np.asarray(img.resize((self.w, self.h), Image.Resampling.BILINEAR), np.float32) / 255.0
        outs = self.run_raw(((a - MEAN) / STD).transpose(2, 0, 1)[None].astype(np.float32))
        dets = next(v for v in outs if v.shape[-1] == 4)[0]
        logits = next(v for v in outs if v.shape[-1] != 4)[0]
        p = 1 / (1 + np.exp(-logits[:, VALID91]))
        cls, sc = np.array(VALID91)[p.argmax(1)], p.max(1)
        out = []
        for (cx, cy, bw, bh), c, s in zip(dets, cls, sc, strict=True):
            g = GROUP.get(int(c))
            if g and s >= 0.25:
                out.append(
                    [
                        g,
                        float(s),
                        float(cx - bw / 2),
                        float(cy - bh / 2),
                        float(cx + bw / 2),
                        float(cy + bh / 2),
                    ]
                )
        return out


def iou(a, b) -> float:
    ix = max(0.0, min(a[4], b[4]) - max(a[2], b[2]))
    iy = max(0.0, min(a[5], b[5]) - max(a[3], b[3]))
    inter = ix * iy
    union = (a[4] - a[2]) * (a[5] - a[3]) + (b[4] - b[2]) * (b[5] - b[3]) - inter
    return inter / union if union > 0 else 0.0


def live_frame(img: Image.Image, cam: str) -> Image.Image:
    w, h = img.size
    s = LIVE_MAX_EDGE.get(cam, DEFAULT_MAX_EDGE) / max(w, h)
    return img.resize((round(w * s) // 2 * 2, round(h * s) // 2 * 2), Image.Resampling.BILINEAR)


def score(gt: list, pred: list, threshold: float) -> tuple[int, int, int]:
    """Greedy match by confidence at IoU >= MATCH_IOU: (TP, FP, FN)."""
    used: set[int] = set()
    tp = fp = 0
    for b in sorted((b for b in pred if b[1] >= threshold), key=lambda b: -b[1]):
        best, bi = MATCH_IOU, None
        for i, t in enumerate(gt):
            if i not in used and (v := iou(b, t)) >= best:
                best, bi = v, i
        if bi is None:
            fp += 1
        else:
            used.add(bi)
            tp += 1
    return tp, fp, len(gt) - len(used)


def by_group(boxes: list, g: str) -> list:
    return [b for b in boxes if b[0] == g]


def cmd_ref(frames: Path, ref_path: Path) -> None:
    from teacher import Teacher

    teacher, ref = Teacher(), {}
    for f in sorted(frames.glob("*.jpg")):
        img = Image.open(f).convert("RGB")
        w, h = img.size
        ref[f.name] = [
            [GROUP[int(c)], s, x1 / w, y1 / h, x2 / w, y2 / h]
            for c, s, x1, y1, x2, y2 in teacher.boxes(img)
            if c in GROUP
        ]
    ref_path.write_text(json.dumps(ref))
    print("reference boxes", sum(len(v) for v in ref.values()))


def cmd_cmp(frames: Path, ref_path: Path, spec: dict, preds_path: Path) -> None:
    ref = json.loads(ref_path.read_text())
    models = {p: Model(p) for routes in spec.values() for p in routes.values()}
    preds: dict[str, dict[str, list]] = defaultdict(dict)
    for name in sorted(ref):
        cam = name.split("__")[0]
        img = live_frame(Image.open(frames / name).convert("RGB"), cam)
        for label, routes in spec.items():
            preds[label][name] = models[routes.get(cam, routes.get("*"))].boxes(img)
    preds_path.write_text(json.dumps(preds))
    for label, per_frame in preds.items():
        st: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
        for name, pred in per_frame.items():
            cam = name.split("__")[0]
            for g in ("person", "vehicle"):
                for i, v in enumerate(
                    score(by_group(ref[name], g), by_group(pred, g), THRESHOLD[g])
                ):
                    st[(cam, g)][i] += v
                    st[("ALL", g)][i] += v
        print(f"== {label}")
        for (cam, g), (tp, fp, fn) in sorted(st.items()):
            print(
                f"  {cam:9s} {g:8s} TP {tp:3d} FP {fp:3d} FN {fn:3d}"
                f"  P {tp / max(tp + fp, 1):.2f} R {tp / max(tp + fn, 1):.2f}"
            )


def cmd_sweep(ref_path: Path, preds_path: Path) -> None:
    ref, preds = json.loads(ref_path.read_text()), json.loads(preds_path.read_text())
    for label, per_frame in preds.items():
        row = []
        for g in ("person", "vehicle"):
            cells = []
            for t in SWEEP:
                tot = np.zeros(3, int)
                for name, pred in per_frame.items():
                    tot += score(by_group(ref[name], g), by_group(pred, g), t)
                cells.append(f"{t:.2f}:{tot[0]}/{tot[1]}/{tot[2]}")
            row.append(f"{g[:3]} " + " ".join(cells))
        print(f"{label:17s}", " | ".join(row))


def main() -> None:
    cmd, *a = sys.argv[1:]
    if cmd == "ref":
        cmd_ref(Path(a[0]), Path(a[1]))
    elif cmd == "cmp":
        cmd_cmp(Path(a[0]), Path(a[1]), json.loads(a[2]), Path(a[3]))
    elif cmd == "sweep":
        cmd_sweep(Path(a[0]), Path(a[1]))
    else:
        sys.exit(f"unknown command {cmd!r}: ref | cmp | sweep")


if __name__ == "__main__":
    main()
