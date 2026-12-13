# Trunk-based repo: diffing against main is always empty, so mutate what the last commit and the work tree change.
BASE := HEAD~1

# >>> bootstrap (managed block: rerun /bootstrap to update)
MUTATION_THRESHOLD ?= 60
BASE ?= main
.PHONY: fmt check test build mutate mutate-full verify
fmt:
	uv run ruff format
check:
	uv run ruff format --check
	uv run ruff check
	uv run ty check
test:
	uv run pytest --ignore=mutants
build:
	@if grep -q '^\[build-system\]' pyproject.toml; then uv build -q; else uv sync --locked; fi
mutate:
	THRESHOLD=$(MUTATION_THRESHOLD) BASE=$(BASE) scripts/mutate.sh diff
mutate-full:
	THRESHOLD=$(MUTATION_THRESHOLD) scripts/mutate.sh full
verify: check test mutate build
# <<< bootstrap
