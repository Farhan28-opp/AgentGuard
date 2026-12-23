#!/usr/bin/env bash
set -eu
export APP_ENV=test GUARD_RAIL=simulation
if [[ ${1:-} == --drunix ]]; then
  export DRUNIX_MODE=enforce GUARD_LOCAL_TEST=0
  : "${DRUNIX_BRIDGE_URL:?Set DRUNIX_BRIDGE_URL first}"
else
  export GUARD_LOCAL_TEST=1 DRUNIX_MODE=off
fi
export GUARD_DIR=.runtime/guard TENANT=pilot GUARD_URL=http://127.0.0.1:9300
pids=()
trap 'for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null || true; done' EXIT
serve() {
  python -m uvicorn "$1" --factory --host 127.0.0.1 --port "$2" &
  pids+=("$!")
}
serve agentguard.api:factory 9300
MERCHANT_DIR=.runtime/grove serve agentguard.shops:factory 9301
MERCHANT_DIR=.runtime/bay serve integrations.bay:factory 9302
for attempt in {1..40}; do
  if curl -fs "$GUARD_URL/health" && curl -fs http://127.0.0.1:9301/catalog >/dev/null && curl -fs http://127.0.0.1:9302/catalog >/dev/null; then
    echo
    python -m experiments.pilot
    exit
  fi
  sleep 1
done
exit 1
