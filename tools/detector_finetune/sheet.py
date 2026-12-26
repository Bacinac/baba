"""Contact sheet of teacher labels, to look at before training on them.

    python sheet.py /w/train/ds /w/train/labels.jpg

Nine random frames with a person and nine random frames of any kind, persons
red, cars and trucks cyan, other classes that matter yellow.
"""

import json
import random
import sys
from pathlib import Path

from PIL import Image, ImageDraw

DRAWN = {
    1: "red",
    3: "cyan",
    8: "cyan",
    2: "yellow",
    4: "yellow",
    6: "yellow",
    16: "yellow",
    17: "yellow",
    18: "yellow",
}
TILE_W, TILE_H = 400, 240


def main() -> None:
    ds, out = Path(sys.argv[1]), Path(sys.argv[2])
    d = json.loads((ds / "annotations/instances_train2017.json").read_text())
    names = {c["id"]: c["name"] for c in d["categories"]}
    anns: dict[int, list] = {}
    for a in d["annotations"]:
        anns.setdefault(a["image_id"], []).append(a)
    imgs = {i["id"]: i for i in d["images"]}
    with_person = [i for i, v in anns.items() if any(a["category_id"] == 1 for a in v)]
    r = random.Random(3)
    pick = r.sample(with_person, 9) + r.sample(sorted(imgs), 9)
    sheet = Image.new("RGB", (3 * TILE_W, 6 * TILE_H), "black")
    for k, iid in enumerate(pick):
        info = imgs[iid]
        im = Image.open(ds / "train2017" / info["file_name"]).convert("RGB")
        draw = ImageDraw.Draw(im)
        for a in anns.get(iid, []):
            col = DRAWN.get(a["category_id"])
            if col:
                x, y, w, h = a["bbox"]
                draw.rectangle((x, y, x + w, y + h), outline=col, width=3)
                draw.text((x + 2, y + 2), f"{names[a['category_id']]} {a['score']:.2f}", fill=col)
        im.thumbnail((TILE_W, TILE_H - 20))
        x0, y0 = (k % 3) * TILE_W, (k // 3) * TILE_H
        sheet.paste(im, (x0, y0 + 18))
        ImageDraw.Draw(sheet).text((x0 + 2, y0 + 2), info["file_name"][:40], fill="white")
    sheet.save(out, quality=80)


if __name__ == "__main__":
    main()
