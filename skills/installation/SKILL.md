---
name: installation
description: How to install prime-rl and its optional dependencies. Use when setting up the project, installing extras like deep-gemm for FP8 models, or troubleshooting dependency issues.
---

# Installation

## Basic
```bash
uv sync              # core dependencies only
uv sync --group dev  # dev tools: pytest, ruff, pre-commit
uv sync --all-extras # recommended: includes flash-attn, flash-attn-cute, etc.
```

## Advanced

### Mamba-SSM (NemotronH models)

For NemotronH (hybrid Mamba-Transformer-MoE) models, install `mamba-ssm` for Triton-based SSD kernels that match vLLM's precision:

```bash
CUDA_HOME=/usr/local/cuda uv pip install mamba-ssm
```

Requires `nvcc` (CUDA toolkit). Without `mamba-ssm`, NemotronH falls back to HF's pure-PyTorch implementation which computes softplus in bf16, causing ~0.4 KL divergence vs vLLM.

Note: do NOT install `causal-conv1d` unless your GPU architecture matches the compiled CUDA kernels. The code automatically falls back to PyTorch nn.Conv1d when it's absent.

### FP8 inference with deep-gemm

For certain models like GLM-5-FP8, you need `deep-gemm`. Install it via the `fp8-inference` dependency group:

```bash
uv sync --group fp8-inference
```

This installs the pre-built `deep-gemm` wheel. No CUDA build step is needed.

## Trainer DeepEP backend

The trainer-side MoE `deepep` backend is optional and requires a local DeepEP build.

Install using the provided script, which auto-detects CUDA toolkit and GPU architecture:

```bash
bash scripts/install_ep_kernels.sh
```

The script downloads NVSHMEM, builds DeepEP from source, and places the wheel in `deps/`. It skips if DeepEP is already installed. Options:

- `--workspace DIR` — build directory (default: `./ep_kernels_workspace`)
- `--deepep-ref REF` — DeepEP commit hash (default: `73b6ea4`)
- `--nvshmem-ver VER` — NVSHMEM version (default: `3.3.24`)
- `--configure-drivers` — configure IBGDA drivers for multi-node (requires sudo + reboot)

Verify the install:

```bash
uv run python -c 'import deep_ep; print(deep_ep.__file__)'
```

## Lustre / NFS clusters (e.g. Mila)

The `transformers` dev version used by prime-rl calls `define_import_structure()` at import time, which opens every `.py` file in the models directory. On Lustre/NFS this triggers intermittent `FileNotFoundError` due to stale metadata caches.

**Fix:** install a node-local venv on ext4 (`/tmp` or `$SLURM_TMPDIR`) instead of running from the Lustre-backed `.venv`:

```bash
source scripts/setup_node.sh   # creates/updates local venv, exports VIRTUAL_ENV
uv run --frozen --active rl @ examples/reverse_text/rl.toml
```

`setup_node.sh` uses `$SLURM_TMPDIR` for batch jobs and `/tmp` for interactive sessions. It skips the rebuild if `uv.lock` hasn't changed (uses a hash marker file).

The base `.venv` on Lustre is still used for login-node tasks (config validation, dry-runs, `uv sync`). Only processes that actually import `transformers` need the local venv.

## Dev dependencies

```bash
uv sync --group dev
```

Installs pytest, ruff, pre-commit, and other development tools.

## Key files

- `pyproject.toml` — all dependencies, extras, and dependency groups
- `uv.lock` — pinned lockfile (update with `uv sync --all-extras`)
