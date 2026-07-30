#!/usr/bin/env bash
# Evaluate one completed SWE-Chain chain (called with the chain id, e.g.
# poetry_1.5.0_to_1.8.5, plus an optional arm). Runs the lane leak audit and
# then — only on a clean verdict — upstream eval.sh (replay + compute) with 2
# workers, appending under runs/_artifacts/logs/swechain/evaluation/. Safe to
# re-run: pass --resume through by appending it to the args.
#
# The arm token selects WHICH results dir is scored. Without it "evaluate this
# chain" silently scored whichever arm happened to run last, because both arms
# used to share one output dir.
set -euo pipefail

chain="${1:?usage: swechain_eval.sh <chain-id> [synspec|direct] [eval.sh args...]}"
shift
arm=synspec
case "${1:-}" in
  synspec|direct) arm="$1"; shift ;;
esac
name="${chain%%_*}"
provider=openai
model=gpt-5.4-mini

die() { echo "[eval] FATAL: $*" >&2; exit 2; }

repo="$(cd "$(dirname "$0")/.." && pwd)"
runs="${repo}/runs"
log_dir="${runs}/_artifacts/logs/swechain/evaluation"
chk="${repo}/vendor/SWE-Chain"

case "$arm" in
  synspec) agent=synergyspec;        tag="${name}" ;;
  direct)  agent=synergyspec-direct; tag="${name}-direct" ;;
  *) die "unknown arm '${arm}' (expected synspec or direct)" ;;
esac

[ -d "$chk" ] || die "no SWE-Chain checkout at ${chk}"
[ -f "${chk}/eval.sh" ] || die "no eval.sh in ${chk}"
[ -f "${chk}/.venv/bin/activate" ] || die "no venv at ${chk}/.venv"
mkdir -p "$log_dir" || die "cannot create ${log_dir}"

cd "$chk"
source .venv/bin/activate
export PYTHONUNBUFFERED=1

# Same normalization chain.py applies to the model when it builds the output
# dir name (re.sub(r"[^A-Za-z0-9_.-]+", "-", model).strip(".-")).
safe_model="$(printf '%s' "$model" | sed -e 's/[^A-Za-z0-9_.-]\{1,\}/-/g' -e 's/^[.-]*//' -e 's/[.-]*$//')"
outdir="results/${chain}/${agent}-${provider}-${safe_model}"
[ -f "${outdir}/chain.json" ] || die "no chain.json at ${chk}/${outdir}"

# Replay depends on the chain_replay/apply_diff patches, so assert the adapter
# state here too and land the manifest next to the score it produced.
python "${repo}/benchmarks/swechain/install_adapter.py" \
  --checkout "$chk" --manifest-out "${outdir}/adapter_manifest.json" \
  || die "install_adapter failed; refusing to score against a drifted checkout"

# "A run without a clean leak-gate verdict is invalid" — make that mechanical
# rather than a convention: no clean verdict, no score. The audit runs BEFORE
# the scorer, not after it: a score already on disk is indistinguishable from an
# attested one, and every consumer that walks results/ (resolving_from_live.py,
# any results.jsonl conversion) picks it up regardless of what exit status this
# script eventually returned. leak_audit reads only record.jsonl and leak/ —
# neither of which the replay produces — so nothing forces the other order.
# Exit code is the gate: 0 only for a literal `clean` verdict (leak_audit.py
# CLEAN_LEAK_VERDICTS, mirroring sseval.index).
python "${repo}/benchmarks/swechain/leak_audit.py" --chain-dir "$outdir" \
  >> "${log_dir}/swechain-eval-${tag}.log" 2>&1 \
  || die "leak audit not clean for ${outdir} (see ${log_dir}/swechain-eval-${tag}.log)"

bash eval.sh "${outdir}/chain.json" 2 replay "$@" \
  >> "${log_dir}/swechain-eval-${tag}.log" 2>&1
