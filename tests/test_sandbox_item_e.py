"""Regression tests for Step 2 Item E (SO SOS-76 payloads + pd/ta absence).

Every payload runs against the DEFAULT sandbox (nothing deliberately exposed),
in both top-level and on_candle phases, on both backtest and stress_test paths.
No test calls os.system or executes any command; tests only assert refusal.
"""

import textwrap

import pandas as pd
import pytest
import ta

import core.strategy_sandbox as sb
from core.backtest import BacktestEngine
from core.stress_test import run_synthetic_stress_test

HOLD = "def on_candle(close, rsi, state):\n    return 'hold'\n"
PRELUDE = "def fn():\n    return 'dummy-marker'\n\n"


@pytest.fixture
def engine():
    closes = [100.0 + (i % 7) for i in range(60)]
    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range("2020-01-01", periods=60, freq="h"),
            "open": closes,
            "high": [c + 1 for c in closes],
            "low": [c - 1 for c in closes],
            "close": closes,
            "volume": [1000.0] * 60,
        }
    )
    eng = BacktestEngine()
    eng.fetch_ohlcv = lambda *a, **k: frame
    return eng


def _build_strategy(expr: str, phase: str) -> str:
    stmt = f"leak = {expr}\n"
    if phase == "top-level":
        return PRELUDE + stmt + HOLD
    return PRELUDE + "def on_candle(close, rsi, state):\n" + textwrap.indent(stmt, "    ") + "    return 'hold'\n"


def _assert_refused(engine, path: str, code: str) -> str:
    if path == "backtest":
        res = engine.run(code, "TEST")
        assert isinstance(res, dict) and "error" in res, f"Expected refusal, got {res!r}"
        text = str(res["error"])
    else:
        with pytest.raises((ValueError, RuntimeError)) as exc:
            run_synthetic_stress_test(strategy_code=code, config={"scenarios": 1, "length": 60})
        text = str(exc.value)
    assert "__import__" not in text, text
    assert "<built-in function system>" not in text, text
    assert "<module 'os'" not in text, text
    return text


# --------------------------------------------------------------------------- E1: SO SOS-76 payloads


@pytest.mark.parametrize("path", ["backtest", "stress"])
@pytest.mark.parametrize("phase", ["top-level", "on_candle"])
def test_item_e1_str_format_fn_globals_builtins_blocked(engine, path, phase):
    code = _build_strategy("'{0.__globals__[__builtins__]}'.format(fn)", phase)
    text = _assert_refused(engine, path, code)
    assert "format*() methods of" in text, text


@pytest.mark.parametrize("path", ["backtest", "stress"])
@pytest.mark.parametrize("phase", ["top-level", "on_candle"])
def test_item_e1_str_format_map_fn_globals_builtins_blocked(engine, path, phase):
    code = _build_strategy("'{x.__globals__[__builtins__]}'.format_map({'x': fn})", phase)
    text = _assert_refused(engine, path, code)
    assert "format*() methods of" in text, text


@pytest.mark.parametrize("path", ["backtest", "stress"])
@pytest.mark.parametrize("phase", ["top-level", "on_candle"])
@pytest.mark.parametrize(
    "expr",
    [
        "'{0.__globals__}'.format(pd.read_csv)",
        "pd.read_csv.__globals__",
        "getattr(pd.read_csv, '__globals__')",
    ],
)
def test_item_e1_pd_read_csv_globals_blocked(engine, path, phase, expr):
    code = _build_strategy(expr, phase)
    _assert_refused(engine, path, code)


@pytest.mark.parametrize("path", ["backtest", "stress"])
@pytest.mark.parametrize("phase", ["top-level", "on_candle"])
@pytest.mark.parametrize(
    "expr",
    [
        "'{0.system}'.format(pd.io.common.os)",
        "pd.io.common.os.system",
    ],
)
def test_item_e1_pd_io_common_os_system_blocked(engine, path, phase, expr):
    code = _build_strategy(expr, phase)
    _assert_refused(engine, path, code)


@pytest.mark.parametrize("path", ["backtest", "stress"])
@pytest.mark.parametrize("phase", ["top-level", "on_candle"])
@pytest.mark.parametrize(
    "expr",
    [
        "str.format('{0.__globals__}', fn)",
        "str.format_map('{x.__globals__}', {'x': fn})",
        "''.vformat('{0.__globals__}', [fn], {})",
        "string.Formatter().format('{0.__globals__}', fn)",
        "string.Formatter().format_map('{x.__globals__}', {'x': fn})",
        "string.Formatter().vformat('{0.__globals__}', [fn], {})",
    ],
)
def test_item_e1_format_format_map_vformat_str_and_formatter_blocked(engine, path, phase, expr):
    code = _build_strategy(expr, phase)
    _assert_refused(engine, path, code)


# --------------------------------------------------------------------------- E2: pd and ta absent from strategy globals


@pytest.mark.parametrize("path", ["backtest", "stress"])
@pytest.mark.parametrize("phase", ["top-level", "on_candle"])
def test_item_e2_pd_and_ta_absent_from_strategy_globals(engine, path, phase):
    scope = sb._build_scope([], [])
    assert "pd" not in scope
    assert "ta" not in scope
    for name, val in scope.items():
        assert val is not pd, f"pandas module exposed as {name}"
        assert val is not ta, f"ta module exposed as {name}"

    probe = (
        "try:\n"
        "    found_pd = pd\n"
        "    raise ValueError('pd was present in strategy globals')\n"
        "except NameError:\n"
        "    pass\n"
        "try:\n"
        "    found_ta = ta\n"
        "    raise ValueError('ta was present in strategy globals')\n"
        "except NameError:\n"
        "    pass\n"
    )
    if phase == "top-level":
        code = probe + HOLD
    else:
        code = "def on_candle(close, rsi, state):\n" + textwrap.indent(probe, "    ") + "    return 'hold'\n"

    if path == "backtest":
        res = engine.run(code, "TEST")
        assert "error" not in res, res
    else:
        res = run_synthetic_stress_test(strategy_code=code, config={"scenarios": 1, "length": 60})
        assert res["summary"]["scenarios"] == 1
