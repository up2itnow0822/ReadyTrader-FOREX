"""Regression tests for GHSA-hp3v-5vw7-fx9w: string.Formatter field resolution."""

import string
import sys
import textwrap
import types

import pandas as pd
import pytest

import core.strategy_sandbox as sb
from core.backtest import BacktestEngine
from core.stress_test import run_synthetic_stress_test

MARKER = "dummy-formatter-marker"
HOLD = "def on_candle(close, rsi, state):\n    return 'hold'\n"

# (field suffix, object supplied to the formatter)
TRAVERSALS = [
    (".__class__", "holder"),
    (".__globals__", "holder"),
    (".__globals__[__builtins__]", "holder"),
    ("[__builtins__]", "{'__builtins__': MARKER}"),
    ("[0]", "[MARKER]"),
]

# The real child still runs with -I. This test-only launcher simulates a policy
# that accidentally exposes Formatter, to check the underlying library guard.
_EXPOSED_CHILD = """
import runpy, string, sys
main = runpy.run_path(sys.argv[1])["_child_main"]
scope = main.__globals__
build = scope["_build_scope"]
mode = sys.argv[2]

def exposed_build(candles, scenarios):
    result = build(candles, scenarios)
    if mode == "module":
        original_import = result["__builtins__"]["__import__"]
        def exposed_import(name, *args, **kwargs):
            if name == "string":
                return string
            return original_import(name, *args, **kwargs)
        result["__builtins__"]["__import__"] = exposed_import
    elif mode == "instance":
        result["instance"] = string.Formatter()
        class Subclass(string.Formatter):
            pass
        result["subclass"] = Subclass
    return result

scope["_build_scope"] = exposed_build
sys.exit(main())
"""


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


def _probes(expression):
    for suffix, target in TRAVERSALS:
        field = "0" + suffix
        yield f"{expression}.vformat('{{{field}}}', [{target}], {{}})"
        yield f"{expression}.get_field({field!r}, [{target}], {{}})"
    yield f"{expression}.format('{{0.__class__}}', holder)"


def _guarded(body, expected):
    return (
        "try:\n"
        + textwrap.indent(body, "    ")
        + "\nexcept Exception as exc:\n"
        + f"    if str(exc) not in {tuple(expected)!r}:\n"
        + "        raise\n"
        + "else:\n"
        + "    raise ValueError('Formatter traversal was not refused')\n"
    )


def _body(setup, expression, expected):
    parts = []
    for probe in _probes(expression):
        operation = f"leak = {probe}"
        if setup:
            operation = setup + "\n" + operation
        parts.append(_guarded(operation, expected))
    return "".join(parts)


def _code(body, phase):
    prelude = f"MARKER = {MARKER!r}\n\ndef holder():\n    return MARKER\n\n"
    if phase == "top-level":
        return prelude + HOLD + body
    return prelude + "def on_candle(close, rsi, state):\n" + textwrap.indent(body, "    ") + "    return 'hold'\n"


def _run(engine, path, code):
    if path == "backtest":
        result = engine.run(code, "TEST")
        assert "error" not in result, (result, code)
    else:
        result = run_synthetic_stress_test(strategy_code=code, config={"scenarios": 1, "length": 60})
        assert result
    assert MARKER not in str(result)


@pytest.mark.parametrize("path", ["backtest", "stress"])
@pytest.mark.parametrize("phase", ["top-level", "on_candle"])
def test_formatter_traversal_refused_in_default_sandbox(engine, path, phase):
    cases = [
        ("", "string.Formatter()", ("string.Formatter is not safe",)),
        ("", "Formatter()", ("name 'Formatter' is not defined",)),
        ("import string as imported_string", "imported_string.Formatter()", ("Importing 'string' is forbidden.",)),
        ("from string import Formatter as imported_formatter", "imported_formatter()", ("Importing 'string' is forbidden.",)),
    ]
    body = "".join(_body(setup, expression, expected) for setup, expression, expected in cases)
    body += _body("class Custom(string.Formatter):\n    pass", "Custom()", ("string.Formatter is not safe",))
    _run(engine, path, _code(body, phase))


@pytest.mark.parametrize("path", ["backtest", "stress"])
@pytest.mark.parametrize("phase", ["top-level", "on_candle"])
def test_allowed_imports_do_not_expose_formatter(engine, path, phase):
    scope = sb._build_scope([], [])
    for name, value in {**scope, **scope["__builtins__"]}.items():
        assert value is not string, name
        assert value is not string.Formatter, name
    modules = sorted(name for name, value in scope.items() if isinstance(value, types.ModuleType))
    assert modules == ["math", "random", "whrandom"]

    body = ""
    for module in modules:
        assert not hasattr(scope[module], "Formatter"), module
        assert not hasattr(scope[module], "string"), module
        setup = "import math" if module == "math" else ""
        for attribute in ("Formatter", "string"):
            if setup:
                body += setup + "\n"
            body += (
                f"if {module}.{attribute} is not None:\n"
                "    raise ValueError('unexpected Formatter access')\n"
            )
            body += _body(setup, f"{module}.{attribute}()", ("'NoneType' object is not callable",))
    _run(engine, path, _code(body, phase))


@pytest.mark.parametrize("path", ["backtest", "stress"])
@pytest.mark.parametrize("phase", ["top-level", "on_candle"])
@pytest.mark.parametrize("exposure", ["module", "instance"])
def test_library_guard_refuses_exposed_formatter(engine, monkeypatch, path, phase, exposure):
    real_popen = sb.subprocess.Popen

    def launch(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) == 3 and cmd[1] == "-I" and cmd[2].endswith("_sandbox_runner.py"):
            cmd = [sys.executable, "-I", "-c", _EXPOSED_CHILD, cmd[2], exposure]
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(sb.subprocess, "Popen", launch)

    if exposure == "module":
        body = _body("import string as imported_string", "imported_string.Formatter()", ("string.Formatter is not safe",))
    else:
        expected = ("Using string.Formatter methods is not safe",)
        body = _body("", "instance", expected) + _body("", "subclass()", expected)
    _run(engine, path, _code(body, phase))
