#!/bin/bash

set -euo pipefail

# Build standalone tools with stable Rust, not the library's pinned MSRV toolchain.
rustup toolchain install stable --profile minimal

cargo +stable install \
    --version '0.10.1' \
    --locked \
    cargo-machete

cargo +stable install \
    --version '0.9.2' \
    --locked \
    cargo-llvm-cov

cargo +stable install \
    --version '0.22.2' \
    --locked \
    cargo-deny
