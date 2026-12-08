# Cobro Inmediato for WooCommerce: one entry point for every dev task.
# Needs GNU Make, Docker, uv, Node.js 22+, PHP 8.2+ and Composer (gitleaks for scan-secrets).
# The AWS targets use the credentials and the region of your shell (AWS_PROFILE, AWS_REGION).
# Run `make help` for the list of targets.

SHELL := bash
.SHELLFLAGS := -euo pipefail -c
.DEFAULT_GOAL := help

PLUGIN_SLUG := cobro-inmediato
PLUGIN_DIR  := plugin/$(PLUGIN_SLUG)
BUILD_DIR   := build
COMPOSE     := docker compose -f docker/compose.yml

.PHONY: help
help: ## List the available targets
	@grep -hE '^[a-zA-Z0-9_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "} {printf "  %-16s %s\n", $$1, $$2}'

# --- Setup -------------------------------------------------------------------

.PHONY: setup setup-backend setup-infra setup-plugin setup-e2e
setup: setup-backend setup-infra setup-plugin setup-e2e ## Install every dependency from the lock files

setup-backend: ## Install the backend's Python dependencies
	cd backend && uv sync --locked

setup-infra: ## Install the CDK app's Python dependencies and the pinned CDK CLI
	cd infra && uv sync --locked && npm ci --no-audit --no-fund

setup-plugin: ## Install the plugin's Composer dependencies
	cd $(PLUGIN_DIR) && composer install --no-interaction --no-progress

setup-e2e: ## Install Playwright and its Chromium for the browser tests
	cd e2e && npm ci --no-audit --no-fund && npx playwright install $(if $(CI),--with-deps) chromium

# --- Local store (Docker) ----------------------------------------------------

.PHONY: up down reset wp restart-backend onboarding-code connect-store smoke simulate-payment real-mode fake-mode
up: ## Start the local store at http://localhost:8080 (prints the admin login the first time)
	$(COMPOSE) up --detach --wait --build
	$(COMPOSE) run --rm wpcli
	bash docker/connect-store.sh

down: ## Stop the local store and keep its data
	$(COMPOSE) --profile tools down --remove-orphans

reset: ## Stop the local store and delete its data; the next `make up` starts from scratch
	$(COMPOSE) --profile tools down --remove-orphans --volumes

wp: ## Run WP-CLI in the local store, e.g. make wp CMD="plugin list"
	$(COMPOSE) --progress quiet run --rm wpcli wp $(CMD)

restart-backend: ## Restart the local backend to pick up edited Python code
	$(COMPOSE) restart backend

onboarding-code: ## Issue an onboarding code in the local backend (STORE=st_... to reconnect a store)
	$(COMPOSE) exec -T backend python scripts/issue_onboarding_code.py $(if $(STORE),--store-id $(STORE))

connect-store: ## Connect the local store to the local backend, if it is not (fake Pey only)
	bash docker/connect-store.sh

smoke: ## Check that the running local store and backend are set up as expected
	bash docker/smoke.sh

simulate-payment: ## Pay a local order at the fake Pey: ORDER=123 [AMOUNT=1.00] [WEBHOOKS=2] [STORE=st_...]
	@test -n "$(ORDER)" || { echo "Which order? make simulate-payment ORDER=<order number>" >&2; exit 2; }
	$(COMPOSE) exec -T backend python -m local_adapter.simulate_payment --order "$(ORDER)" \
		$(if $(AMOUNT),--amount "$(AMOUNT)") $(if $(WEBHOOKS),--webhooks "$(WEBHOOKS)") $(if $(STORE),--store "$(STORE)")

real-mode: ## Point the local backend at the real Pey API: charges take real money
	bash docker/pey-mode.sh live

fake-mode: ## Point the local backend back at the fake Pey
	bash docker/pey-mode.sh fake

# --- Demo store on a server of your own (docs/deployment.md) -------------------

.PHONY: own-server-store
own-server-store: ## Start or update the demo store on a server whose proxy already ends HTTPS (SITE_URL=https://... the first time)
	$(if $(SITE_URL),COBRO_SITE_URL="$(SITE_URL)") bash docker/own-server/store.sh up

# --- Lint and static analysis ------------------------------------------------

.PHONY: lint lint-backend lint-infra lint-plugin lint-docker lint-e2e fmt
lint: lint-backend lint-infra lint-plugin lint-docker lint-e2e ## Run every linter and type checker

lint-backend: ## Ruff and mypy --strict on the backend
	cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy

lint-infra: ## Ruff and mypy --strict on the CDK app
	cd infra && uv run ruff check . && uv run ruff format --check . && uv run mypy

lint-plugin: ## PHP syntax lint, WordPress Coding Standards and PHPStan on the plugin
	cd $(PLUGIN_DIR) && composer validate --strict && composer lint && composer phpcs && composer phpstan

lint-docker: ## Validate the Compose files and shellcheck the scripts of the local and the demo store
	$(COMPOSE) config --quiet
	COBRO_DB_PASSWORD=x COBRO_SITE_URL=https://store.example COBRO_RELEASE_DIR=/release docker compose -f infra/demo_store/compose.yml config --quiet
	COBRO_DB_PASSWORD=x COBRO_SITE_URL=https://store.example COBRO_RELEASE_DIR=/release COBRO_PROXY_NETWORK=shared-host COBRO_PROXY_ALIAS=cobro-store \
		docker compose -f infra/demo_store/compose.yml -f docker/own-server/compose.yml config --quiet
	docker run --rm -v "$(CURDIR)/docker:/mnt:ro" -v "$(CURDIR)/infra/demo_store:/demo:ro" \
		-v "$(CURDIR)/infra/rehearsal:/rehearsal:ro" koalaman/shellcheck:v0.11.0 \
		/mnt/smoke.sh /mnt/connect-store.sh /mnt/pey-mode.sh /mnt/wordpress/bootstrap.sh /mnt/own-server/store.sh \
		/demo/provision.sh /demo/cobro-store /rehearsal/inside.sh \
		/rehearsal/shims/aws /rehearsal/shims/systemctl /rehearsal/shims/swapon /rehearsal/shims/mkswap

lint-e2e: ## Type-check the browser tests
	cd e2e && npx tsc --noEmit

fmt: ## Auto-format Python (ruff) and PHP (phpcbf)
	cd backend && uv run ruff check --fix . && uv run ruff format .
	cd infra && uv run ruff check --fix . && uv run ruff format .
	cd $(PLUGIN_DIR) && composer phpcbf

# --- Tests -------------------------------------------------------------------

.PHONY: test test-backend test-infra test-plugin e2e rehearse-demo-store pey-spec-diff
test: test-backend test-infra test-plugin ## Run every unit test suite

test-backend: ## Backend unit tests
	cd backend && uv run pytest

test-infra: ## CDK synthesis tests
	cd infra && uv run pytest

test-plugin: ## Plugin unit tests (PHPUnit, no WordPress needed)
	cd $(PLUGIN_DIR) && composer test

e2e: ## Browser tests (Playwright) against the running local store; SLOW=1 adds the expiry test
	cd e2e && $(if $(SLOW),E2E_SLOW=1) npx playwright test

REHEARSAL_DIR := $(BUILD_DIR)/demo-store-rehearsal

rehearse-demo-store: ## Run the demo store's provisioning in an Amazon Linux container (Docker in Docker, no AWS)
	rm -rf $(REHEARSAL_DIR)
	cd infra && uv run python rehearsal/render.py ../$(REHEARSAL_DIR)
	docker run --rm --privileged -v "$(CURDIR)/$(REHEARSAL_DIR):/rehearsal:ro" -v /var/lib/docker \
		amazonlinux:2023 bash /rehearsal/inside.sh

PEY_SPEC_URL      := https://docs.pey.mx/openapi.json
PEY_SPEC_SNAPSHOT := backend/tests/contract/pey-openapi.json

pey-spec-diff: ## Compare Pey's published OpenAPI document with the snapshot the contract tests use
	@curl -fsSL --max-time 60 $(PEY_SPEC_URL) | diff -u $(PEY_SPEC_SNAPSHOT) - && echo "The snapshot matches $(PEY_SPEC_URL)."

# --- AWS ---------------------------------------------------------------------

# CDK_ARGS goes to the CDK as it is: CDK_ARGS="-c demoStore=false", CDK_ARGS="--profile pey".
# STACKS names the stacks to deploy or delete; all of them by default.
DEPLOY_OUTPUTS := cdk.out/outputs.json

.PHONY: cdk-bootstrap deploy destroy
cdk-bootstrap: ## Prepare an AWS account and region for the CDK (once for each)
	cd infra && npx cdk bootstrap $(CDK_ARGS)

deploy: ## Deploy the backend and the demo store to AWS, then print what to do next (STACKS=, CDK_ARGS=)
	cd infra && npx cdk deploy $(or $(STACKS),--all) --outputs-file $(DEPLOY_OUTPUTS) $(CDK_ARGS)
	cd infra && uv run python next_steps.py $(DEPLOY_OUTPUTS)

destroy: ## Delete the stacks from AWS; the backend's table and key stay (docs/deployment.md)
	cd infra && npx cdk destroy $(or $(STACKS),--all) $(CDK_ARGS)

# --- Security ----------------------------------------------------------------

.PHONY: scan-secrets
scan-secrets: ## Scan the whole git history for committed secrets (needs gitleaks)
	gitleaks git --redact --no-banner .

# --- Translations ------------------------------------------------------------

# WP-CLI's i18n commands, from the image the local store's WP-CLI uses. They need no WordPress.
WP_I18N := docker run --rm --user "$$(id -u):$$(id -g)" -e HOME=/tmp -v "$(CURDIR)/$(PLUGIN_DIR):/app" -w /app --entrypoint wp wordpress:cli-3.0-php8.3 i18n
POT     := languages/$(PLUGIN_SLUG).pot

.PHONY: i18n
i18n: ## Update the plugin's translation template and .po files from the code, and compile them
	$(WP_I18N) make-pot . $(POT) --domain=$(PLUGIN_SLUG) --exclude=tests,vendor,assets/lib --no-location \
		--headers='{"Report-Msgid-Bugs-To":"https://github.com/DEV1-Softworks/woocommerce-immediate-payment/issues","Last-Translator":"","Language-Team":""}'
	$(WP_I18N) update-po $(POT)
	$(WP_I18N) make-mo languages

# --- Build -------------------------------------------------------------------

.PHONY: synth plugin-dist clean
synth: ## Synthesize the CloudFormation templates for every stack (bundles Lambdas in Docker)
	cd infra && npx cdk synth --quiet $(CDK_ARGS)

plugin-dist: ## Build the installable plugin into build/cobro-inmediato
	rm -rf $(BUILD_DIR)/$(PLUGIN_SLUG)
	mkdir -p $(BUILD_DIR)
	tar -C plugin --exclude-from=$(PLUGIN_DIR)/.distignore -cf - $(PLUGIN_SLUG) | tar -C $(BUILD_DIR) -xf -

clean: ## Remove build output and tool caches
	rm -rf $(BUILD_DIR) infra/cdk.out
	find . -type d \( -name .mypy_cache -o -name .ruff_cache -o -name .pytest_cache -o -name __pycache__ \) -not -path '*/node_modules/*' -not -path '*/.venv/*' -prune -exec rm -rf {} +
