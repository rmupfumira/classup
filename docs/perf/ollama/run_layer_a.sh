#!/usr/bin/env bash
# Layer A (design §21.4): golden cases against each local model config, one at a time.
set -u
cd "$(dirname "$0")/../../.."
OUT=docs/perf/ollama
for cfg in "qwen2.5:3b auto" "qwen3:4b off" "qwen3:4b auto" "qwen3-vl:4b auto"; do
  set -- $cfg; model=$1; think=$2
  tag="${model//:/-}_think-${think}"
  echo "=== $tag $(date -Iseconds)"
  python scripts/eval_wa_answers.py --llm ollama --model "$model" --think "$think" \
    --json "$OUT/layer_a_${tag}.json" > "$OUT/layer_a_${tag}.log" 2>&1
  tail -1 "$OUT/layer_a_${tag}.log" >/dev/null
  grep -c '^PASS' "$OUT/layer_a_${tag}.log"
done
echo "=== done $(date -Iseconds)"
