.PHONY: test typecheck lint compile validate compose check clean dist

PYTHON ?= python3
PYTEST_WORKERS ?= auto

test:
	@if $(PYTHON) -c "import xdist" 2>/dev/null; then \
		$(PYTHON) -m pytest -n $(PYTEST_WORKERS) --dist worksteal; \
	else \
		$(PYTHON) -m pytest; \
	fi
	./pyunifiwire/test.sh

typecheck:
	$(PYTHON) -m mypy --config-file mypy.ini
	(cd pyunifiwire && $(PYTHON) -m mypy .)

lint:
	ruff check .

compile:
	$(PYTHON) -m compileall -q src pyunifiwire/src

validate:
	./scripts/validate-repo.sh
	sh homeassistant/validate.sh

compose:
	command -v docker >/dev/null || { echo 'docker is required for compose validation' >&2; exit 1; }
	OSPREY_HOST=127.0.0.1 OSPREY_BIND=127.0.0.1 OSPREY_CAMERA_MAC=001122334455 OSPREY_IMAGE=ghcr.io/grayslawson/osprey:v0.0.0 docker compose -f compose.yaml config --quiet
	OSPREY_HOST=127.0.0.1 OSPREY_BIND=127.0.0.1 OSPREY_CAMERA_MAC=001122334455 OSPREY_IMAGE=ghcr.io/grayslawson/osprey:v0.0.0 docker compose -f compose.release.yaml config --quiet
	OSPREY_HOST=127.0.0.1 OSPREY_BIND=127.0.0.1 OSPREY_CAMERA_MAC=001122334455 OSPREY_IMAGE=ghcr.io/grayslawson/osprey:v0.0.0 docker compose -f compose.release-bridge.yaml config --quiet
	OSPREY_HOST=127.0.0.1 OSPREY_BIND=127.0.0.1 OSPREY_CAMERA_MAC=001122334455 OSPREY_IMAGE=ghcr.io/grayslawson/osprey:v0.0.0 docker compose -f compose.yaml -f compose.readonly.yaml config --quiet
	OSPREY_HOST=127.0.0.1 OSPREY_BIND=127.0.0.1 OSPREY_CAMERA_MAC=001122334455 OSPREY_IMAGE=ghcr.io/grayslawson/osprey:v0.0.0 docker compose -f compose.yaml -f compose.physical.yaml config --quiet

dist:
	$(PYTHON) -m build --outdir dist

check: lint typecheck test compile validate

clean:
	rm -rf .pytest_cache .mypy_cache src/osprey/__pycache__ tests/__pycache__ pyunifiwire/.pytest_cache pyunifiwire/src/unifiwire/__pycache__ pyunifiwire/tests/__pycache__
