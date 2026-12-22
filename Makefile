.PHONY: verify live test lint fmt fmt-check typecheck mdlint

verify: lint fmt-check typecheck test mdlint

# Tests run in WORKERS parallel processes (bounded on purpose: the machine may be shared). Every
# test gets a private tmp dir and HOME (tests/conftest.py), so workers share no state. The slowest
# tests are listed so growth stays visible.
WORKERS ?= 4

test:
	uv run pytest -n $(WORKERS) --durations=15

# The live suite talks to real forges with the maintainer's credentials. It is never run in CI
# and never by `verify`; see docs/live-testing.md. Tests skip when their variables are unset.
live:
	uv run pytest -m live tests/live -rs

lint:
	uv run ruff check .

fmt:
	uv run ruff format .

fmt-check:
	uv run ruff format --check .

typecheck:
	uv run pyright

mdlint:
	uv run pymarkdown --config .pymarkdown.json scan -r --respect-gitignore .
