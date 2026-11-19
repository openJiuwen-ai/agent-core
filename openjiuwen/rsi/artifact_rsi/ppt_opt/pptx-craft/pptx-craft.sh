#!/usr/bin/env bash
# pptx-craft CLI entry shim (POSIX).
# Pins the entry to this file's directory, so the invocation is cwd-independent.
# If PATH resolves a different node than expected, replace `node` with the absolute
# node path printed by: node "$(dirname "$0")/packages/cli/dist/cli.js" check-env
exec node "$(dirname "$0")/packages/cli/dist/cli.js" "$@"
