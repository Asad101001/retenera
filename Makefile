COMPOSE = docker compose --env-file .env -f infra/compose/docker-compose.yml
PY ?= python

.PHONY: env up up-obs down nuke logs ps migrate preflight-migration-0013 install test test-int lint fmt typecheck audit check smoke drill-duplicate drill-kill-worker drill-stop-redis

env:
	@test -f .env || cp .env.example .env

up: env
	$(COMPOSE) up -d --build --wait

up-obs: env
	OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 $(COMPOSE) --profile obs up -d --build --wait

down:
	$(COMPOSE) --profile obs down

nuke:
	$(COMPOSE) --profile obs down -v

logs:
	$(COMPOSE) logs -f --tail=100

ps:
	$(COMPOSE) --profile obs ps

migrate: env
	$(COMPOSE) run --rm migrate

preflight-migration-0013:
	$(PY) scripts/preflight_migration_0013.py

install:
	uv venv --python 3.12 .venv
	uv pip install --python .venv/bin/python -r requirements-dev.txt

test:
	$(PY) -m pytest tests/unit

test-int:
	REQUIRE_INTEGRATION=1 $(PY) -m pytest tests/integration tests/invariants

lint:
	ruff check .
	ruff format --check .

fmt:
	ruff check --fix .
	ruff format .

typecheck:
	mypy

audit:
	pip-audit --local --skip-editable

check: lint typecheck test test-int

smoke:
	$(PY) scripts/smoke.py

drill-duplicate:
	bash scripts/drills/01_duplicate_upload.sh

drill-kill-worker:
	bash scripts/drills/02_kill_worker.sh

drill-stop-redis:
	bash scripts/drills/03_stop_redis.sh
