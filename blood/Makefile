BLOOD ?= blood
BIN := target/prover
SOURCES := $(wildcard *.blood)
PREFIX ?= $(HOME)/.local
JOBS ?= 1
BUNDLE := lean-prover-blood-$(shell uname -s)-$(shell uname -m)

.PHONY: all check test verifier-test verifier-lean-test sdk-test client-build client-test compat-test mathlib-test lean-test live-test integration-test dist install verify-19
all: $(BIN)

$(BIN): $(SOURCES)
	mkdir -p target
	$(BLOOD) build --release -o $@

check:
	$(BLOOD) check --all-errors
	$(BLOOD) lint
	$(BLOOD) test --release

target/verifier-fixture/probe: tests/verifier.blood.in
	mkdir -p target/verifier-fixture
	cp $< target/verifier-fixture/main.blood
	cd target/verifier-fixture && $(BLOOD) build verifier_fixture.main --release -o probe

verifier-test: $(BIN) target/verifier-fixture/probe
	./target/verifier-fixture/probe --probe $(BIN)

verifier-lean-test: $(BIN) target/verifier-fixture/probe
	./target/verifier-fixture/probe --installed $(BIN)

.PHONY: provider-test tui-test
target/provider-fixture/probe: tests/providers.blood.in
	mkdir -p target/provider-fixture
	cp $< target/provider-fixture/main.blood
	cd target/provider-fixture && $(BLOOD) build provider_fixture.main --release -o probe

provider-test: $(BIN) target/provider-fixture/probe
	./target/provider-fixture/probe --probe $(BIN)

tui-test: $(BIN) target/provider-fixture/probe
	./target/provider-fixture/probe --terminal $(BIN)

test: check verifier-test provider-test tui-test
	python3 tests/cli_test.py -v
	./$(BIN) connect mcp --offline --test

sdk-test:
	BLOOD="$(BLOOD)" python3 tests/sdk_test.py

client-build:
	npm --offline --prefix ../clients/typescript run build

client-test: $(BIN) client-build
	node tests/node_client.mjs

compat-test: $(BIN)
	python3 tests/compatibility.py

mathlib-test: $(BIN)
	"$${PROVER_REFERENCE_PYTHON:-python3}" tests/mathlib_compat.py

lean-test: $(BIN)
	./tests/lean_smoke.sh

live-test: $(BIN)
	python3 tests/live_transport.py

# Actual Lean and curl, scripted OpenAI Chat, Responses and Anthropic replies.
# This never selects a user-configured provider or downloads a toolchain.
integration-test: $(BIN)
	./$(BIN) setup --offline
	python3 tests/live_transport.py --lean

dist: $(BIN)
	BLOOD="$(BLOOD)" ./bundle.sh

install: dist
	@set -eu; stage=$$(mktemp -d); trap 'rm -rf -- "$$stage"' EXIT; \
	tar -xzf "target/$(BUNDLE).tar.gz" -C "$$stage"; \
	./$(BIN) update --offline --from "$$stage/$(BUNDLE)" --install --prefix "$(DESTDIR)$(PREFIX)"

target/release-driver/probe: tests/release_driver.blood.in
	mkdir -p target/release-driver
	cp $< target/release-driver/main.blood
	cd target/release-driver && $(BLOOD) build release_driver.main --release -o probe

verify-19: client-build dist target/release-driver/probe
	VERIFY_COMPILER="$(BLOOD)" BLOOD="$(abspath target/release-driver/probe)" python3 tests/verify_port.py --jobs $(JOBS)
