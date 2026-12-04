#!/usr/bin/env bash
# Focus run (owner, 2026-12-04): qwen3:4b only, the best model measured so far.
# Layer B (end-to-end, 80 s dev loop limit so every scenario shows an answer;
# the report states whether each turn met the real 30 s limit), thinking off
# then on; then layer A with thinking on (the first such run hit nginx 504s).
# English only.
set -u
cd "$(dirname "$0")/../../.."
export OLLAMA_LOOP_TIMEOUT_S=80
for think in off auto; do
  echo "=== layer B qwen3:4b think=$think $(date -Iseconds)"
  python -m scripts.wa_sim.suite --model qwen3:4b --think "$think" 2>&1 | tail -30
done
CONFIGS="qwen3:4b auto" bash docs/perf/ollama/run_layer_a.sh
echo "=== all done $(date -Iseconds)"
