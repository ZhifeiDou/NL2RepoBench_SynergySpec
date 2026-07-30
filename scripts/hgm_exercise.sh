#!/usr/bin/env bash
# hgm_exercise.sh — exercise the /synspec:hgm skill against a COPY of a completed
# hgm-smoke workspace, through the real agent harness (opencode command),
# replicating ss_build.sh's canonical container shape (same image, same three
# workspace mounts + ro auth, same exec env, --agent build, pinned model).
#
# Usage (inside WSL):
#   bash hgm_exercise.sh <command-name> <log-name> [timeout-s] [prompt...]
# e.g.
#   bash hgm_exercise.sh synspec-hgm hgm-preview.log 900 \
#     "Run /synspec:hgm preview for this project. Do not ask questions."
set -uo pipefail

die() { echo "[hgm-exercise] FATAL: $*" >&2; exit 2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${SSEVAL_REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
RUN="${SSEVAL_HGM_RUN_ROOT:-$ROOT/runs/3.0.3/unittest-parametrize/rollout-0/synspec}"
ARTIFACTS="$ROOT/runs/_artifacts"
IMG="${SSEVAL_HGM_IMAGE:-ss-smoke-builder:3.0.3}"
NAME="${SSEVAL_HGM_CONTAINER_NAME:-ss-hgm-exercise-$$}"
MODEL="${SSEVAL_MODEL:-openai/gpt-5.4-mini}"
AUTH="${SSEVAL_AUTH_FILE:-${HOME:?HOME must be set}/.local/share/opencode/auth.json}"

cmd_name="${1:?opencode command name required (e.g. synspec-hgm)}"
log_name="${2:?log name required}"
timeout_s="${3:-900}"
shift 3 || true
prompt="${*:-Run /synspec:hgm preview for this project. Do not ask questions. Do not use subagents. Keep all work inside /workspace.}"

case "$log_name" in
  /*) log="$log_name" ;;
  *)  log="$ARTIFACTS/logs/hgm/$log_name" ;;
esac

[ -d "$RUN/workspace" ] || die "no source workspace at $RUN/workspace"
[ -d "$RUN/_ocdata" ] || die "no source opencode data at $RUN/_ocdata"
[ -d "$ROOT/configs/opencode" ] || die "no staged opencode config under $ROOT"
[ -f "$AUTH" ] || die "no auth file at $AUTH (set SSEVAL_AUTH_FILE)"
mkdir -p "$(dirname "$log")" || die "cannot create log directory for $log"

# NEVER mount a scored run root rw. $RUN is cited by runs/<version>/results.jsonl as the
# artifacts behind a published row (finalize/score_result.json, leak_result.json), while
# an HGM session edits /workspace and appends opencode sessions to _ocdata. Writing into
# it would invalidate the evidence for a number already published: re-deriving with
# score.py / leak_gate.py over that run root would produce different values with nothing
# on disk explaining why. Exercise a dated COPY and leave the run root byte-identical.
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
EXERCISE="$ARTIFACTS/scratch/hgm/$stamp"
mkdir -p "$EXERCISE" || { echo "EXERCISE_RC=2 (cannot create $EXERCISE)"; exit 2; }
cp -a "$RUN/workspace" "$EXERCISE/workspace" || { echo "EXERCISE_RC=2 (cannot copy workspace)"; exit 2; }
cp -a "$RUN/_ocdata" "$EXERCISE/_ocdata" || { echo "EXERCISE_RC=2 (cannot copy _ocdata)"; exit 2; }
echo "[hgm-exercise] scratch copy: $EXERCISE (source run root is never mounted)"

docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --rm --name "$NAME" \
  -e SYNERGYSPEC_SELFEVOLVING_TELEMETRY=0 \
  -e SYNERGYSPEC_TELEMETRY=0 \
  -e DO_NOT_TRACK=1 \
  -e NO_TELEMETRY=1 \
  -e OPENCODE_DISABLE_TELEMETRY=1 \
  -v "$EXERCISE/workspace:/workspace:rw" \
  -v "$ROOT/configs/opencode:/home/builder/.config/opencode:ro" \
  -v "$EXERCISE/_ocdata:/home/builder/.local/share/opencode:rw" \
  -v "$AUTH:/home/builder/.local/share/opencode/auth.json:ro" \
  "$IMG" sleep infinity >/dev/null || { echo "EXERCISE_RC=125 (docker run failed)"; exit 125; }

timeout "$timeout_s" docker exec \
  -e SYNERGYSPEC_SELFEVOLVING_TELEMETRY=0 \
  -e SYNERGYSPEC_TELEMETRY=0 \
  -e DO_NOT_TRACK=1 \
  -w /workspace "$NAME" \
  opencode run \
    --model "$MODEL" \
    --agent build \
    --dangerously-skip-permissions \
    --command "$cmd_name" \
    "$prompt" > "$log" 2>&1
rc=$?

docker rm -f "$NAME" >/dev/null 2>&1 || true
echo "EXERCISE_RC=$rc log=$log exercise=$EXERCISE"
