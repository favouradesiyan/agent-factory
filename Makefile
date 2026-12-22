TEST_COMPOSE = docker compose -p agent-factory-tests --profile test

.PHONY: dev test smoke down
dev:
	docker compose up --build --wait --wait-timeout 120

test:
	@set -e; trap '$(TEST_COMPOSE) down' EXIT; \
	$(TEST_COMPOSE) run --build --rm tests

smoke:
	docker compose exec -T api python scripts/smoke.py start
	@set -e; trap 'docker compose start worker' EXIT; \
	docker compose stop worker; \
	docker compose exec -T api python scripts/smoke.py reply
	docker compose exec -T api python scripts/smoke.py verify

down:
	docker compose down
.PHONY: project
project:
	docker compose exec -T api python scripts/project-smoke.py
