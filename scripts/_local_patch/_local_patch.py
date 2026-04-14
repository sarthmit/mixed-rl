"""Local subprocess-based drop-in for the prime_sandboxes remote clients.

Activated when environment variable ``PRIME_RL_LOCAL_SANDBOX=1`` is set.
Every sandbox becomes a directory under ``PRIME_RL_LOCAL_SB_BASE`` (default
``/tmp/prime-rl-local-sb``) and every ``execute_command`` call is a host
subprocess. The placeholder ``__SB_ROOT__`` in any command is rewritten to
the per-sandbox directory, and ``pip install`` lines are neutralised (the
host python is expected to already have numpy/sympy/etc.).

See EDITS.md at the prime-rl repo root for revert instructions.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from prime_sandboxes.exceptions import CommandTimeoutError
from prime_sandboxes.models import (
    BulkDeleteSandboxResponse,
    CommandResponse,
    CreateSandboxRequest,
    FileUploadResponse,
    ReadFileResponse,
    Sandbox,
    SandboxListResponse,
)

SANDBOX_ROOT_PLACEHOLDER = "__SB_ROOT__"
LOCAL_SB_BASE = Path(os.environ.get("PRIME_RL_LOCAL_SB_BASE", "/tmp/prime-rl-local-sb"))

_PIP_INSTALL_RE = re.compile(r"pip install [^\n]*")

# Some environments (code-env) hard-code paths like /sandbox-workspace/...
# Rewrite them to per-sandbox dirs so hosts don't collide on a shared /sandbox-workspace.
_HARDCODED_ABS_DIRS = ("/sandbox-workspace",)

# Shared across threads within a process. Each subprocess (spawn'd worker)
# gets its own dict because this module is reimported.
_PROCESSES: dict[str, subprocess.Popen] = {}
_DIRS: dict[str, Path] = {}
_SANDBOXES: dict[str, Sandbox] = {}


def _sandbox_dir(sandbox_id: str) -> Path:
    LOCAL_SB_BASE.mkdir(parents=True, exist_ok=True)
    p = LOCAL_SB_BASE / sandbox_id
    p.mkdir(parents=True, exist_ok=True)
    return p


def _rewrite_path(path: str, sandbox_dir: Path) -> str:
    """Map a sandbox-visible absolute path to its host-visible location."""
    if SANDBOX_ROOT_PLACEHOLDER in path:
        return path.replace(SANDBOX_ROOT_PLACEHOLDER, str(sandbox_dir))
    for hard in _HARDCODED_ABS_DIRS:
        if path == hard or path.startswith(hard + "/"):
            return str(sandbox_dir) + path
    return path


def _substitute(cmd: str, sandbox_dir: Path) -> str:
    cmd = cmd.replace(SANDBOX_ROOT_PLACEHOLDER, str(sandbox_dir))
    for hard in _HARDCODED_ABS_DIRS:
        cmd = cmd.replace(hard, str(sandbox_dir) + hard)
    cmd = _PIP_INSTALL_RE.sub("true # pip install skipped by local sandbox patch", cmd)
    return cmd


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _make_sandbox_obj(sandbox_id: str, request: CreateSandboxRequest) -> Sandbox:
    now = _now_iso()
    return Sandbox.model_validate(
        {
            "id": sandbox_id,
            "name": request.name,
            "dockerImage": request.docker_image,
            "startCommand": request.start_command,
            "cpuCores": request.cpu_cores,
            "memoryGB": request.memory_gb,
            "diskSizeGB": request.disk_size_gb,
            "diskMountPath": "/",
            "gpuCount": request.gpu_count,
            "gpuType": request.gpu_type,
            "vm": request.vm,
            "networkAccess": request.network_access,
            "status": "RUNNING",
            "timeoutMinutes": request.timeout_minutes,
            "environmentVars": request.environment_vars,
            "secrets": request.secrets,
            "advancedConfigs": request.advanced_configs,
            "labels": request.labels,
            "createdAt": now,
            "updatedAt": now,
        }
    )


def _build_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Ensure the sandbox subprocess uses the current (venv) python interpreter."""
    import sys

    base = dict(os.environ)
    # NOTE: do NOT resolve() — .venv/bin/python is a symlink into a uv-managed
    # python, and we need PATH to point at .venv/bin (which has numpy etc.).
    bin_dir = str(Path(sys.executable).parent)
    path = base.get("PATH", "")
    if bin_dir not in path.split(":"):
        base["PATH"] = f"{bin_dir}:{path}" if path else bin_dir
    # Drop a forced VIRTUAL_ENV mismatch from a parent shell.
    base.setdefault("VIRTUAL_ENV", str(Path(sys.executable).parent.parent))
    if extra:
        base.update(extra)
    return base


def _spawn_start(sandbox_id: str, sandbox_dir: Path, start_command: str | None) -> None:
    if not start_command:
        return
    cmd = _substitute(start_command, sandbox_dir)
    log_path = sandbox_dir / "start.log"
    with open(log_path, "w") as log_file:
        proc = subprocess.Popen(
            ["bash", "-c", cmd],
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
            cwd=str(sandbox_dir),
            env=_build_subprocess_env(),
        )
    _PROCESSES[sandbox_id] = proc


def _terminate(sandbox_id: str) -> None:
    proc = _PROCESSES.pop(sandbox_id, None)
    if proc is not None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    sandbox_dir = _DIRS.pop(sandbox_id, None)
    _SANDBOXES.pop(sandbox_id, None)
    if sandbox_dir and sandbox_dir.exists():
        shutil.rmtree(sandbox_dir, ignore_errors=True)


class LocalAsyncSandboxClient:
    """Async drop-in for prime_sandboxes.AsyncSandboxClient."""

    def __init__(self, **kwargs: Any) -> None:
        # accept and ignore all remote-client kwargs (max_connections, etc.)
        self._kwargs = kwargs

    async def create(self, request: CreateSandboxRequest) -> Sandbox:
        sandbox_id = uuid.uuid4().hex
        sandbox_dir = _sandbox_dir(sandbox_id)
        _DIRS[sandbox_id] = sandbox_dir
        _spawn_start(sandbox_id, sandbox_dir, request.start_command)
        sandbox = _make_sandbox_obj(sandbox_id, request)
        _SANDBOXES[sandbox_id] = sandbox
        return sandbox

    async def list(
        self,
        team_id: str | None = None,
        per_page: int = 1000,
        page: int = 1,
        exclude_terminated: bool = True,
        **kwargs: Any,
    ) -> SandboxListResponse:
        # Single page is enough for our local store.
        items = list(_SANDBOXES.values())
        return SandboxListResponse.model_validate(
            {
                "sandboxes": items,
                "total": len(items),
                "page": page,
                "perPage": per_page,
                "hasNext": False,
            }
        )

    async def get(self, sandbox_id: str) -> Sandbox:
        sandbox = _SANDBOXES.get(sandbox_id)
        if sandbox is None:
            raise KeyError(f"unknown sandbox {sandbox_id!r}")
        return sandbox

    async def upload_bytes(
        self,
        sandbox_id: str,
        file_path: str,
        file_bytes: bytes,
        filename: str | None = None,
        **kwargs: Any,
    ) -> FileUploadResponse:
        sandbox_dir = _DIRS.get(sandbox_id) or _sandbox_dir(sandbox_id)
        _DIRS.setdefault(sandbox_id, sandbox_dir)
        target = Path(_rewrite_path(file_path, sandbox_dir))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(file_bytes)
        return FileUploadResponse.model_validate(
            {
                "success": True,
                "path": file_path,
                "size": len(file_bytes),
                "timestamp": datetime.now(timezone.utc),
            }
        )

    async def upload_file(
        self,
        sandbox_id: str,
        file_path: str,
        local_path: str,
        **kwargs: Any,
    ) -> FileUploadResponse:
        data = Path(local_path).read_bytes()
        return await self.upload_bytes(sandbox_id, file_path, data, **kwargs)

    async def read_file(self, sandbox_id: str, file_path: str, **kwargs: Any) -> ReadFileResponse:
        sandbox_dir = _DIRS.get(sandbox_id) or _sandbox_dir(sandbox_id)
        _DIRS.setdefault(sandbox_id, sandbox_dir)
        target = Path(_rewrite_path(file_path, sandbox_dir))
        data = target.read_bytes() if target.exists() else b""
        return ReadFileResponse(content=data.decode("utf-8", errors="replace"), size=len(data))

    async def wait_for_creation(self, sandbox_id: str, timeout: float = 120.0) -> None:
        # The local start command is already launched; no remote provisioning.
        return None

    async def execute_command(
        self,
        sandbox_id: str,
        command: str,
        working_dir: str | None = None,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> CommandResponse:
        sandbox_dir = _DIRS.get(sandbox_id)
        if sandbox_dir is None:
            sandbox_dir = _sandbox_dir(sandbox_id)
            _DIRS[sandbox_id] = sandbox_dir
        sub_command = _substitute(command, sandbox_dir)
        cwd = working_dir or str(sandbox_dir)
        loop = asyncio.get_running_loop()
        sub_env = _build_subprocess_env(env)

        def _run() -> CommandResponse:
            try:
                cp = subprocess.run(
                    ["bash", "-c", sub_command],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    env=sub_env,
                )
            except subprocess.TimeoutExpired as exc:
                raise CommandTimeoutError(
                    sandbox_id=sandbox_id,
                    command=sub_command,
                    timeout=int(timeout or 0),
                ) from exc
            return CommandResponse(
                stdout=cp.stdout or "",
                stderr=cp.stderr or "",
                exit_code=cp.returncode,
            )

        return await loop.run_in_executor(None, _run)

    async def delete(self, sandbox_id: str) -> None:
        _terminate(sandbox_id)

    async def bulk_delete(
        self,
        sandbox_ids: list[str] | None = None,
        labels: list[str] | None = None,
    ) -> BulkDeleteSandboxResponse:
        succeeded: list[str] = []
        failed: list[dict[str, str]] = []
        for sid in sandbox_ids or []:
            try:
                _terminate(sid)
                succeeded.append(sid)
            except Exception as exc:  # noqa: BLE001
                failed.append({"id": sid, "error": str(exc)})
        return BulkDeleteSandboxResponse(
            succeeded=succeeded, failed=failed, message="local"
        )

    async def aclose(self) -> None:
        return None


class LocalSandboxClient:
    """Sync drop-in for prime_sandboxes.SandboxClient (used during teardown)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._args = args
        self._kwargs = kwargs

    def bulk_delete(
        self,
        sandbox_ids: list[str] | None = None,
        labels: list[str] | None = None,
    ) -> BulkDeleteSandboxResponse:
        succeeded: list[str] = []
        for sid in sandbox_ids or []:
            _terminate(sid)
            succeeded.append(sid)
        return BulkDeleteSandboxResponse(
            succeeded=succeeded, failed=[], message="local"
        )

    def delete(self, sandbox_id: str) -> None:
        _terminate(sandbox_id)


def is_enabled() -> bool:
    return os.environ.get("PRIME_RL_LOCAL_SANDBOX", "0") not in {"", "0", "false", "False"}


_LOCAL_WORKER_SCRIPT = r"""
import ast
import contextlib
import io
import json
import os
from pathlib import Path
import traceback

WORKER_PATH = os.path.abspath(__file__)
_ROOT = os.environ["SANDBOX_ROOT"]
COMMAND_FIFO = _ROOT + "/python_env_cmd"
RESPONSE_FIFO = _ROOT + "/python_env_res"
READY_FLAG = _ROOT + "/python_env_ready"

def ensure_fifo(path):
    if os.path.exists(path):
        os.remove(path)
    os.mkfifo(path)

for fifo_path in (COMMAND_FIFO, RESPONSE_FIFO):
    ensure_fifo(fifo_path)

Path(READY_FLAG).write_text("ready", encoding="utf-8")

namespace = {"__name__": "__main__"}
execution_count = 0

while True:
    with open(COMMAND_FIFO, "r", encoding="utf-8") as command_file:
        payload = command_file.read()
    if not payload:
        continue
    request = json.loads(payload)
    if request.get("shutdown"):
        break
    code = request.get("code", "")
    execution_count += 1
    result = {
        "status": "ok",
        "stdout": "",
        "stderr": "",
        "result": None,
        "execution_count": execution_count,
    }
    stdout_buffer = io.StringIO()
    stderr_buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(stdout_buffer), contextlib.redirect_stderr(stderr_buffer):
            module_ast = ast.parse(code, mode="exec")
            body = list(module_ast.body)
            trailing_expr = None
            if body and isinstance(body[-1], ast.Expr):
                trailing_expr = body.pop()
            if body:
                exec_module = ast.Module(body=body, type_ignores=[])
                exec(compile(exec_module, "<cell>", "exec"), namespace, namespace)
            if trailing_expr is not None:
                value = eval(
                    compile(ast.Expression(trailing_expr.value), "<cell>", "eval"),
                    namespace,
                    namespace,
                )
                if value is not None:
                    result["result"] = repr(value)
    except Exception:
        result["status"] = "error"
        result["result"] = traceback.format_exc()
    result["stdout"] = stdout_buffer.getvalue()
    result["stderr"] = stderr_buffer.getvalue()
    with open(RESPONSE_FIFO, "w", encoding="utf-8") as response_file:
        response_file.write(json.dumps(result))
"""


def patch_python_env_class_attrs() -> None:
    """Rewrite verifiers.envs.python_env.PythonEnv class attrs to use placeholders.

    Must run before any PythonEnv() is constructed. Safe to call multiple times.

    The stock _WORKER_SCRIPT has fifo paths formatted in at class init time, so
    when it is base64-encoded and decoded inside the sandbox the placeholder
    string ``__SB_ROOT__`` would never be rewritten. We replace the template
    with one that reads ``SANDBOX_ROOT`` from the environment at runtime; the
    start command exports ``SANDBOX_ROOT=__SB_ROOT__`` which is substituted by
    ``_substitute`` when the command actually runs.
    """
    from verifiers.envs.python_env import PythonEnv

    PythonEnv._WORKER_PATH = f"{SANDBOX_ROOT_PLACEHOLDER}/python_worker.py"
    PythonEnv._WORKER_PID_FILE = f"{SANDBOX_ROOT_PLACEHOLDER}/python_worker.pid"
    PythonEnv._COMMAND_FIFO = f"{SANDBOX_ROOT_PLACEHOLDER}/python_env_cmd"
    PythonEnv._RESPONSE_FIFO = f"{SANDBOX_ROOT_PLACEHOLDER}/python_env_res"
    PythonEnv._READY_FLAG = f"{SANDBOX_ROOT_PLACEHOLDER}/python_env_ready"

    # Rewrite the worker script to read SANDBOX_ROOT at runtime. Escape all
    # braces because PythonEnv.__init__ calls .format() on this template; our
    # version has no format fields but still contains dict literals.
    escaped = _LOCAL_WORKER_SCRIPT.replace("{", "{{").replace("}", "}}")
    PythonEnv._WORKER_SCRIPT = escaped

    # Prepend ``export SANDBOX_ROOT=...`` inside the inner ``bash -lc`` so the
    # worker sees the real directory. The placeholder here is replaced per
    # sandbox by _substitute().
    original_template = PythonEnv._START_COMMAND_TEMPLATE
    if "export SANDBOX_ROOT" not in original_template:
        PythonEnv._START_COMMAND_TEMPLATE = original_template.replace(
            "set -euo pipefail",
            f'set -euo pipefail\n        export SANDBOX_ROOT="{SANDBOX_ROOT_PLACEHOLDER}"',
            1,
        )


def install_python_env_import_hook() -> None:
    """Ensure PythonEnv class attrs are patched immediately after its module loads."""
    import importlib.abc
    import importlib.util
    import sys

    target = "verifiers.envs.python_env"
    if target in sys.modules:
        patch_python_env_class_attrs()
        return

    class _PatchingLoader(importlib.abc.Loader):
        def __init__(self, inner: importlib.abc.Loader) -> None:
            self._inner = inner

        def create_module(self, spec):  # type: ignore[override]
            if hasattr(self._inner, "create_module"):
                return self._inner.create_module(spec)  # type: ignore[attr-defined]
            return None

        def exec_module(self, module):  # type: ignore[override]
            self._inner.exec_module(module)  # type: ignore[attr-defined]
            patch_python_env_class_attrs()

    class _PatchingFinder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):  # type: ignore[override]
            if fullname != "verifiers.envs.python_env":
                return None
            # Find the real spec without re-triggering ourselves.
            for finder in sys.meta_path:
                if finder is self:
                    continue
                find = getattr(finder, "find_spec", None)
                if find is None:
                    continue
                spec = find(fullname, path, target)
                if spec is not None and spec.loader is not None:
                    spec.loader = _PatchingLoader(spec.loader)
                    return spec
            return None

    # De-dupe: only insert one finder.
    for f in sys.meta_path:
        if isinstance(f, _PatchingFinder):
            return
    sys.meta_path.insert(0, _PatchingFinder())


def apply() -> None:
    """Apply all local-sandbox patches. Idempotent."""
    import prime_sandboxes

    prime_sandboxes.AsyncSandboxClient = LocalAsyncSandboxClient  # type: ignore[attr-defined]
    prime_sandboxes.SandboxClient = LocalSandboxClient  # type: ignore[attr-defined]
    # verifiers.utils.threaded_sandbox_client pulls AsyncSandboxClient by name
    # at import time, so we must install this patch before that module is
    # imported for the first time.
    install_python_env_import_hook()
