#!/bin/bash
# List every reachable p5e node with the number of GPUs that are effectively free (< 1024 MiB used).
# Output: IP ROLE FREE_GPUS FREE_IDS USED_MIB_PER_GPU LOAD
aws ec2 describe-instances --region us-west-2 --filters Name=instance-type,Values=p5e.48xlarge,p5en.48xlarge Name=instance-state-name,Values=running \
  --query 'Reservations[].Instances[].[PrivateIpAddress,Tags[?Key==`aws:autoscaling:groupName`]|[0].Value]' --output text \
  | awk '{print $1, ($2 ~ /baseModelingTeam/)?"ASG":"Batch"}' > /tmp/free_gpus_$$.txt
probe() {
  ip=$1; role=$2
  r=$(timeout 25 ssh -i ${SSH_KEY:-$HOME/.ssh/id_rsa} -o BatchMode=yes -o ConnectTimeout=6 -o StrictHostKeyChecking=accept-new ${SSH_USER:-$USER}@$ip \
      'nvidia-smi --query-gpu=index,memory.used --format=csv,noheader,nounits | tr -d " " | tr "\n" ";"; echo " load=$(cut -d" " -f1 /proc/loadavg)"' 2>/dev/null) || { echo "$ip $role NA"; return; }
  gpus=${r%% *}; load=${r##*load=}
  free=0; ids=""; used=""
  IFS=';' read -ra arr <<< "$gpus"
  for e in "${arr[@]}"; do [ -z "$e" ] && continue; i=${e%%,*}; m=${e##*,}; used="$used$m,"; if [ "$m" -lt 1024 ]; then free=$((free+1)); ids="$ids$i,"; fi; done
  echo "$ip $role $free ${ids:-none} $used $load"
}
export -f probe
xargs -P 16 -L 1 bash -c 'probe "$@"' _ < /tmp/free_gpus_$$.txt | sort -k3,3nr -k1,1
rm -f /tmp/free_gpus_$$.txt
