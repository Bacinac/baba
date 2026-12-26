"""Label training frames with the teacher into a COCO dataset rfdetr trains on.

    docker run --rm --gpus all --ipc=host -v <work>:/w -v $PWD/tools/detector_finetune:/t:ro \\
        baba-detector-finetune python /t/label.py /w/train/frames /w/train/ds

Images are stored with their short side at 576 px (long side at most 2048),
which keeps the dataset small and still above every training resolution; 8 %
go to the validation split, chosen with a fixed seed.
"""

import argparse
import json
import random
from pathlib import Path

from PIL import Image
from rfdetr.assets.coco_classes import COCO_CLASSES  # pyright: ignore[reportMissingImports] — installed only in the detector_finetune image
from teacher import Teacher

SHORT, LONG_CAP = 576, 2048
VAL_FRACTION = 0.08


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("frames", type=Path)
    ap.add_argument("ds", type=Path)
    args = ap.parse_args()
    teacher = Teacher()
    files = sorted(f.name for f in args.frames.glob("*.jpg"))
    random.Random(7).shuffle(files)
    nval = int(len(files) * VAL_FRACTION)
    splits = {"val2017": files[:nval], "train2017": files[nval:]}
    cats = [{"id": i, "name": n} for i, n in sorted(COCO_CLASSES.items())]
    (args.ds / "annotations").mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    for split, names in splits.items():
        (args.ds / split).mkdir(exist_ok=True)
        images, anns = [], []
        for n, name in enumerate(names):
            img = Image.open(args.frames / name).convert("RGB")
            boxes = teacher.boxes(img)
            w, h = img.size
            s = min(SHORT / min(w, h), LONG_CAP / max(w, h))
            w2, h2 = round(w * s), round(h * s)
            img.resize((w2, h2), Image.Resampling.BILINEAR).save(args.ds / split / name, quality=92)
            iid = len(images) + 1
            images.append({"id": iid, "file_name": name, "width": w2, "height": h2})
            for c, sc, x1, y1, x2, y2 in boxes:
                anns.append(
                    {
                        "id": len(anns) + 1,
                        "image_id": iid,
                        "category_id": c,
                        "iscrowd": 0,
                        "bbox": [x1 * s, y1 * s, (x2 - x1) * s, (y2 - y1) * s],
                        "area": (x2 - x1) * (y2 - y1) * s * s,
                        "score": sc,
                    }
                )
                label = COCO_CLASSES.get(c, str(c))
                counts[label] = counts.get(label, 0) + 1
            if n % 200 == 0:
                print(split, n, len(anns), flush=True)
        (args.ds / "annotations" / f"instances_{split}.json").write_text(
            json.dumps({"images": images, "annotations": anns, "categories": cats})
        )
    print(sorted(counts.items(), key=lambda kv: -kv[1])[:25])


if __name__ == "__main__":
    main()
