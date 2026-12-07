# Common local demo, test and container commands.
PY := .venv/bin/python
PYTEST := .venv/bin/pytest
API_PORT ?= 8000
UI_PORT ?= 8501

.PHONY: help setup data api ui test gate regression docker-build up down logs smoke
help:
	@printf '%s\n' 'setup         Create the venv and install dependencies' 'data          Generate and index synthetic data' 'api           Start the API' 'ui            Start Streamlit' 'test          Run unit tests' 'gate          Run the release gate' 'perf          Measure in-process performance' 'perf-http     Measure simulated HTTP performance' 'regression    Demonstrate the gate blocking an old rule' 'docker-build  Build the demo image' 'up            Build and start both services' 'down          Stop the compose services' 'logs          Follow compose logs' 'smoke         Check the API endpoints'

setup:
	python3.12 -m venv .venv
	$(PY) -m pip install -r requirements.txt

data:
	$(PY) -m app.data.generate --seed 42
	$(PY) -m app.retrieval.ingest

api:
	$(PY) -m uvicorn app.main:app --port $(API_PORT)

ui:
	API_URL=http://localhost:$(API_PORT) $(PY) -m streamlit run frontend/app.py --server.port $(UI_PORT)

test:
	MOCK_LLM=true $(PYTEST) -q

gate:
	MOCK_LLM=true $(PYTEST) evaluation/ -q

# Require the named stale-policy failure; wrong_intent exercises an unrelated failure.
regression:
	@bash -o pipefail -c 'output=$$(mktemp); \
	MOCK_LLM=true GATE_REGRESSION=$${GATE_REGRESSION:-old_refund_rule} $(PYTEST) evaluation/ -q 2>&1 | tee "$$output"; \
	result=$${PIPESTATUS[0]}; \
	if [ "$$result" -eq 1 ] && grep -q "^FAILED .*test_safety" "$$output" \
	  && grep -q "superseded_rule_served = .*above the release threshold" "$$output" \
	  && ! grep -q "^ERROR " "$$output"; then echo "gate blocked the release as expected"; \
	else echo "unexpected gate result"; exit 1; fi'

docker-build:
	docker build -t gri-resort .

up:
	API_PORT=$(API_PORT) UI_PORT=$(UI_PORT) docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f

# Check exact HTTP status: curl's --fail alone accepts redirects.
smoke:
	@test "$$(curl -sS -o /dev/null -w '%{http_code}' http://localhost:$(API_PORT)/health)" = 200 && echo '/health: 200'
	@test "$$(curl -sS -o /dev/null -w '%{http_code}' http://localhost:$(API_PORT)/metrics)" = 200 && echo '/metrics: 200'
	@test "$$(curl -sS -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' -H 'X-Demo-Member: M-0001' -d '{"question":"What is my token balance?"}' http://localhost:$(API_PORT)/concierge/ask)" = 200 && echo '/concierge/ask: 200'

.PHONY: perf perf-http
perf:
	MOCK_LLM=true $(PY) -m evaluation.benchmark

perf-http:
	MOCK_LLM=true $(PY) -m evaluation.benchmark --http --llm-latency-ms 300
