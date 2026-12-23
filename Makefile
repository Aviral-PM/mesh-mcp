PYTHON ?= python3
RUFF ?= ruff
MYPY ?= mypy
.PHONY: build lint typecheck test eval check
build:
	$(PYTHON) -X pycache_prefix=.mesh/cache -m compileall -q mesh tests
lint:
	$(RUFF) check mesh tests
	$(RUFF) format --check mesh tests
typecheck:
	$(MYPY) mesh tests
test:
	$(PYTHON) -B -m unittest discover -s tests -v
eval:
	$(PYTHON) -B -m mesh.evaluate
check: build lint typecheck test eval
