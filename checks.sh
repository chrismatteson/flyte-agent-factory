#!/usr/bin/env bash
# The workspace harness entry point for this project: the engine's own checks (factory-improvement/checks.sh).
export AGENT_FACTORY_RUN_SLOW=1
exec bash "$(dirname "$0")/factory-improvement/checks.sh" "$@"
