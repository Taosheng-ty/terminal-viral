#!/usr/bin/env bash
# Stop (and remove) wowbench model-serving containers. ONLY containers named wowbench-serve-* are touched.
#
#   scripts/serve/stop.sh            # list running wowbench-serve-* containers
#   scripts/serve/stop.sh <name|all> # stop + remove one container (full name or unique suffix) or all of them
#
# The container log is saved to $LOG_DIR (default /mnt/nvme/toyng/models/_serve_logs) before removal.
set -euo pipefail
LOG_DIR="${LOG_DIR:-/mnt/nvme/toyng/models/_serve_logs}"
D="${DOCKER:-sg docker -c}"

list() { $D "docker ps -a --filter name=^wowbench-serve- --format '{{.Names}}\t{{.Status}}\t{{.Ports}}'"; }
if [[ $# -lt 1 ]]; then list; exit 0; fi
mkdir -p "$LOG_DIR"
mapfile -t ALL < <($D "docker ps -a --filter name=^wowbench-serve- --format '{{.Names}}'")
if [[ "$1" == "all" ]]; then TARGETS=("${ALL[@]}"); else
  TARGETS=(); for n in "${ALL[@]}"; do [[ "$n" == "$1" || "$n" == *"$1" ]] && TARGETS+=("$n"); done
fi
[[ ${#TARGETS[@]} -gt 0 ]] || { echo "no wowbench-serve-* container matches '$1'"; list; exit 1; }
for n in "${TARGETS[@]}"; do
  case "$n" in wowbench-serve-*) ;; *) echo "refusing to touch $n"; continue;; esac
  $D "docker logs $n" > "$LOG_DIR/$n.$(date -u +%Y%m%dT%H%M%SZ).log" 2>&1 || true
  $D "docker stop -t 30 $n >/dev/null && docker rm $n >/dev/null" && echo "stopped+removed $n (log in $LOG_DIR)"
done
