# Trunk-based repo: diffing against main is always empty, so mutate what the last commit and the work tree change.
BASE ?= HEAD~1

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

# Deploy to a Docker host over SSH, building the image here: the host only loads and runs it.
# The host never needs the repository; its .env (secrets) is created once by hand in DEPLOY_DIR.
-include local.mk
DEPLOY_DIR ?= /opt/instagram-rss
DEPLOY_PLATFORM ?= linux/arm64
IMAGE ?= ghcr.io/skynewz/instagram-rss:latest
COMPOSE_FILES := -f compose.yml -f compose.tailscale.yml
.PHONY: deploy deploy-compose
deploy-compose:
	@TS_AUTHKEY=unused docker compose $(COMPOSE_FILES) config --no-interpolate --no-path-resolution \
		| yq 'del(.services.app.build) | del(.name) | .services.app.labels["com.centurylinklabs.watchtower.enable"] = "false"'
deploy:
	@test -n "$(DEPLOY_HOST)" || { echo "set DEPLOY_HOST (e.g. in local.mk)"; exit 1; }
	docker buildx build --platform $(DEPLOY_PLATFORM) -t $(IMAGE) --load .
	docker save $(IMAGE) | gzip -1 | ssh $(DEPLOY_HOST) 'gunzip | sudo docker load'
	mkdir -p reports && $(MAKE) -s deploy-compose > reports/deploy-compose.yaml
	ssh $(DEPLOY_HOST) 'sudo mkdir -p $(DEPLOY_DIR) && sudo tee $(DEPLOY_DIR)/docker-compose.yaml.new >/dev/null && sudo mv $(DEPLOY_DIR)/docker-compose.yaml.new $(DEPLOY_DIR)/docker-compose.yaml' < reports/deploy-compose.yaml
	ssh $(DEPLOY_HOST) 'cd $(DEPLOY_DIR) && sudo docker compose up -d && sudo docker image prune -f >/dev/null'
