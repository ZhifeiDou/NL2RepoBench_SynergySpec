#!/usr/bin/env bash
set -uo pipefail

usage() {
  cat <<'EOF'
Usage:
  ss_build.sh --ss-version VERSION --task TASK --workspace PATH --ocdata PATH \
    --config PATH --model MODEL --fallback-model MODEL [options]

Required:
  --ss-version VERSION       SynergySpec version baked into ss-smoke-builder:VERSION
  --task TASK                Benchmark task name, used for metadata/default container name
  --workspace PATH           Host/WSL workspace directory mounted rw at /workspace
  --ocdata PATH              Host/WSL opencode data directory mounted rw
  --config PATH              Host/WSL opencode config directory mounted ro
  --model MODEL              Primary opencode model id
  --fallback-model MODEL     Model id used on the final attempt

Options:
  --mode direct|synspec      Build mode (default: direct)
  --env-file PATH            Optional docker --env-file
  --auth-file PATH           Optional opencode auth.json mounted ro into the data dir
  --max-attempts N           Maximum attempts (default: 3)
  --attempt-timeout SECONDS  Timeout for each attempt (default: 1200)
  --max-total-seconds SECONDS Overall wall-clock deadline across attempts (default: 3300)
  --change NAME              SynergySpec change name (default: build-benchmark-project)
  --port PORT                Optional docker port publish, PORT or HOST:CONTAINER
  --container-name NAME      Docker container name (default: ss-build-TASK)
  --rollout-index N          Rollout index for multi-rollout runs (default: none)
  --seed S                   Rollout seed recorded in metadata (default: none)
  --with-learn               (synspec only) after apply, run synspec-verify then trigger an
                             in-container self-evolution episode; records the learn outcome
  --strict-exit              Exit nonzero when built != complete
  -h, --help                 Show this help

Container lifecycle: each attempt runs in a FRESH 'docker run --rm' container. The container
is force-removed (docker rm -f) before each attempt and on exit, so no in-container opencode
process can survive an attempt timeout. Resume works because /workspace and _ocdata are bind
mounts and 'opencode run --continue' reads the session DB from the mounted _ocdata.
EOF
}

die_usage() {
  echo "error: $*" >&2
  usage >&2
  exit 2
}

require_value() {
  local flag="$1"
  local value="${2-}"
  [[ -n "$value" && "$value" != --* ]] || die_usage "$flag requires a value"
}

is_positive_int() {
  [[ "${1-}" =~ ^[1-9][0-9]*$ ]]
}

to_wsl_path() {
  local input="$1"
  if [[ "$input" =~ ^[A-Za-z]:\\ ]]; then
    if ! command -v wslpath >/dev/null 2>&1; then
      echo "error: Windows path '$input' requires wslpath" >&2
      return 1
    fi
    wslpath -a "$input"
    return $?
  fi

  if command -v realpath >/dev/null 2>&1; then
    realpath -m "$input"
  else
    case "$input" in
      /*) printf '%s\n' "$input" ;;
      *) printf '%s/%s\n' "$PWD" "$input" ;;
    esac
  fi
}

json_escape() {
  local s="${1-}"
  s=${s//\\/\\\\}
  s=${s//\"/\\\"}
  s=${s//$'\n'/\\n}
  s=${s//$'\r'/\\r}
  s=${s//$'\t'/\\t}
  printf '%s' "$s"
}

utc_now() {
  date -u +"%Y-%m-%dT%H:%M:%SZ"
}

ss_version=""
task=""
mode="direct"
workspace=""
ocdata=""
config=""
env_file=""
auth_file=""
model=""
fallback_model=""
max_attempts=3
attempt_timeout=1200
max_total_seconds=3300
change="build-benchmark-project"
port=""
container_name=""
rollout_index=""
seed=""
with_learn=0
strict_exit=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ss-version)
      require_value "$1" "${2-}"
      ss_version="$2"
      shift 2
      ;;
    --task)
      require_value "$1" "${2-}"
      task="$2"
      shift 2
      ;;
    --mode)
      require_value "$1" "${2-}"
      mode="$2"
      shift 2
      ;;
    --workspace)
      require_value "$1" "${2-}"
      workspace="$2"
      shift 2
      ;;
    --ocdata)
      require_value "$1" "${2-}"
      ocdata="$2"
      shift 2
      ;;
    --config)
      require_value "$1" "${2-}"
      config="$2"
      shift 2
      ;;
    --env-file)
      require_value "$1" "${2-}"
      env_file="$2"
      shift 2
      ;;
    --auth-file)
      require_value "$1" "${2-}"
      auth_file="$2"
      shift 2
      ;;
    --model)
      require_value "$1" "${2-}"
      model="$2"
      shift 2
      ;;
    --fallback-model)
      require_value "$1" "${2-}"
      fallback_model="$2"
      shift 2
      ;;
    --max-attempts)
      require_value "$1" "${2-}"
      max_attempts="$2"
      shift 2
      ;;
    --attempt-timeout)
      require_value "$1" "${2-}"
      attempt_timeout="$2"
      shift 2
      ;;
    --max-total-seconds)
      require_value "$1" "${2-}"
      max_total_seconds="$2"
      shift 2
      ;;
    --change)
      require_value "$1" "${2-}"
      change="$2"
      shift 2
      ;;
    --port)
      require_value "$1" "${2-}"
      port="$2"
      shift 2
      ;;
    --container-name)
      require_value "$1" "${2-}"
      container_name="$2"
      shift 2
      ;;
    --rollout-index)
      require_value "$1" "${2-}"
      rollout_index="$2"
      shift 2
      ;;
    --seed)
      require_value "$1" "${2-}"
      seed="$2"
      shift 2
      ;;
    --with-learn)
      with_learn=1
      shift
      ;;
    --strict-exit)
      strict_exit=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die_usage "unknown argument: $1"
      ;;
  esac
done

[[ -n "$ss_version" ]] || die_usage "--ss-version is required"
[[ -n "$task" ]] || die_usage "--task is required"
[[ -n "$workspace" ]] || die_usage "--workspace is required"
[[ -n "$ocdata" ]] || die_usage "--ocdata is required"
[[ -n "$config" ]] || die_usage "--config is required"
[[ -n "$model" ]] || die_usage "--model is required"
[[ -n "$fallback_model" ]] || die_usage "--fallback-model is required"
[[ "$mode" == "direct" || "$mode" == "synspec" ]] || die_usage "--mode must be direct or synspec"
is_positive_int "$max_attempts" || die_usage "--max-attempts must be a positive integer"
is_positive_int "$attempt_timeout" || die_usage "--attempt-timeout must be a positive integer"
is_positive_int "$max_total_seconds" || die_usage "--max-total-seconds must be a positive integer"
if [[ -n "$rollout_index" ]]; then
  [[ "$rollout_index" =~ ^(0|[1-9][0-9]*)$ ]] || die_usage "--rollout-index must be a non-negative integer"
fi

workspace="$(to_wsl_path "$workspace")" || exit 2
ocdata="$(to_wsl_path "$ocdata")" || exit 2
config="$(to_wsl_path "$config")" || exit 2
if [[ -n "$env_file" ]]; then
  env_file="$(to_wsl_path "$env_file")" || exit 2
fi
if [[ -n "$auth_file" ]]; then
  auth_file="$(to_wsl_path "$auth_file")" || exit 2
fi

if [[ -z "$container_name" ]]; then
  safe_task="${task//[^A-Za-z0-9_.-]/-}"
  container_name="ss-build-${safe_task}"
fi
# rec #7: include the rollout index in the container name so concurrent rollouts of the
# same task never collide on a docker name (run-root path construction stays host-side).
if [[ -n "$rollout_index" ]]; then
  container_name="${container_name}-r${rollout_index}"
fi

image="ss-smoke-builder:${ss_version}"
started_at="$(utc_now)"
start_epoch="$(date +%s)"
finished_at=""
built="failed"
success="false"
attempts_run=0
last_exit_code=0
last_reason="not_started"
final_model=""
container_started=0
attempt_logs=()
learn_outcome="not-run"
finished=0

mkdir -p "$ocdata" || {
  echo "error: could not create ocdata directory: $ocdata" >&2
  exit 2
}
log_dir="$ocdata/ss_build_logs"
mkdir -p "$log_dir" || {
  echo "error: could not create log directory: $log_dir" >&2
  exit 2
}
main_log="$log_dir/ss_build.log"
# Canonical layout: <run-root>/_ocdata/ss_build_logs/ss_build_result.json (== $log_dir).
result_file="$log_dir/ss_build_result.json"
baseline_snapshot="$log_dir/workspace_baseline.tsv"
current_snapshot="$log_dir/workspace_current.tsv"
: > "$main_log"

log() {
  printf '[%s] %s\n' "$(utc_now)" "$*" | tee -a "$main_log"
}

write_result() {
  finished_at="$(utc_now)"
  local logs_json=""
  local sep=""
  local p
  for p in "$main_log" ${attempt_logs[@]+"${attempt_logs[@]}"}; do
    logs_json+="${sep}\"$(json_escape "$p")\""
    sep=", "
  done

  local rollout_json="null"
  if [[ -n "$rollout_index" ]]; then
    rollout_json="$rollout_index"
  fi
  local seed_json="null"
  if [[ -n "$seed" ]]; then
    seed_json="\"$(json_escape "$seed")\""
  fi

  # Atomic write: render to a temp file then move into place so a kill mid-write
  # never leaves a truncated/half-written result record.
  local tmp_result="${result_file}.tmp.$$"
  cat > "$tmp_result" <<EOF
{
  "task": "$(json_escape "$task")",
  "ss_version": "$(json_escape "$ss_version")",
  "mode": "$(json_escape "$mode")",
  "change": "$(json_escape "$change")",
  "built": "$(json_escape "$built")",
  "success": $success,
  "attempts": $attempts_run,
  "max_attempts": $max_attempts,
  "attempt_timeout": $attempt_timeout,
  "max_total_seconds": $max_total_seconds,
  "rollout_index": $rollout_json,
  "seed": $seed_json,
  "with_learn": $([[ "$with_learn" -eq 1 ]] && echo true || echo false),
  "learn_outcome": "$(json_escape "$learn_outcome")",
  "model": "$(json_escape "$model")",
  "fallback_model": "$(json_escape "$fallback_model")",
  "final_model": "$(json_escape "$final_model")",
  "last_exit_code": $last_exit_code,
  "last_reason": "$(json_escape "$last_reason")",
  "container_name": "$(json_escape "$container_name")",
  "image": "$(json_escape "$image")",
  "workspace": "$(json_escape "$workspace")",
  "ocdata": "$(json_escape "$ocdata")",
  "config": "$(json_escape "$config")",
  "env_file": "$(json_escape "$env_file")",
  "auth_file": "$(json_escape "$auth_file")",
  "started_at": "$(json_escape "$started_at")",
  "finished_at": "$(json_escape "$finished_at")",
  "logs": [$logs_json]
}
EOF
  mv -f "$tmp_result" "$result_file" 2>/dev/null || cp -f "$tmp_result" "$result_file"
}

cleanup_container() {
  # Force-remove guarantees the in-container opencode process dies; combined with the
  # per-attempt fresh-container model this eliminates the orphaning bug where 'timeout'
  # killed only the exec CLIENT while in-container opencode kept running.
  if [[ -n "${container_name-}" ]]; then
    docker rm -f "$container_name" >/dev/null 2>&1 || true
  fi
}

exit_by_policy() {
  if [[ "$strict_exit" -eq 1 && "$built" != "complete" ]]; then
    exit 1
  fi
  exit 0
}

runtime_fail() {
  local reason="$1"
  local code="${2:-1}"
  built="failed"
  success="false"
  last_reason="$reason"
  last_exit_code="$code"
  log "ERROR: $reason"
  # Finalize as a hard failure (do not let finish() reclassify to partial). Set the
  # guard so the EXIT trap's finish() is a no-op, then exit by policy.
  finished=1
  write_result
  cleanup_container
  exit_by_policy
}

snapshot_workspace() {
  local out="$1"
  (
    cd "$workspace" &&
      find . -mindepth 1 -printf '%P\t%s\t%T@\n' 2>/dev/null | sort
  ) > "$out"
}

workspace_changed_since_init() {
  snapshot_workspace "$current_snapshot"
  ! cmp -s "$baseline_snapshot" "$current_snapshot"
}

run_logged_command() {
  local label="$1"
  local timeout_seconds="$2"
  local log_file="$3"
  shift 3
  local cmd=("$@")

  {
    printf '\n## %s\n' "$label"
    printf 'command:'
    printf ' %q' "${cmd[@]}"
    printf '\n'
  } | tee -a "$main_log" "$log_file" >/dev/null

  timeout --signal=TERM --kill-after=30s "${timeout_seconds}s" "${cmd[@]}" 2>&1 |
    tee -a "$log_file" "$main_log"
  return "${PIPESTATUS[0]}"
}

retryable_reason() {
  local log_file="$1"
  local code="$2"

  case "$code" in
    124|137|143)
      printf 'timeout'
      return 0
      ;;
  esac

  if grep -Eiq '(^|[^0-9])504([^0-9]|$)|gateway timeout|provider returned status code 504|api[_ -]?call.*504|upstream request timeout' "$log_file"; then
    printf 'provider_504'
    return 0
  fi

  if grep -Eiq 'truncat(ed|ion)|finish[_ -]?reason.*length|max[_ -]?tokens|context length|output token limit|response.*incomplete|unexpected end|premature close' "$log_file"; then
    printf 'truncation'
    return 0
  fi

  return 1
}

finish() {
  # Guard so the EXIT/INT/TERM trap can never double-run finalize.
  if [[ "$finished" -eq 1 ]]; then
    return 0
  fi
  finished=1

  if [[ "$built" != "complete" ]]; then
    if [[ -f "$baseline_snapshot" ]] && workspace_changed_since_init; then
      built="partial"
    else
      built="failed"
    fi
    success="false"
  fi

  write_result
  cleanup_container
}

# rec #2: ALWAYS finalize. The trap fires on normal EXIT and on INT/TERM (e.g. a
# host-side 'timeout' or operator abort), so write_result + cleanup_container always run
# and no in-container build process survives. finish() is guarded against double-run, and
# runtime_fail()/the main path also call it explicitly so the exit policy still applies.
on_signal() {
  log "Received termination signal; finalizing"
  finish
  # Re-raise default disposition isn't necessary; we exit by policy below.
  exit_by_policy
}
trap finish EXIT
trap on_signal INT TERM

log "Starting smoke build wrapper for task=$task mode=$mode image=$image"

[[ -d "$workspace" ]] || runtime_fail "workspace directory not found: $workspace" 2
[[ -f "$workspace/start.md" ]] || runtime_fail "workspace is missing start.md: $workspace/start.md" 2
[[ -d "$config" ]] || runtime_fail "config directory not found: $config" 2
if [[ -n "$env_file" && ! -f "$env_file" ]]; then
  runtime_fail "env-file not found: $env_file" 2
fi
if [[ -n "$auth_file" && ! -f "$auth_file" ]]; then
  runtime_fail "auth-file not found: $auth_file" 2
fi
command -v docker >/dev/null 2>&1 || runtime_fail "docker is not available on PATH" 127
command -v timeout >/dev/null 2>&1 || runtime_fail "timeout is not available on PATH" 127
if [[ ! -f "$config/.gitignore" ]]; then
  log "WARNING: config directory has no .gitignore; opencode may require one even though the mount is read-only"
fi

# rec #1 (orphaning) + rec #--rm contract: each attempt runs in its OWN fresh container.
# build_docker_run_cmd assembles the canonical 'docker run' argv (always with --rm so the
# container self-destructs, AND we docker rm -f before/after to guarantee the in-container
# opencode process dies on an attempt timeout). exec_base targets the live container by name.
build_docker_run_cmd() {
  # Emits into the global array 'docker_run'. Preserves the three-mount shape, optional
  # --auth-file mount, telemetry env vars, and optional port publish exactly as before.
  docker_run=(docker run -d --rm --name "$container_name")
  if [[ -n "$env_file" ]]; then
    docker_run+=(--env-file "$env_file")
  fi
  docker_run+=(
    -e SYNERGYSPEC_SELFEVOLVING_TELEMETRY=0
    -e SYNERGYSPEC_TELEMETRY=0
    -e DO_NOT_TRACK=1
    -e NO_TELEMETRY=1
    -e OPENCODE_DISABLE_TELEMETRY=1
    -v "${workspace}:/workspace:rw"
    -v "${config}:/home/builder/.config/opencode:ro"
    -v "${ocdata}:/home/builder/.local/share/opencode:rw"
  )
  if [[ -n "$auth_file" ]]; then
    docker_run+=(-v "${auth_file}:/home/builder/.local/share/opencode/auth.json:ro")
  fi
  if [[ -n "$port" ]]; then
    if [[ "$port" == *:* ]]; then
      docker_run+=(-p "$port")
    else
      docker_run+=(-p "${port}:${port}")
    fi
  fi
  docker_run+=("$image" sleep infinity)
}

exec_base=(
  docker exec
  -e SYNERGYSPEC_SELFEVOLVING_TELEMETRY=0
  -e SYNERGYSPEC_TELEMETRY=0
  -e DO_NOT_TRACK=1
  -w /workspace
  "$container_name"
)

# start_fresh_container: force-remove any prior container of this name (kills a survivor),
# then start a fresh --rm container. Returns nonzero on docker run failure.
start_fresh_container() {
  log "Clearing prior container, if present: $container_name"
  docker rm -f "$container_name" >/dev/null 2>&1 || true

  build_docker_run_cmd
  log "Starting fresh --rm build container with canonical workspace/config/ocdata mounts"
  local out rc
  out="$("${docker_run[@]}" 2>&1)"
  rc=$?
  printf '%s\n' "$out" >> "$main_log"
  if [[ "$rc" -ne 0 ]]; then
    log "ERROR: docker run failed for $image (rc=$rc): $out"
    return "$rc"
  fi
  container_started=1
  log "Container started: $out"
  return 0
}

# ensure_synspec_init: idempotently initialize the SynergySpec tree inside the fresh
# container. Because /workspace is a bind mount, the SS tree persists across attempts; we
# only run init when the tree is absent OR (defensively) with --force as before. The
# baseline snapshot is captured once, after the first successful init.
ensure_synspec_init() {
  local init_log="$log_dir/init.log"
  : > "$init_log"
  local init_cmd=("${exec_base[@]}" synergyspec-selfevolving init --tools opencode --force .)
  run_logged_command "synergyspec init" 300 "$init_log" "${init_cmd[@]}"
  local rc=$?
  if [[ "$rc" -ne 0 ]]; then
    return "$rc"
  fi
  # rec #6: when --with-learn is set, seed the canonical self-evolution policy
  # lineage (baked into the image at $SS_POLICY_SEED by builder.Dockerfile) into
  # the workspace so the loop-v2 episode starts from a baseline/lineage instead of
  # an empty policy. Only when the lineage is absent; safe no-op otherwise. Behind
  # --with-learn so default runs are unaffected.
  if [[ "$with_learn" -eq 1 ]]; then
    local seed_cmd=("${exec_base[@]}" bash -lc 'seed="${SS_POLICY_SEED:-/opt/ss-policy-seed}"; if [ -d "$seed/self-evolution" ] && [ ! -d /workspace/.synergyspec-selfevolving/self-evolution ]; then mkdir -p /workspace/.synergyspec-selfevolving && cp -r "$seed/self-evolution" /workspace/.synergyspec-selfevolving/ && echo "seeded policy lineage from $seed"; else echo "policy seed skipped (seed absent or lineage already present)"; fi')
    run_logged_command "seed policy lineage" 60 "$init_log" "${seed_cmd[@]}" || true
  fi
  if [[ ! -f "$baseline_snapshot" ]]; then
    snapshot_workspace "$baseline_snapshot"
    log "SynergySpec initialized with telemetry disabled (baseline captured)"
  else
    log "SynergySpec re-initialized in fresh container (baseline preserved)"
  fi
  return 0
}

# rec #8: verify -> learn. Entirely behind --with-learn (default off) so existing
# behavior is unchanged when the flag is absent.
#
# In SYNSPEC mode only, after the build loop reaches apply we:
#   1. run an in-container 'opencode run --continue --command synspec-verify' continuation
#      (pinned model, --agent build, no subagents) to produce durable verify evidence;
#   2. ASSERT the verify evidence (verification-report.md / a test-evidence file) exists
#      before learning;
#   3. trigger an IN-CONTAINER self-evolution episode:
#        synergyspec-selfevolving self-evolution episode --change <name> --harness opencode
#      NOTE: this CLI CODE-SPAWNS its own reward/evolving agents, so triggering it does NOT
#      violate the BUILD agent's no-subagent rule (the build's opencode invocations remain
#      single --agent build runs with no Task subagents).
# The learn outcome (evolved/kept/abstained/refused/error/not-run) is recorded in
# ss_build_result.json. In DIRECT mode, --with-learn records 'learn-not-applicable'.
maybe_learn() {
  if [[ "$with_learn" -ne 1 ]]; then
    learn_outcome="not-run"
    return 0
  fi

  if [[ "$mode" != "synspec" ]]; then
    learn_outcome="learn-not-applicable"
    log "--with-learn requested but mode=$mode is not synspec; recording learn-not-applicable"
    write_result
    return 0
  fi

  # Need wall-clock budget for the verify+episode continuation.
  local budget_left
  budget_left="$(total_seconds_left)"
  if [[ "$budget_left" -le 0 ]]; then
    learn_outcome="not-run"
    log "No wall-clock budget left for --with-learn verify/episode; recording not-run"
    write_result
    return 0
  fi

  # Fall back to the primary model if no attempt set final_model (e.g. budget exhausted
  # before attempt 1). The verify continuation must still use a pinned model.
  if [[ -z "$final_model" ]]; then
    final_model="$model"
  fi

  if ! start_fresh_container; then
    learn_outcome="error"
    last_reason="learn_container_start_failed"
    log "--with-learn: could not start a container for verify/episode; recording error"
    write_result
    return 0
  fi
  # init is idempotent and the SS tree is on the bind mount; ensure it is present.
  ensure_synspec_init || true

  # 1. Verify continuation (pinned model, --agent build, no subagents).
  local verify_log="$log_dir/learn_verify.log"
  : > "$verify_log"
  attempt_logs+=("$verify_log")
  local verify_prompt="${change}: Run /synspec-verify for this change. Do not ask questions. Do not use subagents. Validate durable runner evidence and write synergyspec-selfevolving/changes/${change}/verification-report.md."
  local verify_cmd=(
    "${exec_base[@]}"
    opencode run
    --model "$final_model"
    --agent build
    --dangerously-skip-permissions
    --continue
    --command synspec-verify
    "$verify_prompt"
  )
  local verify_timeout
  verify_timeout="$(total_seconds_left)"
  if [[ "$verify_timeout" -gt "$attempt_timeout" ]]; then
    verify_timeout="$attempt_timeout"
  fi
  if [[ "$verify_timeout" -gt 0 ]]; then
    log "--with-learn: running synspec-verify continuation (timeout ${verify_timeout}s)"
    run_logged_command "learn synspec-verify" "$verify_timeout" "$verify_log" "${verify_cmd[@]}"
  else
    log "--with-learn: no budget for synspec-verify continuation"
  fi

  # 2. Assert verify evidence exists before learning (the change dir is on the bind mount).
  local change_dir="$workspace/synergyspec-selfevolving/changes/${change}"
  local has_evidence=0
  if [[ -f "$change_dir/verification-report.md" ]]; then
    has_evidence=1
  elif [[ -d "$change_dir/test-evidence" ]] && [[ -n "$(ls -A "$change_dir/test-evidence" 2>/dev/null)" ]]; then
    has_evidence=1
  elif [[ -f "$change_dir/test-report.md" ]]; then
    has_evidence=1
  fi

  if [[ "$has_evidence" -ne 1 ]]; then
    learn_outcome="abstained"
    last_reason="learn_no_verify_evidence"
    log "--with-learn: no verify evidence (verification-report.md / test-evidence) under $change_dir; recording abstained, skipping episode"
    cleanup_container
    container_started=0
    write_result
    return 0
  fi

  # 3. Trigger the in-container self-evolution episode (CLI code-spawns reward/evolving agents).
  local episode_log="$log_dir/learn_episode.log"
  : > "$episode_log"
  attempt_logs+=("$episode_log")
  local episode_cmd=(
    "${exec_base[@]}"
    synergyspec-selfevolving self-evolution episode
    --change "$change"
    --harness opencode
  )
  local episode_timeout
  episode_timeout="$(total_seconds_left)"
  if [[ "$episode_timeout" -gt "$attempt_timeout" ]]; then
    episode_timeout="$attempt_timeout"
  fi
  if [[ "$episode_timeout" -le 0 ]]; then
    learn_outcome="not-run"
    log "--with-learn: no budget for self-evolution episode; recording not-run"
    cleanup_container
    container_started=0
    write_result
    return 0
  fi

  log "--with-learn: triggering in-container self-evolution episode (timeout ${episode_timeout}s)"
  run_logged_command "learn self-evolution episode" "$episode_timeout" "$episode_log" "${episode_cmd[@]}"
  local episode_rc=$?

  # Classify the learn outcome from the episode exit code + log keywords.
  if [[ "$episode_rc" -ne 0 ]]; then
    if grep -Eiq 'busy-in-flight|in-flight' "$episode_log"; then
      learn_outcome="error"
    elif grep -Eiq 'refus(e|ed|al)|frozen|out of scope' "$episode_log"; then
      learn_outcome="refused"
    else
      learn_outcome="error"
    fi
  elif grep -Eiq '\bevolved\b' "$episode_log"; then
    learn_outcome="evolved"
  elif grep -Eiq '\bkept\b|rolled-back|rolled back' "$episode_log"; then
    learn_outcome="kept"
  elif grep -Eiq 'abstain' "$episode_log"; then
    learn_outcome="abstained"
  elif grep -Eiq 'refus(e|ed|al)' "$episode_log"; then
    learn_outcome="refused"
  else
    learn_outcome="kept"
  fi
  log "--with-learn: episode finished rc=$episode_rc learn_outcome=$learn_outcome"

  cleanup_container
  container_started=0
  write_result
  return 0
}

direct_first_prompt="Read /workspace/start.md and implement the requested benchmark project directly in /workspace. Do not ask questions. Do not use subagents. Do not read external benchmark tests, answer keys, reference solutions, sibling directories, or any path outside /workspace. Create the package, setup files, helpers, and local smoke tests needed for a working installable project. Run local smoke tests if feasible."
direct_retry_prompt="Continue the implementation in /workspace from the existing files, using /workspace/start.md as the source of truth. Do not ask questions. Do not use subagents. Finish incomplete modules, packaging, command helpers, and local smoke checks. Keep all work inside /workspace."
synspec_first_prompt="${change}: Read /workspace/start.md and create only the SynergySpec artifacts needed to implement the benchmark project. Do not ask questions. Do not use subagents. Do not read external benchmark tests, answer keys, reference solutions, sibling directories, or any path outside /workspace. Keep artifacts bounded and move toward implementation."
synspec_retry_prompt="${change}: Continue the current SynergySpec workflow from existing workspace state. Do not re-run completed artifacts from scratch. Do not ask questions. Do not use subagents. If tasks are ready, apply them to code; otherwise create the next ready artifact only. Keep all work inside /workspace."

total_seconds_left() {
  # Remaining wall-clock budget; never returns negative.
  local now elapsed left
  now="$(date +%s)"
  elapsed=$(( now - start_epoch ))
  left=$(( max_total_seconds - elapsed ))
  if [[ "$left" -lt 0 ]]; then
    left=0
  fi
  printf '%s' "$left"
}

for ((attempt = 1; attempt <= max_attempts; attempt++)); do
  # rec #3: overall wall-clock deadline. Stop launching new attempts once exceeded.
  budget_left="$(total_seconds_left)"
  if [[ "$budget_left" -le 0 ]]; then
    last_reason="max_total_seconds_exceeded"
    log "Wall-clock budget (${max_total_seconds}s) exhausted before attempt $attempt; finalizing"
    break
  fi

  attempts_run="$attempt"
  attempt_model="$model"
  # rec (max-attempts==1 fallback bug): only use the fallback model when there is more
  # than one attempt AND this is the final attempt. For max_attempts==1 use the PRIMARY.
  if [[ "$max_attempts" -gt 1 && "$attempt" -eq "$max_attempts" ]]; then
    attempt_model="$fallback_model"
  fi
  final_model="$attempt_model"

  attempt_log="$log_dir/attempt_${attempt}.log"
  : > "$attempt_log"
  attempt_logs+=("$attempt_log")

  # Fresh --rm container per attempt (rec #1). Resume still works: /workspace and _ocdata
  # are bind mounts, so 'opencode run --continue' reads the prior session DB from _ocdata.
  if ! start_fresh_container; then
    last_reason="container_start_failed"
    last_exit_code=1
    log "Attempt $attempt could not start a container; finalizing"
    break
  fi

  # Idempotent init in the fresh container (the SS tree persists on the bind mount).
  ensure_synspec_init
  init_rc=$?
  if [[ "$init_rc" -ne 0 ]]; then
    last_exit_code=$init_rc
    last_reason="init_failed"
    log "Attempt $attempt: synergyspec init failed (rc=$init_rc)"
    cleanup_container
    if [[ "$attempt" -lt "$max_attempts" ]]; then
      continue
    fi
    break
  fi

  # Clamp this attempt's timeout to the remaining wall-clock budget.
  budget_left="$(total_seconds_left)"
  effective_timeout="$attempt_timeout"
  if [[ "$budget_left" -lt "$effective_timeout" ]]; then
    effective_timeout="$budget_left"
  fi
  if [[ "$effective_timeout" -le 0 ]]; then
    last_reason="max_total_seconds_exceeded"
    log "No wall-clock budget left for attempt $attempt; finalizing"
    cleanup_container
    break
  fi

  opencode_cmd=(
    "${exec_base[@]}"
    opencode run
    --model "$attempt_model"
    --agent build
    --dangerously-skip-permissions
  )

  if [[ "$mode" == "direct" ]]; then
    if [[ "$attempt" -eq 1 ]]; then
      opencode_cmd+=("$direct_first_prompt" --file /workspace/start.md)
    else
      opencode_cmd+=(--continue "$direct_retry_prompt")
    fi
  else
    if [[ "$attempt" -eq 1 ]]; then
      opencode_cmd+=("$synspec_first_prompt" --command synspec-propose --file /workspace/start.md)
    else
      opencode_cmd+=(--continue --command synspec-continue "$synspec_retry_prompt")
    fi
  fi

  log "Attempt $attempt/$max_attempts using model=$attempt_model (timeout ${effective_timeout}s, budget_left ${budget_left}s)"
  run_logged_command "attempt $attempt/$max_attempts" "$effective_timeout" "$attempt_log" "${opencode_cmd[@]}"
  attempt_rc=$?
  last_exit_code=$attempt_rc

  # rec #1: kill the in-container process now. --rm + force-remove guarantees no
  # in-container opencode survives this attempt timeout before the next attempt.
  cleanup_container
  container_started=0

  # Refresh the incremental result record after EACH attempt (rec #3 incremental write),
  # so a kill mid-run still leaves a current ss_build_result.json.
  retry_reason=""
  if retry_reason="$(retryable_reason "$attempt_log" "$attempt_rc")"; then
    last_reason="$retry_reason"
  else
    retry_reason=""
    if [[ "$attempt_rc" -eq 0 ]]; then
      last_reason="completed"
    else
      last_reason="exit_${attempt_rc}"
    fi
  fi
  write_result

  if [[ "$attempt_rc" -eq 0 && -z "$retry_reason" ]]; then
    built="complete"
    success="true"
    log "Attempt $attempt completed without retryable failure"
    break
  fi

  if [[ -n "$retry_reason" && "$attempt" -lt "$max_attempts" ]]; then
    log "Attempt $attempt hit retryable reason=$retry_reason; continuing"
    continue
  fi

  if [[ -n "$retry_reason" ]]; then
    log "Final attempt ended with retryable reason=$retry_reason"
  else
    log "Attempt $attempt failed with non-retryable exit=$attempt_rc"
  fi
  break
done

# rec #8: verify -> learn (opt-in via --with-learn). SYNSPEC mode only.
maybe_learn

finish
exit_by_policy
