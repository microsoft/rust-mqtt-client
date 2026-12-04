.PHONY: default
default:
	cargo build


.PHONY: clean
clean:
	rm -rf Cargo.lock target/ freestanding/Cargo.lock freestanding/target/


.PHONY: test
test:
	cargo test --lib
# TEMPORARY, remove with the feature. Lib-only: the strict integration tests reject what it allows.
	cargo test --lib --features __allow_omitted_auth_method
	cargo test --doc
	cargo test --doc --features websockets
# `--tests` rather than `--test '*'`: the glob counts as explicit target selection,
# so Cargo hard-errors on a target whose `required-features` are unmet (the live
# interop suites). Bulk selection skips those instead.
	set -eu; \
	for feature_set in '__integration' 'websockets,__integration'; do \
		cargo test --features "$$feature_set" --tests; \
	done


# Live tests against a real MQTT server. BROKER selects which broker implementation gets
# provisioned -- the suite itself is server-agnostic. Each broker directory exposes
# up.sh/down.sh, so a broker that isn't a container (AIO MQ needs a k3d cluster)
# plugs in the same way.
# Deliberately not part of `test`: these need a server running.
BROKER ?= mosquitto
# Extra cargo features for the interop suite, e.g. __allow_omitted_auth_method for aio-mq-1.6.1.
FEATURES ?=

.PHONY: interop-test
interop-test:
	tests/interop/fixtures/up.sh $(BROKER)
# Teardown shares one shell with the test run so it happens even on failure.
	set -u; \
	MQTT_SERVER=$(BROKER) cargo test --features "__interop,websockets $(FEATURES)" --test interop; \
	status=$$?; \
	tests/interop/fixtures/down.sh $(BROKER); \
	exit $$status


.PHONY: coverage
coverage:
	cargo llvm-cov clean --workspace
	cargo llvm-cov --no-report --features websockets,__integration --tests
	cargo llvm-cov report --html
	cargo llvm-cov report --summary-only


.PHONY: interop-coverage
interop-coverage:
	cargo llvm-cov clean --workspace
	tests/interop/fixtures/up.sh $(BROKER)
	# Run every test with one feature set so LLVM coverage maps stay compatible.
	set -u; \
	MQTT_SERVER=$(BROKER) cargo llvm-cov --no-report \
		--features websockets,__integration,__interop \
		--tests; \
	test_status=$$?; \
	if test "$$test_status" -ne 0; then \
		bash tests/interop/fixtures/diagnostics.sh $(BROKER) || \
			echo "error: fixture diagnostics were incomplete" >&2; \
	fi; \
	tests/interop/fixtures/down.sh $(BROKER); \
	down_status=$$?; \
	if test "$$test_status" -ne 0; then exit "$$test_status"; fi; \
	exit "$$down_status"
	cargo llvm-cov report --html
	cargo llvm-cov report --summary-only


.PHONY: test-infra
test-infra:
	python3 -B -m unittest discover -s .github/scripts -p 'test_*.py'
	python3 -B -m unittest discover -s tests/interop/fixtures -p 'test_*.py'

.PHONY: check-infra
check-infra:
	if [ -n "$$LINT_PATHS" ]; then \
		python3 -B .github/scripts/lint_infra.py --paths-json "$$LINT_PATHS"; \
	else \
		python3 -B .github/scripts/lint_infra.py --all; \
	fi


.PHONY: check-source
check-source:
	cargo fmt --verbose --all --check
# `__interop` is enabled here (and nowhere in `test`) so the live interop suites
# are compiled and linted on every check, without ever being run.
	set -eu; \
	for feature_set in '__integration,__interop' 'websockets,__integration,__interop'; do \
		cargo clippy \
			--features "$$feature_set" \
			--tests \
			--examples \
			-- \
			--deny=warnings; \
	done
	cargo machete
	# Advisories are deliberately excluded here: they depend on the RustSec
	# database (which updates independently of our code) and so belong in the
	# separate `Dependency advisories` workflow, not this blanket PR check.
	# That workflow also gates PRs changing Cargo.toml or deny.toml.
	# Bans, licenses, and sources only change when our dependencies do.
	cargo deny check bans licenses sources
