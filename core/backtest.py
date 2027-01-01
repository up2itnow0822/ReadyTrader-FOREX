from typing import Any, Dict

import pandas as pd
import ta

from core.strategy_sandbox import StrategySandboxError, candles_from_frame, run_strategy_isolated
from marketdata.exchange_provider import ExchangeProvider


class BacktestEngine:
    def __init__(self):
        self.exchange = ExchangeProvider()

    def fetch_ohlcv(self, symbol: str, timeframe: str = "1h", limit: int = 100) -> pd.DataFrame:
        """Fetch historical data and return as DataFrame."""
        try:
            ohlcv = self.exchange.fetch_ohlcv(symbol, timeframe, limit=limit)
            df = pd.DataFrame(ohlcv, columns=["timestamp", "open", "high", "low", "close", "volume"])
            df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
            return df
        except Exception as e:
            raise ValueError(f"Error fetching data: {str(e)}")

    def run(
        self,
        strategy_code: str,
        symbol: str,
        timeframe: str = "1h",
        initial_capital: float = 10000.0,
    ) -> Dict[str, Any]:
        """
        Run a backtest using provided strategy code.
        Strategy code must define a function: `def on_candle(candle, indicators, state): -> str ('buy', 'sell', 'hold')`
        """
        try:
            # 1. Fetch Data
            df = self.fetch_ohlcv(symbol, timeframe, limit=500)

            # 2. Add Indicators (Pre-calc for ease)
            df["rsi"] = ta.momentum.rsi(df["close"], window=14)
            df["sma_20"] = ta.trend.sma_indicator(df["close"], window=20)
            df["sma_50"] = ta.trend.sma_indicator(df["close"], window=50)

            # 3. Run the strategy in an isolated child process.
            # No pandas/ta module objects are exposed to strategy code; it receives plain
            # precomputed candle data, and the child has a minimal environment and no network.
            candles = candles_from_frame(
                df, ["timestamp", "open", "high", "low", "close", "volume", "rsi", "sma_20", "sma_50"]
            )
            try:
                outcome = run_strategy_isolated(strategy_code, [candles])
            except StrategySandboxError as e:
                if e.kind == "compile":
                    return {"error": f"Strategy Compilation Error: {str(e)}"}
                if e.kind == "missing":
                    return {"error": "Strategy code must define 'def on_candle(close, rsi, state):' or similar"}
                if e.kind == "runtime":
                    return {"error": f"Runtime error in strategy at row {e.index}: {str(e)}"}
                return {"error": f"Strategy sandbox error: {str(e)}"}
            actions = outcome["results"][0]

            # 4. Simulation Loop
            capital = initial_capital
            position = 0.0  # Amount of asset
            trades = []

            for i, (_, row) in enumerate(df.iterrows()):
                # Provide simple inputs for Phase 4 proof
                current_price = row["close"]
                rsi = row["rsi"]

                # Handling NaN for first few rows
                if pd.isna(rsi):
                    continue

                # Strategy decision computed in the isolated child process
                action = actions[i]

                # Execute Logic (Simple)
                if action == "buy" and capital > 0:
                    # Buy All
                    amount = capital / current_price
                    position = amount
                    capital = 0
                    trades.append({"type": "buy", "price": current_price, "time": str(row["timestamp"])})

                elif action == "sell" and position > 0:
                    # Sell All
                    capital = position * current_price
                    position = 0
                    trades.append({"type": "sell", "price": current_price, "time": str(row["timestamp"])})

            # Final Value
            final_value = capital if capital > 0 else position * df.iloc[-1]["close"]
            pnl = final_value - initial_capital
            pnl_percent = (pnl / initial_capital) * 100

            return {
                "symbol": symbol,
                "initial_capital": initial_capital,
                "final_value": round(final_value, 2),
                "pnl": round(pnl, 2),
                "pnl_percent": round(pnl_percent, 2),
                "total_trades": len(trades),
                "trades_log": trades[-5:],  # Show last 5
            }

        except Exception as e:
            return {"error": f"Backtest Engine Error: {str(e)}"}
