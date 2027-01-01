"""The backtest and stress-test MCP tools are rate limited."""

import asyncio
import json

from app.core.container import global_container
from common.rate_limiter import FixedWindowRateLimiter

HOLD = "def on_candle(close, rsi, state):\n    return 'hold'\n"


def call(name, args):
    from fastmcp import Client

    from app.main import mcp

    async def go():
        async with Client(mcp) as client:
            result = await client.call_tool(name, args, raise_on_error=False)
            return json.loads(result.content[0].text)

    return asyncio.run(go())


def call_many(name, args, count):
    from fastmcp import Client

    from app.main import mcp

    async def go():
        out = []
        async with Client(mcp) as client:
            for _ in range(count):
                result = await client.call_tool(name, args, raise_on_error=False)
                out.append(json.loads(result.content[0].text))
        return out

    return asyncio.run(go())


def test_backtest_tool_is_rate_limited(monkeypatch):
    global_container.rate_limiter = FixedWindowRateLimiter()
    monkeypatch.setattr(global_container.backtest_engine, "run", lambda *a, **k: {"ok": True})
    try:
        bodies = call_many("run_backtest_simulation", {"strategy_code": HOLD, "symbol": "TEST"}, 11)
    finally:
        global_container.rate_limiter = FixedWindowRateLimiter()
    assert all(b["ok"] is True for b in bodies[:10]), bodies[:10]
    assert bodies[10]["ok"] is False and bodies[10]["error"]["code"] == "rate_limited", bodies[10]


def test_stress_tool_is_rate_limited(monkeypatch):
    global_container.rate_limiter = FixedWindowRateLimiter()
    monkeypatch.setattr("app.tools.research._run_stress", lambda **k: {"summary": {}})
    try:
        bodies = call_many("run_synthetic_stress_test", {"strategy_code": HOLD, "config_json": "{}"}, 11)
    finally:
        global_container.rate_limiter = FixedWindowRateLimiter()
    assert all(b["ok"] is True for b in bodies[:10]), bodies[:10]
    assert bodies[10]["ok"] is False and bodies[10]["error"]["code"] == "rate_limited", bodies[10]


def test_backtest_tool_runs_under_the_limit():
    global_container.rate_limiter = FixedWindowRateLimiter()
    body = call("run_synthetic_stress_test", {"strategy_code": HOLD, "config_json": json.dumps({"scenarios": 2, "length": 60})})
    assert body["ok"] is True, body
