.DEFAULT_GOAL := help

.PHONY: help sync fmt fmt-check lint typecheck test up down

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

up:  ## build + start the stack
	docker compose up --build -d

down:  ## stop the stack
	docker compose down
