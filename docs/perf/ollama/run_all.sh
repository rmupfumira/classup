#!/usr/bin/env bash
# Rerun after the streaming fix (nginx answered 504 to silent calls > ~60 s).
# Layer B (end-to-end) for every config with an 80 s dev loop limit so each
# scenario shows what the model answers; the report also states whether each
# turn would have met the real 30 s limit. Then layer A for the thinking
# configs, whose first runs were invalid (504s). English only.
set -u
cd "$(dirname "$0")/../../.."
export OLLAMA_LOOP_TIMEOUT_S=80
for cfg in "qwen2.5:3b auto" "qwen3:4b off" "qwen3:4b auto" "qwen3-vl:4b auto"; do
  set -- $cfg
  echo "=== layer B $1 think=$2 $(date -Iseconds)"
  python -m scripts.wa_sim.suite --model "$1" --think "$2" 2>&1 | tail -30
done
CONFIGS="qwen3:4b auto|qwen3-vl:4b auto" bash docs/perf/ollama/run_layer_a.sh
echo "=== all done $(date -Iseconds)"
