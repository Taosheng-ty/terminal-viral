#!/usr/bin/env bash
# Download one or more Hugging Face model repos into /mnt/nvme/toyng/models/<name>.
#
#   scripts/serve/download.sh <org/repo>[=<local_name>] [...]
#
# Defaults: local name = repo name (part after the slash). Resumable (re-running skips finished files).
# Uses the `hf` CLI from the wowbench venv with hf_xet / hf_transfer acceleration. Every repo is checked against
# the free-space floor (MIN_FREE_GB, default 3000 GB): a repo is skipped when the download would leave less than
# that on the volume. Progress and a throughput line per repo go to stdout; the queue runner redirects to
# $MODELS_DIR/_download.log.
#
# Env: MODELS_DIR (default /mnt/nvme/toyng/models), MIN_FREE_GB (default 3000), HF_TOKEN (optional),
#      HF_MAX_WORKERS (default 16).
set -uo pipefail

MODELS_DIR="${MODELS_DIR:-/mnt/nvme/toyng/models}"
MIN_FREE_GB="${MIN_FREE_GB:-3000}"
VENV="${WOWBENCH_VENV:-/mnt/nvme/toyng/venvs/wowbench}"
HF_MAX_WORKERS="${HF_MAX_WORKERS:-16}"

if [[ $# -lt 1 ]]; then
  sed -n '2,15p' "$0"; exit 2
fi

# shellcheck disable=SC1091
source "$VENV/bin/activate"
export HF_HUB_ENABLE_HF_TRANSFER="${HF_HUB_ENABLE_HF_TRANSFER:-1}"
export HF_XET_HIGH_PERFORMANCE="${HF_XET_HIGH_PERFORMANCE:-1}"
export HF_HUB_DISABLE_PROGRESS_BARS=1
mkdir -p "$MODELS_DIR"

repo_size_gb() {   # total size of the repo's files in GB (integer); empty on failure
  python - "$1" <<'PY'
import sys
from huggingface_hub import HfApi
try:
    info = HfApi().model_info(sys.argv[1], files_metadata=True)
    print(int(sum((s.size or 0) for s in info.siblings) / 1e9))
except Exception as e:  # noqa: BLE001
    print("", end="")
    print(f"size lookup failed: {e}", file=sys.stderr)
PY
}

free_gb() { df -BG --output=avail "$MODELS_DIR" | tail -1 | tr -dc '0-9'; }

status=0
for spec in "$@"; do
  repo="${spec%%=*}"
  name="${spec#*=}"; [[ "$name" == "$spec" ]] && name="${repo##*/}"
  dest="$MODELS_DIR/$name"
  ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }

  size_gb="$(repo_size_gb "$repo")"
  have_gb=0
  [[ -d "$dest" ]] && have_gb="$(du -sBG "$dest" 2>/dev/null | cut -f1 | tr -dc '0-9')"
  need_gb=$(( ${size_gb:-0} - ${have_gb:-0} )); (( need_gb < 0 )) && need_gb=0
  avail_gb="$(free_gb)"
  echo "[$(ts)] $repo -> $dest  repo=${size_gb:-?} GB  have=${have_gb} GB  need=${need_gb} GB  free=${avail_gb} GB"
  if [[ -z "$size_gb" ]]; then
    echo "[$(ts)] SKIP $repo: could not determine repo size"; status=1; continue
  fi
  if (( avail_gb - need_gb < MIN_FREE_GB )); then
    echo "[$(ts)] SKIP $repo: would leave $(( avail_gb - need_gb )) GB free (< ${MIN_FREE_GB} GB floor)"; status=1; continue
  fi
  if [[ -f "$dest/.download_complete" ]]; then
    echo "[$(ts)] DONE already: $dest"; continue
  fi

  t0=$(date +%s)
  if hf download "$repo" --repo-type model --local-dir "$dest" --max-workers "$HF_MAX_WORKERS"; then
    t1=$(date +%s); dt=$(( t1 - t0 )); (( dt < 1 )) && dt=1
    rate=$(python -c "print(f'{$need_gb*8/$dt:.2f} Gbit/s ({$need_gb/$dt*1000:.0f} MB/s)')")
    echo "$repo $(ts) ${size_gb}GB ${dt}s" > "$dest/.download_complete"
    echo "[$(ts)] DONE $repo: ${need_gb} GB in ${dt}s = $rate; free now $(free_gb) GB"
  else
    echo "[$(ts)] FAILED $repo (exit $?); re-run to resume"; status=1
  fi
done
exit $status
