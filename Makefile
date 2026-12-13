.PHONY: up down logs migrate seed test lint fmt eval eval-targets eval-nummern eval-voice eval-record readme-assets readme-check backup lock lock-sanitiser

up:       ## Container starten
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f api

migrate:  ## Schema auf den neuesten Stand, as the owner of the schema (docs/13 §3)
	bash scripts/migrate.sh upgrade head

seed:     ## Testdaten für den Pilotbetrieb
	docker compose exec api python -m scripts.seed

test:     ## The whole checkout and ENV=test, as CI runs it: repository checks read .github, .claude and README
	docker compose run --rm -e ENV=test -v "$(CURDIR):/app" api pytest -q -p no:cacheprovider

lint:
	docker compose exec api ruff check api scripts evals printbridge sim db deploy/sanitiser
	docker compose exec api mypy

fmt:
	docker compose exec api ruff format api scripts evals printbridge sim db deploy/sanitiser

# The runner works in the api container, which sees neither .git nor .github/: the run is
# recorded here on the host, after it (docs/08 §4). Best effort: a failed record
# prints a warning, and the target exits with the eval's own code. The runner keeps
# the run in the table eval_runs itself, with the commit passed from here (docs/08 §3);
# the container runs the checkout as it is, so changes not committed mark it -dirty.
PYTHON ?= python3
define eval_and_record
	@start=$$(date +%s); \
	sha=$$(git rev-parse HEAD 2>/dev/null); \
	[ -z "$$sha" ] || [ -z "$$(git status --porcelain 2>/dev/null)" ] || sha="$$sha-dirty"; \
	docker compose exec api python -m evals.runner $(1) --git-sha "$$sha" $(if $(TAGS),--tags $(TAGS),) $(if $(MODEL),--model $(MODEL),); \
	code=$$?; \
	$(PYTHON) scripts/readme_assets.py auto-record --suite $(2) --since $$start \
		|| echo "warning: the eval run was not recorded (docs/08 §4)" >&2; \
	exit $$code
endef

eval:     ## Eval-Suite, optional TAGS=menu,noise; a full real-model run records itself on a branch
	$(call eval_and_record,,cases)

eval-targets: ## Target cases, level 3-5 and delivery, not in CI, red allowed (docs/08 §1)
	$(call eval_and_record,--cases evals/targets,targets)

eval-nummern: ## Nummernerkennung, ohne DB und ohne Modell
	python -m evals.number_eval

# The service voice's image with its engines and model files, on the graphics
# card, against the stack's database (`make up` first); the report goes to
# evals/reports/voice. As the host user, so it can write there.
eval-voice: ## Audio evals: the cases spoken and heard (T-10.7, docs/08 §8), optional MODEL=, LIMIT=, VOICE=
	docker compose --profile voice run --rm --no-deps --user "$$(id -u):$$(id -g)" -e HOME=/tmp \
		-v "$(CURDIR):/app" -w /app voice python -m evals.voice --run-dir evals/reports/voice \
		$(if $(MODEL),--model $(MODEL),) $(if $(LIMIT),--limit $(LIMIT),) $(if $(VOICE),--voice $(VOICE),)

eval-record: ## Record an eval report by hand and redraw (SUITE=targets, REPORT=<file>); make eval does it on its own
	$(PYTHON) scripts/readme_assets.py add $(REPORT) $(if $(SUITE),--suite $(SUITE),)

readme-assets: ## Redraw the README images in .github/assets/ (docs/15 §Assets and design)
	$(PYTHON) scripts/readme_assets.py render

readme-check: ## README links, anchors, image safety and size, blocked terms; then images up to date with their data
	$(PYTHON) scripts/readme_check.py
	$(PYTHON) scripts/readme_assets.py render --check

backup:
	bash scripts/backup.sh

# Rebuilds api/requirements.txt (exact versions with hashes) from api/requirements.in,
# in the base image of api/Dockerfile: the pins are for Linux and Python 3.12.
# Existing pins stay; ARGS="--upgrade-package jinja2" moves one, ARGS=--upgrade all.
LOCK_DIR ?= api
lock:     ## Lock file from api/requirements.in, optional ARGS=--upgrade
	MSYS_NO_PATHCONV=1 docker run --rm --user "$$(id -u):$$(id -g)" -e HOME=/tmp \
		-v "$(CURDIR)/$(LOCK_DIR):/work" -w /work python:3.12-slim sh -c \
		"pip install --quiet --user --no-warn-script-location pip-tools==7.6.2 && python -m piptools compile --quiet --generate-hashes --strip-extras --output-file=requirements.txt $(ARGS) requirements.in"

lock-sanitiser:  ## Lock file of the upload sanitiser's image (deploy/sanitiser)
	$(MAKE) lock LOCK_DIR=deploy/sanitiser
