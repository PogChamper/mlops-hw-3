SHELL := bash
COMPOSE := docker compose
RUN := uv run --frozen python -m
CONFIG ?= baseline
SPLIT ?= eval
CONCURRENCY ?= 1
REQUESTS ?= 10
WARMUP ?= 3

.PHONY: up health seed test eval load switch demo trace down clean

# First run: random tokens and DB password; LLM_API_KEY stays empty until you set it.
# sed -i.bak works with both GNU and BSD (macOS) sed.
.env:
	cp .env.example .env
	for v in TOKEN_ALICE TOKEN_ANTON TOKEN_OLGA TOKEN_BORIS ADMIN_TOKEN POSTGRES_PASSWORD; do \
		sed -i.bak "s|^$$v=$$|$$v=$$(openssl rand -hex 16)|" .env; done
	rm -f .env.bak
	chmod 600 .env

up: .env
	sed -i.bak "s|^AGENT_CONFIG=.*|AGENT_CONFIG=$(CONFIG)|" .env && rm -f .env.bak
	$(COMPOSE) up -d --build --wait

health:
	$(RUN) scripts.health

seed:
	$(RUN) scripts.seed

test:
	$(COMPOSE) --profile test up -d --build --wait llm-sim app-sim
	uv run --frozen pytest -q

eval: switch
	$(RUN) scripts.eval --config $(CONFIG) --split $(SPLIT)

load: switch
	$(RUN) scripts.load --config $(CONFIG) --concurrency $(CONCURRENCY) --requests $(REQUESTS) --warmup $(WARMUP)

# Restart only the agent with another config; dialogs and indexes stay in the volumes.
switch:
	sed -i.bak "s|^AGENT_CONFIG=.*|AGENT_CONFIG=$(CONFIG)|" .env && rm -f .env.bak
	$(COMPOSE) up -d --wait --no-deps --force-recreate app

demo:
	set -o pipefail; bash scripts/demo.sh 2>&1 | tee results/demo.log

trace:
	$(RUN) scripts.trace $(ARGS)

down:
	$(COMPOSE) --profile test down

clean:
	$(COMPOSE) --profile test down -v --remove-orphans
