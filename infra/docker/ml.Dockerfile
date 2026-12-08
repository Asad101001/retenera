FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MODEL_CACHE_DIR=/models_cache

RUN groupadd --system app && useradd --system --gid app --home-dir /app app

WORKDIR /build
COPY services/ml ./ml
RUN pip install --extra-index-url https://download.pytorch.org/whl/cpu ./ml \
    && rm -rf /build

WORKDIR /app
RUN mkdir -p /models_cache && chown -R app:app /app /models_cache
USER app

EXPOSE 8001
CMD ["python", "-m", "retenera_ml"]
