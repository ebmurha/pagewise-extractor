# syntax=docker/dockerfile:1
FROM python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2 AS runtime

ARG PAGEWISE_VERSION
ARG PAGEWISE_REVISION
ARG PIP_NO_INDEX=0
LABEL org.opencontainers.image.source="https://github.com/ebmurha/pagewise-extractor" \
      org.opencontainers.image.version="${PAGEWISE_VERSION}" \
      org.opencontainers.image.revision="${PAGEWISE_REVISION}" \
      org.opencontainers.image.licenses="Apache-2.0"

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN groupadd -g 10001 pagewise \
    && useradd --no-log-init -u 10001 -g pagewise -m pagewise \
    && install -d -o pagewise -g pagewise /work /output /models
WORKDIR /work
ENTRYPOINT ["pagewise-extract"]
CMD ["--help"]

FROM runtime AS core
RUN --mount=type=bind,source=wheelhouse,target=/wheels \
    python -m pip install --no-cache-dir --find-links /wheels "/wheels/pagewise_extract-${PAGEWISE_VERSION}-py3-none-any.whl"
USER pagewise

FROM core AS ocr
USER root
RUN --mount=type=bind,source=wheelhouse,target=/wheels \
    python -m pip install --no-cache-dir --find-links /wheels "/wheels/pagewise_extract-${PAGEWISE_VERSION}-py3-none-any.whl[ocr]"
USER pagewise
