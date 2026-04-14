# Local sandbox monkey-patch (prime-rl debug)

**Purpose.** Run `verifiers.PythonEnv` / `SandboxEnv` rollouts against a local
subprocess instead of the Prime Intellect remote sandbox API. Used for the
`math-python` debug config on Mila where the remote API is unreachable.

**Activation gate.** The patch is **off by default**. Set
`PRIME_RL_LOCAL_SANDBOX=1` in the environment of the orchestrator (and, via
inheritance, every `verifiers` worker subprocess) to turn it on. With the
variable unset every import returns the stock remote clients — verified.

Optional env vars:

- `PRIME_RL_LOCAL_SANDBOX_BASE` — directory holding per-sandbox subdirs.
  Defaults to `/tmp/prime-rl-local-sb`.

---

## What the patch does

1. Replaces `prime_sandboxes.AsyncSandboxClient` and
   `prime_sandboxes.SandboxClient` with `LocalAsyncSandboxClient` /
   `LocalSandboxClient` (see
   [.venv/lib/python3.12/site-packages/prime_sandboxes/_local_patch.py](/network/scratch/m/mittalsa/prime-rl/.venv/lib/python3.12/site-packages/prime_sandboxes/_local_patch.py)).
   Every sandbox becomes a temp directory; every `execute_command` call is
   a host `bash -c` subprocess with `__SB_ROOT__` rewritten to that dir.
   `pip install …` lines are neutralised (host venv already has
   numpy/sympy).
2. Installs a `sys.meta_path` import hook that patches
   `verifiers.envs.python_env.PythonEnv` the moment the module loads —
   before any instance is constructed:
   - `_WORKER_PATH`, `_COMMAND_FIFO`, `_RESPONSE_FIFO`, `_READY_FLAG`,
     `_WORKER_PID_FILE` → `__SB_ROOT__/…` placeholders.
   - `_WORKER_SCRIPT` → reads `SANDBOX_ROOT` from env at runtime (stock
     version baked fifo paths in at `.format()` time, so the base64-encoded
     worker saw `__SB_ROOT__` literal).
   - `_START_COMMAND_TEMPLATE` → exports `SANDBOX_ROOT="__SB_ROOT__"` right
     after `set -euo pipefail`; the local client substitutes at exec time.
3. Ensures subprocesses use the prime-rl venv's `python` by prepending
   `.venv/bin` to `PATH` (not `Path(sys.executable).resolve().parent` —
   that points at the uv-managed interpreter without numpy installed).

The only process-level state is `LocalAsyncSandboxClient._PROCESSES` and
`_DIRS`, both module-level dicts. Each `mp.get_context("spawn")` worker
gets its own copies because `_local_patch` is reimported on every fresh
interpreter.

---

## Files touched

Two locations hold the patch. `scripts/_local_patch/` is the source of truth
staged in the repo on BeeGFS. `setup_node.sh` copies these into whatever
node-local venv it builds (`$SLURM_TMPDIR/prime-rl-venv` or `/tmp/prime-rl-venv`)
so every fresh node self-applies.

| File | Change |
| --- | --- |
| `scripts/_local_patch/prime_sandboxes_init.py` | **New.** Drop-in replacement for `prime_sandboxes/__init__.py` with a gated block that imports `_local_patch` when `PRIME_RL_LOCAL_SANDBOX=1`. |
| `scripts/_local_patch/_local_patch.py` | **New.** Local subprocess client + import hook for `PythonEnv`. Replaces `AsyncSandboxClient` + `SandboxClient`, implements `create`, `list`, `get`, `execute_command`, `upload_bytes`, `upload_file`, `read_file`, `delete`, `bulk_delete`. Adds `/sandbox-workspace/` path rewriting. |
| `scripts/setup_node.sh` | Added an idempotent copy step right after `uv sync` that installs the two files into the venv and invalidates their bytecode. Backs up the original `__init__.py` to `__init__.py.orig` once. Also moved `TRITON_CACHE_DIR` and `TORCHINDUCTOR_CACHE_DIR` from `$REPO_CACHE` (BeeGFS) to `$SLURM_TMPDIR/…` (node-local ext4) — BeeGFS client-side metadata caching intermittently returns "file not found" on read-after-write, which crashed vLLM `profile_run` during kernel compile on job 9271002. |

A mirrored copy also lives in
`/network/scratch/m/mittalsa/prime-rl/.venv/lib/python3.12/site-packages/prime_sandboxes/`
(BeeGFS). That was the original scratch patch and is no longer load-bearing —
any new run picks up the version from `scripts/_local_patch/` via the sourced
`setup_node.sh`.

No other repo files were modified.

---

## How to revert

```bash
# 1. Remove the setup_node.sh copy step (between "uv sync" block and "VIRTUAL_ENV export").
# 2. Remove the staged patch files:
rm -rf /network/scratch/m/mittalsa/prime-rl/scripts/_local_patch

# 3. Restore the BeeGFS venv (optional — no longer load-bearing):
VENV=/network/scratch/m/mittalsa/prime-rl/.venv/lib/python3.12/site-packages
mv "$VENV/prime_sandboxes/__init__.py.orig" "$VENV/prime_sandboxes/__init__.py" 2>/dev/null
rm -f "$VENV/prime_sandboxes/_local_patch.py"

# 4. On any node with an already-built venv, restore:
#    mv $LOCAL_VENV/lib/python3.12/site-packages/prime_sandboxes/__init__.py{.orig,}
```

Or more thoroughly: wipe the node-local venv (delete `$SLURM_TMPDIR/prime-rl-venv`
or `/tmp/prime-rl-venv`) so `setup_node.sh` rebuilds fresh, then remove the
setup_node.sh patch-copy block.

---

## How to use

```bash
cd /network/scratch/m/mittalsa/prime-rl
source scripts/setup_node.sh
PRIME_RL_LOCAL_SANDBOX=1 uv run --no-sync rl @ configs/math_python/math_python.toml --log.level debug
```

The orchestrator inherits the env var into every spawned `EnvWorker`
(because `mp.get_context("spawn")` copies `os.environ`).

---

## Verified

- Import-time patching — `verifiers.utils.threaded_sandbox_client` captures
  the patched `AsyncSandboxClient`. Checked.
- Lifecycle — create → wait → execute → delete round-trips return correct
  stdout, exit code, and timeout raises `CommandTimeoutError`.
- `PythonEnv` end-to-end — numpy + sympy + error-path executions through
  the persistent REPL succeed; 8 concurrent sandboxes interleave cleanly
  and `/tmp/prime-rl-local-sb/` ends empty.
- Env var off — `AsyncSandboxClient` and `PythonEnv._WORKER_PATH` retain
  their stock values. No surprise leakage.

---

## Known limitations (dev-only patch)

- **No isolation** beyond a per-sandbox tmp dir. The host python environment
  is shared; `pip install …` inside the start command is silently skipped
  and the host venv's packages are assumed sufficient.
- **No resource limits.** `cpu_cores` / `memory_gb` / `gpu_count` from
  `CreateSandboxRequest` are echoed in the returned `Sandbox` object but
  not enforced.
- **`sandbox-fusion.sif`** (`/network/scratch/m/mittalsa/sandbox-fusion.sif`,
  8.8 GB, built from `volcengine/sandbox-fusion:server-20250609`) is not
  used — its REST API is stateless and would not support PythonEnv's
  persistent REPL without significant extra glue. Kept on disk for future
  use if stronger isolation becomes necessary.
