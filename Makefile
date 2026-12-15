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
INTEROP_LOG_DIR ?= target/interop-logs/$(BROKER)
INTEROP_START_TIMEOUT ?= 720s

.PHONY: interop-test
interop-test: INTEROP_TIMEOUT ?= 360s
interop-test:
	exec python3 -B tests/interop/fixtures/run_interop.py --mode test \
		--broker "$(BROKER)" --features "$(FEATURES)" --log-dir "$(INTEROP_LOG_DIR)" \
		--startup-timeout "$(INTEROP_START_TIMEOUT)" --timeout "$(INTEROP_TIMEOUT)" \
		--parent-pid "$$PPID" --owner-pid "$${INTEROP_OWNER_PID:-$$PPID}"


.PHONY: coverage
coverage:
	cargo llvm-cov clean --workspace
	cargo llvm-cov --no-report --features websockets,__integration --tests
	cargo llvm-cov report --html
	cargo llvm-cov report --summary-only


.PHONY: interop-coverage
interop-coverage: INTEROP_TIMEOUT ?= 960s
interop-coverage:
	exec python3 -B tests/interop/fixtures/run_interop.py --mode coverage \
		--broker "$(BROKER)" --log-dir "$(INTEROP_LOG_DIR)" \
		--startup-timeout "$(INTEROP_TIMEOUT)" --timeout "$(INTEROP_TIMEOUT)" \
		--parent-pid "$$PPID" --owner-pid "$${INTEROP_OWNER_PID:-$$PPID}"


.PHONY: test-workflow-components
test-workflow-components:
	python3 -B -m unittest discover -s .github/scripts -p 'test_*.py'

.PHONY: test-fixture-lifecycle
test-fixture-lifecycle:
	python3 -B -m unittest discover -s tests/interop/fixtures -p 'test_*.py'

.PHONY: lint-workflows-and-scripts
lint-workflows-and-scripts:
	if [ -n "$$LINT_PATHS" ]; then \
		python3 -B .github/scripts/lint_workflows_and_scripts.py --paths-json "$$LINT_PATHS"; \
	else \
		python3 -B .github/scripts/lint_workflows_and_scripts.py --all; \
	fi

GH_AW ?= gh aw

.PHONY: check-generated-workflow-drift
check-generated-workflow-drift:
	for artifact in .github/workflows/advisory-risk-review.lock.yml \
		.github/workflows/release-preparation.lock.yml .github/aw/actions-lock.json; do \
		git cat-file -e "HEAD:$$artifact" || exit $$?; \
	done
	$(GH_AW) compile advisory-risk-review release-preparation \
		--action-mode action --action-tag 53d0749e19424a918acd82b4d140264ce48f2f14 \
		--no-check-update
	git diff --exit-code HEAD -- '.github/workflows/*.lock.yml' .github/aw/actions-lock.json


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
