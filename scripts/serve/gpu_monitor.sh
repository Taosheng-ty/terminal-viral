#!/bin/bash
# Poll the fleet; log to <models-dir>/_gpu_monitor.log; exit when a node other than this host
# offers >= MIN_FREE fully free GPUs on STABLE consecutive polls with 1-min load below MAX_LOAD (a job that is just
# starting shows ~0 MiB briefly, and Batch nodes flip from idle to fully booked within minutes).
MIN_FREE=${1:-4}
STABLE=${STABLE:-3}
MAX_LOAD=${MAX_LOAD:-30}
SELF="${SELF_IP:-$(hostname -I | awk '{print $1}')}"
EXCLUDE=${EXCLUDE:-}   # space-separated IPs already claimed by us
LOG="${LOG:-${MODELS_DIR:-$HOME/models}/_gpu_monitor.log}"
declare -A streak
while true; do
  out=$(timeout 150 "$(dirname "$0")/gpu_monitor_once.sh" 2>/dev/null)
  echo "== $(date -u +%FT%TZ)" >> "$LOG"; echo "$out" >> "$LOG"
  hit=$(echo "$out" | awk -v s=$SELF -v m=$MIN_FREE -v ex=" $EXCLUDE " -v ml=$MAX_LOAD '$1!=s && $3!="NA" && $3>=m && index(ex, " "$1" ")==0 && ($NF=="NA" || $NF+0 < ml) {print $1}')
  for ip in "${!streak[@]}"; do case " $hit " in *" $ip "*) ;; *) unset "streak[$ip]";; esac; done
  stable=""
  for ip in $hit; do streak[$ip]=$(( ${streak[$ip]:-0} + 1 )); [ "${streak[$ip]}" -ge "$STABLE" ] && stable="$stable $ip"; done
  if [ -n "$stable" ]; then echo "FREE GPUS FOUND (stable over $STABLE polls, load < $MAX_LOAD):"; echo "$out" | grep -E "^($(echo $stable | tr ' ' '|')) "; exit 0; fi
  sleep ${POLL:-120}
done
