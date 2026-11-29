.PHONY: test plan validate
PYTHON ?= python3
export PYTHONPATH=src

test:
	$(PYTHON) -m unittest discover -s tests -v
validate:
	$(PYTHON) -m superbuildtiger.cli validate specs/examples/ha-airgap.json
plan:
	$(PYTHON) -m superbuildtiger.cli build-plan specs/examples/ha-airgap.json --output out/demo

.PHONY: check preview
check:
	bash scripts/check_environment.sh
preview:
	$(PYTHON) scripts/serve_mockup.py --port 8765

.PHONY: serve
serve:
	$(PYTHON) -m superbuildtiger.cli serve --port 8765 --db out/superbuildtiger-dev.sqlite3

# Optional browser E2E. Needs an existing Node `playwright` package + Chromium (nothing is downloaded).
# Usage: make e2e NODE_PATH=/path/to/node_modules
.PHONY: e2e
e2e:
	rm -f out/e2e.sqlite3*; mkdir -p out
	$(PYTHON) -m superbuildtiger.cli serve --port 8799 --db out/e2e.sqlite3 > out/e2e-server.log 2>&1 & echo $$! > out/e2e-server.pid; sleep 1.5; \
	NODE_PATH=$(NODE_PATH) node scripts/e2e_build_plan_ui.mjs http://127.0.0.1:8799 out/e2e; rc=$$?; kill `cat out/e2e-server.pid`; exit $$rc
