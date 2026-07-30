#!/usr/bin/env bash
# Orchestrator: wait for the pytest chain to finish, harvest its container's
# still-valid opencode token onto the host, then run conan SOLO.
#
# Why: opencode OAuth refresh tokens rotate on use. Every container copies the
# host auth.json; when one refreshes, the provider invalidates the shared
# token, so the host copy goes stale and any NEW container 401s ("Token
# refresh failed: 401") — which is what killed conan's concurrent rerun. A
# live chain's container still holds a valid (rotated) token, so we copy it
# back to the host before launching conan, and run conan with no concurrent
# container so nothing rotates the token out from under it.
set -uo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
runs="$repo/runs"
artifacts="$runs/_artifacts"
log_dir="$artifacts/logs/swechain/selfevo"
control_dir="$artifacts/control/swechain/selfevo"
log="$log_dir/swechain-se-conan.log"
pytest_status="$control_dir/swechain-se-pytest.pid"
scripts="$repo/scripts"
auth="${SSEVAL_AUTH_FILE:-${HOME:?HOME must be set}/.local/share/opencode/auth.json}"
mkdir -p "$log_dir" "$control_dir" || {
  echo "[orch] cannot create artifact directories under $artifacts" >&2
  exit 2
}

# Wait-loop bounds (globals so the loop stays a testable pure-shell fragment).
wait_iterations=480   # 480 * 30s ≈ 4h
wait_interval=30

# Wait until the pytest launcher records an exit= line (normal or failed).
# Returns 0 when pytest finished, 1 when the budget ran out with pytest still live.
wait_for_pytest() {
  local _i
  for _i in $(seq 1 "$wait_iterations"); do
    grep -q "^exit=" "$pytest_status" 2>/dev/null && return 0
    sleep "$wait_interval"
  done
  return 1
}

echo "[orch] waiting for pytest to finish ..." >> "$log"
# The timeout path must NOT fall through into the destructive sweep below: recorded
# chain durations run past this budget (pytest 4h33m, conan ~20.5h), and force-removing
# a chain that is still PROGRESSING truncates its live_results.jsonl / chain.json, which
# resolving_from_live.py then aggregates into a smaller-but-plausible resolving number.
# Refuse instead: a missing conan run is visible, a silently short chain is not.
if ! wait_for_pytest; then
  echo "[orch] pytest still running after $((wait_iterations * wait_interval))s; refusing to sweep containers or launch conan" \
    >> "$log"
  exit 1
fi

# Stage + validate before replacing the host credential: this is the operator's only
# opencode token, opencode rewrites auth.json in place while rotating, and `docker cp`
# exits 0 on a torn/empty capture — which would 401 every later container. Keep a dated
# 0600 backup. NEVER print the file's contents.
harvest_auth_from() {
  local container="$1" tmp ok=1
  tmp="$(mktemp)" || return 1
  if ! docker cp "$container:/home/agent/.local/share/opencode/auth.json" "$tmp" 2>/dev/null; then
    rm -f "$tmp"
    return 1
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import json,sys; d=json.load(open(sys.argv[1], encoding="utf-8")); sys.exit(0 if isinstance(d, dict) and d else 1)' \
      "$tmp" >/dev/null 2>&1 || ok=0
  else
    # No python3: fall back to a shape check (non-empty, starts with a JSON object).
    [ -s "$tmp" ] && [ "$(head -c 1 "$tmp")" = "{" ] || ok=0
  fi
  if [ "$ok" != 1 ]; then
    rm -f "$tmp"
    return 1
  fi
  if [ -f "$auth" ]; then
    install -m 600 "$auth" "$auth.bak.$(date -u +%Y%m%dT%H%M%SZ)" || { rm -f "$tmp"; return 1; }
  fi
  install -m 600 "$tmp" "$auth" || { rm -f "$tmp"; return 1; }
  rm -f "$tmp"
  return 0
}

# Harvest a valid token from pytest's (lingering) container, if present. Reading with
# docker cp is non-destructive, so the lookup may see a running container; the REMOVAL
# below is scoped to containers that are already dead.
pc="$(docker ps -a --format '{{.Names}}' | grep 'swe-chain-pytest' | head -1)"
if [ -n "$pc" ]; then
  if harvest_auth_from "$pc"; then
    echo "[orch] harvested valid opencode token from $pc -> host (previous token backed up)" >> "$log"
  else
    echo "[orch] no usable token in $pc; host auth.json left untouched" >> "$log"
  fi
fi
# Clear stale swe-chain orphans so conan runs truly solo — but only ones that have
# already stopped. `docker ps -a` includes RUNNING containers, so an unscoped sweep can
# kill a live chain mid-step (see the wait-loop note above); status filters are OR'ed.
docker ps -a --filter status=exited --filter status=created --format '{{.Names}}' \
  | grep -E 'swe-chain-(pytest|poetry|jinja|xarray|conan)' \
  | xargs -r docker rm -f >/dev/null 2>&1
still_live="$(docker ps --format '{{.Names}}' | grep -E 'swe-chain-(pytest|poetry|jinja|xarray|conan)' | tr '\n' ' ')"
if [ -n "$still_live" ]; then
  echo "[orch] WARNING: chain container(s) still running: $still_live — conan is NOT solo and the token may rotate under it" \
    >> "$log"
fi

echo "[orch] launching conan solo" >> "$log"
exec bash "$scripts/swechain_launch_selfevo.sh" conan_2.23.0_to_2.28.1
