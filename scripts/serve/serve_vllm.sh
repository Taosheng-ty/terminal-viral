#!/usr/bin/env bash
# Serve a local model directory with vLLM (docker) as an OpenAI-compatible server bound to 127.0.0.1 only.
#
#   scripts/serve/serve_vllm.sh <model_dir> <port> <gpu_ids> [extra vllm args...]
#
#   model_dir  directory name under $MODELS_DIR (/mnt/nvme/toyng/models) or an absolute path below it
#   port       host port; the container's 8000 is published as 127.0.0.1:<port> (never 0.0.0.0)
#   gpu_ids    comma separated GPU indices, e.g. 4,5,6 ; tensor parallel size = number of ids unless -tp is given
#   extra      appended to `vllm serve` (e.g. --max-model-len 131072 --gpu-memory-utilization 0.9)
#
# The container is named wowbench-serve-<model_dir>-<port> (scripts/serve/stop.sh only touches that prefix),
# runs detached, mounts the models dir read-only, HF_HUB_OFFLINE=1, and enables native tool calling with the
# parser for the model family (table below; override with TOOL_PARSER / REASONING_PARSER env vars).
# Logs: docker logs -f <container>  (also copied to $LOG_DIR/<container>.log by `docker logs` on stop.sh).
#
# Env: MODELS_DIR, VLLM_IMAGE (default vllm/vllm-openai:nightly; see docs/selfhost_serving.md), SERVED_NAME (default = model_dir),
#      TOOL_PARSER, REASONING_PARSER (set to "none" to disable), MAX_MODEL_LEN (default 131072),
#      MM_IMAGES (images per prompt for vision models, default 32; the vLLM default is 1),
#      GPU_MEM_UTIL (default 0.90), SHM_SIZE (default 64g), EXTRA_DOCKER_ARGS, DOCKER (default "sg docker -c").
set -euo pipefail

if [[ $# -lt 3 ]]; then sed -n '2,22p' "$0"; exit 2; fi
MODEL_ARG="$1"; PORT="$2"; GPUS="$3"; shift 3
MODELS_DIR="${MODELS_DIR:-/mnt/nvme/toyng/models}"
VLLM_IMAGE="${VLLM_IMAGE:-vllm/vllm-openai:nightly}"   # 0.36.0rc1.dev432+g4e761c0cd (2026-12-20); v0.35.0 lacks Qwen4Moe/Ergo
MAX_MODEL_LEN="${MAX_MODEL_LEN:-131072}"
MM_IMAGES="${MM_IMAGES:-32}"
GPU_MEM_UTIL="${GPU_MEM_UTIL:-0.90}"
SHM_SIZE="${SHM_SIZE:-64g}"

if [[ "$MODEL_ARG" = /* ]]; then MODEL_PATH="$MODEL_ARG"; else MODEL_PATH="$MODELS_DIR/$MODEL_ARG"; fi
case "$MODEL_PATH" in "$MODELS_DIR"/*) ;; *) echo "model must live under $MODELS_DIR" >&2; exit 2;; esac
[[ -f "$MODEL_PATH/config.json" ]] || { echo "no config.json in $MODEL_PATH" >&2; exit 2; }
MODEL_NAME="$(basename "$MODEL_PATH")"
SERVED_NAME="${SERVED_NAME:-$MODEL_NAME}"
CONTAINER="wowbench-serve-${MODEL_NAME}-${PORT}"
NGPU=$(( $(tr -cd ',' <<<"$GPUS" | wc -c) + 1 ))

# -- parser defaults by model family (architectures from config.json) --------------------------------------
ARCH="$(python3 -c "import json,sys; print((json.load(open(sys.argv[1])).get('architectures') or [''])[0])" "$MODEL_PATH/config.json")"
case "$ARCH" in   # registered parser names in vLLM nightly 0.36.0rc1 (vllm serve lists them when a name is wrong)
  Qwen4*)                     TP_DEF=qwen4;        RP_DEF=qwen4 ;;        # nightly only
  Qwen3*)                     TP_DEF=qwen3_xml;    RP_DEF=qwen3 ;;
  DeepseekV41*)               TP_DEF=deepseek_v41; RP_DEF=deepseek_v41 ;;
  DeepseekV4*)                TP_DEF=deepseek_v4;  RP_DEF=deepseek_v4 ;;
  DeepseekV3*)                TP_DEF=deepseek_v32; RP_DEF=deepseek_v3 ;;
  Glm5*|GlmMoeDsa*)           TP_DEF=glm47;        RP_DEF=glm47 ;;
  Glm4Moe*)                   TP_DEF=glm45;        RP_DEF=glm45 ;;
  MiMoV2*|MiMo*)              TP_DEF=mimo;         RP_DEF=mimo ;;
  MiniMaxM3*)                 TP_DEF=minimax_m3;   RP_DEF=minimax_m3 ;;
  MiniMaxM2*)                 TP_DEF=minimax_m2;   RP_DEF=minimax_m2 ;;
  KimiK3*)                    TP_DEF=kimi_k3;      RP_DEF=kimi_k3 ;;
  KimiK2*)                    TP_DEF=kimi_k2;      RP_DEF=kimi_k2 ;;
  MistralLarge4*|Mistral*)    TP_DEF=mistral;      RP_DEF=mistral ;;
  Ergo*)                      TP_DEF=ergo;         RP_DEF=ergo ;;         # nightly only
  GptOss*)                    TP_DEF=openai;       RP_DEF=openai_gptoss ;;
  *)                          TP_DEF=hermes;       RP_DEF=none ;;
esac
HAS_VISION="$(python3 -c "import json,sys; c=json.load(open(sys.argv[1])); print(int('vision_config' in c))" "$MODEL_PATH/config.json")"
TOOL_PARSER="${TOOL_PARSER:-$TP_DEF}"
REASONING_PARSER="${REASONING_PARSER:-$RP_DEF}"

ARGS=(vllm serve "/models/$MODEL_NAME" --served-model-name "$SERVED_NAME" --host 0.0.0.0 --port 8000
      --max-model-len "$MAX_MODEL_LEN" --gpu-memory-utilization "$GPU_MEM_UTIL" --trust-remote-code)
# --host 0.0.0.0 is INSIDE the container network namespace; docker publishes it on 127.0.0.1:$PORT only.
grep -q -- '-tp\b\|--tensor-parallel-size' <<<"$*" || ARGS+=(--tensor-parallel-size "$NGPU")
if [[ "$TOOL_PARSER" != "none" ]]; then ARGS+=(--enable-auto-tool-choice --tool-call-parser "$TOOL_PARSER"); fi
if [[ "$REASONING_PARSER" != "none" ]]; then ARGS+=(--reasoning-parser "$REASONING_PARSER"); fi
if [[ "$HAS_VISION" == 1 && "$MM_IMAGES" != "0" ]]; then ARGS+=(--limit-mm-per-prompt "{\"image\": $MM_IMAGES}"); fi
ARGS+=("$@")

read -ra EXTRA_DOCKER <<<"${EXTRA_DOCKER_ARGS:-}"
DOCKER_RUN=(docker run -d --name "$CONTAINER" --restart no
  --gpus "\"device=$GPUS\"" --ipc=host --shm-size "$SHM_SIZE"
  -p "127.0.0.1:${PORT}:8000"
  -v "$MODELS_DIR:/models:ro"
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e VLLM_NO_USAGE_STATS=1 -e DO_NOT_TRACK=1
  -e "VLLM_LOGGING_LEVEL=${VLLM_LOGGING_LEVEL:-INFO}"
  "${EXTRA_DOCKER[@]}"
  --entrypoint bash "$VLLM_IMAGE" -c "exec ${ARGS[*]@Q}")

echo "[serve_vllm] container=$CONTAINER image=$VLLM_IMAGE gpus=$GPUS (n=$NGPU) arch=$ARCH"
echo "[serve_vllm] tool_parser=$TOOL_PARSER reasoning_parser=$REASONING_PARSER url=http://127.0.0.1:$PORT/v1"
echo "[serve_vllm] ${ARGS[*]}"
# Every element is shell-quoted (@Q) so the command survives the `sg docker -c "<string>"` hop, including the
# literal double quotes docker needs around device=4,5,6 (without them "5" is taken as a GPU count).
${DOCKER:-sg docker -c} "${DOCKER_RUN[*]@Q}"
echo "[serve_vllm] started. Follow logs:  sg docker -c 'docker logs -f $CONTAINER'"
echo "[serve_vllm] ready check:        curl -s http://127.0.0.1:$PORT/v1/models"
