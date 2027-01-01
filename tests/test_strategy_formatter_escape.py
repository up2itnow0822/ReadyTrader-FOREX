"""Regression tests for GHSA-hp3v-5vw7-fx9w: string.Formatter field resolution."""

import textwrap

import pandas as pd
import pytest

import core.backtest as backtest
import core.stress_test as stress
from core.backtest import BacktestEngine
from core.stress_test import run_synthetic_stress_test

MARKER = "dummy-formatter-marker"
HOLD = "def on_candle(close, rsi, state):\n    return 'hold'\n"

# (field suffix, dummy object supplied to the formatter)
TRAVERSALS = {
    "attribute-class": (".__class__", "holder"),
    "attribute-globals": (".__globals__", "holder"),
    "attribute-then-index": (".__globals__[MARKER]", "holder"),
    "index-private": ("[__builtins__]", "{'__builtins__': MARKER}"),
    "index-numeric": ("[0]", "[MARKER]"),
    "index-then-attribute": ("[0].__class__", "[holder]"),
}

ACCESS = {
    "utility-string": ("", "string.Formatter()", "string.Formatter is not safe"),
    "bare-formatter": ("", "Formatter()", "name 'Formatter' is not defined"),
    "import-string": ("import string as imported_string", "imported_string.Formatter()", "Importing 'string' is forbidden."),
    "from-string": ("from string import Formatter as imported_formatter", "imported_formatter()", "Importing 'string' is forbidden."),
}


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


def _run(engine, path, code):
    if path == "backtest":
        result = engine.run(code, "TEST")
        assert "error" not in result, (result, code)
    else:
        result = run_synthetic_stress_test(strategy_code=code, config={"scenarios": 1, "length": 60})
        assert result
    assert MARKER not in str(result)


def _code(body, phase):
    prelude = f"MARKER = {MARKER!r}\n\ndef holder():\n    return MARKER\n\n"
    if phase == "top-level":
        return prelude + HOLD + body
    return prelude + "def on_candle(close, rsi, state):\n" + textwrap.indent(body, "    ") + "    return 'hold'\n"


@pytest.mark.parametrize("path", ["backtest", "stress"])
@pytest.mark.parametrize("phase", ["top-level", "on_candle"])
@pytest.mark.parametrize("method", ["vformat", "get_field"])
@pytest.mark.parametrize("access", list(ACCESS))
def test_formatter_traversal_refused(engine, monkeypatch, path, phase, method, access):
    setup, expression, expected = ACCESS[access]
    probes = []
    for name, (suffix, target) in TRAVERSALS.items():
        field = "0" + suffix
        if method == "vformat":
            call = f"{expression}.vformat('{{{field}}}', [{target}], {{}})"
        else:
            call = f"{expression}.get_field({field!r}, [{target}], {{}})"
        operation = (setup + "\n" if setup else "") + f"leak = {call}"
        probes.append(
            "try:\n"
            + textwrap.indent(operation, "    ")
            + "\nexcept Exception as exc:\n"
            + f"    if str(exc) != {expected!r}:\n"
            + "        raise\n"
            + f"    record_refusal({name!r})\n"
            + "else:\n"
            + f"    raise ValueError({'Formatter traversal was not refused: ' + name!r})\n"
        )
    body = "".join(probes)

    # Record that every probe actually ran and was refused, including in on_candle.
    refused = []
    module = backtest if path == "backtest" else stress
    original = module.safe_globals.copy()
    original["record_refusal"] = refused.append
    monkeypatch.setattr(module, "safe_globals", original)

    _run(engine, path, _code(body, phase))
    assert refused, "No Formatter probe was executed"
    assert len(refused) % len(TRAVERSALS) == 0
    assert refused == list(TRAVERSALS) * (len(refused) // len(TRAVERSALS))


@pytest.mark.parametrize("path", ["backtest", "stress"])
def test_holder_strategy_runs(engine, path):
    _run(engine, path, _code("", "top-level"))
