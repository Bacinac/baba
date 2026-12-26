"""Fine-tune RF-DETR-Nano on the teacher-labelled dataset.

    docker run --rm --gpus all --ipc=host -v <work>:/w -v $PWD/tools/detector_finetune:/t:ro \\
        baba-detector-finetune python /t/train.py /w/train/ds /w/run

num_classes=90 keeps the 91-logit COCO head, so the student is a drop-in for
RFDetrPostprocessor and every detector_global_rules class id stays valid.
Trained square at 512 (square_resize_div_64) and exported smaller: the gain
came from our footage, not from the geometry, and a camera-aspect training
lost vehicles (val mAP50-95 0.37 against 0.57 square). Batch 4 x accumulation
4 fits a 12 GB RTX 3060 at about two minutes an epoch; early stopping took
epoch 11 of round three.
"""

import argparse

from rfdetr import RFDETRNano  # pyright: ignore[reportMissingImports] — installed only in the detector_finetune image


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("ds")
    ap.add_argument("run")
    ap.add_argument("--epochs", type=int, default=24)
    args = ap.parse_args()
    RFDETRNano(resolution=512, num_classes=90).train(
        dataset_dir=args.ds,
        dataset_file="coco",
        output_dir=args.run,
        epochs=args.epochs,
        batch_size=4,
        grad_accum_steps=4,
        lr=1e-4,
        num_workers=3,
        square_resize_div_64=True,
        early_stopping=True,
        early_stopping_patience=6,
        checkpoint_interval=4,
    )


if __name__ == "__main__":
    main()
