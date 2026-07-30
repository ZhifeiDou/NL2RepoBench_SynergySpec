#!/usr/bin/env bash
set -uo pipefail

usage() {
  cat <<'EOF'
Usage:
  ss_build.sh --ss-version VERSION --task TASK --workspace PATH --ocdata PATH \
    --host-transcript PATH --config PATH --model MODEL \
    --fallback-model MODEL [options]

Required:
  --ss-version VERSION       SynergySpec version baked into ss-smoke-builder:VERSION
  --task TASK                Benchmark task name, used for metadata/default container name
  --workspace PATH           Host/WSL workspace directory mounted rw at /workspace
  --ocdata PATH              Host/WSL opencode data directory mounted rw
  --host-transcript PATH     Host-only opencode stdout/stderr capture; must be
                             outside workspace and ocdata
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
  --container-name NAME      Docker container name (default includes cell path hash)
  --rollout-index N          Rollout index for multi-rollout runs (default: none)
  --seed S                   Rollout seed recorded in metadata (default: none)
  --with-learn               Seed/retain a learn-capable lineage; learning is deferred
                             until a post-score --learn-only invocation
  --learn-only               Run one post-score episode; requires --with-learn,
                             --mode synspec, and --golden-objective
  --golden-objective PATH    Harness objective.json consumed by --learn-only
  --strict-exit              Exit nonzero when built != complete
  -h, --help                 Show this help

Container lifecycle: each attempt runs in a FRESH 'docker run --rm' container. Its immutable
ID is captured directly from docker run and ownership-labelled before any exec/inspect/remove,
so no name-recycling race can target another container. Resume works because /workspace and
_ocdata are bind mounts and 'opencode run --continue' reads mounted session state.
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

to_wsl_host_path() {
  local input="$1"
  if [[ "$input" =~ ^[A-Za-z]:\\ ]]; then
    if ! command -v wslpath >/dev/null 2>&1; then
      echo "error: Windows path '$input' requires wslpath" >&2
      return 1
    fi
    wslpath -a "$input"
    return $?
  fi

  # Keep symlinks unresolved until prepare_host_transcript can reject them.
  if command -v realpath >/dev/null 2>&1; then
    realpath -ms "$input"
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
host_transcript=""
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
learn_only=0
golden_objective=""
golden_mount_target=""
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
    --host-transcript)
      require_value "$1" "${2-}"
      host_transcript="$2"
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
    --learn-only)
      learn_only=1
      shift
      ;;
    --golden-objective)
      require_value "$1" "${2-}"
      golden_objective="$2"
      shift 2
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
if [[ "$learn_only" -eq 0 ]]; then
  [[ -n "$host_transcript" ]] ||
    die_usage "--host-transcript is required for a build"
fi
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
if [[ -n "$host_transcript" ]]; then
  host_transcript="$(to_wsl_host_path "$host_transcript")" || exit 2
fi
config="$(to_wsl_path "$config")" || exit 2
if [[ -n "$env_file" ]]; then
  env_file="$(to_wsl_path "$env_file")" || exit 2
fi
if [[ -n "$auth_file" ]]; then
  auth_file="$(to_wsl_path "$auth_file")" || exit 2
fi
if [[ -n "$golden_objective" ]]; then
  golden_objective="$(to_wsl_path "$golden_objective")" || exit 2
fi
if [[ "$learn_only" -eq 1 ]]; then
  [[ "$with_learn" -eq 1 ]] || die_usage "--learn-only requires --with-learn"
  [[ "$mode" == "synspec" ]] || die_usage "--learn-only requires --mode synspec"
  [[ -n "$golden_objective" ]] || die_usage "--learn-only requires --golden-objective"
fi

if [[ -z "$container_name" ]]; then
  safe_task="${task//[^A-Za-z0-9_.-]/-}"
  safe_version="${ss_version//[^A-Za-z0-9_.-]/-}"
  command -v sha256sum >/dev/null 2>&1 ||
    die_usage "sha256sum is required to derive a collision-safe container name"
  workspace_key="$(
    printf '%s' "$workspace" | sha256sum | awk '{print substr($1,1,12)}'
  )"
  container_name="ss-build-${safe_version}-${safe_task}-${mode}-${workspace_key}"
fi
# Include rollout in the human-readable Docker name. Names are never used as
# lifecycle identity (the immutable, ownership-labelled container ID is), but a
# collision must still make docker run fail closed instead of delaying another
# cell. The path hash separates identical labels across campaign roots.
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
image_id=""
expected_build_image_id=""
builder_versions_sha256=""
container_started=0
container_cleanup_failed=0
cleanup_unconfirmed_exit=70
# Immutable id written to a private cidfile, plus a random per-process
# ownership label. No lifecycle operation resolves a mutable Docker name.
container_id=""
container_owner_label="org.sseval.owner"
container_owner_token=""
attempt_logs=()
learn_outcome="not-run"
finished=0
result_write_failed=0
host_capture_active=0
host_transcript_capture_failed=0
host_transcript_sealed=0
shell_lock_dir="${workspace}.ss-build-lock"
container_cidfile="${shell_lock_dir}/container.cid"
shell_lock_owned=0

mkdir -p "$ocdata" || {
  echo "error: could not create ocdata directory: $ocdata" >&2
  exit 2
}
log_dir="$ocdata/ss_build_logs"
mkdir -p "$log_dir" || {
  echo "error: could not create log directory: $log_dir" >&2
  exit 2
}

release_shell_lock() {
  [[ "$shell_lock_owned" -eq 1 ]] || return 0
  rm -f "$shell_lock_dir/owner"
  if ! rmdir "$shell_lock_dir"; then
    echo "error: could not release build lock: $shell_lock_dir" >&2
    return 1
  fi
  shell_lock_owned=0
}

if ! mkdir -m 700 "$shell_lock_dir" 2>/dev/null; then
  echo "error: workspace is already locked by another build: $shell_lock_dir" >&2
  exit 2
fi
shell_lock_owned=1
if ! printf 'pid=%s task=%s mode=%s rollout=%s\n' \
    "$$" "$task" "$mode" "$rollout_index" > "$shell_lock_dir/owner"; then
  release_shell_lock || true
  echo "error: could not write build lock owner: $shell_lock_dir" >&2
  exit 2
fi

main_log="$log_dir/ss_build.log"
# Canonical layout: <run-root>/_ocdata/ss_build_logs/ss_build_result.json (== $log_dir).
result_file="$log_dir/ss_build_result.json"
learn_result_file="$log_dir/learn_result.json"
builder_versions_file="$log_dir/builder_versions.txt"
baseline_snapshot="$log_dir/workspace_baseline.tsv"
current_snapshot="$log_dir/workspace_current.tsv"
if [[ "$learn_only" -eq 1 ]]; then
  : >> "$main_log"
else
  : > "$main_log"
fi

log() {
  printf '[%s] %s\n' "$(utc_now)" "$*" | tee -a "$main_log"
}

trusted_persistence_allowed() {
  if [[ -n "${container_id-}" ||
        "${container_started-0}" -ne 0 ||
        "${container_cleanup_failed-0}" -ne 0 ||
        -e "$container_cidfile" ||
        -L "$container_cidfile" ]]; then
    echo "error: refusing trusted persistence before owned container removal is confirmed" >&2
    result_write_failed=1
    return 1
  fi
  return 0
}

render_change_tree_attestation() {
  # Hash every harvestable change while the build container is stopped. The
  # resulting object is embedded in ss_build_result.json, whose exact bytes are
  # later covered by the host-generated index manifest.
  python3 - "$workspace/synergyspec-selfevolving/changes" <<'PY'
import hashlib
import json
import os
import stat
import sys

ALGORITHM = "sseval-change-tree-sha256-v1"
SKIP = {"archive", ".archive", "_archive"}


def add_field(digest, value):
    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)


def tree_digest(root):
    try:
        root_mode = os.lstat(root).st_mode
        if not stat.S_ISDIR(root_mode) or os.path.islink(root):
            return None
    except OSError:
        return None

    digest = hashlib.sha256()
    digest.update((ALGORITHM + "\0").encode("ascii"))
    pending = [os.path.abspath(root)]
    try:
        while pending:
            current = pending.pop()
            entries = sorted(os.scandir(current), key=lambda item: item.name)
            child_dirs = []
            for entry in entries:
                node_stat = entry.stat(follow_symlinks=False)
                relative = os.path.relpath(entry.path, root).replace(os.sep, "/")
                relative_bytes = relative.encode("utf-8")
                if entry.is_symlink():
                    return None
                if stat.S_ISDIR(node_stat.st_mode):
                    add_field(digest, b"D")
                    add_field(digest, relative_bytes)
                    child_dirs.append(entry.path)
                    continue
                if not stat.S_ISREG(node_stat.st_mode):
                    return None

                before = os.stat(entry.path, follow_symlinks=False)
                file_digest = hashlib.sha256()
                with open(entry.path, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        file_digest.update(chunk)
                    after_fd = os.fstat(fh.fileno())
                after_path = os.stat(entry.path, follow_symlinks=False)
                fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns")
                if any(
                    getattr(before, field, None) != getattr(after_fd, field, None)
                    or getattr(before, field, None)
                    != getattr(after_path, field, None)
                    for field in fields
                ):
                    return None
                add_field(digest, b"F")
                add_field(digest, relative_bytes)
                add_field(digest, file_digest.digest())
            pending.extend(reversed(child_dirs))
    except (OSError, UnicodeError, ValueError):
        return None
    return digest.hexdigest()


changes_root = sys.argv[1]
changes = {}
if os.path.lexists(changes_root):
    try:
        root_stat = os.lstat(changes_root)
        if os.path.islink(changes_root) or not stat.S_ISDIR(root_stat.st_mode):
            raise SystemExit("unsafe changes root")
        entries = sorted(os.scandir(changes_root), key=lambda item: item.name)
    except OSError as exc:
        raise SystemExit(f"cannot inspect changes root: {exc}")
    for entry in entries:
        if entry.name in SKIP:
            continue
        try:
            entry_stat = entry.stat(follow_symlinks=False)
        except OSError as exc:
            raise SystemExit(f"cannot inspect change {entry.name}: {exc}")
        if entry.is_symlink() or not stat.S_ISDIR(entry_stat.st_mode):
            raise SystemExit(f"unsafe change node: {entry.name}")
        value = tree_digest(entry.path)
        if value is None:
            raise SystemExit(f"unsafe or unstable change tree: {entry.name}")
        changes[entry.name] = value

print(json.dumps(
    {
        "schemaVersion": 1,
        "algorithm": ALGORITHM,
        "changes": changes,
    },
    sort_keys=True,
    separators=(",", ":"),
))
PY
}

write_result() {
  # This guard runs before change-tree hashing as well as before the atomic
  # write. A container retaining either rw mount could race both operations.
  trusted_persistence_allowed || return 1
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
  local change_tree_attestation_json
  if ! change_tree_attestation_json="$(render_change_tree_attestation)"; then
    change_tree_attestation_json="null"
    if [[ "$built" == "complete" ]]; then
      built="failed"
      success="false"
      last_exit_code=1
      last_reason="change_tree_attestation_failed"
    fi
  fi

  # Atomic write: render to a temp file then move into place so a kill mid-write
  # never leaves a truncated/half-written result record.
  local tmp_result="${result_file}.tmp.$$"
  if ! cat > "$tmp_result" <<EOF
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
  "image_id": "$(json_escape "$image_id")",
  "builder_versions_file": "$(json_escape "$builder_versions_file")",
  "builder_versions_sha256": "$(json_escape "$builder_versions_sha256")",
  "change_tree_attestation": $change_tree_attestation_json,
  "workspace": "$(json_escape "$workspace")",
  "ocdata": "$(json_escape "$ocdata")",
  "host_transcript": "$(json_escape "$host_transcript")",
  "workspace_lock": "$(json_escape "$shell_lock_dir")",
  "config": "$(json_escape "$config")",
  "env_file": "$(json_escape "$env_file")",
  "auth_file": "$(json_escape "$auth_file")",
  "started_at": "$(json_escape "$started_at")",
  "finished_at": "$(json_escape "$finished_at")",
  "logs": [$logs_json]
}
EOF
  then
    echo "error: could not render build result: $tmp_result" >&2
    rm -f "$tmp_result"
    result_write_failed=1
    return 1
  fi
  if mv -f "$tmp_result" "$result_file" 2>/dev/null; then
    return 0
  fi
  if cp -f "$tmp_result" "$result_file" 2>/dev/null; then
    rm -f "$tmp_result"
    return 0
  fi
  echo "error: could not persist build result: $result_file" >&2
  rm -f "$tmp_result"
  result_write_failed=1
  return 1
}

write_learn_result() {
  trusted_persistence_allowed || return 1
  # Update only learning fields in the existing build record. A post-score
  # invocation must never replace the already-attested build status with its
  # own freshly initialized defaults.
  local objective_hash=""
  if [[ -f "$golden_objective" ]]; then
    objective_hash="$(sha256sum "$golden_objective" | awk '{print $1}')"
  fi
  python3 - \
    "$result_file" "$learn_result_file" "$learn_outcome" "$last_reason" \
    "$golden_objective" "$objective_hash" "$(utc_now)" <<'PY'
import json
import os
import sys

build_path, learn_path, outcome, reason, objective, digest, completed = sys.argv[1:]
try:
    with open(build_path, encoding="utf-8") as fh:
        build = json.load(fh)
except (OSError, ValueError) as exc:
    raise SystemExit(f"cannot update missing/malformed build result: {exc}")
if not isinstance(build, dict):
    raise SystemExit("cannot update non-object build result")

evidence = {
    "objectivePath": objective or None,
    "objectiveSha256": digest or None,
    "completedAt": completed,
}
build["learn_outcome"] = outcome
build["learn_last_reason"] = reason
build["learn_evidence"] = evidence

learn = {
    "schemaVersion": 1,
    "outcome": outcome,
    "reason": reason,
    **evidence,
}
for path, value in ((build_path, build), (learn_path, learn)):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(value, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
PY
}

read_container_cidfile() {
  python3 - "$container_cidfile" <<'PY'
import os
import re
import stat
import sys

path = sys.argv[1]
flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
flags |= getattr(os, "O_NOFOLLOW", 0)
try:
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SystemExit(1)
        raw = os.read(fd, 68)
    finally:
        os.close(fd)
except OSError:
    raise SystemExit(1)
match = re.fullmatch(rb"([0-9a-fA-F]{64})(?:\r?\n)?", raw)
if match is None:
    raise SystemExit(1)
print(match.group(1).decode("ascii").lower())
PY
}

recover_owned_container_id() {
  # A docker client can lose or garble its response after the daemon has
  # created the container. The random ownership label is therefore the only
  # safe fallback when the private cidfile is unavailable.
  local listed line recovered="" count=0
  docker info >/dev/null 2>&1 || return 2
  listed="$(
    docker ps -aq --no-trunc \
      --filter "label=${container_owner_label}=${container_owner_token}" \
      2>/dev/null
  )" || return 2
  while IFS= read -r line; do
    line="${line//$'\r'/}"
    [[ -n "$line" ]] || continue
    [[ "$line" =~ ^[0-9a-fA-F]{64}$ ]] || return 3
    recovered="${line,,}"
    count=$((count + 1))
  done <<< "$listed"
  if [[ "$count" -eq 0 ]]; then
    return 1
  fi
  [[ "$count" -eq 1 ]] || return 3
  printf '%s' "$recovered"
}

clear_confirmed_container_state() {
  # Retain the cidfile as quarantine evidence until daemon-backed absence has
  # been established. A failure to remove it also keeps the workspace lock.
  if [[ -e "$container_cidfile" || -L "$container_cidfile" ]]; then
    if ! rm -f -- "$container_cidfile"; then
      container_cleanup_failed=1
      log "ERROR: could not remove private container cidfile after confirmed cleanup"
      return 1
    fi
  fi
  container_id=""
  container_started=0
  container_cleanup_failed=0
  return 0
}

cleanup_container() {
  # Force-remove guarantees the in-container opencode process dies; combined with the
  # per-attempt fresh-container model this eliminates the orphaning bug where 'timeout'
  # killed only the exec CLIENT while in-container opencode kept running.
  # Remove by the immutable ID written by docker run, never by name. Recheck the
  # random ownership label before destructive cleanup as a second fail-closed
  # guard against ever acting on a container this process did not create.
  local recovered_id recovery_rc cid_id
  if [[ -z "${container_id-}" &&
        ( -e "$container_cidfile" || -L "$container_cidfile" ) ]]; then
    # Covers a signal arriving after Docker created the cidfile but before the
    # client command returned and start_fresh_container set its state flag.
    container_started=1
    cid_id="$(read_container_cidfile 2>/dev/null || true)"
    if [[ "$cid_id" =~ ^[0-9a-f]{64}$ ]]; then
      container_id="$cid_id"
    fi
  fi
  if [[ -z "${container_id-}" &&
        "${container_started-0}" -ne 0 ]]; then
    if recovered_id="$(recover_owned_container_id)"; then
      container_id="$recovered_id"
    else
      recovery_rc=$?
      if [[ "$recovery_rc" -eq 1 ]]; then
        # The daemon is reachable and the unique label has no matches.
        clear_confirmed_container_state
        return $?
      fi
      container_cleanup_failed=1
      log "ERROR: cannot recover exactly one immutable id for the potentially live owned container"
      return 1
    fi
  fi
  if [[ -z "${container_id-}" ]]; then
    if [[ "${container_cleanup_failed-0}" -ne 0 ||
          -e "$container_cidfile" ||
          -L "$container_cidfile" ]]; then
      container_cleanup_failed=1
      log "ERROR: cannot confirm removal of an owned container without its immutable id"
      return 1
    fi
    return 0
  fi

  local owned_id="$container_id"
  local actual_owner
  if ! actual_owner="$(
    docker inspect -f \
      "{{ index .Config.Labels \"$container_owner_label\" }}" \
      "$owned_id" 2>/dev/null
  )"; then
    local existing_ids
    if ! docker info >/dev/null 2>&1 ||
        ! existing_ids="$(
          docker ps -a --no-trunc --format '{{.ID}}' 2>/dev/null
        )"; then
      container_cleanup_failed=1
      log "ERROR: Docker is unreachable; cannot confirm removal of owned container ${owned_id:0:12}"
      return 1
    fi
    if printf '%s\n' "$existing_ids" | grep -Fxq "$owned_id"; then
      container_cleanup_failed=1
      log "ERROR: owned container ${owned_id:0:12} still exists but cannot be ownership-inspected"
      return 1
    fi
    clear_confirmed_container_state
    return $?
  fi
  if [[ "$actual_owner" != "$container_owner_token" ]]; then
    container_cleanup_failed=1
    log "ERROR: refusing cleanup of container id ${owned_id:0:12}: ownership label mismatch"
    return 1
  fi
  if ! docker rm -f "$owned_id" >/dev/null 2>&1; then
    container_cleanup_failed=1
    log "ERROR: docker rm failed for owned container ${owned_id:0:12}"
    return 1
  fi

  # `docker inspect` failing is evidence of absence only while the daemon is
  # demonstrably reachable. Otherwise a daemon outage would be mistaken for a
  # stopped container and host-trusted files could be written through live rw
  # mounts.
  local remaining_ids
  if ! docker info >/dev/null 2>&1 ||
      ! remaining_ids="$(
        docker ps -a --no-trunc --format '{{.ID}}' 2>/dev/null
      )"; then
    container_cleanup_failed=1
    log "ERROR: Docker is unreachable; cannot confirm removal of owned container ${owned_id:0:12}"
    return 1
  fi
  if docker inspect "$owned_id" >/dev/null 2>&1 ||
      printf '%s\n' "$remaining_ids" | grep -Fxq "$owned_id"; then
    container_cleanup_failed=1
    log "ERROR: owned container ${owned_id:0:12} still exists after cleanup"
    return 1
  fi

  clear_confirmed_container_state
}

exit_by_policy() {
  if [[ "$container_cleanup_failed" -ne 0 ]]; then
    exit "$cleanup_unconfirmed_exit"
  fi
  if [[ "$result_write_failed" -ne 0 ||
        "$host_transcript_capture_failed" -ne 0 ]]; then
    exit 1
  fi
  if [[ "$strict_exit" -eq 1 && "$built" != "complete" ]]; then
    exit 1
  fi
  exit 0
}

runtime_fail() {
  local reason="$1"
  local code="${2:-1}"
  if [[ "$learn_only" -eq 1 ]]; then
    learn_outcome="error"
    last_reason="$reason"
    last_exit_code="$code"
    log "ERROR: $reason"
    if ! cleanup_container; then
      result_write_failed=1
      # Keep the lock: the unconfirmed container may still hold both rw mounts.
      exit "$cleanup_unconfirmed_exit"
    fi
    write_learn_result || true
    release_shell_lock || true
    exit "$code"
  fi
  built="failed"
  success="false"
  last_reason="$reason"
  last_exit_code="$code"
  log "ERROR: $reason"
  # Finalize as a hard failure (do not let finish() reclassify to partial). Set the
  # guard so the EXIT trap's finish() is a no-op, then exit by policy.
  finished=1
  if ! cleanup_container; then
    result_write_failed=1
    # Do not seal/hash/write or release the lock while a container may live.
    exit_by_policy
  fi
  seal_host_transcript || true
  write_result
  release_shell_lock || true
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

# In synspec mode a clean first attempt often means "artifacts proposed" with
# no code yet — a clean exit alone must NOT count as built. An implementation
# exists when packaging or a source tree is present outside the SS dirs.
workspace_has_implementation() {
  [[ -f "$workspace/pyproject.toml" || -f "$workspace/setup.py" || -d "$workspace/src" ]]
}

# Post-build isolation assertion for the paired control arm. `direct` means "same agent,
# no SynergySpec": if the SS tree or the opencode synspec-* command surface ever appears
# in a direct workspace, the arm is contaminated and its number would silently measure
# prompt choice instead of presence-of-SynergySpec. Fail the cell rather than publish it.
# No-op in synspec mode.
assert_direct_workspace_clean() {
  [[ "$mode" == "direct" ]] || return 0

  local hits=() d f
  for d in ".synergyspec-selfevolving" "synergyspec-selfevolving"; do
    if [[ -e "$workspace/$d" ]]; then
      hits+=("$d")
    fi
  done
  for f in "$workspace"/.opencode/command/synspec-*; do
    # An unmatched glob expands to itself; -e filters that out.
    [[ -e "$f" ]] || continue
    hits+=(".opencode/command/$(basename "$f")")
  done

  if [[ "${#hits[@]}" -gt 0 ]]; then
    runtime_fail "direct-mode (control arm) workspace contains SynergySpec artifacts: ${hits[*]}" 3
  fi
  return 0
}

path_is_within() {
  local candidate="$1"
  local base="$2"
  [[ "$candidate" == "$base" || "$candidate" == "$base/"* ]]
}

host_transcript_fail() {
  host_transcript_capture_failed=1
  runtime_fail "$1" "${2:-2}"
}

prepare_host_transcript() {
  [[ "$learn_only" -eq 0 ]] || return 0
  if path_is_within "$host_transcript" "$workspace" ||
      path_is_within "$host_transcript" "$ocdata"; then
    host_transcript_fail \
      "host transcript must be outside the mounted workspace and ocdata: $host_transcript" \
      2
  fi
  if [[ -L "$host_transcript" ]]; then
    host_transcript_fail \
      "host transcript must not be a symbolic link: $host_transcript" 2
  fi
  local parent
  parent="$(dirname "$host_transcript")"
  mkdir -p "$parent" ||
    host_transcript_fail "could not create host transcript directory: $parent" 2
  # Re-resolve after mkdir so a parent symlink cannot redirect the capture into
  # either rw mount (or any other location than the requested host path).
  local resolved_host_transcript
  resolved_host_transcript="$(to_wsl_path "$host_transcript")" ||
    host_transcript_fail "could not resolve host transcript: $host_transcript" 2
  if path_is_within "$host_transcript" "$workspace" ||
      path_is_within "$host_transcript" "$ocdata" ||
      path_is_within "$resolved_host_transcript" "$workspace" ||
      path_is_within "$resolved_host_transcript" "$ocdata"; then
    host_transcript_fail \
      "host transcript resolves inside the mounted workspace or ocdata: $host_transcript" \
      2
  fi
  if [[ "$resolved_host_transcript" != "$host_transcript" ]]; then
    host_transcript_fail \
      "host transcript path contains a symbolic-link redirect: $host_transcript" 2
  fi
  host_transcript="$resolved_host_transcript"
  if [[ -L "$host_transcript" || ( -e "$host_transcript" && ! -f "$host_transcript" ) ]]; then
    host_transcript_fail \
      "host transcript is not a regular host file: $host_transcript" 2
  fi
  (
    umask 077
    : > "$host_transcript"
  ) || host_transcript_fail \
    "could not initialize host transcript: $host_transcript" 2
  chmod 600 "$host_transcript" ||
    host_transcript_fail "could not protect host transcript: $host_transcript" 2
}

seal_host_transcript() {
  [[ "$learn_only" -eq 0 ]] || return 0
  [[ "$host_transcript_sealed" -eq 0 ]] || return 0
  host_transcript_sealed=1
  if [[ ! -f "$host_transcript" || ! -s "$host_transcript" ]]; then
    echo "error: host transcript is absent or empty: $host_transcript" >&2
    host_transcript_capture_failed=1
    return 1
  fi
  if ! chmod 400 "$host_transcript"; then
    echo "error: could not seal host transcript read-only: $host_transcript" >&2
    host_transcript_capture_failed=1
    return 1
  fi
  return 0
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

  if [[ "$host_capture_active" -eq 1 ]]; then
    timeout --signal=TERM --kill-after=30s "${timeout_seconds}s" "${cmd[@]}" 2>&1 |
      tee -a "$log_file" "$main_log" "$host_transcript"
    local pipeline_status=("${PIPESTATUS[@]}")
    if [[ "${pipeline_status[1]}" -ne 0 ]]; then
      host_transcript_capture_failed=1
      return 125
    fi
    return "${pipeline_status[0]}"
  fi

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

  # A ZERO exit is not a provider failure, so the keyword heuristics below must not
  # run on it: they scan the WHOLE tee'd transcript (the agent's own prose and tool
  # output), so a task that merely mentions truncation / max tokens / "unexpected end"
  # would demote a clean, working attempt to a retryable one — burning the remaining
  # attempts and mislabelling built/last_reason in ss_build_result.json.
  if [[ "$code" -eq 0 ]]; then
    return 1
  fi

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

  # Stop and positively confirm absence before reading mutable workspace state,
  # sealing the transcript, hashing the change tree, or writing trusted JSON.
  if ! cleanup_container; then
    result_write_failed=1
    return 1
  fi

  if [[ "$built" != "complete" ]]; then
    if [[ -f "$baseline_snapshot" ]] && workspace_changed_since_init; then
      built="partial"
    else
      built="failed"
    fi
    success="false"
  fi

  seal_host_transcript || true
  write_result
  if ! release_shell_lock; then
    result_write_failed=1
  fi
}

# rec #2: ALWAYS finalize. The trap fires on normal EXIT and on INT/TERM (e.g. a
# host-side 'timeout' or operator abort), so cleanup + trusted finalization always run
# and no in-container build process survives. finish() is guarded against double-run, and
# runtime_fail()/the main path also call it explicitly so the exit policy still applies.
on_signal() {
  log "Received termination signal; finalizing"
  finish
  # Re-raise default disposition isn't necessary; we exit by policy below.
  exit_by_policy
}
on_exit() {
  local prior_status=$?
  finish || true
  if [[ "$container_cleanup_failed" -ne 0 ]]; then
    trap - EXIT
    exit "$cleanup_unconfirmed_exit"
  fi
  return "$prior_status"
}
on_learn_exit() {
  local prior_status=$?
  if ! cleanup_container; then
    log "ERROR: leaving workspace lock in place because container removal is unconfirmed"
    trap - EXIT
    exit "$cleanup_unconfirmed_exit"
  fi
  if ! release_shell_lock; then
    prior_status=1
  fi
  return "$prior_status"
}
trap on_exit EXIT
trap on_signal INT TERM

log "Starting smoke build wrapper for task=$task mode=$mode image=$image"

prepare_host_transcript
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
command -v python3 >/dev/null 2>&1 || runtime_fail "python3 is not available on PATH" 127
container_owner_token="$(
  python3 -c 'import secrets; print(secrets.token_hex(32))'
)" || runtime_fail "could not generate container ownership token" 127
[[ "$container_owner_token" =~ ^[0-9a-f]{64}$ ]] ||
  runtime_fail "generated container ownership token is invalid" 127
if [[ ! -f "$config/.gitignore" ]]; then
  log "WARNING: config directory has no .gitignore; opencode may require one even though the mount is read-only"
fi

# rec #1 (orphaning) + rec #--rm contract: each attempt runs in its OWN fresh container.
# build_docker_run_cmd assembles the canonical 'docker run' argv. Lifecycle operations use
# only the immutable ID from a private cidfile, verified against a random ownership label.
build_docker_run_cmd() {
  # Emits into the global array 'docker_run'. Preserves the three-mount shape, optional
  # --auth-file mount, telemetry env vars, and optional port publish exactly as before.
  docker_run=(
    docker run -d --rm --cidfile "$container_cidfile" --name "$container_name"
    --label "${container_owner_label}=${container_owner_token}"
  )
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
  if [[ "$learn_only" -eq 1 ]]; then
    [[ -n "$golden_mount_target" ]] ||
      runtime_fail "post-score objective mount target was not prepared" 2
    docker_run+=(-v "${golden_objective}:${golden_mount_target}:ro")
  fi
  if [[ -n "$port" ]]; then
    if [[ "$port" == *:* ]]; then
      docker_run+=(-p "$port")
    else
      docker_run+=(-p "${port}:${port}")
    fi
  fi
  docker_run+=("$image" sleep infinity)
  assert_mount_contract
}

# Isolation contract, asserted rather than merely documented: the agent container gets
# Exactly three ordinary mounts: /workspace rw, opencode config ro, and opencode
# data rw. --auth-file adds one read-only credential mount. A --learn-only
# process adds one read-only golden-objective mount directly over its canonical
# evidence path, so the evolving agent cannot rewrite its own reward. Nothing
# else may be bind-mounted silently.
assert_mount_contract() {
  local mounts=() i
  for ((i = 0; i < ${#docker_run[@]}; i++)); do
    [[ "${docker_run[i]}" == "-v" ]] || continue
    mounts+=("${docker_run[i + 1]}")
  done

  local expected=3
  if [[ -n "$auth_file" ]]; then
    expected=$((expected + 1))
  fi
  if [[ "$learn_only" -eq 1 ]]; then
    expected=$((expected + 1))
  fi
  if [[ "${#mounts[@]}" -ne "$expected" ]]; then
    runtime_fail "mount contract violated: expected $expected bind mount(s), got ${#mounts[@]}" 2
  fi
  [[ "${mounts[0]}" == "${workspace}:/workspace:rw" ]] ||
    runtime_fail "mount contract violated: first mount must be the run workspace rw" 2
  [[ "${mounts[1]}" == "${config}:/home/builder/.config/opencode:ro" ]] ||
    runtime_fail "mount contract violated: the opencode config mount must be read-only" 2
  [[ "${mounts[2]}" == "${ocdata}:/home/builder/.local/share/opencode:rw" ]] ||
    runtime_fail "mount contract violated: third mount must be the run _ocdata rw" 2
  local optional_index=3
  if [[ -n "$auth_file" ]]; then
    [[ "${mounts[optional_index]}" == "${auth_file}:/home/builder/.local/share/opencode/auth.json:ro" ]] ||
      runtime_fail "mount contract violated: the credential mount must be the declared --auth-file, read-only" 2
    optional_index=$((optional_index + 1))
  fi
  if [[ "$learn_only" -eq 1 ]]; then
    [[ "${mounts[optional_index]}" == "${golden_objective}:${golden_mount_target}:ro" ]] ||
      runtime_fail "mount contract violated: golden objective must be mounted read-only" 2
  fi
  return 0
}

exec_base=()

set_exec_base() {
  [[ -n "$container_id" ]] ||
    runtime_fail "cannot construct docker exec command without a container id" 3
  exec_base=(
    docker exec
    -e SYNERGYSPEC_SELFEVOLVING_TELEMETRY=0
    -e SYNERGYSPEC_TELEMETRY=0
    -e DO_NOT_TRACK=1
    -w /workspace
    "$container_id"
  )
}

# Start a fresh --rm container. A pre-existing name makes docker run fail;
# it is never inspected or removed because mutable names are not ownership.
start_fresh_container() {
  if ! cleanup_container; then
    return "$cleanup_unconfirmed_exit"
  fi
  container_id=""
  # Docker refuses an existing cidfile. It may be removed only after the prior
  # container's absence has been confirmed by cleanup_container.
  if ! rm -f -- "$container_cidfile"; then
    container_cleanup_failed=1
    log "ERROR: could not prepare private container cidfile"
    return "$cleanup_unconfirmed_exit"
  fi

  build_docker_run_cmd
  log "Starting fresh --rm build container with canonical workspace/config/ocdata mounts"
  local out rc emitted_id cid_id recovered_id recovery_rc
  # Set this before invoking the client. INT/TERM may be delivered as soon as
  # the foreground command returns, before Bash executes the next assignment.
  # Cleanup must therefore assume a container may exist throughout the call.
  container_started=1
  container_cleanup_failed=0
  out="$("${docker_run[@]}" 2>> "$main_log")"
  rc=$?
  # Until daemon-backed absence is proved, fail closed: even a nonzero or
  # malformed client response can arrive after container creation.

  emitted_id="${out//$'\r'/}"
  emitted_id="${emitted_id//$'\n'/}"
  cid_id="$(read_container_cidfile 2>/dev/null || true)"
  if [[ "$cid_id" =~ ^[0-9a-f]{64}$ ]]; then
    container_id="$cid_id"
  elif recovered_id="$(recover_owned_container_id)"; then
    container_id="$recovered_id"
    log "WARNING: recovered new container id from its unique ownership label"
  else
    recovery_rc=$?
    if [[ "$recovery_rc" -eq 1 ]]; then
      # Reachable daemon plus zero ownership-label matches proves that no
      # container from this invocation remains.
      if ! clear_confirmed_container_state; then
        return "$cleanup_unconfirmed_exit"
      fi
      if [[ "$rc" -ne 0 ]]; then
        log "ERROR: docker run failed for $image (rc=$rc)"
        return "$rc"
      fi
      log "ERROR: docker run succeeded without a recoverable immutable container id"
      return 3
    fi
    container_cleanup_failed=1
    log "ERROR: docker run response was ambiguous and owned-container recovery could not be confirmed"
    return "$cleanup_unconfirmed_exit"
  fi

  if [[ ! "$emitted_id" =~ ^[0-9a-fA-F]{64}$ ]]; then
    log "WARNING: docker run stdout was malformed; using the private cidfile identity"
  elif [[ "${emitted_id,,}" != "$container_id" ]]; then
    log "ERROR: docker run stdout and private cidfile identities disagree"
    if ! cleanup_container; then
      return "$cleanup_unconfirmed_exit"
    fi
    return 3
  fi

  if [[ "$rc" -ne 0 ]]; then
    log "ERROR: docker run failed for $image (rc=$rc); removing any owned container"
    if ! cleanup_container; then
      return "$cleanup_unconfirmed_exit"
    fi
    return "$rc"
  fi
  local actual_owner current_image_id
  actual_owner="$(
    docker inspect -f \
      "{{ index .Config.Labels \"$container_owner_label\" }}" \
      "$container_id" 2>/dev/null || true
  )"
  if [[ "$actual_owner" != "$container_owner_token" ]]; then
    runtime_fail "new build container ownership label is missing or invalid" 3
  fi
  set_exec_base
  current_image_id="$(docker inspect -f '{{.Image}}' "$container_id" 2>/dev/null || true)"
  if [[ -z "$current_image_id" ]]; then
    runtime_fail "could not resolve immutable image id for $container_name" 3
  fi
  if [[ "$learn_only" -eq 1 ]]; then
    if [[ -z "$expected_build_image_id" || "$current_image_id" != "$expected_build_image_id" ]]; then
      runtime_fail "post-score learner image differs from scored build image: expected=$expected_build_image_id actual=$current_image_id" 3
    fi
  else
    if [[ -n "$image_id" && "$image_id" != "$current_image_id" ]]; then
      runtime_fail "builder image id changed during one cell: $image_id -> $current_image_id" 3
    fi
    image_id="$current_image_id"
    local versions_tmp="${builder_versions_file}.tmp.$$"
    if ! docker exec "$container_id" cat /opt/ss-smoke-versions.txt \
      > "$versions_tmp" 2>> "$main_log"; then
      rm -f "$versions_tmp"
      runtime_fail "builder image has no readable /opt/ss-smoke-versions.txt" 3
    fi
    local version_check
    if ! version_check="$(
      python3 - "$versions_tmp" "$ss_version" <<'PY'
import sys

path, expected = sys.argv[1:]
values = {}
duplicates = set()
malformed = []
try:
    with open(path, encoding="utf-8-sig", newline=None) as fh:
        lines = fh.read().splitlines()
except (OSError, UnicodeError) as exc:
    raise SystemExit(f"unreadable builder version manifest: {exc}")

for line_number, line in enumerate(lines, 1):
    if not line.strip():
        continue
    if "=" not in line:
        malformed.append(str(line_number))
        continue
    key, value = (part.strip() for part in line.split("=", 1))
    if not key or not value:
        malformed.append(str(line_number))
        continue
    if key in values:
        duplicates.add(key)
    else:
        values[key] = value

errors = []
if malformed:
    errors.append("malformed line(s): " + ", ".join(malformed))
if duplicates:
    errors.append("duplicate key(s): " + ", ".join(sorted(duplicates)))
for key in ("synergyspec-selfevolving", "ss_version_requested"):
    actual = values.get(key)
    if actual is None:
        errors.append(f"missing {key}")
    elif actual != expected:
        errors.append(f"{key}={actual!r}, expected {expected!r}")
if errors:
    raise SystemExit("; ".join(errors))
PY
    )"; then
      rm -f "$versions_tmp"
      runtime_fail \
        "builder image version manifest does not attest --ss-version $ss_version: $version_check" 3
    fi
    mv -f "$versions_tmp" "$builder_versions_file"
    builder_versions_sha256="$(
      sha256sum "$builder_versions_file" | awk '{print $1}'
    )"
    if [[ -z "$builder_versions_sha256" ]]; then
      runtime_fail "could not hash builder version manifest" 3
    fi
  fi
  log "Container started: ${container_id:0:12}"
  return 0
}

# opencode's plugin auto-loader background-installs the local dashboard
# plugin's deps into /workspace/.opencode/node_modules; on a drvfs (9p)
# /workspace bind mount chmod(2) is unsupported, so npm aborts with EPERM
# (WARN "background dependency install failed") and stalls attempt 1 ~70s.
# There is no opencode.json switch for this — redirect the install target
# onto container-local overlayfs instead. The symlink is skipped by the
# scoring copytree (symlinks are excluded) and keeps the workspace stable
# after the baseline snapshot. Best-effort: plugin deps are optional.
# Mode-independent: this is opencode's own dir, carries no SynergySpec surface,
# and both arms run opencode — so both arms get the identical treatment.
redirect_opencode_node_modules() {
  local init_log="$1"
  local nm_cmd=("${exec_base[@]}" bash -lc 'mkdir -p /workspace/.opencode /tmp/oc-node_modules && rm -rf /workspace/.opencode/node_modules && ln -sfn /tmp/oc-node_modules /workspace/.opencode/node_modules')
  run_logged_command "redirect .opencode/node_modules off 9p" 30 "$init_log" "${nm_cmd[@]}" || true
}

# prepare_direct_workspace: the DIRECT arm's per-attempt container prep. It deliberately
# does NOT run 'synergyspec-selfevolving init' — direct is the paired ablation control
# ("same agent, no SynergySpec"), and opencode auto-loads project-local
# .opencode/command/*.md and .opencode/skills/ from its cwd, so initializing SS into
# /workspace would hand the control arm the whole SynergySpec command surface and turn
# the synspec-vs-direct delta into a comparison of prompts. The baseline snapshot that
# ensure_synspec_init takes for synspec is taken here instead, so finish()'s
# partial-vs-failed classification (workspace_changed_since_init) still works.
prepare_direct_workspace() {
  local init_log="$log_dir/init.log"
  : > "$init_log"
  redirect_opencode_node_modules "$init_log"
  if [[ ! -f "$baseline_snapshot" ]]; then
    snapshot_workspace "$baseline_snapshot"
    log "Direct control arm: no SynergySpec init; workspace baseline captured"
  fi
  return 0
}

# ensure_synspec_init: idempotently initialize the SynergySpec tree inside the fresh
# container. Because /workspace is a bind mount, the SS tree persists across attempts; we
# only run init when the tree is absent OR (defensively) with --force as before. The
# baseline snapshot is captured once, after the first successful init.
# SYNSPEC MODE ONLY — every call site must be mode-guarded (see prepare_direct_workspace).
ensure_synspec_init() {
  local init_log="$log_dir/init.log"
  : > "$init_log"
  local init_cmd=("${exec_base[@]}" synergyspec-selfevolving init --tools opencode --force .)
  run_logged_command "synergyspec init" 300 "$init_log" "${init_cmd[@]}"
  local rc=$?
  if [[ "$rc" -ne 0 ]]; then
    return "$rc"
  fi
  redirect_opencode_node_modules "$init_log"
  # rec #6: when --with-learn is set, seed the canonical self-evolution policy
  # lineage (baked into the image at $SS_POLICY_SEED by builder.Dockerfile) into
  # the workspace so the loop-v2 episode starts from a baseline/lineage instead of
  # an empty policy. Only when the lineage is absent; safe no-op otherwise. Behind
  # --with-learn so default runs are unaffected.
  if [[ "$with_learn" -eq 1 ]]; then
    local seed_cmd=("${exec_base[@]}" bash -lc '
valid_lineage() {
  root="$1"
  [ -d "$root" ] &&
    [ ! -L "$root" ] &&
    [ -d "$root/policy" ] &&
    [ ! -L "$root/policy" ] &&
    [ -z "$(find "$root" -type l -print -quit)" ] &&
    [ -n "$(find "$root/policy" -type f -print -quit)" ]
}
seed="${SS_POLICY_SEED:-/opt/ss-policy-seed}/self-evolution"
dest=/workspace/.synergyspec-selfevolving/self-evolution
if [ -e "$dest" ]; then
  valid_lineage "$dest" || {
    echo "existing policy lineage is empty, partial, or linked: $dest" >&2
    exit 41
  }
  echo "retained validated workspace policy lineage"
elif valid_lineage "$seed"; then
  mkdir -p "$(dirname "$dest")" &&
    cp -r "$seed" "$dest" &&
    valid_lineage "$dest" || {
      echo "policy seed copy failed validation" >&2
      exit 42
    }
  echo "seeded policy lineage from $seed"
else
  echo "canonical policy seed is empty, partial, or linked: $seed" >&2
  exit 43
fi')
    run_logged_command "seed policy lineage" 60 "$init_log" "${seed_cmd[@]}" ||
      return $?
  fi
  if [[ ! -f "$baseline_snapshot" ]]; then
    snapshot_workspace "$baseline_snapshot"
    log "SynergySpec initialized with telemetry disabled (baseline captured)"
  else
    log "SynergySpec re-initialized in fresh container (baseline preserved)"
  fi
  return 0
}

golden_objective_is_verified() {
  python3 - \
    "$golden_objective" "$result_file" "$task" "$ss_version" "$mode" \
    "$rollout_index" "$model" "$seed" "$workspace" <<'PY'
import json
import hashlib
import math
import os
import posixpath
import re
import stat
import sys
from pathlib import Path

REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

def is_reparse(info):
    return bool(
        getattr(info, "st_file_attributes", 0) & REPARSE_POINT
    )

def fingerprint(info):
    return (
        info.st_dev,
        info.st_ino,
        stat.S_IFMT(info.st_mode),
        info.st_nlink,
        info.st_size,
        getattr(info, "st_mtime_ns", int(info.st_mtime * 1_000_000_000)),
    )

def assert_safe_parents(path):
    target = Path(os.path.abspath(path))
    for parent in reversed(target.parents):
        info = os.lstat(parent)
        if (
            stat.S_ISLNK(info.st_mode)
            or is_reparse(info)
            or not stat.S_ISDIR(info.st_mode)
        ):
            raise SystemExit(f"unsafe linked/non-directory parent: {parent}")

def stream_stable_file(path, label, on_size, on_chunk):
    path = os.path.abspath(path)
    assert_safe_parents(path)
    path_before = os.lstat(path)
    if (
        stat.S_ISLNK(path_before.st_mode)
        or is_reparse(path_before)
        or not stat.S_ISREG(path_before.st_mode)
        or path_before.st_nlink != 1
    ):
        raise SystemExit(f"{label} is not a regular non-linked file")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise SystemExit(f"cannot open {label} safely: {exc}")
    try:
        descriptor_before = os.fstat(fd)
        if (
            not stat.S_ISREG(descriptor_before.st_mode)
            or is_reparse(descriptor_before)
            or descriptor_before.st_nlink != 1
            or fingerprint(descriptor_before) != fingerprint(path_before)
        ):
            raise SystemExit(f"{label} changed before descriptor read")
        on_size(descriptor_before.st_size)
        total_read = 0
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            total_read += len(chunk)
            on_chunk(chunk)
        descriptor_after = os.fstat(fd)
    finally:
        os.close(fd)
    path_after = os.lstat(path)
    if (
        fingerprint(descriptor_before) != fingerprint(descriptor_after)
        or fingerprint(descriptor_after) != fingerprint(path_after)
        or is_reparse(path_after)
        or not stat.S_ISREG(path_after.st_mode)
        or path_after.st_nlink != 1
        or total_read != descriptor_before.st_size
    ):
        raise SystemExit(f"{label} changed while being read")
    return total_read

def stable_file_bytes(path, label):
    chunks = []
    stream_stable_file(path, label, lambda _size: None, chunks.append)
    return b"".join(chunks)

def load_stable_json(path, label):
    raw = stable_file_bytes(path, label)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise SystemExit(f"{label} is malformed: {exc}")

obj = load_stable_json(sys.argv[1], "objective")
if not isinstance(obj, dict):
    raise SystemExit("objective must be a JSON object")
build = load_stable_json(sys.argv[2], "build result")
if not isinstance(build, dict):
    raise SystemExit("build result must be a JSON object")

schema_version = obj.get("schemaVersion")
if (
    isinstance(schema_version, bool)
    or not isinstance(schema_version, int)
    or schema_version < 3
):
    raise SystemExit("objective schemaVersion must be at least 3")
if obj.get("physicalCellAttested") is not True:
    raise SystemExit("objective physical cell is not attested")
digest_fields = (
    "buildResultSha256",
    "scoreResultSha256",
    "leakResultSha256",
    "workspaceSha256",
    "hostTranscriptSha256",
)
for key in digest_fields:
    value = obj.get(key)
    if (
        not isinstance(value, str)
        or re.fullmatch(r"[0-9a-f]{64}", value.lower()) is None
    ):
        raise SystemExit(f"objective {key} is missing or invalid")

def portable_path(value):
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip().replace("\\", "/")
    match = re.match(r"^/mnt/([A-Za-z])(?:/(.*))?$", value)
    if match:
        value = f"{match.group(1)}:/{match.group(2) or ''}"
    value = posixpath.normpath(value)
    if re.match(r"^[A-Za-z]:/", value):
        return value.casefold()
    return value

def same_path(actual, expected):
    return portable_path(actual) == portable_path(expected)

def file_digest(path):
    digest = hashlib.sha256()
    stream_stable_file(
        path,
        f"attested file {path}",
        lambda _size: None,
        digest.update,
    )
    return digest.hexdigest()

def assert_safe_directory(path):
    path = os.path.abspath(path)
    assert_safe_parents(path)
    info = os.lstat(path)
    if (
        stat.S_ISLNK(info.st_mode)
        or is_reparse(info)
        or not stat.S_ISDIR(info.st_mode)
    ):
        raise SystemExit(f"unsafe attested directory: {path}")
    return info

def tree_digest(root):
    root = os.path.abspath(root)
    root_before = assert_safe_directory(root)
    digest = hashlib.sha256()
    def walk_error(exc):
        raise SystemExit(f"cannot traverse attested tree {root}: {exc}")
    for dirpath, dirnames, filenames in os.walk(
        root, topdown=True, onerror=walk_error
    ):
        assert_safe_directory(dirpath)
        dirnames.sort()
        filenames.sort()
        for name in dirnames:
            path = os.path.join(dirpath, name)
            assert_safe_directory(path)
            relative = os.path.relpath(path, root).replace(os.sep, "/").encode()
            digest.update(b"D\0")
            digest.update(len(relative).to_bytes(8, "big"))
            digest.update(relative)
        for name in filenames:
            path = os.path.join(dirpath, name)
            relative = os.path.relpath(path, root).replace(os.sep, "/").encode()
            digest.update(b"F\0")
            digest.update(len(relative).to_bytes(8, "big"))
            digest.update(relative)
            stream_stable_file(
                path,
                f"attested tree file {path}",
                lambda size: digest.update(size.to_bytes(8, "big")),
                digest.update,
            )
    root_after = os.lstat(root)
    if (
        fingerprint(root_before) != fingerprint(root_after)
        or is_reparse(root_after)
        or not stat.S_ISDIR(root_after.st_mode)
    ):
        raise SystemExit(f"attested tree changed while hashing: {root}")
    return digest.hexdigest()

def stable_tree_digest(root):
    before = tree_digest(root)
    after = tree_digest(root)
    if before != after:
        raise SystemExit(f"attested tree changed while hashing: {root}")
    return before

objective_path = os.path.abspath(sys.argv[1])
actual_build_path = os.path.abspath(sys.argv[2])
finalize_dir = os.path.dirname(objective_path)
run_root = os.path.dirname(finalize_dir)
workspace_path = os.path.join(run_root, "workspace")
ocdata_path = os.path.join(run_root, "_ocdata")
transcript_path = os.path.join(
    run_root, "_host_attestation", "opencode.stdout.log"
)
expected_build_path = os.path.join(
    ocdata_path, "ss_build_logs", "ss_build_result.json"
)
score_path = os.path.join(finalize_dir, "score_result.json")
leak_path = os.path.join(finalize_dir, "leak_result.json")
learner_workspace_path = os.path.abspath(sys.argv[9])
if (
    os.path.basename(finalize_dir) != "finalize"
    or os.path.basename(objective_path) != "objective.json"
    or not same_path(actual_build_path, expected_build_path)
):
    raise SystemExit("objective/build paths are not in one canonical cell")
if (
    same_path(learner_workspace_path, workspace_path)
    or not same_path(os.path.dirname(learner_workspace_path), run_root)
    or not os.path.basename(learner_workspace_path).startswith(".learning-")
    or os.path.basename(learner_workspace_path) == ".learning-"
    or os.path.realpath(learner_workspace_path) != learner_workspace_path
):
    raise SystemExit(
        "learning workspace must be a distinct real .learning-* child of "
        "the scored run root"
    )
for directory in (
    run_root,
    finalize_dir,
    workspace_path,
    ocdata_path,
    os.path.join(ocdata_path, "ss_build_logs"),
    os.path.dirname(transcript_path),
    learner_workspace_path,
):
    assert_safe_directory(directory)
source_workspace_info = os.lstat(workspace_path)
learner_workspace_info = os.lstat(learner_workspace_path)
if (
    source_workspace_info.st_dev,
    source_workspace_info.st_ino,
) == (
    learner_workspace_info.st_dev,
    learner_workspace_info.st_ino,
):
    raise SystemExit(
        "learning workspace aliases the scored workspace directory"
    )
for key, expected_path in (
    ("runRoot", run_root),
    ("finalizeDir", finalize_dir),
    ("workspace", workspace_path),
    ("hostTranscript", transcript_path),
):
    if not same_path(obj.get(key), expected_path):
        raise SystemExit(
            f"objective {key} does not match canonical physical cell"
        )
for label, actual, expected_path in (
    ("build workspace", build.get("workspace"), workspace_path),
    ("build ocdata", build.get("ocdata"), ocdata_path),
    (
        "build host_transcript",
        build.get("host_transcript"),
        transcript_path,
    ),
):
    if not same_path(actual, expected_path):
        raise SystemExit(f"{label} does not match canonical physical cell")

score = load_stable_json(score_path, "score result")
leak = load_stable_json(leak_path, "leak result")
if not isinstance(score, dict) or not isinstance(leak, dict):
    raise SystemExit("score/leak results must be JSON objects")
for label, result in (("score", score), ("leak", leak)):
    if result.get("task") != sys.argv[3]:
        raise SystemExit(f"{label} task does not match current cell")
for label, actual, expected_path in (
    ("score workspace", score.get("workspace"), workspace_path),
    ("leak workspace", leak.get("workspace"), workspace_path),
    ("leak run_root", leak.get("run_root"), run_root),
    (
        "leak host_transcript",
        leak.get("host_transcript"),
        transcript_path,
    ),
):
    if not same_path(actual, expected_path):
        raise SystemExit(f"{label} does not match canonical physical cell")

current_digests = {
    "buildResultSha256": file_digest(actual_build_path),
    "scoreResultSha256": file_digest(score_path),
    "leakResultSha256": file_digest(leak_path),
    "workspaceSha256": stable_tree_digest(workspace_path),
    "hostTranscriptSha256": file_digest(transcript_path),
}
for key, actual in current_digests.items():
    if obj.get(key) != actual:
        raise SystemExit(f"objective {key} does not match current cell bytes")
if (
    score.get("workspace_sha256") != current_digests["workspaceSha256"]
    or leak.get("workspace_sha256") != current_digests["workspaceSha256"]
    or leak.get("host_transcript_sha256")
    != current_digests["hostTranscriptSha256"]
):
    raise SystemExit("score/leak content digests do not match current cell")
learner_workspace_sha256 = stable_tree_digest(learner_workspace_path)
if learner_workspace_sha256 != obj.get("workspaceSha256"):
    raise SystemExit(
        "current learning workspace bytes do not match scored workspace"
    )

expected = {
    "task": sys.argv[3],
    "version": sys.argv[4],
    "mode": sys.argv[5],
    "rollout": sys.argv[6],
}
for key, wanted in expected.items():
    actual = obj.get(key)
    if key == "rollout":
        actual = "" if actual is None else str(actual)
    if actual != wanted:
        raise SystemExit(
            f"objective {key} {actual!r} does not match cell {wanted!r}"
        )
expected_build = {
    "task": sys.argv[3],
    "ss_version": sys.argv[4],
    "mode": sys.argv[5],
    "rollout_index": sys.argv[6],
    "model": sys.argv[7],
    "seed": sys.argv[8],
}
for key, wanted in expected_build.items():
    actual = build.get(key)
    if key in {"rollout_index", "seed"}:
        actual = "" if actual is None else str(actual)
    if actual != wanted:
        raise SystemExit(
            f"build {key} {actual!r} does not match cell {wanted!r}"
        )
if build.get("built") != "complete" or build.get("success") is not True:
    raise SystemExit("build result is not complete/successful")
counts = [obj.get(k) for k in ("passed", "failed", "errors", "totalCollected")]
if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in counts):
    raise SystemExit("objective counts are invalid")
passed, failed, errors, total = counts
if passed + failed + errors != total or total <= 0:
    raise SystemExit("objective counts are inconsistent")
if obj.get("reportedCount") != total or obj.get("denominatorOk") is not True:
    raise SystemExit("objective denominator is not attested")
rate = obj.get("passRate")
if isinstance(rate, bool) or not isinstance(rate, (int, float)):
    raise SystemExit("objective passRate is invalid")
if not math.isfinite(float(rate)) or not math.isclose(
    float(rate), passed / total, rel_tol=0.0, abs_tol=1e-12
):
    raise SystemExit("objective passRate contradicts its counts")
expected_verdict = (
    "pass" if passed > 0 and failed == 0 and errors == 0 else "fail"
)
if obj.get("scoreVerdict") != expected_verdict:
    raise SystemExit("objective scoreVerdict contradicts its counts")
score_exit = obj.get("scoreExitCode")
if (
    isinstance(score_exit, bool)
    or not isinstance(score_exit, int)
    or score_exit < 0
    or (expected_verdict == "pass" and score_exit != 0)
    or (expected_verdict == "fail" and score_exit == 0)
):
    raise SystemExit("objective scoreExitCode contradicts its verdict")
if obj.get("scoreIdentityOk") is not True:
    raise SystemExit("objective score identity is not attested")
if obj.get("buildAttested") is not True:
    raise SystemExit("objective build identity/status is not attested")
if obj.get("verified") is not True:
    raise SystemExit("objective is not verified")
if obj.get("leakVerdict") != "clean" or obj.get("transcriptStatus") != "scanned":
    raise SystemExit("objective is not leak/transcript attested")
PY
}

maybe_learn_post_score() {
  # This is the only learning path used by the orchestrator. It never runs an
  # agent-authored/local test continuation: the immutable host objective from
  # the hidden golden-test container is staged as the authoritative evidence.
  if ! golden_objective_is_verified; then
    learn_outcome="abstained"
    last_reason="golden_objective_unverified"
    log "--learn-only: golden objective is absent or unverified; abstaining"
    write_learn_result
    return 0
  fi

  local changes_root="$workspace/synergyspec-selfevolving/changes"
  local change_dir="" actual_change="" d
  if [[ -d "$changes_root/$change" ]]; then
    change_dir="$changes_root/$change"
  else
    local candidates=()
    for d in "$changes_root"/*/; do
      [[ -d "$d" ]] && candidates+=("${d%/}")
    done
    if [[ "${#candidates[@]}" -eq 1 ]]; then
      change_dir="${candidates[0]}"
    elif [[ "${#candidates[@]}" -eq 0 ]]; then
      learn_outcome="abstained"
      last_reason="learn_change_not_found"
      log "--learn-only: no SynergySpec change directory found; abstaining"
      write_learn_result
      return 0
    else
      learn_outcome="error"
      last_reason="learn_change_ambiguous"
      log "--learn-only: multiple change directories and no exact '$change' match"
      write_learn_result
      return 1
    fi
  fi
  actual_change="$(basename "$change_dir")"

  local golden_dir="$change_dir/test-evidence/sseval-golden"
  mkdir -p "$golden_dir" || {
    learn_outcome="error"
    last_reason="learn_evidence_stage_failed"
    write_learn_result
    return 1
  }
  cp -f "$golden_objective" "$golden_dir/objective.json" || {
    learn_outcome="error"
    last_reason="learn_evidence_copy_failed"
    write_learn_result
    return 1
  }
  if [[ -f "$(dirname "$golden_objective")/diagnosis.json" ]]; then
    cp -f "$(dirname "$golden_objective")/diagnosis.json" \
      "$golden_dir/diagnosis.json" || true
  fi
  local source_hash copied_hash
  source_hash="$(sha256sum "$golden_objective" | awk '{print $1}')"
  copied_hash="$(sha256sum "$golden_dir/objective.json" | awk '{print $1}')"
  if [[ -z "$source_hash" || "$source_hash" != "$copied_hash" ]]; then
    learn_outcome="error"
    last_reason="learn_evidence_hash_mismatch"
    write_learn_result
    return 1
  fi
  cat > "$golden_dir/README.md" <<EOF
# Authoritative golden-harness reward

The host harness produced \`objective.json\` from the isolated hidden-test
container after leak and transcript attestation. Its SHA-256 is
\`$source_hash\`. This evidence, not agent-authored local tests, is the reward
signal for this self-evolution episode.
EOF
  if [[ ! -f "$change_dir/verification-report.md" ]]; then
    cat > "$change_dir/verification-report.md" <<EOF
# Harness verification

The authoritative reward is recorded at
\`test-evidence/sseval-golden/objective.json\` (SHA-256 \`$source_hash\`).
The objective is structurally verified, denominator-matched, leak-clean, and
transcript-scanned. Functional failures remain represented in its counts.
EOF
  fi
  golden_mount_target="/workspace/synergyspec-selfevolving/changes/${actual_change}/test-evidence/sseval-golden/objective.json"

  local budget_left
  budget_left="$(total_seconds_left)"
  if [[ "$budget_left" -le 0 ]]; then
    learn_outcome="not-run"
    last_reason="learn_budget_exhausted"
    write_learn_result
    return 0
  fi
  final_model="$model"
  if ! start_fresh_container; then
    learn_outcome="error"
    last_reason="learn_container_start_failed"
    write_learn_result
    return 1
  fi
  local build_result_backup
  build_result_backup="$(mktemp)" || {
    learn_outcome="error"
    last_reason="learn_build_record_backup_failed"
    if ! cleanup_container; then
      return "$cleanup_unconfirmed_exit"
    fi
    write_learn_result
    return 1
  }
  if ! cp -f "$result_file" "$build_result_backup"; then
    rm -f "$build_result_backup"
    learn_outcome="error"
    last_reason="learn_build_record_backup_failed"
    if ! cleanup_container; then
      return "$cleanup_unconfirmed_exit"
    fi
    write_learn_result
    return 1
  fi

  local episode_log="$log_dir/learn_episode.log"
  : > "$episode_log"
  local episode_timeout="$budget_left"
  if [[ "$episode_timeout" -gt "$attempt_timeout" ]]; then
    episode_timeout="$attempt_timeout"
  fi
  local episode_cmd=(
    "${exec_base[@]}"
    synergyspec-selfevolving self-evolution episode
    --change "$actual_change"
    --harness opencode
  )
  log "--learn-only: consuming golden objective $source_hash for change=$actual_change"
  run_logged_command "post-score self-evolution episode" \
    "$episode_timeout" "$episode_log" "${episode_cmd[@]}"
  local episode_rc=$?

  if [[ "$episode_rc" -ne 0 ]]; then
    learn_outcome="error"
    last_reason="learn_episode_exit_${episode_rc}"
  elif grep -Eiq '\bevolved\b' "$episode_log"; then
    learn_outcome="evolved"
    last_reason="learn_episode_completed"
  elif grep -Eiq '\bkept\b|rolled-back|rolled back' "$episode_log"; then
    learn_outcome="kept"
    last_reason="learn_episode_completed"
  elif grep -Eiq 'abstain' "$episode_log"; then
    learn_outcome="abstained"
    last_reason="learn_episode_abstained"
  elif grep -Eiq 'refus(e|ed|al)' "$episode_log"; then
    learn_outcome="refused"
    last_reason="learn_episode_refused"
  else
    learn_outcome="kept"
    last_reason="learn_episode_completed"
  fi
  if ! cleanup_container; then
    rm -f "$build_result_backup"
    return "$cleanup_unconfirmed_exit"
  fi
  copied_hash="$(sha256sum "$golden_dir/objective.json" | awk '{print $1}')"
  if [[ "$copied_hash" != "$source_hash" ]]; then
    learn_outcome="error"
    last_reason="learn_modified_golden_objective"
  fi
  if ! cmp -s "$result_file" "$build_result_backup"; then
    # Reward/evolving agents run inside the learn container and the opencode
    # data mount is writable. They may not rewrite the already-finalized build
    # attestation. Restore the host snapshot and fail the learn stage.
    cp -f "$build_result_backup" "$result_file"
    learn_outcome="error"
    last_reason="learn_modified_build_attestation"
  fi
  rm -f "$build_result_backup"
  write_learn_result
  [[ "$learn_outcome" != "error" ]]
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

if [[ "$learn_only" -eq 1 ]]; then
  # Do not let the build-finalization EXIT trap overwrite the completed build
  # record during this separate post-score process.
  trap - EXIT INT TERM
  trap on_learn_exit EXIT
  finished=1
  expected_build_image_id="$(
    python3 - "$result_file" <<'PY'
import json
import sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        value = json.load(fh)
except (OSError, ValueError):
    value = {}
print(value.get("image_id", "") if isinstance(value, dict) else "")
PY
  )"
  if [[ -z "$expected_build_image_id" ]]; then
    learn_outcome="error"
    last_reason="learn_missing_build_image_identity"
    write_learn_result
    exit 1
  fi
  log "Starting post-score learning for task=$task mode=$mode"
  maybe_learn_post_score
  learn_rc=$?
  if ! cleanup_container; then
    learn_rc="$cleanup_unconfirmed_exit"
  elif ! release_shell_lock; then
    learn_rc=1
  fi
  trap - EXIT
  exit "$learn_rc"
fi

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
  # SYNSPEC ONLY: the direct arm is the no-SynergySpec control, so it gets
  # prepare_direct_workspace (baseline snapshot + node_modules redirect) instead.
  init_rc=0
  if [[ "$mode" == "synspec" ]]; then
    ensure_synspec_init
    init_rc=$?
  else
    prepare_direct_workspace
  fi
  if [[ "$init_rc" -ne 0 ]]; then
    last_exit_code=$init_rc
    last_reason="init_failed"
    log "Attempt $attempt: synergyspec init failed (rc=$init_rc)"
    if ! cleanup_container; then
      last_exit_code="$cleanup_unconfirmed_exit"
      last_reason="container_cleanup_unconfirmed"
      break
    fi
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
    if ! cleanup_container; then
      last_exit_code="$cleanup_unconfirmed_exit"
      last_reason="container_cleanup_unconfirmed"
    fi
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
    elif ! workspace_has_implementation; then
      # SS >= 3.x: once artifacts are 5/5, `synspec-continue` only reports
      # "no next artifact" and exits; implementation needs an explicit apply.
      opencode_cmd+=(--continue --command synspec-apply "${change}: Artifacts are complete. Apply the tasks: implement the project in code under /workspace until it is installable and passes its local smoke tests. Do not ask questions. Do not use subagents. Keep all work inside /workspace.")
    else
      opencode_cmd+=(--continue --command synspec-continue "$synspec_retry_prompt")
    fi
  fi

  log "Attempt $attempt/$max_attempts using model=$attempt_model (timeout ${effective_timeout}s, budget_left ${budget_left}s)"
  host_capture_active=1
  run_logged_command "attempt $attempt/$max_attempts" "$effective_timeout" "$attempt_log" "${opencode_cmd[@]}"
  attempt_rc=$?
  host_capture_active=0
  last_exit_code=$attempt_rc
  if [[ "$host_transcript_capture_failed" -ne 0 ]]; then
    runtime_fail "host_transcript_capture_failed" 125
  fi

  # rec #1: kill the in-container process now. --rm + force-remove guarantees no
  # in-container opencode survives this attempt timeout before the next attempt.
  if ! cleanup_container; then
    last_exit_code="$cleanup_unconfirmed_exit"
    last_reason="container_cleanup_unconfirmed"
    built="failed"
    success="false"
    break
  fi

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
    if [[ "$mode" == "synspec" ]] && ! workspace_has_implementation; then
      last_reason="synspec_no_implementation"
      if [[ "$attempt" -lt "$max_attempts" ]]; then
        log "Attempt $attempt clean but no implementation in workspace yet (synspec); continuing"
        continue
      fi
      log "Final attempt clean but workspace has no implementation; not marking complete"
      break
    fi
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

# Post-build isolation gate for the control arm: assert the direct workspace never
# acquired a SynergySpec surface (via a stray init, a resumed run, or a pre-seeded
# lineage). Fails the cell loudly — a contaminated control publishes a plausible but
# meaningless synspec-vs-direct delta.
assert_direct_workspace_clean

# Learning cannot run until the isolated golden scorer and leak gate have
# produced objective.json. Record the hand-off; run.py invokes this script
# again with --learn-only after episode assembly.
if [[ "$with_learn" -eq 1 ]]; then
  if [[ "$mode" == "synspec" ]]; then
    learn_outcome="deferred-to-post-score"
  else
    learn_outcome="learn-not-applicable"
  fi
fi

finish
exit_by_policy
