.DEFAULT_GOAL := help

# Local Postgres is published on :5433 (5432 is often taken on the host).
DATABASE_URL ?= postgresql+asyncpg://attribution:attribution@localhost:5433/attribution
export DATABASE_URL

.PHONY: help sync fmt fmt-check lint typecheck test test-integration e2e \
        migration migrate downgrade queues db-up db-down up down

help:  ## show this help
	@grep -E '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

sync:  ## install/sync dependencies
	uv sync

fmt:  ## format code
	uv run ruff format .

fmt-check:  ## check formatting only
	uv run ruff format --check .

lint:  ## lint (ruff)
	uv run ruff check .

typecheck:  ## type-check (mypy strict)
	uv run mypy

test:  ## run unit tests
	uv run pytest

test-integration: db-up  ## in-process integration tests against a live Postgres and broker
	docker compose up -d rabbitmq-ingest
	@echo "waiting for postgres..."
	@until docker compose exec -T postgres pg_isready -U attribution -d attribution >/dev/null 2>&1; do sleep 1; done
	@echo "waiting for rabbitmq..."
	@until docker compose exec -T rabbitmq-ingest rabbitmq-diagnostics -q ping >/dev/null 2>&1; do sleep 1; done
	uv run pytest -m integration

e2e:  ## TODO real e2e: compose up --build -> replay/feed.py -> assert each mock /received
	@echo "e2e not implemented yet - needs fan-out/delivery to assert against the mock ledgers."
	@echo "Plan: docker compose up --build; run replay/feed.py (dupes/chaos on); assert /networks/<net>/received is exactly-once; compose down."
	@exit 1

migration:  ## autogenerate a migration: make migration name=<slug>
	@test -n "$(name)" || { echo "usage: make migration name=<slug>"; exit 1; }
	uv run alembic revision --autogenerate -m "$(name)"

migrate:  ## apply migrations to head
	uv run alembic upgrade head

downgrade:  ## revert the last migration
	uv run alembic downgrade -1

queues:  ## declare the ingest queues on the running broker
	uv run provision-ingest-queues

db-up:  ## start Postgres
	docker compose up -d postgres

db-down:  ## stop the stack and wipe volumes
	docker compose down -v

up:  ## build + start the stack
	docker compose up --build -d

down:  ## stop the stack
	docker compose down
