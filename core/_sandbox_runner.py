"""Minimal isolated child runner for caller-supplied strategy code.

This script is invoked via ``python -I`` in an empty temporary working directory.
Module globals deliberately exclude ``os``, ``subprocess``, and ``sys``.
"""

from __future__ import annotations

_DEFAULT_CPU_SECONDS = 120
_CHILD_MEMORY_BYTES = 1024 * 1024 * 1024
_CHILD_FILE_BYTES = 1024 * 1024
_VALID_ACTIONS = frozenset(("buy", "sell", "hold"))
_MAX_PARAMS_KEYS = 64
_MAX_PARAMS_BYTES = 4096
_MAX_ERROR_CHARS = 512
_INDICATOR_COLUMNS = ("rsi", "sma_20", "sma_50")
_CANDLE_COLUMNS = ("timestamp", "open", "high", "low", "close", "volume", "rsi", "sma_20", "sma_50")


def _block_network() -> None:
    import socket

    def _denied(*_a, **_k):
        raise OSError("Network access is disabled in the strategy sandbox")

    class _DeniedSocket:
        def __init__(self, *_a, **_k) -> None:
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


def _build_scope(candles=(), scenarios=()):
    from types import MappingProxyType

    from RestrictedPython import safe_globals, utility_builtins
    from RestrictedPython.Guards import safer_getattr

    del candles, scenarios  # Full-series globals are never exposed to strategy code.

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
    global_scope["_getattr_"] = safer_getattr
    global_scope["_getitem_"] = safe_getitem
    global_scope["_setitem_"] = safe_setitem
    global_scope["_getiter_"] = iter

    # Read-only empty views at module load time; populated per step up to index i only.
    global_scope["candles"] = ()
    global_scope["indicators"] = MappingProxyType({col: () for col in _INDICATOR_COLUMNS})
    return global_scope


def _normalize_action(action):
    if isinstance(action, str) and action in _VALID_ACTIONS:
        return action
    return None


def _truncate_error(text) -> str:
    s = str(text)
    if len(s) > _MAX_ERROR_CHARS:
        return s[:_MAX_ERROR_CHARS] + "... [truncated]"
    return s


def _sanitize_params(raw) -> dict:
    import json

    if not isinstance(raw, dict):
        return {}
    capped = {}
    for k, v in raw.items():
        if len(capped) >= _MAX_PARAMS_KEYS:
            break
        if not isinstance(k, str):
            continue
        try:
            clean_v = json.loads(json.dumps(v))
        except (TypeError, ValueError):
            continue
        candidate = dict(capped)
        candidate[k] = clean_v
        if len(json.dumps(candidate).encode("utf-8")) > _MAX_PARAMS_BYTES:
            continue
        capped = candidate
    return capped


def _plain(value):
    import math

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


def _candles_from_frame(df) -> list:
    present = [c for c in _CANDLE_COLUMNS if c in df.columns]
    return [{k: _plain(v) for k, v in record.items()} for record in df[present].to_dict(orient="records")]


def _run_scenario(on_candle, scope, scenario):
    from types import MappingProxyType

    candle_views = tuple(MappingProxyType(dict(row)) for row in scenario)
    indicator_views = {col: tuple(row.get(col) for row in scenario) for col in _INDICATOR_COLUMNS}
    state = {}
    actions = []
    for i, row in enumerate(scenario):
        rsi = row.get("rsi")
        if rsi is None:
            actions.append(None)
            continue
        scope["candles"] = candle_views[: i + 1]
        scope["indicators"] = MappingProxyType({col: vals[: i + 1] for col, vals in indicator_views.items()})
        try:
            action = on_candle(row.get("close"), rsi, state)
        except Exception as e:  # noqa: BLE001
            return None, ("runtime", _truncate_error(e), i)
        actions.append(_normalize_action(action))
    return actions, None


def _compute_metrics(candles, actions, initial_capital: float):
    capital = float(initial_capital)
    position = 0.0
    trades_count = 0
    equity_curve = []
    for i, row in enumerate(candles):
        price = float(row["close"])
        rsi = row.get("rsi")
        if rsi is None:
            equity = capital if capital > 0 else position * price
            equity_curve.append(float(equity))
            continue
        action = actions[i]
        if action == "buy" and capital > 0:
            position = capital / price
            capital = 0.0
            trades_count += 1
        elif action == "sell" and position > 0:
            capital = position * price
            position = 0.0
            trades_count += 1
        equity = capital if capital > 0 else position * price
        equity_curve.append(float(equity))

    final_return = float((equity_curve[-1] - initial_capital) / initial_capital) if equity_curve and initial_capital > 0 else 0.0
    max_drawdown = 0.0
    if equity_curve:
        peak = equity_curve[0]
        for v in equity_curve:
            if v > peak:
                peak = v
            if peak > 0:
                dd = (peak - v) / peak
                if dd > max_drawdown:
                    max_drawdown = dd
    return final_return, float(max_drawdown), trades_count


def _child_main() -> int:
    import json
    import sys

    real_stdout = sys.stdout
    sys.stdout = sys.stderr  # strategy prints must not corrupt the result channel
    _block_network()
    _apply_limits(_DEFAULT_CPU_SECONDS)

    def emit(obj) -> None:
        real_stdout.write(json.dumps(obj))
        real_stdout.flush()

    try:
        request = json.loads(sys.stdin.read())
        strategy_code = str(request["strategy_code"])
        mode = str(request.get("mode", "scenarios"))
    except Exception as e:  # noqa: BLE001
        emit({"ok": False, "kind": "sandbox", "error": _truncate_error(f"bad sandbox request: {type(e).__name__}")})
        return 0

    from RestrictedPython import compile_restricted

    scope = _build_scope((), ())
    try:
        byte_code = compile_restricted(strategy_code, "<strategy>", "exec")
        # RestrictedPython sandbox: exec runs caller strategy code under the guards above.
        exec(byte_code, scope, scope)  # nosec B102
    except Exception as e:  # noqa: BLE001
        emit({"ok": False, "kind": "compile", "error": _truncate_error(e)})
        return 0

    on_candle = scope.get("on_candle")
    if not on_candle:
        emit({"ok": False, "kind": "missing", "error": "Strategy code must define on_candle(...)"})
        return 0

    if mode == "synthetic_stress":
        repo_root = str(request.get("repo_root", ""))
        cfg = request.get("stress_config") or {}
        seeds = [int(s) for s in cfg.get("seeds", [])]
        length = int(cfg.get("length", 500))
        timeframe = str(cfg.get("timeframe", "1h"))
        initial_capital = float(cfg.get("initial_capital", 10_000.0))
        start_price = float(cfg.get("start_price", 100.0))
        base_vol = float(cfg.get("base_vol", 0.01))
        black_swan_prob = float(cfg.get("black_swan_prob", 0.02))
        parabolic_prob = float(cfg.get("parabolic_prob", 0.02))

        added = False
        if repo_root and repo_root not in sys.path:
            sys.path.insert(0, repo_root)
            added = True
        try:
            import ta

            from marketdata.synthetic import generate_synthetic_ohlcv
        finally:
            if added and repo_root in sys.path:
                sys.path.remove(repo_root)

        scenario_summaries = []
        worst_dd_seed = None
        worst_dd_val = -1.0
        worst_dd_actions = []

        for s in seeds:
            gen = generate_synthetic_ohlcv(
                seed=s,
                length=length,
                timeframe=timeframe,
                start_price=start_price,
                base_vol=base_vol,
                black_swan_prob=black_swan_prob,
                parabolic_prob=parabolic_prob,
            )
            df = gen["df"].copy()
            df["rsi"] = ta.momentum.rsi(df["close"], window=14)
            df["sma_20"] = ta.trend.sma_indicator(df["close"], window=20)
            df["sma_50"] = ta.trend.sma_indicator(df["close"], window=50)
            candles = _candles_from_frame(df)
            del df

            actions, err = _run_scenario(on_candle, scope, candles)
            if err is not None:
                kind, msg, idx = err
                emit({"ok": False, "kind": kind, "error": msg, "index": idx})
                return 0

            fr, dd, trades_count = _compute_metrics(candles, actions, initial_capital)
            scenario_summaries.append(
                {
                    "seed": s,
                    "final_return": fr,
                    "max_drawdown": dd,
                    "trades": trades_count,
                    "meta": gen["meta"],
                }
            )
            if worst_dd_seed is None or dd > worst_dd_val:
                worst_dd_val = dd
                worst_dd_seed = s
                worst_dd_actions = actions

        params = _sanitize_params(scope.get("PARAMS"))
        emit(
            {
                "ok": True,
                "scenario_summaries": scenario_summaries,
                "worst_dd_seed": worst_dd_seed,
                "worst_dd_actions": worst_dd_actions,
                "params": params,
            }
        )
        return 0

    scenarios = request.get("scenarios") or [[]]
    results = []
    for scenario in scenarios:
        actions, err = _run_scenario(on_candle, scope, scenario)
        if err is not None:
            kind, msg, idx = err
            emit({"ok": False, "kind": kind, "error": msg, "index": idx})
            return 0
        results.append(actions)

    params = _sanitize_params(scope.get("PARAMS"))
    emit({"ok": True, "results": results, "params": params})
    return 0


if __name__ == "__main__":
    raise SystemExit(_child_main())
