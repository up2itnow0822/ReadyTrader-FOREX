"""Isolated runner for caller-supplied strategy code.

Strategy code used to run in the server process with the pd and ta modules in its
globals. pd.io.common.os reaches the real os module, so that was a sandbox escape.
Now:

* no module objects are placed in the strategy globals; before each ``on_candle`` call,
  the harness exposes read-only per-step views (tuples of read-only mappings) holding
  history up to and including index ``i`` only, preventing look-ahead;
* the RestrictedPython guards (including ``safer_getattr``) enforce attribute, format and
  Formatter restrictions;
* the strategy is compiled, executed and called once per candle inside a dedicated
  minimal child runner script started with ``python -I`` in an empty temporary directory.
  The child gets a scrubbed environment (PATH, locale, TZ and Windows system variables
  only), so no keys or tokens from the server environment are visible to it. Before any
  strategy code runs, the child blocks socket creation and connections, applies CPU,
  address-space, file-size and core-dump limits, and sends its own stdout to stderr so
  strategy print calls cannot corrupt the result;
* concurrency is bounded to at most 2 concurrent sandbox runs, child stdout is read
  incrementally up to ``MAX_OUTPUT_BYTES`` (killing the child's process group on
  overflow), and child stderr is capped at 64 KB.

Limits: this is NOT full OS isolation (uid/namespace/nsjail). The network block is a
Python-level monkeypatch, and the child runs as the same OS user. A guard bypass can
still read any file the server user can read, ``.env`` included, until OS isolation
lands. On Linux, ``harden_process()`` sets ``PR_SET_DUMPABLE=0`` at server start to
block ``/proc/<ppid>/environ`` reads across the child boundary. Wall-clock time is
bounded by a parent-side timeout that kills the child's process group.
"""

from __future__ import annotations

import importlib.util
import json
import math
import os
import signal
import subprocess  # nosec B404 - runs this interpreter on the fixed minimal runner script
import sys
import tempfile
import threading
from typing import Any, Dict, List, Optional, Sequence


def _load_runner_module():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_sandbox_runner.py")
    spec = importlib.util.spec_from_file_location("core._sandbox_runner", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_RUNNER_MOD = _load_runner_module()
_block_network = _RUNNER_MOD._block_network
_build_scope = _RUNNER_MOD._build_scope

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_CONCURRENT_RUNS",
    "MAX_OUTPUT_BYTES",
    "MAX_STDERR_BYTES",
    "RUNNER_SCRIPT",
    "StrategySandboxError",
    "_block_network",
    "_build_scope",
    "candles_from_frame",
    "child_environment",
    "harden_process",
    "run_strategy_isolated",
    "run_stress_strategy_isolated",
]

DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
MAX_CONCURRENT_RUNS = 2
_ENV_ALLOWLIST = ("PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "SYSTEMROOT", "WINDIR")

RUNNER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_sandbox_runner.py")
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SANDBOX_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT_RUNS)


class StrategySandboxError(Exception):
    """The strategy failed to compile, did not define on_candle, or raised."""

    def __init__(self, kind: str, message: str, index: Optional[int] = None):
        super().__init__(message)
        self.kind = kind  # "compile" | "missing" | "runtime" | "sandbox"
        self.index = index


def harden_process() -> bool:
    """Disable core dumps and /proc/<pid>/environ ptrace access on Linux via prctl(PR_SET_DUMPABLE, 0).

    No-op on non-Linux platforms.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        pr_set_dumpable = 4
        return int(libc.prctl(pr_set_dumpable, 0, 0, 0, 0)) == 0
    except Exception:  # noqa: BLE001
        return False


def child_environment() -> Dict[str, str]:
    """Minimal environment for the strategy child: never a copy of os.environ."""
    env = {k: os.environ[k] for k in _ENV_ALLOWLIST if k in os.environ}
    env.setdefault("PATH", os.defpath)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _plain(value: Any) -> Any:
    """Convert numpy/pandas scalars to plain Python values; NaN/NaT become None."""
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        try:
            value = value.item()
        except (ValueError, AttributeError):
            pass
    if isinstance(value, float) and math.isnan(value):
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if value != value:  # NaT
        return None
    return str(value)


def candles_from_frame(df: Any, columns: Sequence[str]) -> List[Dict[str, Any]]:
    """Plain list of dicts built from a DataFrame, outside the sandbox."""
    rows: List[Dict[str, Any]] = []
    present = [c for c in columns if c in df.columns]
    for record in df[present].to_dict(orient="records"):
        rows.append({k: _plain(v) for k, v in record.items()})
    return rows


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    """Kill the child's entire process group (falls back to proc.kill if killpg unavailable)."""
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _run_runner(payload_obj: Dict[str, Any], *, timeout: float) -> Dict[str, Any]:
    """Spawn the minimal runner script under the concurrency semaphore with bounded I/O."""
    payload_bytes = json.dumps(payload_obj).encode("utf-8")
    cmd = [sys.executable, "-I", RUNNER_SCRIPT]
    max_stdout = MAX_OUTPUT_BYTES
    max_stderr = MAX_STDERR_BYTES

    with _SANDBOX_SEMAPHORE:
        with tempfile.TemporaryDirectory(prefix="rt-sandbox-") as tmpdir:
            proc = subprocess.Popen(  # nosec B603 - fixed argv, no shell
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_environment(),
                cwd=tmpdir,
                start_new_session=True,
            )

            stdout_chunks: List[bytes] = []
            stderr_buf = bytearray()
            overflow = threading.Event()

            def _write_stdin() -> None:
                assert proc.stdin is not None
                try:
                    proc.stdin.write(payload_bytes)
                    proc.stdin.flush()
                except OSError:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass

            def _read_stdout() -> None:
                assert proc.stdout is not None
                total = 0
                try:
                    while True:
                        chunk = proc.stdout.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_stdout:
                            overflow.set()
                            _kill_process_group(proc)
                            break
                        stdout_chunks.append(chunk)
                except OSError:
                    pass
                finally:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass

            def _read_stderr() -> None:
                assert proc.stderr is not None
                try:
                    while True:
                        chunk = proc.stderr.read(8192)
                        if not chunk:
                            break
                        remaining = max_stderr - len(stderr_buf)
                        if remaining > 0:
                            stderr_buf.extend(chunk[:remaining])
                except OSError:
                    pass
                finally:
                    try:
                        proc.stderr.close()
                    except OSError:
                        pass

            t_in = threading.Thread(target=_write_stdin, daemon=True)
            t_out = threading.Thread(target=_read_stdout, daemon=True)
            t_err = threading.Thread(target=_read_stderr, daemon=True)
            t_in.start()
            t_out.start()
            t_err.start()

            timed_out = False
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_process_group(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

            t_in.join(timeout=2)
            t_out.join(timeout=2)
            t_err.join(timeout=2)

            if timed_out:
                raise StrategySandboxError("sandbox", f"Strategy exceeded the {int(timeout)}s time limit") from None
            if overflow.is_set():
                raise StrategySandboxError("sandbox", "Strategy sandbox output exceeded the size limit")

            stdout_bytes = b"".join(stdout_chunks)
            if proc.returncode != 0 or not stdout_bytes:
                raise StrategySandboxError("sandbox", f"Strategy sandbox exited with status {proc.returncode}")
            try:
                out = json.loads(stdout_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise StrategySandboxError("sandbox", "Strategy sandbox returned an unreadable result") from None
            if not out.get("ok"):
                raise StrategySandboxError(out.get("kind", "sandbox"), str(out.get("error", "strategy failed")), out.get("index"))
            return out


def run_strategy_isolated(
    strategy_code: str,
    scenarios: List[List[Dict[str, Any]]],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Run strategy_code over each scenario in the isolated child.

    Returns {"results": [[action or None per candle], ...], "params": {...}}.
    A None action means the candle was skipped because its rsi is missing or returned an invalid action.
    Raises StrategySandboxError on strategy failure, timeout or child failure.
    """
    return _run_runner(
        {"mode": "scenarios", "strategy_code": strategy_code, "scenarios": scenarios},
        timeout=timeout,
    )


def run_stress_strategy_isolated(
    strategy_code: str,
    stress_config: Dict[str, Any],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Generate synthetic scenarios from seeds inside the child and run strategy_code over them.

    Returns {"scenario_summaries": [...], "worst_dd_seed": int | None, "worst_dd_actions": [...], "params": {...}}.
    """
    return _run_runner(
        {
            "mode": "synthetic_stress",
            "strategy_code": strategy_code,
            "repo_root": _REPO_ROOT,
            "stress_config": stress_config,
        },
        timeout=timeout,
    )
