#!/usr/bin/env python3
"""
Nifty 200 Trend Pullback + Relative Strength Backtester
======================================================

Strategy:
- Daily timeframe, 3-year test period (+ indicator warm-up)
- Trend: Close > EMA50, EMA20 > EMA50, EMA50 rising over 10 sessions,
         EMA50 > EMA200
- Relative strength: 20d and 50d stock returns outperform Nifty 200
- Pullback: in the 5 sessions before confirmation, at least 2 down-close
            sessions; at least one low touches/approaches EMA20 or EMA50
            (within 1% above either average); average pullback volume below
            the 20-session average immediately preceding that 5-session window
- Confirmation: bullish candle, close > previous high, RSI14 in [40, 60]
                and RSI14 rising
- Entry: next available trading session's open
- Stop: lowest low over the 5 sessions ending on signal date - 0.25*ATR14
- Target: 2R
- Maximum initial stop distance: 5% of entry price
- Maximum holding period: 10 sessions
- Portfolio: ₹10,00,000 initial capital, max 5 concurrent positions,
             equal-notional allocation, no pyramiding, daily mark-to-market

Required:
    pip install kiteconnect pandas numpy python-dotenv

Files:
    .env                 KITE_API_KEY=... (same file used by your other Kite scripts)
    access_token.txt     Existing daily Kite access token (plain text)
    nifty200_symbols.csv A column named tradingsymbol, symbol, or Symbol.
                         One NSE cash-market trading symbol per row.

Run:
    python nifty200_trend_pullback_backtester.py

Notes:
- Uses the current Nifty 200 constituent list supplied in the CSV for the
  entire historical period. This creates survivorship bias.
- The 0.15% round-trip cost is modeled as 0.075% on entry notional and
  0.075% on exit notional. Slippage is not separately modeled.
- The 5% risk cap is the stop distance as a percentage of entry price;
  it is NOT a 5% portfolio-equity risk budget.
"""

from __future__ import annotations

import os
import sys
import time
import math
import logging
from pathlib import Path
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from kiteconnect import KiteConnect


# ============================== CONFIGURATION ==============================

BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "kite_daily_cache"
OUTPUT_DIR = BASE_DIR / "backtest_output"
UNIVERSE_FILE = BASE_DIR / "nifty200_symbols.csv"

INITIAL_CAPITAL = 1_000_000.0
MAX_POSITIONS = 5
TARGET_R = 2.0
MAX_STOP_DISTANCE_PCT = 5.0
MAX_HOLDING_SESSIONS = 10
BACKTEST_YEARS = 3
WARMUP_CALENDAR_DAYS = 450

ROUND_TRIP_COST_PCT = 0.15
ENTRY_COST_RATE = ROUND_TRIP_COST_PCT / 2.0 / 100.0
EXIT_COST_RATE = ROUND_TRIP_COST_PCT / 2.0 / 100.0

PULLBACK_LOOKBACK = 5
MIN_PULLBACK_DOWN_CLOSES = 2
EMA_PROXIMITY_PCT = 1.0
ATR_STOP_BUFFER = 0.25

# Kite historical API requests are split into smaller windows.
HISTORY_CHUNK_DAYS = 400
API_RETRY_ATTEMPTS = 4
API_RETRY_SLEEP_SECONDS = 2

# Set True to refresh all cached history from Kite.
FORCE_REFRESH = False

# Nifty 200 is resolved automatically from the NSE instrument master, with
# an LTP lookup fallback. No manually supplied index token is required.
BENCHMARK_SYMBOL_CANDIDATES = ["NIFTY 200", "NIFTY200"]
BENCHMARK_EXCHANGE = "NSE"
ACCESS_TOKEN_FILE = BASE_DIR / "access_token.txt"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("nifty200_backtester")


# ================================ UTILITIES ================================

def ensure_directories() -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def load_universe(path: Path) -> List[str]:
    if not path.exists():
        raise FileNotFoundError(
            f"Universe file not found: {path}\n"
            "Create nifty200_symbols.csv with a column named "
            "'tradingsymbol' (or 'symbol'/'Symbol') containing NSE symbols."
        )

    df = pd.read_csv(path)
    if df.empty:
        raise ValueError(f"Universe file is empty: {path}")

    possible = ["tradingsymbol", "symbol", "Symbol", "SYMBOL", "Tradingsymbol"]
    col = next((c for c in possible if c in df.columns), None)
    if col is None:
        if len(df.columns) == 1:
            col = df.columns[0]
        else:
            raise ValueError(
                "Could not find a symbol column. Expected tradingsymbol, "
                "symbol, or Symbol."
            )

    symbols = (
        df[col].dropna().astype(str).str.strip().str.upper()
        .replace("", np.nan).dropna().unique().tolist()
    )
    if not symbols:
        raise ValueError("No valid symbols found in universe CSV.")
    return sorted(symbols)


def make_kite() -> KiteConnect:
    """Connect using the same .env + access_token.txt convention as the
    user's existing Zerodha scripts. The access token must be refreshed daily
    by the existing Kite login process; this backtester does not ask for it.
    """
    load_dotenv(BASE_DIR / ".env")
    api_key = os.getenv("API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            f"KITE_API_KEY is missing from {BASE_DIR / '.env'}. "
            "Use the same .env file as your existing Kite scripts."
        )

    if not ACCESS_TOKEN_FILE.exists():
        raise FileNotFoundError(
            f"Kite access token file not found: {ACCESS_TOKEN_FILE}\n"
            "Run your existing Kite login/token-generation script first. "
            "It should save the current access token as plain text in "
            "access_token.txt in this folder."
        )

    access_token = ACCESS_TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not access_token:
        raise RuntimeError(
            f"{ACCESS_TOKEN_FILE.name} is empty. Generate a fresh Kite access token."
        )

    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)
    try:
        profile = kite.profile()
    except Exception as exc:
        raise RuntimeError(
            "Kite authentication failed. Your access_token.txt may have expired. "
            "Run your existing Kite login script to generate a fresh token, "
            f"then retry. Original error: {exc}"
        ) from exc

    log.info("Connected to Kite as %s", profile.get("user_name", "user"))
    return kite


def fetch_instruments(kite: KiteConnect) -> pd.DataFrame:
    path = CACHE_DIR / "kite_instruments.csv"
    if path.exists() and not FORCE_REFRESH:
        try:
            df = pd.read_csv(path)
            if {"exchange", "tradingsymbol", "instrument_token"}.issubset(df.columns):
                return df
        except Exception:
            pass

    log.info("Downloading Kite instruments list...")
    instruments = kite.instruments("NSE")
    df = pd.DataFrame(instruments)
    df.to_csv(path, index=False)
    return df


def resolve_tokens(
    kite: KiteConnect, instruments: pd.DataFrame, symbols: List[str]
) -> Tuple[Dict[str, int], int]:
    """Resolve all equity tokens and the Nifty 200 index token automatically."""
    required = {"exchange", "tradingsymbol", "instrument_token"}
    missing_cols = required - set(instruments.columns)
    if missing_cols:
        raise RuntimeError(
            "Kite NSE instrument master is missing columns: "
            + ", ".join(sorted(missing_cols))
        )

    nse = instruments[instruments["exchange"].astype(str).str.upper() == "NSE"].copy()
    nse["tradingsymbol"] = nse["tradingsymbol"].astype(str).str.upper().str.strip()
    nse["instrument_type"] = nse.get(
        "instrument_type", pd.Series("", index=nse.index)
    ).astype(str).str.upper()

    token_map: Dict[str, int] = {}
    for symbol in symbols:
        rows = nse[
            (nse["tradingsymbol"] == symbol)
            & (nse["instrument_type"].isin(["EQ", ""]))
        ]
        if rows.empty:
            rows = nse[nse["tradingsymbol"] == symbol]
        if not rows.empty:
            token_map[symbol] = int(rows.iloc[0]["instrument_token"])

    missing = sorted(set(symbols) - set(token_map))
    if missing:
        log.warning(
            "%d symbols not found in Kite NSE instruments: %s",
            len(missing), ", ".join(missing[:25])
        )

    # First try the downloaded NSE instrument master. Index instruments are
    # sometimes tagged INDEX rather than EQ, so match by symbol without an
    # instrument_type restriction.
    benchmark_token = 0
    for candidate in BENCHMARK_SYMBOL_CANDIDATES:
        rows = nse[nse["tradingsymbol"] == candidate.upper()]
        if not rows.empty:
            benchmark_token = int(rows.iloc[0]["instrument_token"])
            log.info(
                "Resolved Nifty 200 benchmark token from NSE instruments: %s",
                benchmark_token
            )
            break

    # Fallback: ask Kite for the Nifty 200 quote and read its instrument token.
    # This avoids asking the user to copy an index token into .env or the code.
    if not benchmark_token:
        for candidate in BENCHMARK_SYMBOL_CANDIDATES:
            instrument_key = f"{BENCHMARK_EXCHANGE}:{candidate}"
            try:
                quote = kite.ltp(instrument_key)
                quote_row = quote.get(instrument_key, {})
                benchmark_token = int(quote_row.get("instrument_token", 0) or 0)
                if benchmark_token:
                    log.info(
                        "Resolved Nifty 200 benchmark token through Kite LTP: %s",
                        benchmark_token
                    )
                    break
            except Exception as exc:
                log.debug("Benchmark LTP lookup failed for %s: %s", instrument_key, exc)

    if not benchmark_token:
        raise RuntimeError(
            "Could not automatically resolve the Nifty 200 index token from "
            "the NSE instrument master or Kite LTP lookup. Check that your "
            "Kite account can access the NSE Nifty 200 index and that the "
            "instrument master cache is current. No manual token is required "
            "or expected by this version."
        )

    return token_map, benchmark_token


def safe_filename(symbol: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in symbol)


def kite_historical_with_retry(
    kite: KiteConnect, token: int, start: date, end: date
) -> pd.DataFrame:
    last_error = None
    for attempt in range(1, API_RETRY_ATTEMPTS + 1):
        try:
            rows = kite.historical_data(
                instrument_token=token,
                from_date=datetime.combine(start, datetime.min.time()),
                to_date=datetime.combine(end, datetime.max.time()),
                interval="day",
                continuous=False,
                oi=False,
            )
            df = pd.DataFrame(rows)
            if df.empty:
                return pd.DataFrame(
                    columns=["date", "open", "high", "low", "close", "volume"]
                )
            df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None).dt.normalize()
            return df[["date", "open", "high", "low", "close", "volume"]]
        except Exception as exc:
            last_error = exc
            wait = API_RETRY_SLEEP_SECONDS * attempt
            log.warning(
                "Kite history request failed (token=%s, %s to %s), "
                "attempt %d/%d: %s",
                token, start, end, attempt, API_RETRY_ATTEMPTS, exc
            )
            if attempt < API_RETRY_ATTEMPTS:
                time.sleep(wait)

    raise RuntimeError(
        f"Historical data request failed for token {token}, "
        f"{start} to {end}: {last_error}"
    )


def download_history(
    kite: KiteConnect, token: int, cache_key: str,
    fetch_start: date, fetch_end: date
) -> pd.DataFrame:
    cache_path = CACHE_DIR / f"{safe_filename(cache_key)}.csv"
    if cache_path.exists() and not FORCE_REFRESH:
        try:
            cached = pd.read_csv(cache_path, parse_dates=["date"])
            cached["date"] = pd.to_datetime(cached["date"]).dt.normalize()
            if not cached.empty and cached["date"].min().date() <= fetch_start:
                if cached["date"].max().date() >= fetch_end - timedelta(days=5):
                    return cached.sort_values("date").drop_duplicates("date")
        except Exception:
            log.warning("Could not read cache for %s; redownloading.", cache_key)

    chunks = []
    cursor = fetch_start
    while cursor <= fetch_end:
        chunk_end = min(cursor + timedelta(days=HISTORY_CHUNK_DAYS - 1), fetch_end)
        part = kite_historical_with_retry(kite, token, cursor, chunk_end)
        if not part.empty:
            chunks.append(part)
        cursor = chunk_end + timedelta(days=1)
        time.sleep(0.35)  # be polite to the API

    if chunks:
        result = (
            pd.concat(chunks, ignore_index=True)
            .drop_duplicates("date")
            .sort_values("date")
            .reset_index(drop=True)
        )
    else:
        result = pd.DataFrame(
            columns=["date", "open", "high", "low", "close", "volume"]
        )

    result.to_csv(cache_path, index=False)
    return result


# =============================== INDICATORS ================================

def add_indicators(stock: pd.DataFrame, benchmark: pd.DataFrame) -> pd.DataFrame:
    df = stock.copy().sort_values("date").reset_index(drop=True)
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df["ema20"] = df["close"].ewm(span=20, adjust=False, min_periods=20).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False, min_periods=50).mean()
    df["ema200"] = df["close"].ewm(span=200, adjust=False, min_periods=200).mean()

    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df["atr14"] = tr.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()

    delta = df["close"].diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    avg_loss = loss.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    df["rsi14"] = 100 - (100 / (1 + rs))
    df.loc[(avg_loss == 0) & (avg_gain > 0), "rsi14"] = 100

    # Benchmark closes are aligned by calendar date; no forward-filled future data.
    bench = benchmark[["date", "close"]].copy()
    bench = bench.rename(columns={"close": "benchmark_close"})
    df = df.merge(bench, on="date", how="left")
    df["benchmark_close"] = df["benchmark_close"].ffill()

    df["stock_ret20"] = df["close"].pct_change(20) * 100
    df["stock_ret50"] = df["close"].pct_change(50) * 100
    df["benchmark_ret20"] = df["benchmark_close"].pct_change(20) * 100
    df["benchmark_ret50"] = df["benchmark_close"].pct_change(50) * 100
    df["rs20"] = df["stock_ret20"] - df["benchmark_ret20"]
    df["rs50"] = df["stock_ret50"] - df["benchmark_ret50"]
    df["rs_composite"] = df["rs20"] + df["rs50"]

    df["volume_avg20"] = df["volume"].rolling(20, min_periods=20).mean()
    df["prior_pullback_volume_avg20"] = (
        df["volume"].shift(PULLBACK_LOOKBACK + 1)
        .rolling(20, min_periods=20).mean()
    )
    df["lowest_low5"] = df["low"].rolling(5, min_periods=5).min()
    df["prior_high"] = df["high"].shift(1)
    df["prior_rsi"] = df["rsi14"].shift(1)
    df["ema50_10_ago"] = df["ema50"].shift(10)
    return df


# ============================== SIGNAL LOGIC ==============================

def evaluate_signal(df: pd.DataFrame, i: int) -> Tuple[bool, str, dict]:
    """Evaluate one completed candle. Returns pass flag, reason, diagnostics."""
    row = df.iloc[i]
    diagnostics = {
        "date": row["date"],
        "close": row["close"],
        "ema20": row["ema20"],
        "ema50": row["ema50"],
        "ema200": row["ema200"],
        "rsi14": row["rsi14"],
        "rs20": row["rs20"],
        "rs50": row["rs50"],
        "rs_composite": row["rs_composite"],
    }

    required = [
        "ema20", "ema50", "ema200", "ema50_10_ago", "atr14",
        "rsi14", "prior_rsi", "rs20", "rs50",
        "prior_pullback_volume_avg20", "lowest_low5", "prior_high",
    ]
    if any(pd.isna(row.get(c)) for c in required):
        return False, "insufficient_indicator_history", diagnostics

    # Trend filter
    trend_ok = (
        row["close"] > row["ema50"]
        and row["ema20"] > row["ema50"]
        and row["ema50"] > row["ema50_10_ago"]
        and row["ema50"] > row["ema200"]
    )
    if not trend_ok:
        return False, "trend_filter_failed", diagnostics

    # Relative strength filter
    if not (row["rs20"] > 0 and row["rs50"] > 0):
        return False, "relative_strength_filter_failed", diagnostics

    # The five sessions immediately before the confirmation candle.
    pb = df.iloc[i - PULLBACK_LOOKBACK:i]
    if len(pb) != PULLBACK_LOOKBACK:
        return False, "insufficient_pullback_history", diagnostics

    down_closes = int((pb["close"] < pb["close"].shift(1)).sum())
    if down_closes < MIN_PULLBACK_DOWN_CLOSES:
        return False, "pullback_not_deep_enough", diagnostics

    near_ema20 = pb["low"] <= pb["ema20"] * (1 + EMA_PROXIMITY_PCT / 100)
    near_ema50 = pb["low"] <= pb["ema50"] * (1 + EMA_PROXIMITY_PCT / 100)
    if not bool((near_ema20 | near_ema50).any()):
        return False, "no_ema_pullback_touch", diagnostics

    pullback_volume_avg = float(pb["volume"].mean())
    prior_volume_avg = float(row["prior_pullback_volume_avg20"])
    if not np.isfinite(prior_volume_avg) or prior_volume_avg <= 0:
        return False, "invalid_prior_volume_average", diagnostics
    volume_ratio = pullback_volume_avg / prior_volume_avg
    if not pullback_volume_avg < prior_volume_avg:
        return False, "no_pullback_volume_contraction", diagnostics

    # Confirmation candle
    if not row["close"] > row["open"]:
        return False, "confirmation_not_bullish", diagnostics
    if not row["close"] > row["prior_high"]:
        return False, "confirmation_not_above_previous_high", diagnostics
    if not (40 <= row["rsi14"] <= 60):
        return False, "rsi_outside_40_60", diagnostics
    if not row["rsi14"] > row["prior_rsi"]:
        return False, "rsi_not_rising", diagnostics
    if not row["close"] > row["ema50"]:
        return False, "confirmation_close_below_ema50", diagnostics

    diagnostics.update({
        "pullback_down_closes": down_closes,
        "pullback_volume_avg": pullback_volume_avg,
        "prior_volume_avg": prior_volume_avg,
        "pullback_volume_ratio": volume_ratio,
        "signal_low5": row["lowest_low5"],
        "atr14": row["atr14"],
    })
    return True, "qualified", diagnostics


def build_signals(
    data_by_symbol: Dict[str, pd.DataFrame],
    test_start: date,
    test_end: date,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    candidates = []
    audit = []

    for symbol, df in data_by_symbol.items():
        if df.empty:
            continue
        df = df.sort_values("date").reset_index(drop=True)
        for i in range(max(200, PULLBACK_LOOKBACK + 2), len(df) - 1):
            signal_date = pd.Timestamp(df.iloc[i]["date"]).date()
            if signal_date < test_start or signal_date > test_end:
                continue

            passed, reason, diag = evaluate_signal(df, i)
            if passed:
                next_row = df.iloc[i + 1]
                entry_date = pd.Timestamp(next_row["date"]).date()
                entry_price = float(next_row["open"])
                stop = float(df.iloc[i]["lowest_low5"] - ATR_STOP_BUFFER * df.iloc[i]["atr14"])
                risk_pct = ((entry_price - stop) / entry_price * 100) if entry_price > 0 else np.nan
                target = entry_price + TARGET_R * (entry_price - stop)

                rec = {
                    "symbol": symbol,
                    "signal_date": signal_date,
                    "entry_date": entry_date,
                    "entry_price": entry_price,
                    "stop_loss": stop,
                    "target_price": target,
                    "risk_percent": risk_pct,
                    **diag,
                }
                candidates.append(rec)
                audit.append({
                    "symbol": symbol, "signal_date": signal_date,
                    "status": "qualified", "reason": "qualified",
                    "entry_date": entry_date, "entry_price": entry_price,
                    "risk_percent": risk_pct,
                })

    cand_df = pd.DataFrame(candidates)
    audit_df = pd.DataFrame(audit)
    if not cand_df.empty:
        cand_df = cand_df.sort_values(["entry_date", "rs_composite"], ascending=[True, False])
    return cand_df, audit_df


# ============================= TRADE SIMULATION ============================

def simulate_portfolio(
    data_by_symbol: Dict[str, pd.DataFrame],
    candidates: pd.DataFrame,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    if not data_by_symbol:
        raise ValueError("No stock data available.")

    # Per-symbol date lookup for fast OHLC access.
    bars: Dict[str, Dict[date, dict]] = {}
    all_dates = set()
    for symbol, df in data_by_symbol.items():
        lookup = {}
        for rec in df.itertuples(index=False):
            d = pd.Timestamp(rec.date).date()
            lookup[d] = {
                "open": float(rec.open), "high": float(rec.high),
                "low": float(rec.low), "close": float(rec.close),
            }
            all_dates.add(d)
        bars[symbol] = lookup

    candidates_by_date: Dict[date, List[dict]] = {}
    if not candidates.empty:
        for rec in candidates.to_dict("records"):
            candidates_by_date.setdefault(rec["entry_date"], []).append(rec)

    all_dates = sorted(all_dates)
    cash = float(INITIAL_CAPITAL)
    positions: Dict[str, dict] = {}
    trades: List[dict] = []
    equity_rows: List[dict] = []
    skipped_rows: List[dict] = []

    for current_date in all_dates:
        # 1) Process overnight gaps for existing positions before new entries.
        for symbol in list(positions.keys()):
            bar = bars.get(symbol, {}).get(current_date)
            if not bar:
                continue
            pos = positions[symbol]
            if bar["open"] <= pos["stop_loss"]:
                exit_position(symbol, current_date, bar["open"], "gap_stop", pos,
                              positions, trades, cash_holder=None)
                cash += pos["_cash_proceeds"]
                del positions[symbol]
            elif bar["open"] >= pos["target_price"]:
                exit_position(symbol, current_date, pos["target_price"], "gap_target", pos,
                              positions, trades, cash_holder=None)
                cash += pos["_cash_proceeds"]
                del positions[symbol]

        # 2) Enter new candidates at today's open, ordered by relative strength.
        todays = candidates_by_date.get(current_date, [])
        todays = sorted(todays, key=lambda x: x.get("rs_composite", -np.inf), reverse=True)

        for sig in todays:
            symbol = sig["symbol"]
            if symbol in positions:
                skipped_rows.append({
                    "symbol": symbol, "entry_date": current_date,
                    "reason": "already_holding_symbol",
                })
                continue
            if len(positions) >= MAX_POSITIONS:
                skipped_rows.append({
                    "symbol": symbol, "entry_date": current_date,
                    "reason": "max_positions_reached",
                })
                continue
            bar = bars.get(symbol, {}).get(current_date)
            if not bar:
                skipped_rows.append({
                    "symbol": symbol, "entry_date": current_date,
                    "reason": "entry_bar_missing",
                })
                continue

            entry = float(bar["open"])
            stop = float(sig["stop_loss"])
            if not np.isfinite(entry) or entry <= 0 or entry <= stop:
                skipped_rows.append({
                    "symbol": symbol, "entry_date": current_date,
                    "reason": "entry_at_or_below_stop",
                })
                continue
            risk_pct = (entry - stop) / entry * 100
            if risk_pct > MAX_STOP_DISTANCE_PCT:
                skipped_rows.append({
                    "symbol": symbol, "entry_date": current_date,
                    "reason": "risk_above_5_percent",
                    "risk_percent": risk_pct,
                })
                continue

            # Equal-notional allocation: target 1/5 of current equity.
            current_equity = cash + sum(
                p["quantity"] * bars[p["symbol"]].get(current_date, {}).get(
                    "close", p["entry_price"]
                ) for p in positions.values()
            )
            allocation = min(current_equity / MAX_POSITIONS, cash)
            quantity = int(allocation // entry)
            if quantity <= 0:
                skipped_rows.append({
                    "symbol": symbol, "entry_date": current_date,
                    "reason": "insufficient_cash_for_one_share",
                })
                continue

            target = entry + TARGET_R * (entry - stop)
            entry_notional = quantity * entry
            entry_cost = entry_notional * ENTRY_COST_RATE
            if entry_notional + entry_cost > cash:
                quantity = int(cash / (entry * (1 + ENTRY_COST_RATE)))
                if quantity <= 0:
                    continue
                entry_notional = quantity * entry
                entry_cost = entry_notional * ENTRY_COST_RATE

            cash -= entry_notional + entry_cost
            positions[symbol] = {
                "symbol": symbol,
                "signal_date": sig["signal_date"],
                "entry_date": current_date,
                "entry_price": entry,
                "stop_loss": stop,
                "target_price": target,
                "initial_risk_per_share": entry - stop,
                "risk_percent": risk_pct,
                "quantity": quantity,
                "entry_notional": entry_notional,
                "entry_cost": entry_cost,
                "holding_sessions": 0,
                "rs20": sig.get("rs20", np.nan),
                "rs50": sig.get("rs50", np.nan),
                "rs_composite": sig.get("rs_composite", np.nan),
                "rsi14": sig.get("rsi14", np.nan),
                "pullback_volume_ratio": sig.get("pullback_volume_ratio", np.nan),
                "experimental_score": (
                    0.5 * sig.get("rs20", 0) + 0.5 * sig.get("rs50", 0)
                ),
            }

        # 3) Intraday stop/target checks, then time exit at close.
        for symbol in list(positions.keys()):
            bar = bars.get(symbol, {}).get(current_date)
            if not bar:
                continue
            pos = positions[symbol]
            pos["holding_sessions"] += 1

            stop_hit = bar["low"] <= pos["stop_loss"]
            target_hit = bar["high"] >= pos["target_price"]

            if stop_hit and target_hit:
                exit_price, reason = pos["stop_loss"], "stop_both_touched"
            elif stop_hit:
                exit_price, reason = pos["stop_loss"], "stop_loss"
            elif target_hit:
                exit_price, reason = pos["target_price"], "target"
            elif pos["holding_sessions"] >= MAX_HOLDING_SESSIONS:
                exit_price, reason = bar["close"], "time_exit"
            else:
                continue

            cash += close_trade(symbol, current_date, exit_price, reason, pos, trades)
            del positions[symbol]

        # 4) Daily mark-to-market equity after all events for this date.
        market_value = 0.0
        for symbol, pos in positions.items():
            bar = bars.get(symbol, {}).get(current_date)
            mark = bar["close"] if bar else pos["entry_price"]
            market_value += pos["quantity"] * mark
        equity = cash + market_value
        equity_rows.append({
            "date": current_date,
            "cash": cash,
            "market_value": market_value,
            "open_positions": len(positions),
            "equity": equity,
        })

    # Liquidate any remaining positions at their final available close.
    if all_dates:
        final_date = all_dates[-1]
        for symbol in list(positions.keys()):
            pos = positions[symbol]
            bar = bars.get(symbol, {}).get(final_date)
            exit_price = bar["close"] if bar else pos["entry_price"]
            cash += close_trade(symbol, final_date, exit_price, "end_of_data",
                                pos, trades)
            del positions[symbol]
        if equity_rows:
            equity_rows[-1]["cash"] = cash
            equity_rows[-1]["market_value"] = 0.0
            equity_rows[-1]["open_positions"] = 0
            equity_rows[-1]["equity"] = cash

    return pd.DataFrame(trades), pd.DataFrame(equity_rows), pd.DataFrame(skipped_rows)


def close_trade(
    symbol: str, exit_date: date, exit_price: float, exit_reason: str,
    pos: dict, trades: List[dict]
) -> float:
    quantity = int(pos["quantity"])
    exit_notional = quantity * float(exit_price)
    exit_cost = exit_notional * EXIT_COST_RATE
    gross_pnl = quantity * (float(exit_price) - pos["entry_price"])
    total_cost = pos["entry_cost"] + exit_cost
    net_pnl = gross_pnl - total_cost
    risk_amount = quantity * pos["initial_risk_per_share"]
    net_r = net_pnl / risk_amount if risk_amount > 0 else np.nan
    net_return_pct = net_pnl / pos["entry_notional"] * 100

    trades.append({
        "symbol": symbol,
        "signal_date": pos["signal_date"],
        "entry_date": pos["entry_date"],
        "exit_date": exit_date,
        "entry_price": pos["entry_price"],
        "exit_price": float(exit_price),
        "stop_loss": pos["stop_loss"],
        "target_price": pos["target_price"],
        "quantity": quantity,
        "entry_notional": pos["entry_notional"],
        "initial_risk_percent": pos["risk_percent"],
        "holding_sessions": pos["holding_sessions"],
        "exit_reason": exit_reason,
        "gross_pnl": gross_pnl,
        "estimated_cost": total_cost,
        "net_pnl": net_pnl,
        "gross_return_percent": gross_pnl / pos["entry_notional"] * 100,
        "net_return_percent": net_return_pct,
        "net_R_multiple": net_r,
        "rs20": pos["rs20"],
        "rs50": pos["rs50"],
        "rs_composite": pos["rs_composite"],
        "rsi14": pos["rsi14"],
        "pullback_volume_ratio": pos["pullback_volume_ratio"],
        "experimental_score": pos["experimental_score"],
    })
    # Return cash proceeds net of exit transaction cost.
    return exit_notional - exit_cost


def exit_position(
    symbol: str, exit_date: date, exit_price: float, exit_reason: str,
    pos: dict, positions: dict, trades: List[dict], cash_holder=None
) -> None:
    pos["holding_sessions"] += 1
    pos["_cash_proceeds"] = close_trade(
        symbol, exit_date, exit_price, exit_reason, pos, trades
    )


# ============================== REPORTING ==================================

def max_drawdown(equity: pd.Series) -> float:
    if equity.empty:
        return np.nan
    peaks = equity.cummax()
    dd = (equity / peaks) - 1.0
    return float(dd.min() * 100)


def build_reports(
    trades: pd.DataFrame, equity_curve: pd.DataFrame,
    skipped: pd.DataFrame, candidates: pd.DataFrame,
) -> dict:
    if equity_curve.empty:
        raise RuntimeError("No equity curve generated.")

    eq = equity_curve.copy()
    eq["date"] = pd.to_datetime(eq["date"])
    eq = eq.sort_values("date")
    eq["daily_return"] = eq["equity"].pct_change().fillna(0)
    eq["peak_equity"] = eq["equity"].cummax()
    eq["drawdown_percent"] = (eq["equity"] / eq["peak_equity"] - 1) * 100

    final_equity = float(eq["equity"].iloc[-1])
    total_return = (final_equity / INITIAL_CAPITAL - 1) * 100
    mdd = max_drawdown(eq["equity"])

    if trades.empty:
        summary = {
            "initial_capital": INITIAL_CAPITAL,
            "final_equity": final_equity,
            "total_return_percent": total_return,
            "max_drawdown_percent": mdd,
            "total_trades": 0,
        }
        monthly = eq.set_index("date")["equity"].resample("ME").last().pct_change() * 100
        monthly_df = monthly.rename("monthly_return_percent").reset_index()
        return summary, monthly_df, pd.DataFrame(), eq

    t = trades.copy()
    wins = t[t["net_pnl"] > 0]
    losses = t[t["net_pnl"] < 0]
    gross_profit = float(wins["net_pnl"].sum())
    gross_loss = float(abs(losses["net_pnl"].sum()))
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else np.inf
    win_rate = len(wins) / len(t) * 100
    expectancy_r = float(t["net_R_multiple"].mean())
    avg_net = float(t["net_return_percent"].mean())
    median_net = float(t["net_return_percent"].median())

    exit_counts = t["exit_reason"].value_counts().to_dict()
    summary = {
        "initial_capital": INITIAL_CAPITAL,
        "final_equity": final_equity,
        "total_return_percent": total_return,
        "max_drawdown_percent": mdd,
        "total_trades": int(len(t)),
        "winning_trades": int(len(wins)),
        "losing_trades": int(len(losses)),
        "win_rate_percent": win_rate,
        "average_net_return_percent": avg_net,
        "median_net_return_percent": median_net,
        "profit_factor": profit_factor,
        "expectancy_net_R": expectancy_r,
        "average_holding_sessions": float(t["holding_sessions"].mean()),
        "max_consecutive_losses": max_consecutive_losses(t),
        "average_initial_risk_percent": float(t["initial_risk_percent"].mean()),
        "max_initial_risk_percent": float(t["initial_risk_percent"].max()),
        "target_exits": int(exit_counts.get("target", 0) + exit_counts.get("gap_target", 0)),
        "stop_exits": int(
            exit_counts.get("stop_loss", 0)
            + exit_counts.get("stop_both_touched", 0)
            + exit_counts.get("gap_stop", 0)
        ),
        "time_exits": int(exit_counts.get("time_exit", 0)),
        "end_of_data_exits": int(exit_counts.get("end_of_data", 0)),
        "skipped_entries": int(len(skipped)),
        "qualified_signals": int(len(candidates)),
    }

    monthly_equity = eq.set_index("date")["equity"].resample("ME").last()
    monthly_return = monthly_equity.pct_change() * 100
    if not monthly_return.empty:
        first_month = monthly_equity.index[0]
        first_month_return = (monthly_equity.iloc[0] / INITIAL_CAPITAL - 1) * 100
        monthly_return.iloc[0] = first_month_return
    monthly_df = monthly_return.rename("monthly_return_percent").reset_index()

    # Relative-strength bucket analysis uses actual executed trades only.
    t["rs_bucket"] = pd.qcut(
        t["rs_composite"].rank(method="first"),
        q=min(5, t["rs_composite"].nunique()),
        labels=False,
        duplicates="drop",
    ) + 1 if t["rs_composite"].nunique() > 1 else 1

    bucket_rows = []
    for bucket, group in t.groupby("rs_bucket", dropna=True):
        gp = group.loc[group["net_pnl"] > 0, "net_pnl"].sum()
        gl = abs(group.loc[group["net_pnl"] < 0, "net_pnl"].sum())
        bucket_rows.append({
            "rs_bucket": int(bucket),
            "trades": int(len(group)),
            "win_rate_percent": float((group["net_pnl"] > 0).mean() * 100),
            "average_net_return_percent": float(group["net_return_percent"].mean()),
            "expectancy_net_R": float(group["net_R_multiple"].mean()),
            "profit_factor": float(gp / gl) if gl > 0 else np.inf,
            "average_rs_composite": float(group["rs_composite"].mean()),
        })
    bucket_df = pd.DataFrame(bucket_rows)

    return summary, monthly_df, bucket_df, eq


def max_consecutive_losses(trades: pd.DataFrame) -> int:
    if trades.empty:
        return 0
    ordered = trades.sort_values(["exit_date", "entry_date"])
    best = current = 0
    for pnl in ordered["net_pnl"]:
        if pnl < 0:
            current += 1
            best = max(best, current)
        else:
            current = 0
    return best


# ================================ MAIN =====================================

def main() -> None:
    ensure_directories()
    symbols = load_universe(UNIVERSE_FILE)
    log.info("Loaded %d symbols from %s", len(symbols), UNIVERSE_FILE.name)

    kite = make_kite()
    instruments = fetch_instruments(kite)
    token_map, benchmark_token = resolve_tokens(kite, instruments, symbols)

    today = date.today()
    test_end = today
    test_start = today - timedelta(days=int(BACKTEST_YEARS * 365.25))
    fetch_start = test_start - timedelta(days=WARMUP_CALENDAR_DAYS)

    log.info("Backtest window: %s to %s", test_start, test_end)
    log.info("Downloading Nifty 200 benchmark history...")
    benchmark = download_history(
        kite, benchmark_token, "NIFTY200_BENCHMARK", fetch_start, test_end
    )
    if benchmark.empty:
        raise RuntimeError(
            "No Nifty 200 benchmark data downloaded. Check Kite index access and "
            "the automatically resolved benchmark instrument."
        )

    data_by_symbol: Dict[str, pd.DataFrame] = {}
    for n, symbol in enumerate(symbols, start=1):
        token = token_map.get(symbol)
        if token is None:
            continue
        try:
            raw = download_history(kite, token, symbol, fetch_start, test_end)
            if raw.empty or len(raw) < 220:
                log.warning("%s: insufficient history; skipped.", symbol)
                continue
            enriched = add_indicators(raw, benchmark)
            data_by_symbol[symbol] = enriched
            if n % 20 == 0 or n == len(symbols):
                log.info("Downloaded/processed %d/%d symbols; usable=%d",
                         n, len(symbols), len(data_by_symbol))
        except Exception as exc:
            log.exception("%s: data download/processing failed: %s", symbol, exc)

    if len(data_by_symbol) < 20:
        raise RuntimeError(
            f"Only {len(data_by_symbol)} symbols have usable data. "
            "Check Kite access, symbols CSV and instrument-token mapping."
        )

    log.info("Building signals...")
    candidates, audit = build_signals(data_by_symbol, test_start, test_end)
    log.info("Qualified signals: %d", len(candidates))

    log.info("Simulating portfolio...")
    trades, equity_curve, skipped = simulate_portfolio(data_by_symbol, candidates)

    summary, monthly, buckets, equity_report = build_reports(
        trades, equity_curve, skipped, candidates
    )

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    trades_path = OUTPUT_DIR / f"trade_log_{stamp}.csv"
    summary_path = OUTPUT_DIR / f"backtest_summary_{stamp}.csv"
    monthly_path = OUTPUT_DIR / f"monthly_performance_{stamp}.csv"
    buckets_path = OUTPUT_DIR / f"relative_strength_buckets_{stamp}.csv"
    equity_path = OUTPUT_DIR / f"daily_equity_curve_{stamp}.csv"
    candidates_path = OUTPUT_DIR / f"qualified_signals_{stamp}.csv"
    skipped_path = OUTPUT_DIR / f"skipped_entries_{stamp}.csv"

    trades.to_csv(trades_path, index=False)
    pd.DataFrame([summary]).to_csv(summary_path, index=False)
    monthly.to_csv(monthly_path, index=False)
    buckets.to_csv(buckets_path, index=False)
    equity_report.to_csv(equity_path, index=False)
    candidates.to_csv(candidates_path, index=False)
    skipped.to_csv(skipped_path, index=False)

    print("\n" + "=" * 72)
    print("NIFTY 200 TREND PULLBACK + RELATIVE STRENGTH BACKTEST")
    print("=" * 72)
    for key, value in summary.items():
        if isinstance(value, float):
            print(f"{key:34s}: {value:,.4f}")
        else:
            print(f"{key:34s}: {value}")
    print("\nOutput files:")
    for p in [
        trades_path, summary_path, monthly_path, buckets_path,
        equity_path, candidates_path, skipped_path
    ]:
        print(f"  {p}")
    print("=" * 72)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted by user.")
        sys.exit(130)
    except Exception as exc:
        log.exception("Backtest failed: %s", exc)
        sys.exit(1)
