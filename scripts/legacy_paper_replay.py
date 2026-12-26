#!/usr/bin/env python3
"""Isolated historical replay for Legacy PAPER. Never submits exchange orders."""
import json
import os
import sys
import time
from datetime import datetime, timezone

import pandas as pd
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tradings_bot as bot

BASE = "https://api.hyperliquid.xyz/info"
SYMBOLS = ["SOL", "XRP", "kSHIB", "HYPE", "ZEC"]
INTERVAL = "15m"
LOOKBACK_DAYS = max(1, min(30, int(os.environ.get("REPLAY_LOOKBACK_DAYS") or "30")))
NOTIONAL = 100.0
FEE_RATE = 0.00045
SLIPPAGE_RATE = 0.00020


def fetch_candles(symbol, start_ms, end_ms):
    payload = {"type": "candleSnapshot", "req": {
        "coin": symbol, "interval": INTERVAL,
        "startTime": start_ms, "endTime": end_ms,
    }}
    response = requests.post(BASE, json=payload, timeout=30)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, list):
        raise RuntimeError(f"{symbol}: réponse candles invalide: {str(data)[:160]}")
    rows = [{
        "time": int(x["t"]), "open": float(x["o"]), "high": float(x["h"]),
        "low": float(x["l"]), "close": float(x["c"]), "volume": float(x["v"]),
    } for x in data]
    frame = pd.DataFrame(rows).drop_duplicates("time").sort_values("time").reset_index(drop=True)
    if len(frame) < 200:
        raise RuntimeError(f"{symbol}: seulement {len(frame)} bougies historiques")
    return bot.add_indicators(frame).dropna().reset_index(drop=True)


def simulated_execution(symbol, side, notional, reference_price):
    direction = 1 if side.upper() == "BUY" else -1
    return {
        "fill_price": float(reference_price) * (1 + direction * SLIPPAGE_RATE),
        "fee_rate": FEE_RATE,
        "fee_source": "REPLAY_FIXED_TAKER_PROXY",
        "slippage_rate": SLIPPAGE_RATE,
        "slippage_source": "REPLAY_FIXED_SLIPPAGE_PROXY",
        "book_status": "HISTORICAL_BOOK_UNAVAILABLE",
    }


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - LOOKBACK_DAYS * 24 * 60 * 60 * 1000
    frames = {symbol: fetch_candles(symbol, start_ms, end_ms) for symbol in SYMBOLS}

    # Use only timestamps available for every asset, so portfolio scans are synchronized.
    common = set(frames[SYMBOLS[0]]["time"].astype(int))
    for symbol in SYMBOLS[1:]:
        common.intersection_update(set(frames[symbol]["time"].astype(int)))
    timeline = sorted(common)
    if len(timeline) < 200:
        raise RuntimeError(f"Historique synchronisé insuffisant: {len(timeline)} bougies")

    indexed = {}
    for symbol, frame in frames.items():
        frame = frame[frame["time"].isin(timeline)].reset_index(drop=True)
        indexed[symbol] = frame.set_index("time", drop=False)

    # Replace all network/persistence/notification side effects with deterministic PAPER stubs.
    bot.get_active_timeframe = lambda: INTERVAL
    bot.is_mode_enabled = lambda mode: True
    bot.should_adaptive_block = lambda symbol, mode, details: (False, 1.0, "REPLAY_ADAPTIVE_DISABLED")
    bot.get_auto_learning_adjustment = lambda **kwargs: {"multiplier": 1.0, "blocked": False, "reasons": ["REPLAY_NEUTRAL"]}
    bot.paper_estimate_execution = simulated_execution
    bot.paper_derivatives_snapshot = lambda symbol: {}
    bot.save_paper_state = lambda: None
    bot.notify_telegram = lambda *args, **kwargs: None
    bot.schedule_github_backup = lambda *args, **kwargs: None
    bot.PAPER_STATE = {
        "initial_balance": 1000.0, "realized_pnl": 0.0,
        "positions": [], "position": None, "trades": [], "updated_at": None,
    }
    bot.PAPER_TRADE_SIZE_USD = NOTIONAL
    bot.PAPER_MAX_POSITIONS = 5
    bot.PAPER_MAX_GROSS_EXPOSURE_USD = 500.0
    bot.ADAPTIVE_TP1_ENABLED = False  # no look-ahead from today's adaptive history
    bot.PAPER_LOCK = bot.threading.RLock()

    for i, timestamp in enumerate(timeline):
        # Manage all open positions first, matching the PAPER cycle ordering.
        for position in list(bot.PAPER_STATE["positions"]):
            symbol = position["symbol"]
            frame = indexed[symbol].loc[:timestamp].reset_index(drop=True)
            if len(frame) < 80:
                continue
            bot.paper_manage_position(symbol, frame, float(frame.iloc[-1]["close"]), int(timestamp))

        if len(bot.PAPER_STATE["positions"]) >= bot.PAPER_MAX_POSITIONS:
            continue
        held = {p["symbol"] for p in bot.PAPER_STATE["positions"]}
        candidates = []
        for symbol in SYMBOLS:
            if symbol in held:
                continue
            frame = indexed[symbol].loc[:timestamp].reset_index(drop=True)
            if len(frame) < 80:
                continue
            signal_df = frame.copy()
            ok, score, details = bot.buy_signal(signal_df)
            if not ok:
                continue
            mode = details.get("signal_mode") or "UNKNOWN"
            if mode in {"MODE_A_CLASSIQUE", "MODE_C_CAPITULATION"}:
                continue
            # Historical intrabar signals cannot be reconstructed from closed candles.
            candidates.append({
                "symbol": symbol, "df": signal_df, "confirmed_time": int(timestamp),
                "current_price": float(frame.iloc[-1]["close"]), "score": float(score),
                "details": details, "last": signal_df.iloc[-1],
            })
        candidates.sort(key=lambda item: item["score"], reverse=True)
        for candidate in candidates:
            if len(bot.PAPER_STATE["positions"]) >= bot.PAPER_MAX_POSITIONS:
                break
            bot.paper_open_position(candidate, btc_context={})

    # Mark remaining positions at the last close, charging exit fees/slippage.
    for position in list(bot.PAPER_STATE["positions"]):
        symbol = position["symbol"]
        price = float(indexed[symbol].iloc[-1]["close"])
        bot.paper_close_position(symbol, price, "REPLAY_END")

    trades = bot.PAPER_STATE["trades"]
    net = sum(float(t.get("net_pnl", 0) or 0) for t in trades)
    gross = sum(float(t.get("gross_pnl", 0) or 0) for t in trades)
    fees = sum(float(t.get("fees", 0) or 0) for t in trades)
    wins = sum(1 for t in trades if float(t.get("net_pnl", 0) or 0) > 0)

    def grouped(key):
        result = {}
        for trade in trades:
            name = str(trade.get(key) or "UNKNOWN")
            row = result.setdefault(name, {"trades": 0, "wins": 0, "net_pnl": 0.0, "fees": 0.0})
            row["trades"] += 1
            row["wins"] += int(float(trade.get("net_pnl", 0) or 0) > 0)
            row["net_pnl"] += float(trade.get("net_pnl", 0) or 0)
            row["fees"] += float(trade.get("fees", 0) or 0)
        return {k: {**v, "net_pnl": round(v["net_pnl"], 4), "fees": round(v["fees"], 4),
                    "win_rate_pct": round(100*v["wins"]/v["trades"], 2)}
                for k, v in sorted(result.items())}

    result = {
        "engine": "LEGACY_PAPER_HISTORICAL_REPLAY",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "period_days_requested": LOOKBACK_DAYS,
        "timeframe": INTERVAL,
        "symbols": SYMBOLS,
        "candles_per_symbol": {k: len(v) for k, v in indexed.items()},
        "synchronized_candles": len(timeline),
        "start_utc": datetime.fromtimestamp(timeline[0]/1000, timezone.utc).isoformat(),
        "end_utc": datetime.fromtimestamp(timeline[-1]/1000, timezone.utc).isoformat(),
        "assumptions": [
            "Entry signal uses the repository's current buy_signal() on closed candles.",
            "PAPER entry guards and position management are reused.",
            "Historical L2 order book is unavailable: fixed taker fee 0.045% and slippage 0.02% per side are proxies.",
            "Adaptive TP1 is disabled to avoid look-ahead from today's post-trade history; mode base multipliers are retained.",
            "Intrabar MODE E signals are excluded because historical intrabar snapshots are unavailable.",
            "When stop and TP1 are both touched within one candle, existing PAPER stop-first rule is preserved.",
            "Adaptive blocking and auto-learning are neutralized so the replay tests raw Legacy signals, not today's mutable learning state.",
        ],
        "trades": len(trades), "wins": wins, "losses": len(trades)-wins,
        "win_rate_pct": round(100*wins/len(trades), 2) if trades else 0.0,
        "gross_pnl_usdc": round(gross, 4), "fees_usdc": round(fees, 4),
        "net_pnl_usdc": round(net, 4), "ending_equity_usdc": round(1000+net, 4),
        "by_mode": grouped("mode"), "by_symbol": grouped("symbol"),
        "by_exit": grouped("exit_reason"), "trade_log": trades,
    }
    with open("legacy_paper_replay_result.json", "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps({k: v for k, v in result.items() if k != "trade_log"}, ensure_ascii=False, indent=2))
    print(f"Trades détaillés: {len(trades)}")


if __name__ == "__main__":
    main()
