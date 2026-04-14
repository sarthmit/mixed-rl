#!/usr/bin/env bash
# Launch the sokoban RL training run.
#
# Usage:
#   ./scripts/launch_sokoban.sh [OPTIONS]
#
# Options:
#   --batch-size N    Prompts per batch (default: 64)
#   --group-size N    Rollouts per example (default: 8)
#   --output-dir DIR  Output directory (default: outputs/reasoning_gym_sokoban)
#   --clean           Wipe output dir before launch (safe to use on fresh starts)
#
# Example:
#   ./scripts/launch_sokoban.sh --batch-size 32 --group-size 4

set -euo pipefail

if [[ -n "${SLURM_SUBMIT_DIR:-}" ]]; then
    PRIME_RL_DIR="$SLURM_SUBMIT_DIR"
else
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    PRIME_RL_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
fi

# Defaults
BATCH_SIZE=64
GROUP_SIZE=8
OUTPUT_DIR="outputs/reasoning_gym_sokoban"
CLEAN=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --batch-size)   BATCH_SIZE="$2";   shift 2 ;;
        --group-size)   GROUP_SIZE="$2";   shift 2 ;;
        --output-dir)   OUTPUT_DIR="$2";   shift 2 ;;
        --clean)        CLEAN=true;        shift   ;;
        *) echo "Unknown argument: $1" >&2; exit 1 ;;
    esac
done

cd "$PRIME_RL_DIR"

source scripts/setup_node.sh

EXTRA_ARGS=()
if $CLEAN; then
    EXTRA_ARGS+=(--clean-output-dir)
fi

uv run --frozen --active rl \
    @ examples/reasoning_gym_4b/rl.toml \
    --output-dir "$OUTPUT_DIR" \
    --orchestrator.batch-size "$BATCH_SIZE" \
    --orchestrator.rollouts-per-example "$GROUP_SIZE" \
    "${EXTRA_ARGS[@]}"
