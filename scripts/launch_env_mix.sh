#!/usr/bin/env bash
# Launch the multi-environment mix RL training run.
#
# Usage:
#   ./scripts/launch_env_mix.sh [OPTIONS]
#
# Options:
#   --batch-size N          Prompts per batch (default: 512)
#   --group-size N          Rollouts per example (default: 16)
#   --output-dir DIR        Output directory (default: outputs/env_mix)
#   --clean                 Wipe output dir before launch
#   --math-ratio R          Sampling weight for math-env (default: uniform)
#   --code-ratio R          Sampling weight for code-env (default: uniform)
#   --science-ratio R       Sampling weight for science-env (default: uniform)
#   --logic-ratio R         Sampling weight for logic-env (default: uniform)
#
# Ratios are relative weights — they don't need to sum to 1. If any ratio is
# given, all unspecified envs default to weight 1.0. If no ratios are given,
# sampling is uniform across all envs.
#
# Examples:
#   ./scripts/launch_env_mix.sh
#   ./scripts/launch_env_mix.sh --math-ratio 3 --code-ratio 1 --science-ratio 1 --logic-ratio 1
#   ./scripts/launch_env_mix.sh --batch-size 256 --group-size 8 --math-ratio 2 --logic-ratio 2

set -euo pipefail

if [[ -n "${SLURM_SUBMIT_DIR:-}" ]]; then
    PRIME_RL_DIR="$SLURM_SUBMIT_DIR"
else
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    PRIME_RL_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
fi

# Defaults
BATCH_SIZE=512
GROUP_SIZE=16
OUTPUT_DIR="outputs/env_mix"
CLEAN=false

# Per-env ratios (empty = not specified)
RATIO_MATH=""
RATIO_CODE=""
RATIO_SCIENCE=""
RATIO_LOGIC=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --batch-size)         BATCH_SIZE="$2";        shift 2 ;;
        --group-size)         GROUP_SIZE="$2";        shift 2 ;;
        --output-dir)         OUTPUT_DIR="$2";        shift 2 ;;
        --clean)              CLEAN=true;             shift   ;;
        --math-ratio)         RATIO_MATH="$2";        shift 2 ;;
        --code-ratio)         RATIO_CODE="$2";        shift 2 ;;
        --science-ratio)      RATIO_SCIENCE="$2";     shift 2 ;;
        --logic-ratio)        RATIO_LOGIC="$2";       shift 2 ;;
        *) echo "Unknown argument: $1" >&2; exit 1 ;;
    esac
done

cd "$PRIME_RL_DIR"

source scripts/setup_node.sh

# Determine whether any ratio was set
ANY_RATIO=false
for R in "$RATIO_MATH" "$RATIO_CODE" "$RATIO_SCIENCE" "$RATIO_LOGIC"; do
    if [[ -n "$R" ]]; then ANY_RATIO=true; break; fi
done

EXTRA_CONFIGS=()
TEMP_TOML=""

if $ANY_RATIO; then
    # Fill unspecified ratios with 1.0 (uniform weight among unspecified envs)
    [[ -z "$RATIO_MATH" ]]    && RATIO_MATH=1.0
    [[ -z "$RATIO_CODE" ]]    && RATIO_CODE=1.0
    [[ -z "$RATIO_SCIENCE" ]] && RATIO_SCIENCE=1.0
    [[ -z "$RATIO_LOGIC" ]]   && RATIO_LOGIC=1.0

    echo "Env ratios: math=$RATIO_MATH  code=$RATIO_CODE  science=$RATIO_SCIENCE  logic=$RATIO_LOGIC"

    TEMP_TOML="$(mktemp /tmp/env_mix_ratios_XXXXXX.toml)"

    # Generate a TOML override that replaces [[orchestrator.env]] with ratio-annotated entries.
    # Passed after the base config so pydantic_config's deep-merge replaces the env list.
    python3 - <<EOF > "$TEMP_TOML"
rows = [
    ("math-env",    "math",
     'min_avg_reward = 0.1, rubric_max_workers = 128',
     $RATIO_MATH),
    ("code-env",    "code",
     'min_avg_reward = 0.1',
     $RATIO_CODE),
    ("science-env", "science",
     'min_avg_reward = 0.1, pool_size = 128, rubric_max_workers = 128',
     $RATIO_SCIENCE),
    ("logic-env",   "logic",
     'min_avg_reward = 0.1',
     $RATIO_LOGIC),
]
lines = []
for env_id, name, args_inline, ratio in rows:
    lines.append("[[orchestrator.env]]")
    lines.append(f'id = "{env_id}"')
    lines.append(f'name = "{name}"')
    lines.append(f'ratio = {ratio}')
    lines.append(f'args = {{ {args_inline} }}')
    lines.append("")
print("\n".join(lines))
EOF

    EXTRA_CONFIGS=(@ "$TEMP_TOML")
fi

EXTRA_ARGS=()
if $CLEAN; then
    EXTRA_ARGS+=(--clean-output-dir)
fi

uv run --frozen --active rl \
    @ configs/env_mix/env_mix.toml \
    "${EXTRA_CONFIGS[@]}" \
    --output-dir "$OUTPUT_DIR" \
    --orchestrator.batch-size "$BATCH_SIZE" \
    --orchestrator.rollouts-per-example "$GROUP_SIZE" \
    "${EXTRA_ARGS[@]}"

# Clean up temp ratio override
if [[ -n "$TEMP_TOML" && -f "$TEMP_TOML" ]]; then
    rm -f "$TEMP_TOML"
fi
