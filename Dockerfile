# syntax=docker/dockerfile:1
FROM python:3.12.16-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS runtime

ARG PAGEWISE_VERSION
ARG PAGEWISE_REVISION
ARG PIP_NO_INDEX=0
ARG PIP_VERSION=26.3.1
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
    python -m pip install --no-cache-dir --no-deps --find-links /wheels "pip==${PIP_VERSION}" \
    && python -m pip install --no-cache-dir --find-links /wheels "/wheels/pagewise_extract-${PAGEWISE_VERSION}-py3-none-any.whl"
USER pagewise

FROM core AS ocr
USER root
RUN --mount=type=bind,source=wheelhouse,target=/wheels \
    python -m pip install --no-cache-dir --find-links /wheels "/wheels/pagewise_extract-${PAGEWISE_VERSION}-py3-none-any.whl[ocr]"
USER pagewise
