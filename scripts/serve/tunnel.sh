#!/usr/bin/env bash
# Keep an ssh port forward alive: local 127.0.0.1:<local_port> -> <host>:127.0.0.1:<remote_port>.
#   scripts/serve/tunnel.sh <local_port> <host> [remote_port=8000]
# Run detached: nohup scripts/serve/tunnel.sh 8411 10.4.159.45 > runs/_logs/tunnel_8411.log 2>&1 &
set -u
LPORT="$1"; HOST="$2"; RPORT="${3:-8000}"
KEY="${SSH_KEY:-/home/toyng/.ssh/id_rsa_ec2_new}"
while true; do
  echo "[$(date -u +%FT%TZ)] tunnel 127.0.0.1:$LPORT -> $HOST:127.0.0.1:$RPORT up"
  ssh -N -o BatchMode=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes \
      -i "$KEY" -L "127.0.0.1:$LPORT:127.0.0.1:$RPORT" "toyng@$HOST"
  echo "[$(date -u +%FT%TZ)] tunnel exited ($?); retrying in 5 s"
  sleep 5
done
