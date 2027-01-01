"""Regression tests for Step 2 sandbox hardening (Items A, B, C, D)."""

import asyncio
import json
import os
import runpy
import subprocess
import sys
import tempfile
import threading
import time

import pandas as pd
import pytest

import app.tools.research as research_tools
import core.strategy_sandbox as sb
import core.stress_test as stress_mod
from app.core.container import global_container
from common.rate_limiter import FixedWindowRateLimiter
from core.backtest import BacktestEngine
from core.strategy_sandbox import StrategySandboxError, run_strategy_isolated
from core.stress_test import run_synthetic_stress_test

HOLD = "def on_candle(close, rsi, state):\n    return 'hold'\n"


def _frame():
    closes = [100.0 + (i % 7) for i in range(60)]
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2020-01-01", periods=60, freq="h"),
            "open": closes,
            "high": [c + 1 for c in closes],
            "low": [c - 1 for c in closes],
            "close": closes,
            "volume": [1000.0] * 60,
        }
    )


@pytest.fixture
def engine():
    eng = BacktestEngine()
    eng.fetch_ohlcv = lambda *a, **k: _frame()
    return eng


# --------------------------------------------------------------------------- Item A: Look-ahead


_BASELINE_STRATEGY = """
def on_candle(close, rsi, state):
    return 'buy' if rsi < 50 else 'sell'
"""

_LOOKAHEAD_PROBE_STRATEGY = """
if len(candles) != 0:
    raise ValueError('top-level candles must be empty')
try:
    _ = scenarios
    raise ValueError('scenarios global must not exist')
except NameError:
    pass

def on_candle(close, rsi, state):
    if not isinstance(candles, tuple):
        raise ValueError('candles must be a tuple')
    n = len(candles)
    if len(indicators['rsi']) != n:
        raise ValueError('indicator view length mismatch')
    if candles[-1]['close'] != close:
        raise ValueError('last visible candle must be current step')
    # Reading index i+1 must fail with IndexError (no future data).
    try:
        _ = candles[n]
        raise ValueError('future candle readable')
    except IndexError:
        pass
    try:
        _ = indicators['rsi'][n]
        raise ValueError('future indicator readable')
    except IndexError:
        pass
    # Views must be read-only (MappingProxyType lacks mutating dict methods like clear/pop).
    if same_type(candles[0], {}) or same_type(indicators, {}):
        raise ValueError('views must be read-only mappings')
    return 'buy' if rsi < 50 else 'sell'
"""


def test_item_a_no_future_data_in_backtest(engine):
    baseline = engine.run(_BASELINE_STRATEGY, "TEST")
    probed = engine.run(_LOOKAHEAD_PROBE_STRATEGY, "TEST")
    assert "error" not in baseline, baseline
    assert "error" not in probed, probed
    assert probed["final_value"] == baseline["final_value"]
    assert probed["total_trades"] == baseline["total_trades"]


def test_item_a_no_future_data_in_stress_test():
    cfg = {"scenarios": 2, "master_seed": 7, "length": 60}
    baseline = run_synthetic_stress_test(strategy_code=_BASELINE_STRATEGY, config=cfg)
    probed = run_synthetic_stress_test(strategy_code=_LOOKAHEAD_PROBE_STRATEGY, config=cfg)
    assert probed["summary"]["metrics"] == baseline["summary"]["metrics"]


# --------------------------------------------------------------------------- Item B: Resource caps, child gen, semaphore, rate limit


def test_item_b_rejects_scenarios_above_500():
    with pytest.raises(ValueError, match="500"):
        run_synthetic_stress_test(strategy_code=HOLD, config={"scenarios": 501, "length": 60})


def test_item_b_rejects_length_above_5000():
    with pytest.raises(ValueError, match="5000"):
        run_synthetic_stress_test(strategy_code=HOLD, config={"scenarios": 1, "length": 5001})


def test_item_b_stress_generates_in_child_without_parent_materialization(monkeypatch):
    real_gen = stress_mod.generate_synthetic_ohlcv
    calls = {"count": 0}

    def counted(*a, **k):
        calls["count"] += 1
        return real_gen(*a, **k)

    monkeypatch.setattr(stress_mod, "generate_synthetic_ohlcv", counted)
    result = run_synthetic_stress_test(strategy_code=HOLD, config={"scenarios": 4, "master_seed": 1, "length": 60})
    assert result["summary"]["scenarios"] == 4
    # Parent generates at most once for the single worst-drawdown replay artifact, never for all scenarios.
    assert calls["count"] <= 1, f"expected <= 1 parent generation, got {calls['count']}"


def test_item_b_semaphore_caps_concurrency_at_2(monkeypatch):
    real_popen = sb.subprocess.Popen
    lock = threading.Lock()
    state = {"active": 0, "max_active": 0}

    def spy_popen(*a, **k):
        with lock:
            state["active"] += 1
            if state["active"] > state["max_active"]:
                state["max_active"] = state["active"]
        time.sleep(0.25)
        proc = real_popen(*a, **k)
        with lock:
            state["active"] -= 1
        return proc

    monkeypatch.setattr(sb.subprocess, "Popen", spy_popen)

    errors = []

    def worker():
        try:
            out = run_strategy_isolated(HOLD, [[{"close": 100.0, "rsi": 50.0}]])
            assert out["ok"] is True
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    assert state["max_active"] == 2, f"expected max concurrency 2, saw {state['max_active']}"


def test_item_b_rate_limit_10_per_minute_per_caller_and_global_fallback(monkeypatch):
    from fastmcp import Client

    from app.main import mcp

    global_container.rate_limiter = FixedWindowRateLimiter()
    monkeypatch.setattr(global_container.backtest_engine, "run", lambda *a, **k: {"ok": True})

    async def exercise():
        async with Client(mcp) as c1:
            results_c1 = []
            for _ in range(11):
                r = await c1.call_tool("run_backtest_simulation", {"strategy_code": HOLD, "symbol": "TEST"}, raise_on_error=False)
                results_c1.append(json.loads(r.content[0].text))
        async with Client(mcp) as c2:
            r2 = await c2.call_tool("run_backtest_simulation", {"strategy_code": HOLD, "symbol": "TEST"}, raise_on_error=False)
            result_c2 = json.loads(r2.content[0].text)
        return results_c1, result_c2

    try:
        res_c1, res_c2 = asyncio.run(exercise())
        assert all(item["ok"] is True for item in res_c1[:10]), res_c1[:10]
        assert res_c1[10]["ok"] is False and res_c1[10]["error"]["code"] == "rate_limited", res_c1[10]
        # Distinct caller session gets its own bucket.
        assert res_c2["ok"] is True, res_c2

        # Outside MCP context, falls back to global key at 10/min.
        global_container.rate_limiter = FixedWindowRateLimiter()
        direct = [research_tools._rate_limit("run_backtest_simulation") for _ in range(11)]
        assert all(item is None for item in direct[:10]), direct[:10]
        assert direct[10] is not None and json.loads(direct[10])["error"]["code"] == "rate_limited"
    finally:
        global_container.rate_limiter = FixedWindowRateLimiter()


# --------------------------------------------------------------------------- Item C: Bounded I/O


def test_item_c_normalizes_actions_caps_params_truncates_errors():
    code = """
PARAMS = {f"k{i}": i for i in range(100)}
def on_candle(close, rsi, state):
    n = len(candles) - 1
    if n == 0:
        return "buy"
    if n == 1:
        return "sell"
    if n == 2:
        return "hold"
    return "X" * 5000
"""
    candles = [{"close": 100.0 + i, "rsi": 50.0} for i in range(5)]
    out = run_strategy_isolated(code, [candles])
    assert out["results"][0] == ["buy", "sell", "hold", None, None]
    assert len(out["params"]) <= 64

    big_params_code = """
PARAMS = {"big": "B" * 10000, "small": 1}
def on_candle(close, rsi, state):
    return "hold"
"""
    out2 = run_strategy_isolated(big_params_code, [[{"close": 100.0, "rsi": 50.0}]])
    assert len(json.dumps(out2["params"]).encode("utf-8")) <= 4096
    assert out2["params"] == {"small": 1}

    huge_err_code = """
def on_candle(close, rsi, state):
    raise ValueError("E" * 5000)
"""
    with pytest.raises(StrategySandboxError) as exc:
        run_strategy_isolated(huge_err_code, [[{"close": 100.0, "rsi": 50.0}]])
    assert exc.value.kind == "runtime"
    assert len(str(exc.value)) < 1000
    assert "truncated" in str(exc.value)


def test_item_c_popen_overflow_kills_process_group_and_caps_stderr(monkeypatch):
    real_popen = sb.subprocess.Popen
    real_killpg = sb._kill_process_group
    seen = {"start_new_session": None, "killed": 0}

    def spy_popen(*a, **k):
        seen["start_new_session"] = k.get("start_new_session")
        return real_popen(*a, **k)

    def spy_killpg(proc):
        seen["killed"] += 1
        return real_killpg(proc)

    monkeypatch.setattr(sb.subprocess, "Popen", spy_popen)
    monkeypatch.setattr(sb, "_kill_process_group", spy_killpg)
    monkeypatch.setattr(sb, "MAX_OUTPUT_BYTES", 512)

    candles = [{"close": 100.0, "rsi": 50.0} for _ in range(300)]
    with pytest.raises(StrategySandboxError, match="size limit"):
        run_strategy_isolated(HOLD, [candles])
    assert seen["start_new_session"] is True
    assert seen["killed"] >= 1

    # Restore MAX_OUTPUT_BYTES and verify heavy stderr (>64 KB) does not hang and cap constant is 64 KB.
    monkeypatch.setattr(sb, "MAX_OUTPUT_BYTES", 8 * 1024 * 1024)
    assert sb.MAX_STDERR_BYTES == 64 * 1024

    def noisy_popen(cmd, *a, **k):
        noisy_cmd = [
            sys.executable,
            "-I",
            "-c",
            (
                "import json, sys; sys.stdin.read(); sys.stderr.write('S' * 150000); "
                "sys.stderr.flush(); print(json.dumps({'ok': True, 'results': [['hold']], 'params': {}}))"
            ),
        ]
        return real_popen(noisy_cmd, *a, **k)

    monkeypatch.setattr(sb.subprocess, "Popen", noisy_popen)
    out = run_strategy_isolated(HOLD, [[{"close": 100.0, "rsi": 50.0}]])
    assert out["ok"] is True


# --------------------------------------------------------------------------- Item D: F2 minimal hardening


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux-only prctl test")
def test_item_d_prctl_blocks_child_reading_parent_environ():
    probe = """
import ctypes, os, subprocess, sys
import app.main  # noqa: F401 - server startup must apply PR_SET_DUMPABLE=0
libc = ctypes.CDLL("libc.so.6", use_errno=True)
dumpable = libc.prctl(3, 0, 0, 0, 0)
ppid = os.getpid()
child = subprocess.run(
    [sys.executable, "-I", "-c", f'''
try:
    open("/proc/{ppid}/environ", "rb").read()
    print("READABLE")
except PermissionError:
    print("DENIED")
'''],
    capture_output=True,
    text=True,
    check=True,
)
print(f"dumpable={dumpable} child={child.stdout.strip()}")
"""
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(sb.__file__)))
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert "dumpable=0 child=DENIED" in proc.stdout, proc.stdout + proc.stderr


def test_item_d_runner_globals_lack_os_subprocess_sys():
    assert hasattr(sb, "RUNNER_SCRIPT")
    assert os.path.isfile(sb.RUNNER_SCRIPT)
    assert os.path.abspath(sb.RUNNER_SCRIPT) != os.path.abspath(sb.__file__)
    ns = runpy.run_path(sb.RUNNER_SCRIPT, run_name="inspect_runner")
    for forbidden in ("os", "subprocess", "sys"):
        assert forbidden not in ns, f"{forbidden} must not be in runner globals"


def test_item_d_child_cwd_is_empty_temp_dir_and_docstring_updated(monkeypatch):
    real_popen = sb.subprocess.Popen
    captured = {}

    def spy_popen(*a, **k):
        cwd = k.get("cwd")
        captured["cwd"] = cwd
        captured["entries_at_launch"] = os.listdir(cwd) if cwd and os.path.isdir(cwd) else None
        return real_popen(*a, **k)

    monkeypatch.setattr(sb.subprocess, "Popen", spy_popen)
    out = run_strategy_isolated(HOLD, [[{"close": 100.0, "rsi": 50.0}]])
    assert out["ok"] is True
    cwd = captured["cwd"]
    assert cwd is not None
    assert os.path.commonpath([os.path.realpath(cwd), os.path.realpath(tempfile.gettempdir())]) == os.path.realpath(tempfile.gettempdir())
    assert captured["entries_at_launch"] == []
    assert not os.path.exists(cwd)  # temp dir cleaned up after run
    assert sb.__doc__ is not None
    assert ".env" in sb.__doc__
    assert "OS isolation" in sb.__doc__
