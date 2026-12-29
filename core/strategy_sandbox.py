"""Isolated runner for caller-supplied strategy code.

Strategy code used to run in the server process with the pd and ta modules in its
globals. pd.io.common.os reaches the real os module, so that was a sandbox escape.
Now:

* no module objects are placed in the strategy globals; the strategy receives plain
  precomputed data instead (candles: a list of dicts of OHLCV plus the precomputed
  rsi, sma_20 and sma_50 columns; indicators: the same columns as lists);
* the RestrictedPython guards are unchanged;
* the strategy is compiled, executed and called once per candle inside a child process
  started with python -I. The child gets a minimal environment (PATH, locale, TZ and
  the Windows system variables only), so no keys or tokens from the server environment
  are visible to it. Before any strategy code runs, the child blocks socket creation and
  connections, applies CPU, address-space and file-size limits, and sends its own stdout
  to stderr so strategy print calls cannot corrupt the result.

Limits: the network block is a Python-level monkeypatch, not an OS network namespace, so
it holds only while the RestrictedPython guards hold. The child runs as the same OS user
and can still read files the user can read if the guards were bypassed. Wall-clock time is
bounded by a parent-side timeout that kills the child.
"""

from __future__ import annotations

import json
import math
import os
import subprocess  # nosec B404 - runs this interpreter on the fixed sandbox runner script
import sys
from typing import Any, Dict, List, Optional, Sequence

DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
_CHILD_MEMORY_BYTES = 1024 * 1024 * 1024
_CHILD_FILE_BYTES = 1024 * 1024
_ENV_ALLOWLIST = ("PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "SYSTEMROOT", "WINDIR")

_PLAIN_TYPES = (str, int, float, bool, type(None))


class StrategySandboxError(Exception):
    """The strategy failed to compile, did not define on_candle, or raised."""

    def __init__(self, kind: str, message: str, index: Optional[int] = None):
        super().__init__(message)
        self.kind = kind  # "compile" | "missing" | "runtime" | "sandbox"
        self.index = index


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


def run_strategy_isolated(
    strategy_code: str,
    scenarios: List[List[Dict[str, Any]]],
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Run strategy_code over each scenario in the isolated child.

    Returns {"results": [[action or None per candle], ...], "params": {...}}.
    A None action means the candle was skipped because its rsi is missing.
    Raises StrategySandboxError on strategy failure, timeout or child failure.
    """
    payload = json.dumps({"strategy_code": strategy_code, "scenarios": scenarios})
    cmd = [sys.executable, "-I", os.path.abspath(__file__)]
    try:
        proc = subprocess.run(  # nosec B603 - fixed argv, no shell
            cmd,
            input=payload,
            capture_output=True,
            text=True,
            env=child_environment(),
            timeout=timeout,
            cwd=os.path.dirname(os.path.abspath(__file__)),
        )
    except subprocess.TimeoutExpired:
        raise StrategySandboxError("sandbox", f"Strategy exceeded the {int(timeout)}s time limit") from None
    if proc.returncode != 0 or not proc.stdout:
        raise StrategySandboxError("sandbox", f"Strategy sandbox exited with status {proc.returncode}")
    if len(proc.stdout) > MAX_OUTPUT_BYTES:
        raise StrategySandboxError("sandbox", "Strategy sandbox output exceeded the size limit")
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        raise StrategySandboxError("sandbox", "Strategy sandbox returned an unreadable result") from None
    if not out.get("ok"):
        raise StrategySandboxError(out.get("kind", "sandbox"), str(out.get("error", "strategy failed")), out.get("index"))
    return out


# --------------------------------------------------------------------------- child side


def _block_network() -> None:
    import socket

    def _denied(*_a: Any, **_k: Any) -> Any:
        raise OSError("Network access is disabled in the strategy sandbox")

    class _DeniedSocket:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            raise OSError("Network access is disabled in the strategy sandbox")

    socket.socket = _DeniedSocket  # type: ignore[misc,assignment]
    socket.socketpair = _denied  # type: ignore[assignment]
    socket.create_connection = _denied  # type: ignore[assignment]
    socket.create_server = _denied  # type: ignore[assignment]
    socket.getaddrinfo = _denied  # type: ignore[assignment]


def _apply_limits(cpu_seconds: int) -> None:
    try:
        import resource
    except ImportError:  # non-POSIX
        return
    for name, limit in (
        ("RLIMIT_CPU", cpu_seconds),
        ("RLIMIT_AS", _CHILD_MEMORY_BYTES),
        ("RLIMIT_FSIZE", _CHILD_FILE_BYTES),
        ("RLIMIT_CORE", 0),
    ):
        res = getattr(resource, name, None)
        if res is None:
            continue
        try:
            soft, hard = resource.getrlimit(res)
            new_hard = limit if hard == resource.RLIM_INFINITY else min(hard, limit)
            resource.setrlimit(res, (min(limit, new_hard), new_hard))
        except (ValueError, OSError):
            pass


def _build_scope(candles: List[Dict[str, Any]], scenarios: List[List[Dict[str, Any]]]) -> Dict[str, Any]:
    from RestrictedPython import safe_globals, utility_builtins

    def safe_getattr(obj, name):
        """Allow access to attributes that don't start with underscore."""
        if name.startswith("_"):
            raise AttributeError(f"Access to private attribute '{name}' is forbidden")
        return getattr(obj, name)

    def safe_import(name, *args, **kwargs):
        """Restrict imports to a whitelist."""
        whitelist = ["math"]
        if name in whitelist:
            return __import__(name, *args, **kwargs)
        raise ImportError(f"Importing '{name}' is forbidden.")

    def safe_getitem(obj, key):
        if isinstance(key, str) and key.startswith("_"):
            raise KeyError("Access to private keys is forbidden")
        return obj[key]

    def safe_setitem(obj, key, value):
        if isinstance(key, str) and key.startswith("_"):
            raise KeyError("Access to private keys is forbidden")
        obj[key] = value
        return value

    global_scope = safe_globals.copy()
    global_scope.update(utility_builtins)
    global_scope["__builtins__"] = dict(global_scope["__builtins__"])
    global_scope["__builtins__"]["__import__"] = safe_import
    global_scope["_getattr_"] = safe_getattr
    global_scope["_getitem_"] = safe_getitem
    global_scope["_setitem_"] = safe_setitem
    global_scope["_getiter_"] = iter

    # Plain precomputed data only; no pandas/ta module objects.
    global_scope["candles"] = candles
    global_scope["scenarios"] = scenarios
    global_scope["indicators"] = {
        col: [row.get(col) for row in candles] for col in ("rsi", "sma_20", "sma_50")
    }
    return global_scope


def _child_main() -> int:
    real_stdout = sys.stdout
    sys.stdout = sys.stderr  # strategy prints must not corrupt the result channel
    _block_network()
    _apply_limits(int(DEFAULT_TIMEOUT_SECONDS))

    def emit(obj: Dict[str, Any]) -> None:
        real_stdout.write(json.dumps(obj))
        real_stdout.flush()

    try:
        request = json.loads(sys.stdin.read())
        strategy_code = str(request["strategy_code"])
        scenarios = request.get("scenarios") or [[]]
    except Exception as e:  # noqa: BLE001
        emit({"ok": False, "kind": "sandbox", "error": f"bad sandbox request: {type(e).__name__}"})
        return 0

    from RestrictedPython import compile_restricted

    candles = scenarios[0] if scenarios else []
    scope = _build_scope(candles, scenarios)
    try:
        byte_code = compile_restricted(strategy_code, "<strategy>", "exec")
        # RestrictedPython sandbox: exec runs caller strategy code under the guards above.
        exec(byte_code, scope, scope)  # nosec B102
    except Exception as e:  # noqa: BLE001
        emit({"ok": False, "kind": "compile", "error": str(e)})
        return 0

    on_candle = scope.get("on_candle")
    if not on_candle:
        emit({"ok": False, "kind": "missing", "error": "Strategy code must define on_candle(...)"})
        return 0

    results = []
    for scenario in scenarios:
        state: Dict[str, Any] = {}
        actions: List[Any] = []
        for i, row in enumerate(scenario):
            rsi = row.get("rsi")
            if rsi is None:
                actions.append(None)
                continue
            try:
                action = on_candle(row.get("close"), rsi, state)
            except Exception as e:  # noqa: BLE001
                emit({"ok": False, "kind": "runtime", "error": str(e), "index": i})
                return 0
            actions.append(action if isinstance(action, _PLAIN_TYPES) else repr(action)[:200])
        results.append(actions)

    params = scope.get("PARAMS")
    if not isinstance(params, dict):
        params = {}
    try:
        params = json.loads(json.dumps(params))
    except (TypeError, ValueError):
        params = {}
    emit({"ok": True, "results": results, "params": params})
    return 0


if __name__ == "__main__":
    sys.exit(_child_main())
