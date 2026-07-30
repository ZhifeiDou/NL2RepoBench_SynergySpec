#!/usr/bin/env bash
# Detached launcher for ONE SWE-Chain chain under the CORRECTED experiment
# setting: dev build 3.0.3-dev.sedfix1 (from the local npm-pack tarball),
# ripgrep pre-seed, and the self-evolution learn lane enabled per step
# (SSEVAL_WITH_LEARN=1). Session-independent on purpose (see swechain_launch.sh).
#
# Arms: same mechanism as swechain_launch.sh — one `arm` variable drives BOTH
# the agent NAME (which keys the output dir and therefore run.sh's hardcoded
# --resume state) and SSEVAL_MODE, so a control can never resume into the
# treatment's chain.json. NOTE the learn lane itself only runs for
# mode=synspec, so `direct` here is a control WITHOUT self-evolution — that is
# the correct paired control, not "self-evolution off but learn on".
#
# Kill attribution: writes the PID record under
# runs/_artifacts/control/swechain/selfevo/ and appends exit= on normal
# termination.
set -euo pipefail

chain="${1:?usage: swechain_launch_selfevo.sh <chain-id> [synspec|direct]}"
arm="${2:-synspec}"
name="${chain%%_*}"
provider=openai
model=gpt-5.4-mini
ss_version=3.0.3-dev.sedfix1

die() { echo "[launcher] FATAL: $*" >&2; exit 2; }

# Derive every path from the script's own location; the previous hardcoded
# /mnt/d/... roots turned a wrong host layout into a mid-run failure.
repo="$(cd "$(dirname "$0")/.." && pwd)"
runs="${repo}/runs"
artifacts="${runs}/_artifacts"
log_dir="${artifacts}/logs/swechain/selfevo"
control_dir="${artifacts}/control/swechain/selfevo"
chk="${repo}/vendor/SWE-Chain"
tarball="${repo}/docker/pkg/synergyspec-selfevolving-${ss_version}.tgz"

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
# The runner docker-cp's this path inside setup_container, so a wrong root
# otherwise surfaces as a container-setup failure minutes into the run.
if [ "$arm" = "synspec" ]; then
  [ -f "$tarball" ] || die "no SynergySpec tarball: ${tarball}"
fi
mkdir -p "$log_dir" "$control_dir" \
  || die "cannot create SWE-Chain artifact directories under ${artifacts}"

cd "$chk"
source .venv/bin/activate
export PYTHONUNBUFFERED=1
export SSEVAL_MODE="$arm"
export SSEVAL_SS_VERSION="$ss_version"
export SSEVAL_SS_TARBALL="$tarball"
export SSEVAL_OPENCODE_VERSION=1.17.7
export SSEVAL_WITH_LEARN=1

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
  > "${control_dir}/swechain-se-${tag}.pid"
rc=0
bash run.sh "data/${chain}_specs_chain.jsonl" "$agent" "$provider" "$model" \
  >> "${log_dir}/swechain-se-${tag}.log" 2>&1 || rc=$?
echo "exit=${rc} end=$(date -Is)" >> "${control_dir}/swechain-se-${tag}.pid"
echo "[launcher] run.sh exited rc=${rc} at $(date -Is)" \
  >> "${log_dir}/swechain-se-${tag}.log"
exit "${rc}"
