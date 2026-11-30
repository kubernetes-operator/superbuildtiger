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
	$(PYTHON) -m superbuildtiger.cli serve --port 8765 --db out/superbuildtiger-dev.sqlite3 --users-file var/auth/users.json --assets-dir var/assets --bundles-dir out/bundles

# Builder — INTERNET-connected build host only (ADR 0007). Example: make build-assets RELEASE=v2.31.0 OS="ubuntu-24.04 el9"
.PHONY: build-assets assets-list serve-builder
build-assets:
	$(PYTHON) -m superbuildtiger.cli builder build $(if $(RELEASE),--release $(RELEASE),) --arch $(or $(ARCH),amd64) $(if $(KUBE),--kube-version $(KUBE),) $(foreach o,$(or $(OS),ubuntu-24.04),--os $(o)) --assets-dir var/assets
serve-builder:
	$(PYTHON) -m superbuildtiger.cli serve --port 8765 --db out/superbuildtiger-dev.sqlite3 --users-file var/auth/users.json --assets-dir var/assets --bundles-dir out/bundles --builder
assets-list:
	$(PYTHON) -m superbuildtiger.cli assets list --assets-dir var/assets

# Optional browser E2E. Needs an existing Node `playwright` package + Chromium (nothing is downloaded).
# Usage: make e2e NODE_PATH=/path/to/node_modules   (throwaway account with random password, removed afterwards)
.PHONY: e2e
e2e:
	NODE_PATH=$(NODE_PATH) bash scripts/run_e2e.sh
