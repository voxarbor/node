# node-base-av + PyTorch: one torch layer shared by the images built on it (tts and diarize on a GPU node, tts on a
# CPU node). TORCH_VARIANT = cpu | cu132 (CUDA 13.2 wheels, Blackwell included; NVIDIA driver 580 or newer).
ARG BASE_AV=ghcr.io/voxarbor/node-base-av:1
FROM ${BASE_AV}
ARG TORCH_VARIANT=cpu
ARG TORCH_VERSION=2.11.0
# torchaudio ends at 2.11 (maintenance only, no cu132 build); its 2.11.0 CPU wheel works with torch 2.15 for what
# styletts2 and pyannote use (checked on HP 2026-11-29), so it is installed without its torch==2.11 pin
RUN pip install --index-url https://download.pytorch.org/whl/${TORCH_VARIANT} torch==${TORCH_VERSION} \
    && pip install --no-deps --index-url https://download.pytorch.org/whl/cpu torchaudio==2.11.0 \
    && python -c "import torch, torchaudio; print(torch.__version__, torchaudio.__version__)"
