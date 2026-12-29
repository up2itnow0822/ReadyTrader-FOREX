"""Strategy sandbox isolation and credential-leak regressions."""

import json
import subprocess
import sys

import pandas as pd
import pytest

from core.backtest import BacktestEngine
from core.strategy_sandbox import child_environment, run_strategy_isolated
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


def test_benign_strategy_still_runs_and_sees_plain_data(engine):
    code = """
seen = candles[0]['close'] > 0 and len(indicators['rsi']) == len(candles)
def on_candle(close, rsi, state):
    if not seen:
        raise ValueError('plain data missing')
    return 'buy' if rsi < 50 else 'sell'
"""
    result = engine.run(code, "TEST")
    assert "error" not in result, result
    assert result["total_trades"] >= 1


ESCAPE_SNIPPETS = [
    "x = pd.io",
    "x = pd.io.common.os",
    "x = pd.io.common.os.environ",
    "x = pd.read_pickle",
    "x = ta",
]


@pytest.mark.parametrize("snippet", ESCAPE_SNIPPETS)
def test_module_access_is_refused_in_backtest(engine, snippet):
    code = snippet + "\n" + HOLD
    result = engine.run(code, "TEST")
    assert "error" in result, result
    assert "not defined" in result["error"] or "Compilation Error" in result["error"], result


@pytest.mark.parametrize("snippet", ESCAPE_SNIPPETS)
def test_module_access_is_refused_in_stress_test(snippet):
    code = snippet + "\n" + HOLD
    with pytest.raises((ValueError, RuntimeError)) as exc:
        run_synthetic_stress_test(strategy_code=code, config={"scenarios": 2, "length": 60})
    assert "not defined" in str(exc.value)


def test_import_os_still_refused(engine):
    result = engine.run("import os\n" + HOLD, "TEST")
    assert "error" in result and "Importing 'os' is forbidden" in result["error"]


def test_child_environment_has_no_secret_like_variables(monkeypatch):
    monkeypatch.setenv("DUMMY_BROKER_API_KEY", "dummy-marker-value")
    monkeypatch.setenv("DUMMY_SECRET_TOKEN", "dummy-marker-value")
    env = child_environment()
    assert "DUMMY_BROKER_API_KEY" not in env
    assert "DUMMY_SECRET_TOKEN" not in env
    assert not any(k for k in env if any(w in k.upper() for w in ("KEY", "SECRET", "TOKEN", "PASS")))
    assert "dummy-marker-value" not in json.dumps(env)

    # The strategy itself sees only the child's environment.
    code = """
import math
def on_candle(close, rsi, state):
    return 'hold'
"""
    out = run_strategy_isolated(code, [[]])
    assert out["ok"] is True

    probe = subprocess.run(
        [sys.executable, "-I", "-c", "import os, json; print(json.dumps(sorted(os.environ)))"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    keys = json.loads(probe.stdout)
    assert "DUMMY_BROKER_API_KEY" not in keys and "DUMMY_SECRET_TOKEN" not in keys


def test_network_is_blocked_in_child():
    probe = (
        "import runpy, socket, sys\n"
        "m = runpy.run_path(sys.argv[1], run_name='sandbox_probe')\n"
        "m['_block_network']()\n"
        "results = []\n"
        "for fn in (lambda: socket.socket(), lambda: socket.create_connection(('127.0.0.1', 9), timeout=1)):\n"
        "    try:\n"
        "        fn()\n"
        "        results.append('open')\n"
        "    except OSError as e:\n"
        "        results.append('blocked' if 'disabled' in str(e) else 'other')\n"
        "print(','.join(results))\n"
    )
    import core.strategy_sandbox as sb

    proc = subprocess.run(
        [sys.executable, "-I", "-c", probe, sb.__file__],
        env=child_environment(),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert proc.stdout.strip() == "blocked,blocked", proc.stdout + proc.stderr


def test_strategy_runs_in_a_separate_process(monkeypatch):
    import core.strategy_sandbox as sb

    seen = {}
    real = sb.subprocess.run

    def spy(*a, **k):
        seen["env"] = k.get("env")
        seen["cmd"] = a[0]
        return real(*a, **k)

    monkeypatch.setattr(sb.subprocess, "run", spy)
    monkeypatch.setenv("DUMMY_BROKER_API_KEY", "dummy-marker-value")
    out = run_strategy_isolated(HOLD, [[]])
    assert out["ok"] is True
    assert "-I" in seen["cmd"]
    assert "DUMMY_BROKER_API_KEY" not in seen["env"]


def test_strategy_timeout_is_enforced():
    from core.strategy_sandbox import StrategySandboxError

    code = "def on_candle(close, rsi, state):\n    while True:\n        pass\n"
    with pytest.raises(StrategySandboxError) as exc:
        run_strategy_isolated(code, [[{"close": 1.0, "rsi": 50.0}]], timeout=3)
    assert exc.value.kind == "sandbox"


def test_market_news_error_does_not_include_request_text(monkeypatch):
    import requests

    import intelligence.core as core

    marker = "dummy-marker-value"
    monkeypatch.setenv("ALPHAVANTAGE_API_KEY", marker)

    def boom(*a, **k):
        raise requests.exceptions.ConnectionError(
            "HTTPSConnectionPool: failed url: /query?function=NEWS_SENTIMENT&apikey=" + marker
        )

    monkeypatch.setattr(core.requests, "get", boom)
    res = core.get_market_news()
    assert marker not in str(res)
    assert "ConnectionError" in str(res)
