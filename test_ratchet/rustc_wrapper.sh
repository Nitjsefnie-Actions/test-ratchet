#!/bin/sh
# Cargo's cache key holds this file's path.
line=" $* "
case $line in
*' --crate-type proc-macro '* | *' --crate-name build_script_'*) ;;
*) [ -z "$TEST_RATCHET_RUST_COVERAGE" ] || set -- "$@" -C instrument-coverage ;;
esac
${TEST_RATCHET_RUSTC_WRAPPER:+"$TEST_RATCHET_RUSTC_WRAPPER"} "$@"
status=$?
case $line in
*' --test '*) { printf '%s\n' "$CARGO_MANIFEST_DIR" && times; } >> "$TEST_RATCHET_RUST_BUILDS/$$" ;;
esac
exit "$status"
