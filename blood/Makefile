BLOOD ?= blood
BIN := target/prover
SOURCES := $(wildcard *.blood)
PREFIX ?= $(HOME)/.local
BUNDLE := lean-prover-blood-$(shell uname -s)-$(shell uname -m)

.PHONY: all check test sdk-test client-test compat-test mathlib-test lean-test live-test dist install verify-19
all: $(BIN)

$(BIN): $(SOURCES)
	mkdir -p target
	$(BLOOD) build --release -o $@

check:
	$(BLOOD) check --all-errors
	$(BLOOD) lint
	$(BLOOD) test --release

test: check $(BIN)
	python3 tests/cli_test.py -v
	./$(BIN) connect mcp --offline --test

sdk-test:
	BLOOD="$(BLOOD)" python3 tests/sdk_test.py

client-test: $(BIN)
	node tests/node_client.mjs

compat-test: $(BIN)
	python3 tests/compatibility.py

mathlib-test: $(BIN)
	"$${PROVER_REFERENCE_PYTHON:-python3}" tests/mathlib_compat.py

lean-test: $(BIN)
	./tests/lean_smoke.sh

live-test: $(BIN)
	python3 tests/live_transport.py

dist: $(BIN)
	BLOOD="$(BLOOD)" ./bundle.sh

install: dist
	@set -eu; stage=$$(mktemp -d); trap 'rm -rf -- "$$stage"' EXIT; \
	tar -xzf "target/$(BUNDLE).tar.gz" -C "$$stage"; \
	./$(BIN) update --offline --from "$$stage/$(BUNDLE)" --install --prefix "$(DESTDIR)$(PREFIX)"

verify-19: dist
	BLOOD="$(BLOOD)" python3 tests/verify_port.py
