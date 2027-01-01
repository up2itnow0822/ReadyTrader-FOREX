"""The sandbox rate limit uses server-side sessions and has bounded state."""

import asyncio
import json
from types import SimpleNamespace

import pytest

import app.tools.research as research_tools
import common.rate_limiter as rate_limiter
from app.core.container import global_container
from common.rate_limiter import FixedWindowRateLimiter, RateLimitError

HOLD = "def on_candle(close, rsi, state):\n    return 'hold'\n"


@pytest.fixture
def clock(monkeypatch):
    now = [1_800_000_000]
    monkeypatch.setattr(rate_limiter, "time", SimpleNamespace(time=lambda: now[0]))
    return now


@pytest.fixture
def limiter(monkeypatch, clock):
    instance = FixedWindowRateLimiter()
    monkeypatch.setattr(global_container, "rate_limiter", instance)
    return instance


@pytest.mark.parametrize("tool", ["run_backtest_simulation", "run_synthetic_stress_test"])
def test_rotating_client_meta_does_not_bypass_session_limit(limiter, monkeypatch, tool):
    from fastmcp import Client

    from app.main import mcp

    monkeypatch.setattr(global_container.backtest_engine, "run", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(research_tools, "_run_stress", lambda **k: {"summary": {}})
    args = {"strategy_code": HOLD, "symbol": "TEST"} if tool == "run_backtest_simulation" else {
        "strategy_code": HOLD,
        "config_json": "{}",
    }

    async def exercise():
        bodies = []
        async with Client(mcp) as first:
            for i in range(30):
                meta = {"client_id": f"rotating-{i}", "session_id": f"session-{i}"}
                result = await first.call_tool(tool, args, raise_on_error=False, meta=meta)
                bodies.append(json.loads(result.content[0].text))
            async with Client(mcp) as second:
                result = await second.call_tool(tool, args, raise_on_error=False, meta={"client_id": "rotating-0"})
                other = json.loads(result.content[0].text)
        return bodies, other

    bodies, other = asyncio.run(exercise())
    assert all(body["ok"] is True for body in bodies[:10]), bodies
    for body in bodies[10:]:
        assert body["ok"] is False and body["error"]["code"] == "rate_limited", body
    assert other["ok"] is True, other
    assert len(limiter._state) == 2


def test_no_session_falls_back_to_global_key(monkeypatch):
    from fastmcp.server import dependencies

    assert research_tools._rate_limit_key("run_backtest_simulation") == "tool:run_backtest_simulation"
    ctx = SimpleNamespace(request_context=None, client_id="caller-chosen", session_id="also-chosen")
    monkeypatch.setattr(dependencies, "get_context", lambda: ctx)
    assert research_tools._rate_limit_key("run_backtest_simulation") == "tool:run_backtest_simulation"
    ctx.request_context = SimpleNamespace(session=None, meta=SimpleNamespace(client_id="caller-chosen"))
    assert research_tools._rate_limit_key("run_backtest_simulation") == "tool:run_backtest_simulation"


def test_limiter_caps_distinct_keys_and_evicts_expired_windows(clock):
    instance = FixedWindowRateLimiter()
    cap = 10_000
    rejected = 0
    for i in range(cap + 50):
        try:
            instance.check(key=f"key-{i}", limit=1, window_seconds=60)
        except RateLimitError:
            rejected += 1
        assert len(instance._state) <= cap
    assert len(instance._state) == cap
    assert rejected == 50

    # Existing keys keep their limits when the store is full.
    with pytest.raises(RateLimitError):
        instance.check(key="key-0", limit=1, window_seconds=60)

    clock[0] += 60
    instance.check(key="after-expiry", limit=1, window_seconds=60)
    assert set(instance._state) == {"after-expiry"}
