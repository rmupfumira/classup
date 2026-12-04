#!/usr/bin/env bash
# Layer A (design §21.4): English golden cases against each local model config,
# one at a time on the GPU. Afrikaans excluded (owner, 2026-12-04).
# CONFIGS="qwen3:4b auto" bash docs/perf/ollama/run_layer_a.sh  runs a subset.
set -u
cd "$(dirname "$0")/../../.."
OUT=docs/perf/ollama
CONFIGS=${CONFIGS:-"qwen2.5:3b auto|qwen3:4b off|qwen3:4b auto|qwen3-vl:4b auto"}
IFS='|' read -ra LIST <<< "$CONFIGS"
for cfg in "${LIST[@]}"; do
  set -- $cfg; model=$1; think=$2
  tag="${model//:/-}_think-${think}"
  echo "=== $tag $(date -Iseconds)"
  python scripts/eval_wa_answers.py --llm ollama --model "$model" --think "$think" \
    --language en --json "$OUT/layer_a_${tag}.json" > "$OUT/layer_a_${tag}.log" 2>&1
  grep -c '^PASS' "$OUT/layer_a_${tag}.log"
done
echo "=== done $(date -Iseconds)"
