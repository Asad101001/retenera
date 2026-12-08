FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN groupadd --system app && useradd --system --gid app --home-dir /app app

WORKDIR /build
COPY libs/retenera_core ./retenera_core
COPY services/api ./api
COPY services/relay ./relay
COPY services/workers/ingest ./ingest
COPY services/workers/analysis ./analysis
COPY services/workers/learner ./learner
COPY services/workers/agent ./agent
RUN pip install ./retenera_core ./api ./relay ./ingest ./analysis ./learner ./agent alembic==1.20.1 \
    && rm -rf /build

WORKDIR /app
COPY db ./db
RUN chown -R app:app /app
USER app

CMD ["uvicorn", "retenera_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
