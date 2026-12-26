FROM python:3.14-slim
RUN pip install --no-cache-dir numpy==2.5.5 opencv-python-headless==5.1.0.95 onnxruntime==1.32.0 scipy==1.18.1 && \
    pip install --no-cache-dir torch==2.16.0+cpu torchvision==0.29.2+cpu --index-url https://download.pytorch.org/whl/cpu && \
    pip install --no-cache-dir --no-deps timm==1.0.32 einops==0.8.2
WORKDIR /work
