.DEFAULT_GOAL := help

# Local Postgres is published on :5433 (5432 is often taken on the host).
DATABASE_URL ?= postgresql+asyncpg://attribution:attribution@localhost:5433/attribution
export DATABASE_URL

.PHONY: help sync fmt fmt-check lint typecheck test test-integration e2e \
        replay blast attribution-report network-report scheduled-report db-reset \
        migration migrate downgrade queues db-up db-down up down \
        stress-ingest stress-matcher stress-torture

help:  ## show this help
	@grep -E '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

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

# tunables for the e2e / replay flow
RATE ?= 200
LIMIT ?= 5000
DUP_RATE ?= 0.1
OUT_OF_ORDER ?= 20
LATE_CLICKS ?= 0.1

e2e: db-reset  ## clean DB, rebuild+up the stack, replay a bounded stream, report attribution
	docker compose --profile full up --build -d
	@echo "waiting for an ingest api replica (migrations run once in api-migrate)..."
	@until docker compose exec -T api python -c "import urllib.request; urllib.request.urlopen('http://localhost:9000/health')" >/dev/null 2>&1; do sleep 1; done
	@$(MAKE) replay
	@echo "letting the matcher attribute + fan out, and the workers deliver..."
	@sleep 15
	@$(MAKE) attribution-report
	@$(MAKE) network-report
	@$(MAKE) scheduled-report
	@echo "NOTE: immediate conversions (ip_ts, initial_purchase_weekly/yearly) deliver on fan-out;"
	@echo "      trial_qualified is scheduled +3h from the trial start, then the scheduler fires it once due."

replay:  ## stream the CSVs at the ingest api via the blast container (api has no host port): make replay [RATE=.. LIMIT=.. DUP_RATE=.. OUT_OF_ORDER=.. LATE_CLICKS=..]
	BLAST_PROCESSES=1 BLAST_CONCURRENCY=16 BLAST_RATE=$(RATE) BLAST_LIMIT=$(LIMIT) \
	BLAST_DUP=$(DUP_RATE) BLAST_OOO=$(OUT_OF_ORDER) BLAST_LATE=$(LATE_CLICKS) \
		docker compose --env-file .env.stress-test --profile load run --rm --build blast

blast:  ## containerized concurrent load over httpx (config in .env.stress-test, override with BLAST_* env)
	docker compose --env-file .env.stress-test --profile load run --rm blast

attribution-report:  ## raw-row counts + the current (latest-wins) verdict distribution
	@docker compose exec -T postgres psql -U attribution -d attribution -P pager=off \
		-c "SELECT 'raw_clicks' AS table, count(*) FROM raw_clicks \
		     UNION ALL SELECT 'raw_installs', count(*) FROM raw_installs \
		     UNION ALL SELECT 'raw_events', count(*) FROM raw_events \
		     UNION ALL SELECT 'attribution_decisions (append-only rows)', count(*) FROM install_attributions;" \
		-c "SELECT verdict AS current_verdict, count(*) FROM ( \
		      SELECT DISTINCT ON (install_id) verdict \
		      FROM install_attributions ORDER BY install_id, id DESC \
		    ) latest GROUP BY verdict ORDER BY count DESC;"

network-report:  ## per-network delivered-conversion count (exactly-once: the three should match)
	@for net in meta tiktok google; do \
		n=$$(curl -s "http://localhost:8080/networks/$$net/received" -H "Authorization: Bearer admin-token" \
			| python3 -c "import sys,json; d=json.load(sys.stdin); print(len(d if isinstance(d,list) else d.get('events',d.get('received',d))))"); \
		echo "  $$net delivered: $$n"; \
	done

scheduled-report:  ## scheduled sends + their current (latest-wins) lifecycle state
	@docker compose exec -T postgres psql -U attribution -d attribution -P pager=off \
		-c "SELECT conversion_type, count(*) FROM scheduled_conversions GROUP BY conversion_type;" \
		-c "SELECT coalesce(latest.state, 'pending') AS current_state, count(*) \
		     FROM scheduled_conversions sc \
		     LEFT JOIN LATERAL ( \
		       SELECT state FROM scheduled_send_events se \
		       WHERE se.source_event_id = sc.source_event_id AND se.conversion_type = sc.conversion_type \
		       ORDER BY se.id DESC LIMIT 1 \
		     ) latest ON true GROUP BY current_state ORDER BY count DESC;"

db-reset: db-down db-up  ## wipe volumes and bring Postgres back up clean
	@echo "waiting for postgres..."
	@until docker compose exec -T postgres pg_isready -U attribution -d attribution >/dev/null 2>&1; do sleep 1; done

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

up:  ## build + start the whole stack (all profiles)
	docker compose --profile full up --build -d

down:  ## stop the stack
	docker compose down

# --- reliability tests (reproducible harnesses under experiments/) -----------
# each one brings up only the slice it needs, runs, and prints a PASS/FAIL verdict.
# every knob is an env override, e.g. make stress-ingest SWEEP="8 4 2" PER_CORE=15000

stress-ingest:  ## saturate ingest via the blast container (single-core api ceiling) + broker-restart durability
	bash experiments/ingest_saturation.sh

stress-matcher:  ## crash-safety: SIGKILL the matcher mid-drain, assert the verdicts are byte-identical
	bash experiments/matcher_crash.sh

stress-torture:  ## full-stack chaos: load storm + kill brokers/workers, assert exactly-once. PROFILE=warmup|mean|cruel
	bash experiments/torture.sh $(PROFILE)
