#!/usr/bin/env bash
# Sets up a node-local venv to work around Lustre NFS stale-cache failures.
#
# The transformers dev version reads every .py file at import time via
# define_import_structure(), which triggers intermittent FileNotFoundError on
# Lustre-backed paths. Running from a local filesystem (ext4) avoids this.
#
# Usage:
#   source scripts/setup_node.sh        # sets VIRTUAL_ENV in current shell
#   bash scripts/setup_node.sh          # creates venv, prints instructions
#
# The venv is placed in $SLURM_TMPDIR for batch jobs, /tmp for interactive
# sessions. It is rebuilt automatically when uv.lock changes.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCAL_VENV="${SLURM_TMPDIR:-/tmp}/prime-rl-venv"

# Redirect caches off $HOME. UV_CACHE_DIR must be on ext4 (SLURM_TMPDIR) because
# BeeGFS triggers stale-cache FileNotFoundErrors during wheel builds (e.g.
# wget==3.2 / pydantic_config) — setuptools files "disappear" between write and
# import. builds-v0 and sdists-v9 must share a filesystem (uv uses rename(2)
# between them), so the whole uv cache goes local. Other caches stay on BeeGFS
# so HF/wandb/torch-inductor artifacts persist across jobs.
REPO_CACHE="${REPO_ROOT}/.cache"
mkdir -p "${REPO_CACHE}"/{uv-python,huggingface,wandb,wandb-config,triton,torchinductor,xdg,pip}
export UV_CACHE_DIR="${SLURM_TMPDIR:-/tmp}/uv-cache"
mkdir -p "${UV_CACHE_DIR}"
export UV_PYTHON_INSTALL_DIR="${REPO_CACHE}/uv-python"
export HF_HOME="${REPO_CACHE}/huggingface"
export WANDB_CACHE_DIR="${REPO_CACHE}/wandb"
export WANDB_CONFIG_DIR="${REPO_CACHE}/wandb-config"
# Triton + torch-inductor write kernels and immediately read them back. BeeGFS
# client-side metadata caching gives intermittent "file not found" on that
# read (vllm profile_run hit this). Pin to node-local ext4 to avoid the race.
export TRITON_CACHE_DIR="${SLURM_TMPDIR:-/tmp}/triton-cache"
export TORCHINDUCTOR_CACHE_DIR="${SLURM_TMPDIR:-/tmp}/torchinductor-cache"
mkdir -p "${TRITON_CACHE_DIR}" "${TORCHINDUCTOR_CACHE_DIR}"
export XDG_CACHE_HOME="${REPO_CACHE}/xdg"
export PIP_CACHE_DIR="${REPO_CACHE}/pip"

# Locate uv — may not be on PATH in non-login shells (e.g. bare ssh or SLURM)
if ! command -v uv &>/dev/null; then
    if [[ -x "${HOME}/.local/bin/uv" ]]; then
        export PATH="${HOME}/.local/bin:${PATH}"
    else
        echo "[setup_node] ERROR: uv not found. Install it with: curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
        return 1 2>/dev/null || exit 1
    fi
fi
LOCK_HASH_FILE="${LOCAL_VENV}/.lock_hash"
CURRENT_HASH="$(sha256sum "${REPO_ROOT}/uv.lock" | cut -d' ' -f1)"

if [[ ! -d "${LOCAL_VENV}" ]] || [[ ! -f "${LOCK_HASH_FILE}" ]] || [[ "$(cat "${LOCK_HASH_FILE}")" != "${CURRENT_HASH}" ]]; then
    echo "[setup_node] Building local venv at ${LOCAL_VENV} (first run ~2 min, subsequent runs use cache)..."
    UV_PROJECT_ENVIRONMENT="${LOCAL_VENV}" uv --directory "${REPO_ROOT}" sync --frozen --extra flash-attn --extra envs
    echo "${CURRENT_HASH}" > "${LOCK_HASH_FILE}"
    echo "[setup_node] Done."
else
    echo "[setup_node] Local venv is up to date at ${LOCAL_VENV}."
fi

# Apply local-sandbox monkey-patch into the venv so PRIME_RL_LOCAL_SANDBOX=1 works.
# See EDITS.md. Idempotent — safe to re-run.
PATCH_SRC="${REPO_ROOT}/scripts/_local_patch"
PATCH_DST="${LOCAL_VENV}/lib/python3.12/site-packages/prime_sandboxes"
if [[ -d "${PATCH_DST}" && -f "${PATCH_SRC}/_local_patch.py" ]]; then
    [[ ! -f "${PATCH_DST}/__init__.py.orig" ]] && cp "${PATCH_DST}/__init__.py" "${PATCH_DST}/__init__.py.orig"
    cp "${PATCH_SRC}/prime_sandboxes_init.py" "${PATCH_DST}/__init__.py"
    cp "${PATCH_SRC}/_local_patch.py" "${PATCH_DST}/_local_patch.py"
    find "${PATCH_DST}/__pycache__" -maxdepth 1 \( -name "__init__*" -o -name "_local_patch*" \) -delete 2>/dev/null || true
    echo "[setup_node] Applied prime_sandboxes local patch"
fi

if [[ "${BASH_SOURCE[0]}" != "${0}" ]]; then
    # Sourced: export VIRTUAL_ENV so subsequent uv run --active calls use the local venv
    export VIRTUAL_ENV="${LOCAL_VENV}"
    echo "[setup_node] VIRTUAL_ENV=${VIRTUAL_ENV}"
else
    # Run directly: print instructions
    echo ""
    echo "To use the local venv, source this script in your shell:"
    echo "  source ${BASH_SOURCE[0]}"
    echo ""
    echo "Then run training with:"
    echo "  uv run --frozen --active rl @ examples/reverse_text/rl.toml"
fi
