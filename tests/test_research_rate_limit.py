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


def _exhaust(tool):
    global_container.rate_limiter = FixedWindowRateLimiter()
    for _ in range(120):
        global_container.rate_limiter.check(key=f"tool:{tool}", limit=120, window_seconds=60)


def test_backtest_tool_is_rate_limited():
    _exhaust("run_backtest_simulation")
    try:
        body = call("run_backtest_simulation", {"strategy_code": HOLD, "symbol": "TEST"})
    finally:
        global_container.rate_limiter = FixedWindowRateLimiter()
    assert body["ok"] is False and body["error"]["code"] == "rate_limited", body


def test_stress_tool_is_rate_limited():
    _exhaust("run_synthetic_stress_test")
    try:
        body = call("run_synthetic_stress_test", {"strategy_code": HOLD, "config_json": "{}"})
    finally:
        global_container.rate_limiter = FixedWindowRateLimiter()
    assert body["ok"] is False and body["error"]["code"] == "rate_limited", body


def test_backtest_tool_runs_under_the_limit():
    global_container.rate_limiter = FixedWindowRateLimiter()
    body = call("run_synthetic_stress_test", {"strategy_code": HOLD, "config_json": json.dumps({"scenarios": 2, "length": 60})})
    assert body["ok"] is True, body
