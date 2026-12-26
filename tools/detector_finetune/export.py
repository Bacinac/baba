"""Export a fine-tuned checkpoint to the ONNX the detector loads.

    docker run --rm -v <work>:/w -v $PWD/tools/detector_finetune:/t:ro \\
        baba-detector-finetune python /t/export.py /w/run/checkpoint_best_total.pth \\
        /w/export/rf-detr-nano-ft-384.onnx --size 384

The graph takes a static [1, 3, size, size] float input, ImageNet-normalised
RGB, and returns pred_boxes [1, 300, 4] then logits [1, 300, 91]: set
BABA_DETECTOR_MODEL_FAMILY=rfdetr and BABA_DETECTOR_INPUT_SIZE to the same
size. 384 matched 512 on the held-out frames at 57 % of the Arc's time.
"""

import argparse
import shutil
import tempfile
from pathlib import Path

from rfdetr import RFDETRNano  # pyright: ignore[reportMissingImports] — installed only in the detector_finetune image


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("checkpoint")
    ap.add_argument("out", type=Path)
    ap.add_argument("--size", type=int, default=384)
    args = ap.parse_args()
    model = RFDETRNano(pretrain_weights=args.checkpoint, num_classes=90, resolution=512)
    with tempfile.TemporaryDirectory() as tmp:
        model.export(output_dir=tmp, shape=(args.size, args.size))
        (onnx,) = Path(tmp).rglob("*.onnx")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(onnx, args.out)
    print("wrote", args.out)


if __name__ == "__main__":
    main()
