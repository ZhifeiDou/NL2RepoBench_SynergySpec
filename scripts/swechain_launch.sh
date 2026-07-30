#!/usr/bin/env bash
# Detached launcher for ONE SWE-Chain chain and ONE ablation arm (called with
# the chain id, e.g. poetry_1.5.0_to_1.8.5, plus an optional arm). Runs run.sh
# and appends to the per-chain log. Kept session-independent on purpose: the
# Windows-side wsl.exe client must outlive the Claude session or the WSL VM
# idles out and kills the containers.
#
# Arms: the mode CANNOT be an env var alone. generate/chain.py keys
# results/<chain>/<agent>-<provider>-<model> on the CLI agent NAME and run.sh
# hardcodes --resume, so a control launched under the treatment's agent name
# resumes into the treatment's chain.json and silently inherits its completed
# steps. One `arm` variable therefore drives BOTH the agent name and
# SSEVAL_MODE — they cannot disagree — and the patched chain.py refuses to
# start if a hand-run makes them disagree anyway.
#
# Kill attribution: writes the PID record under
# runs/_artifacts/control/swechain/baseline/ at start and appends an exit= line
# on normal termination. A pid file with no exit= line whose pid is gone means
# the launcher was killed externally (session kill, VM shutdown, reboot)
# rather than run.sh finishing or crashing.
set -euo pipefail

chain="${1:?usage: swechain_launch.sh <chain-id> [synspec|direct]}"
arm="${2:-synspec}"
name="${chain%%_*}"
provider=openai
model=gpt-5.4-mini

die() { echo "[launcher] FATAL: $*" >&2; exit 2; }

# Derive every path from the script's own location. The previous hardcoded
# /mnt/d/... roots meant a wrong host layout surfaced as "no eligible task"
# minutes into a run instead of as an error here.
repo="$(cd "$(dirname "$0")/.." && pwd)"
runs="${repo}/runs"
artifacts="${runs}/_artifacts"
log_dir="${artifacts}/logs/swechain/baseline"
control_dir="${artifacts}/control/swechain/baseline"
chk="${repo}/vendor/SWE-Chain"

case "$arm" in
  synspec) agent=synergyspec;        tag="${name}" ;;
  direct)  agent=synergyspec-direct; tag="${name}-direct" ;;
  *) die "unknown arm '${arm}' (expected synspec or direct)" ;;
esac

[ -d "$chk" ] || die "no SWE-Chain checkout at ${chk}"
[ -f "${chk}/run.sh" ] || die "no run.sh in ${chk}"
[ -f "${chk}/.venv/bin/activate" ] || die "no venv at ${chk}/.venv"
[ -f "${chk}/data/${chain}_specs_chain.jsonl" ] \
  || die "no chain data: ${chk}/data/${chain}_specs_chain.jsonl"
[ -d "${chk}/oracle/${chain}" ] || die "no oracle dir: ${chk}/oracle/${chain}"
mkdir -p "$log_dir" "$control_dir" \
  || die "cannot create SWE-Chain artifact directories under ${artifacts}"

cd "$chk"
source .venv/bin/activate
export PYTHONUNBUFFERED=1
export SSEVAL_MODE="$arm"
export SSEVAL_SS_VERSION=3.0.2
export SSEVAL_OPENCODE_VERSION=1.17.7

# Same normalization chain.py applies to the model when it builds the output
# dir name (re.sub(r"[^A-Za-z0-9_.-]+", "-", model).strip(".-")).
safe_model="$(printf '%s' "$model" | sed -e 's/[^A-Za-z0-9_.-]\{1,\}/-/g' -e 's/^[.-]*//' -e 's/[.-]*$//')"
outdir="results/${chain}/${agent}-${provider}-${safe_model}"
mkdir -p "$outdir"

# Reproduce the measured environment (six upstream patches) and stamp the run
# with the patch manifest. Fails loudly if the checkout has drifted.
python "${repo}/benchmarks/swechain/install_adapter.py" \
  --checkout "$chk" --manifest-out "${outdir}/adapter_manifest.json" \
  || die "install_adapter failed; refusing to run against a drifted checkout"

# Refuse to resume into the other arm's state. A chain.json with no "mode"
# predates the arm split and has unknown provenance.
if [ -f "${outdir}/chain.json" ] && [ "${SSEVAL_ARM_FORCE:-0}" != "1" ]; then
  python - "${outdir}/chain.json" "$arm" <<'PY' \
    || die "arm guard (set SSEVAL_ARM_FORCE=1 to override)"
import json, sys
path, want = sys.argv[1], sys.argv[2]
try:
    got = json.load(open(path)).get("mode")
except Exception as exc:
    print(f"[launcher] unreadable {path}: {exc}")
    sys.exit(1)
if got is None:
    print(f"[launcher] {path} has no 'mode': predates the arm split, "
          f"provenance unknown")
    sys.exit(1)
if got != want:
    print(f"[launcher] {path} was produced by arm {got!r}, requested {want!r}")
    sys.exit(1)
PY
fi

echo "pid=$$ chain=${chain} arm=${arm} agent=${agent} start=$(date -Is)" \
  > "${control_dir}/swechain-${tag}.pid"
rc=0
bash run.sh "data/${chain}_specs_chain.jsonl" "$agent" "$provider" "$model" \
  >> "${log_dir}/swechain-${tag}.log" 2>&1 || rc=$?
echo "exit=${rc} end=$(date -Is)" >> "${control_dir}/swechain-${tag}.pid"
echo "[launcher] run.sh exited rc=${rc} at $(date -Is)" \
  >> "${log_dir}/swechain-${tag}.log"
exit "${rc}"
