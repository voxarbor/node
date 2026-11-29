# STT: the upstream speaches image with one change in its transcription call (patch.py): a window that loops is
# decoded again warmer (faster-whisper's temperature fallback) and windows do not condition on each other.
ARG BASE_IMAGE=ghcr.io/speaches-ai/speaches:0.8.3-cpu
FROM ${BASE_IMAGE}
COPY --chown=ubuntu:ubuntu patch.py /tmp/patch.py
RUN python3 /tmp/patch.py /home/ubuntu/speaches/src/speaches/routers/stt.py && rm /tmp/patch.py
