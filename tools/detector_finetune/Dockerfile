# Teacher labels, training and export of the fine-tuned RF-DETR detector.
# Pinned to the versions that trained rf-detr-nano-ft-384 (7.11.2026); raise
# them together and re-run the held-out comparison before shipping a model.
FROM python:3.12.16-slim
RUN apt-get update && apt-get install --no-install-recommends -y libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /bin/
RUN uv pip install --system --index-url https://download.pytorch.org/whl/cu130 \
    torch==2.14.1+cu130 torchvision==0.29.1+cu130
# A layer of its own, so raising rfdetr does not fetch torch again.
# hadolint ignore=DL3059
RUN uv pip install --system "rfdetr[train,onnx]==1.12.0" pycocotools==2.0.11 pillow==13.0.0 \
    onnxruntime==1.31.1
WORKDIR /w
