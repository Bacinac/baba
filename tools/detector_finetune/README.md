# Fine-tuning the detector on a deployment's own footage

RF-DETR-Nano is pretrained on COCO photographs. On fixed CCTV views its false
positives are scene furniture: a lamp through lens glare, garden chairs, a
hedge. Retraining it on frames from the cameras it watches, labelled by the far
larger RF-DETR-L, removes most of them, and the smaller input it then holds up
at relieves the Arc. Nothing is labelled by hand.

    archive ──eval.sql──▶ held-out frames ──bench.py ref──▶ teacher reference
    archive ──train.sql + random segments, ±15 min from held-out──▶ training frames
    training frames ──label.py (teacher)──▶ COCO dataset ──train.py──▶ checkpoint
    checkpoint ──export.py──▶ ONNX ──bench.py cmp / arc_latency.py──▶ decision

## Working data

Everything but these scripts stays out of git, in one working directory
(`models/_ft_eval/`, gitignored), laid out the way the scripts expect:

    eval/frames/       held-out frames <cam>__<kind>__<epoch>.jpg
    eval/ref.json      teacher boxes for them, per frame, normalised
    train/frames/      training frames, same naming
    train/ds/          COCO dataset from label.py (train2017, val2017, annotations)
    run/               checkpoint_best_total.pth, metrics.csv, training_config.json
    export/            the ONNX the detector loads

The archive frames come from the recording host, training needs a CUDA GPU:
copy the directory there, run, copy `run/` and `export/` back.

## Steps

The training image: `docker build -t baba-detector-finetune tools/detector_finetune`.
`W` is the working directory, `T` this directory, `R` the render group id on an
Intel host.

1. **Held-out frames**, on the recording host:

       docker exec -i baba-postgres psql -U baba -d baba -At < $T/eval.sql > eval.txt
       docker exec -i baba-postgres psql -U baba -d baba -At < $T/starts.sql > $W/starts.txt
       docker run --rm -i -v <media>/segments:/seg:ro -v $W/eval/frames:/out -v $W/starts.txt:/starts.txt:ro -v $T:/t:ro \
           --entrypoint python ghcr.io/bacinac/baba/ingestor:intel /t/extract.py /out --starts /starts.txt --accurate < eval.txt

2. **Training frames**, the same way, away from every held-out frame:

       docker exec -i baba-postgres psql -U baba -d baba -At < $T/train.sql > train.txt
       docker run --rm -i -v <media>/segments:/seg:ro -v $W/train/frames:/out \
           -v $W/eval/frames:/held:ro -v $W/starts.txt:/starts.txt:ro -v $T:/t:ro --entrypoint python \
           ghcr.io/bacinac/baba/ingestor:intel /t/extract.py /out --starts /starts.txt --exclude /held --segments 350 < train.txt

3. **Teacher labels** (GPU), then look at them before training on them:

       docker run --rm --gpus all --ipc=host -v $W:/w -v $T:/t:ro baba-detector-finetune \
           python /t/label.py /w/train/frames /w/train/ds
       docker run --rm -v $W:/w -v $T:/t:ro baba-detector-finetune \
           python /t/sheet.py /w/train/ds /w/train/labels.jpg
       docker run --rm --gpus all --ipc=host -v $W:/w -v $T:/t:ro -w /t baba-detector-finetune \
           python /t/bench.py ref /w/eval/frames /w/eval/ref.json

4. **Train** (GPU, about two minutes an epoch on an RTX 3060) and **export**:

       docker run --rm --gpus all --ipc=host -v $W:/w -v $T:/t:ro baba-detector-finetune \
           python /t/train.py /w/train/ds /w/run
       docker run --rm -v $W:/w -v $T:/t:ro baba-detector-finetune \
           python /t/export.py /w/run/checkpoint_best_total.pth /w/export/rf-detr-nano-ft-384.onnx --size 384

5. **Judge** against the live model, on the CPU and again on the Arc at f16:

       docker run --rm -v $W:/w -v $T:/t:ro -w /t baba-detector-finetune python /t/bench.py cmp \
           /w/eval/frames /w/eval/ref.json '{"live": {"*": "/w/live.onnx"},
           "ft": {"*": "/w/export/rf-detr-nano-ft-384.onnx"}}' /w/eval/preds.json
       docker run --rm -v $W:/w -v $T:/t:ro -w /t baba-detector-finetune python /t/bench.py sweep \
           /w/eval/ref.json /w/eval/preds.json
       docker run --rm --device /dev/dri --group-add $R -v $W:/w -v $T:/t:ro --entrypoint python \
           ghcr.io/bacinac/baba/detector:intel /t/arc_latency.py /w/live.onnx /w/export/rf-detr-nano-ft-384.onnx

6. **Switch**: the ONNX into `BABA_MODELS_HOST`, then in `.env`
   `BABA_DETECTOR_MODEL=/models/rf-detr-nano-ft-384.onnx`,
   `BABA_DETECTOR_MODEL_FAMILY=rfdetr`, `BABA_DETECTOR_INPUT_SIZE=384`, and the
   car/truck thresholds in `detector_global_rules` at 0.4 (the student scores
   vehicles lower than the COCO model). No code changes.

## The model that runs today

`rf-detr-nano-ft-384.onnx`, live since 7.11.2026, built by these scripts with
the versions pinned in the Dockerfile:

|            |                                                                                                                      |
| ---------- | -------------------------------------------------------------------------------------------------------------------- |
| ONNX       | sha256 `7ce11152442408d58439073ee3010ae6028d800fc2cff51efc49c5f52fa6b085`                                            |
| checkpoint | `run/checkpoint_best_total.pth`, sha256 `496f419dc88c12d843652896bdcea920adc7f387ae734606b985e57a6d206a85`, epoch 11 |
| data       | 3 511 training frames from 7 cameras (3 231 train / 280 validation), 140 held-out frames from 4                      |

Exporting that checkpoint again gives a file with different bytes but the same
predictions on every held-out frame (largest difference 0.0002).

Held-out frames, teacher reference, threshold 0.4 (TP / FP / FN):

|                          | persons     | vehicles                                   |
| ------------------------ | ----------- | ------------------------------------------ |
| COCO RF-DETR-Nano at 512 | 35 / 20 / 7 | 138 / 8 / 7 (133 / 5 / 12 at its live 0.5) |
| fine-tuned at 384        | 36 / 4 / 6  | 136 / 9 / 9                                |

Arc A380 at f16, live load on the same card: 15.8 ms against 27.7 ms for the
COCO model at 512. Exporting the same checkpoint at 512 was no better and as
slow as the COCO model; training at the camera's own aspect ratio lost
vehicles. The scores are measured against the teacher the student learnt from,
so the person false positives of both models were also checked by eye.
