.PHONY: setup-dev run test test-scripts test-online test-all lint format dist deb deb-check workflow-lint install uninstall purge man docs tags clean help

ARCH := $(shell uname -m)
DIST_PYZ := dist/dcagent-$(ARCH).pyz
DEB_ARCH := $(shell echo "$(ARCH)" | sed -e 's/^x86_64$$/amd64/' -e 's/^aarch64$$/arm64/')
VERSION := $(shell git describe --tags --abbrev=0 2>/dev/null | sed 's/^v//')
ifeq ($(VERSION),)
VERSION := 0.0.0
endif

ACTIONLINT_VERSION := 1.7.12
ACTIONLINT_ARCH := $(shell echo "$(ARCH)" | sed -e 's/^x86_64$$/amd64/' -e 's/^aarch64$$/arm64/')
ACTIONLINT_BIN := build/actionlint
ZIZMOR_VERSION := 1.33.1

# Help
help:
	@echo "dcagent - Makefile targets"
	@echo ""
	@echo "  setup-dev        - Install uv (if needed) and all project/dev dependencies"
	@echo "  run              - Start the agent"
	@echo "  check            - Run pre-commit checks, auto-format, linting, unit tests"
	@echo "  format           - Auto-format code (ruff/Black)"
	@echo "  test-online      - Run online integration tests (reset account using 'make clean')"
	@echo "  test             - Run offline/static as well as online tests"
	@echo "  dist             - Build release binary (dist/dcagent-<arch>.pyz)"
	@echo "  deb              - Build Debian/Ubuntu package (dist/dcagent_<ver>_<arch>.deb)"
	@echo "  deb-check        - Build and validate the deb (lintian + clean-container install)"
	@echo "  workflow-lint    - Lint GitHub Actions workflows (actionlint + zizmor)"
	@echo "  install          - Install as a system service (builds dist if needed)"
	@echo "  uninstall        - Remove a previously installed dcagent service (keeps account data)"
	@echo "  purge            - Uninstall and delete /var/lib/dcagent account data"
	@echo "  man              - Regenerate man/dcagent.1 from the CLI parser"
	@echo "  docs             - Regenerate docs/deltachat-rpc-api.md from installed binary"
	@echo "  tags             - Generate ctags for src/ (ctags)"
	@echo "  clean            - Clean build artifacts"
	@echo "  help             - Show this help message"

# Install uv if needed, then install the project and all dev dependencies
setup-dev:
	@if ! command -v uv >/dev/null 2>&1; then \
		echo "uv not found — installing it..."; \
		curl -LsSf https://astral.sh/uv/install.sh | sh; \
	fi
	@export PATH="$$HOME/.local/bin:$$HOME/.cargo/bin:$$PATH"; \
	command -v uv >/dev/null 2>&1 || { echo "error: uv is not on PATH"; exit 1; }; \
	uv sync; \
	uv run ruff --version; \
	uv run pre-commit --version; \
	uv run pytest --version

# Run the agent
run:
	uv run dcagent serve

# Syntax check all scripts
test-scripts:
	bash -n examples/systemd/setup.sh
	test -d examples/actions
	test -d examples/root-actions
	grep -q 'SCRIPTDIR/\.\./actions' examples/systemd/setup.sh
	grep -q 'SCRIPTDIR/\.\./root-actions' examples/systemd/setup.sh
	! grep -q 'SCRIPTDIR/\.\./examples/' examples/systemd/setup.sh
	python3 scripts/check-alert-script examples/actions
	grep -q '@BINDIR@' examples/systemd/dcagent.service.in
	sed 's|@BINDIR@|/usr/local|g' examples/systemd/dcagent.service.in | grep -q 'ExecStart=/usr/local/bin/dcagent serve'
	sed 's|@BINDIR@|/usr|g' examples/systemd/dcagent.service.in | grep -q 'ExecStart=/usr/bin/dcagent serve'

# Run offline checks: Python lint/format, unit tests, file hygiene
check: test-scripts
	uv run ruff check
	uv run ruff format --check
	uv run pytest
	uv run pre-commit run --all-files

# Run integration tests against a live chatmail server (runs unit tests first)
test-online:
	pgrep dcagent && (echo "WARNING: dcagent instances running in background" && false) || true
	timeout 300 run-parts tests/integration

# Run all tests
test: check test-online

# Auto-fix lint and format code
format:
	uv run ruff check --fix
	uv run ruff format

# Build release binary for the current architecture, using the dependency
# versions pinned in uv.lock. Shiv's own pip resolution would otherwise pull
# incompatible latest releases (e.g. deltachat2 2.x).
dist:
	mkdir -p dist
	rm -rf dist/deps
	uv export --no-hashes --no-dev --no-emit-project -o dist/requirements.txt
	uv pip install --python "$$(uv run --quiet python -c 'import sys; print(sys.executable)')" --target dist/deps -r dist/requirements.txt
	uv run --quiet shiv --site-packages dist/deps -c dcagent -o $(DIST_PYZ) . --no-deps
	@echo
	@echo "Test generated binary:"
	$(DIST_PYZ) -v
	@echo
	@echo "Built done: $(DIST_PYZ)"

$(DIST_PYZ):
	$(MAKE) dist

# Build Debian/Ubuntu package from the release pyz
deb: $(DIST_PYZ)
	scripts/build-deb.sh $(DIST_PYZ) $(DEB_ARCH) $(VERSION)

# Build and validate the deb: lintian + install in clean containers
deb-check: deb
	command -v lintian >/dev/null 2>&1 || { sudo apt-get update && sudo apt-get install -y lintian; }
	lintian dist/*.deb
	for image in debian:trixie ubuntu:24.04; do \
		echo "== $$image =="; \
		docker run --rm -v "$$PWD/dist:/dist" "$$image" bash -c "apt-get update && apt-get install -y /dist/*.deb && dcagent --version"; \
	done

# Install as a system service
install: $(DIST_PYZ)
	@echo "Install as systemd service. Needs sudo. Will ask to confirm."
	sudo examples/systemd/setup.sh --pyz $(DIST_PYZ)

# Remove a previously installed dcagent service (keeps the account database)
uninstall:
	@echo "Uninstall systemd service. Needs sudo. Will ask to confirm."
	@echo "Account data in /var/lib/dcagent is kept; use 'make purge' to delete it."
	sudo examples/systemd/setup.sh --uninstall

# Uninstall and delete the Delta Chat account database
purge:
	@echo "Uninstall systemd service and delete /var/lib/dcagent. Needs sudo. Will ask to confirm."
	sudo examples/systemd/setup.sh --uninstall --purge-home

# Regenerate the man page from the CLI parser
man:
	uv run --with argparse-manpage argparse-manpage \
		--module dcagent.bot --function _build_parser \
		--project-name dcagent --prog dcagent \
		--version $(VERSION) \
		--description "Delta Chat monitoring bot" \
		--author "codesam" --url "https://github.com/codesam88/dcagent" \
		--format pretty --manual-title "User Commands" \
		--include man/dcagent.1.inc \
		--output man/dcagent.1

# Regenerate API reference docs
docs:
	uv run python scripts/gen_rpc_ref.py

# Generate ctags for src/ and tests/
tags:
	ctags -R src/ tests/

$(ACTIONLINT_BIN):
	mkdir -p build
	curl -fsSL -o build/actionlint.tar.gz \
		"https://github.com/rhysd/actionlint/releases/download/v$(ACTIONLINT_VERSION)/actionlint_$(ACTIONLINT_VERSION)_linux_$(ACTIONLINT_ARCH).tar.gz"
	tar -xzf build/actionlint.tar.gz -C build actionlint
	rm -f build/actionlint.tar.gz

# Lint GitHub Actions workflows (actionlint + zizmor)
workflow-lint: $(ACTIONLINT_BIN)
	$(ACTIONLINT_BIN) -color
	uvx --from zizmor==$(ZIZMOR_VERSION) zizmor --min-severity low .github/workflows

# Clean build artifacts
clean:
	rm -rf .ruff_cache/
	rm -rf .pytest_cache/
	find . -type d -name "__pycache__" -delete 2>/dev/null || true
	find . -name "*.pyc" -delete 2>/dev/null || true
	rm -rf tests/integration/out/
	rm -rf dist/
	rm -rf build/
