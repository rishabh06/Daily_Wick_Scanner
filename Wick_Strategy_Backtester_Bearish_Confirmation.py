"""
WICK STRATEGY BACKTESTER - BEARISH CONFIRMATION EXPERIMENT
==========================================================

Configuration:
  Historical period : 3 years
  Universe          : NIFTY 200 (nifty200_symbols.txt)
  Timeframe         : Daily (1D)
  Signal            : Existing long-lower-wick Stage 1 filters
  Trend filter      : Mandatory strict weekly uptrend (Option A)
  Confirmation      : Next daily candle must be bearish and close above
                      BOTH the signal candle high and signal candle close
  Entry             : Open of the trading session after confirmation
  Stop              : Low of the original long-wick signal candle
  Targets           : 2R and 3R
  Risk comparison   : No maximum-risk filter vs maximum 5% initial risk
  Maximum holding   : 10 trading sessions

Four variants are tested in one run:
  BEARISH_CONFIRM_2R_NO_RISK_CAP
  BEARISH_CONFIRM_2R_MAX_RISK_5PCT
  BEARISH_CONFIRM_3R_NO_RISK_CAP
  BEARISH_CONFIRM_3R_MAX_RISK_5PCT

The original Stage 1 filters, Stage 2 experimental scoring, legacy score,
and strict weekly-uptrend filter are retained. The score is calculated on the
original signal candle, not on the confirmation candle.

Required files in the same folder:
  .env                    (KITE_API_KEY=...)
  access_token.txt        (daily Zerodha access token)
  nse_instruments.csv     (instrument master used by your scanner)
  nifty200_symbols.txt    (one NSE trading symbol per line, or official CSV)

Install:
  python -m pip install kiteconnect python-dotenv requests

Run:
  python Wick_Strategy_Backtester_Bearish_Confirmation.py

Outputs:
  bearish_confirmation_trades_*.csv
  bearish_confirmation_summary_*.csv
  bearish_confirmation_score_buckets_*.csv
  bearish_confirmation_errors_*.csv (only if symbol errors occur)
  cache_daily/ (historical data cache)

Execution assumptions:
  - Only completed daily candles are evaluated.
  - The weekly filter uses completed weekly candles available on the signal date.
  - The confirmation candle must close < open and close > signal high and close > signal close.
  - The confirmation candle must be bearish, but its close must remain above the signal high and signal close.
  - Entry is the next session open after the confirmation candle.
  - Stop is the low of the original signal candle; no ATR buffer is added.
  - Risk percentage = (entry - signal low) / entry * 100.
  - The 5% risk-cap variants reject trades whose initial risk exceeds 5%.
  - If stop and target are both touched on one daily candle, stop is assumed first.
  - A gap below stop exits at that day's open; a gap above target fills at target.
  - If neither level is hit, exit at close after 10 trading sessions.
  - Estimated round-trip costs default to 0.15% and are subtracted from returns.

Important limitations:
  - Current NIFTY 200 membership introduces survivorship bias in historical tests.
  - Sequential trade-equity drawdown is not portfolio mark-to-market drawdown,
    especially when trades overlap across different symbols.
  - Results are historical simulations, not a guarantee of future performance.
"""

import csv
import os
import time
import requests
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from kiteconnect import KiteConnect

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
TOKEN_FILE = BASE_DIR / "access_token.txt"
INSTRUMENTS_FILE = BASE_DIR / "nse_instruments.csv"
SYMBOLS_FILE = BASE_DIR / "nifty200_symbols.txt"
CACHE_DIR = BASE_DIR / "cache_daily"
IST = ZoneInfo("Asia/Kolkata")

BACKTEST_YEARS = 3
TIMEFRAME = "1D"
MAX_HOLDING_SESSIONS = 10
ROUND_TRIP_COST_PERCENT = 0.15
HISTORICAL_CHUNK_DAYS = 190
REQUEST_DELAY_SECONDS = 0.35
WARMUP_CALENDAR_DAYS = 500
MAX_INITIAL_RISK_PERCENT = 5.0
TARGET_MULTIPLES = (2.0, 3.0)

# Exact Stage 1 filter settings from the experimental scanner.
MIN_PRICE = 50.0
MIN_LOWER_WICK_PERCENT = 50.0
MIN_WICK_BODY_RATIO = 2.0
MIN_CLOSE_POSITION = 0.70
REQUIRED_PREVIOUS_RED_CANDLES = 2


def load_environment():
    if not ENV_FILE.exists():
        raise FileNotFoundError(f"Missing .env: {ENV_FILE}")
    if load_dotenv:
        load_dotenv(dotenv_path=ENV_FILE, override=True)
    else:
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line=line.strip()
            if line and not line.startswith("#") and "=" in line:
                k,v=line.split("=",1)
                os.environ[k.strip()] = v.strip().strip('"').strip("'")
    key=os.getenv("KITE_API_KEY") or os.getenv("API_KEY") or os.getenv("api_key")
    if not key:
        raise ValueError("KITE_API_KEY not found in .env")
    return key.strip()


def connect_kite():
    if not TOKEN_FILE.exists():
        raise FileNotFoundError("access_token.txt not found. Generate today's Zerodha access token first.")
    token=TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError("access_token.txt is empty")
    kite=KiteConnect(api_key=load_environment())
    kite.set_access_token(token)
    profile=kite.profile()
    print("Connected to Zerodha:", profile.get("user_name", "Kite user"))
    return kite


def read_symbols():
    # Prefer a local list so the exact universe can be frozen/reproduced.
    # If absent, download the current official NIFTY 200 constituent CSV.
    if not SYMBOLS_FILE.exists():
        url = "https://www.niftyindices.com/IndexConstituent/ind_nifty200list.csv"
        print("nifty200_symbols.txt not found; downloading current NIFTY 200 constituent list...")
        response = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
        SYMBOLS_FILE.write_bytes(response.content)
    symbols=set()
    with SYMBOLS_FILE.open("r", encoding="utf-8-sig", newline="") as f:
        sample=f.read(4096)
        f.seek(0)
        try:
            dialect=csv.Sniffer().sniff(sample)
            reader=csv.DictReader(f,dialect=dialect)
            if reader.fieldnames:
                symbol_col=next((c for c in reader.fieldnames if "symbol" in c.lower()),None)
                if symbol_col:
                    for row in reader:
                        value=(row.get(symbol_col) or "").strip().upper()
                        if value and value not in {"SYMBOL","TRADINGSYMBOL"}:
                            symbols.add(value)
        except csv.Error:
            pass
    if not symbols:
        for line in SYMBOLS_FILE.read_text(encoding="utf-8-sig").splitlines():
            value=line.strip().upper()
            if not value or value.startswith("#"):
                continue
            value=value.split(",")[0].split(";")[0].split()[0].strip().strip('"')
            if value not in {"SYMBOL","TRADINGSYMBOL","COMPANY"}:
                symbols.add(value)
    if not symbols:
        raise ValueError("Could not read symbols from nifty200_symbols.txt")
    print(f"Loaded {len(symbols)} symbols from NIFTY 200 list.")
    return symbols


def load_instruments(target_symbols):
    if not INSTRUMENTS_FILE.exists():
        raise FileNotFoundError("nse_instruments.csv not found. Use the instrument master from your scanner.")
    selected={}
    with INSTRUMENTS_FILE.open("r",newline="",encoding="utf-8-sig") as f:
        reader=csv.DictReader(f)
        required={"instrument_token","tradingsymbol","exchange","segment","instrument_type"}
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            raise ValueError("Unexpected nse_instruments.csv format")
        for row in reader:
            symbol=(row.get("tradingsymbol") or "").strip().upper()
            if (symbol in target_symbols and row.get("exchange","").upper()=="NSE"
                and row.get("segment","").upper()=="NSE"
                and row.get("instrument_type","").upper()=="EQ"):
                try:
                    selected[symbol]=int(row["instrument_token"])
                except (TypeError,ValueError):
                    pass
    missing=sorted(target_symbols-set(selected))
    print(f"NIFTY 200 symbols listed: {len(target_symbols)} | matched NSE EQ instruments: {len(selected)}")
    if missing:
        print(f"WARNING: {len(missing)} symbols did not match instrument master; first 20: {missing[:20]}")
    return selected


def parse_stamp(value):
    if isinstance(value,datetime):
        return value.astimezone(IST).replace(tzinfo=None) if value.tzinfo else value
    return datetime.fromisoformat(str(value)).replace(tzinfo=None)


def cache_file(token):
    return CACHE_DIR / f"{token}_1day.csv"


def load_cache(token):
    path=cache_file(token)
    if not path.exists():
        return {}
    out={}
    try:
        with path.open("r",newline="",encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    d=parse_stamp(row["date"])
                    out[d]={"date":d,"open":float(row["open"]),"high":float(row["high"]),
                            "low":float(row["low"]),"close":float(row["close"]),"volume":float(row["volume"])}
                except (KeyError,ValueError,TypeError):
                    continue
    except OSError:
        return {}
    return out


def save_cache(token, candles):
    CACHE_DIR.mkdir(parents=True,exist_ok=True)
    with cache_file(token).open("w",newline="",encoding="utf-8") as f:
        w=csv.DictWriter(f,fieldnames=["date","open","high","low","close","volume"])
        w.writeheader()
        for c in sorted(candles.values(),key=lambda x:x["date"]):
            w.writerow({"date":c["date"].isoformat(sep=" "),**{k:c[k] for k in ("open","high","low","close","volume")}})


def fetch_daily_history(kite, token, symbol, start_date, end_date):
    cache=load_cache(token)
    start_dt=datetime.combine(start_date,datetime.min.time())
    end_dt=datetime.combine(end_date,datetime.max.time())
    oldest=min(cache) if cache else None
    latest=max(cache) if cache else None
    # Fill/refresh the full requested span. Re-fetch one day of overlap to avoid gaps at chunk boundaries.
    need_fetch=(not cache) or oldest>start_dt or latest.date()<end_date
    if need_fetch:
        cursor=start_dt if not cache or oldest>start_dt else max(start_dt,latest-timedelta(days=2))
        while cursor<=end_dt:
            chunk_end=min(cursor+timedelta(days=HISTORICAL_CHUNK_DAYS),end_dt)
            try:
                data=kite.historical_data(token,cursor,chunk_end,"day",continuous=False,oi=False)
            except Exception as exc:
                raise RuntimeError(f"{symbol}: daily history request failed ({cursor.date()} to {chunk_end.date()}): {exc}")
            for item in data:
                stamp=parse_stamp(item["date"])
                cache[stamp]={"date":stamp,"open":float(item["open"]),"high":float(item["high"]),
                              "low":float(item["low"]),"close":float(item["close"]),"volume":float(item.get("volume",0) or 0)}
            cursor=chunk_end+timedelta(seconds=1)
            if cursor<=end_dt:
                time.sleep(REQUEST_DELAY_SECONDS)
        save_cache(token,cache)
    candles=[c.copy() for d,c in cache.items() if start_dt<=d<=end_dt]
    candles.sort(key=lambda x:x["date"])
    return candles


def score_category_points(result, candidate):
    """Reconstruct category contributions using the same experimental scoring thresholds."""
    m=candle_metrics(candidate)
    wick=0
    if m["wick_percent"]>=65: wick+=10
    elif m["wick_percent"]>=55: wick+=7
    elif m["wick_percent"]>=50: wick+=4
    if m["close_position"]>=0.75: wick+=10
    elif m["close_position"]>=0.60: wick+=7
    elif m["close_position"]>=0.50: wick+=4
    body_ratio=m["body"]/m["range"] if m["range"]>0 else 0
    if body_ratio<=0.25: wick+=5
    trend=(5 if result["above_ema20"] else 0)+(5 if result["ema20_above_ema50"] else 0)+(5 if result["ema20_rising"] else 0)
    strength=(7 if result["return_5_candles_percent"] is not None and result["return_5_candles_percent"]>0 else 0)+(8 if result["return_20_candles_percent"] is not None and result["return_20_candles_percent"]>0 else 0)
    structure=(8 if result["support_distance_percent"] is not None and 0<=result["support_distance_percent"]<=1.5 else 0)
    rr=result["resistance_room_percent"]
    structure += 7 if rr is not None and rr>=5 else (4 if rr is not None and rr>=2 else 0)
    volume=(10 if result["volume_ratio"]>=1.5 and m["close_position"]>=0.60 else (6 if result["volume_ratio"]>=1.2 and m["close_position"]>=0.60 else 0))
    selling=(6 if result["red_candles"]>=5 else (4 if result["red_candles"]>=3 else 0))
    selling += 4 if result["return_5_candles_percent"] is not None and result["return_5_candles_percent"]<=-3 else 0
    momentum=(6 if result["bullish_rsi_divergence"] else 0)+(4 if "RSI improving over 3 candles (+4)" in result["experimental_reasons"] else 0)
    return {"candle_points":min(wick,25),"trend_points":trend,"strength_points":strength,
            "structure_points":min(structure,15),"volume_points":volume,
            "selling_points":min(selling,10),"momentum_points":min(momentum,10)}


def is_bearish_confirmation(signal_candle, confirmation_candle):
    """Strict bearish confirmation closing above signal high and signal close."""
    return (
        confirmation_candle["close"] < confirmation_candle["open"]
        and confirmation_candle["close"] > signal_candle["high"]
        and confirmation_candle["close"] > signal_candle["close"]
    )


def simulate_trade(candles, signal_index, confirmation_index, signal_result,
                   symbol, target_r_multiple, apply_risk_cap):
    """Enter after confirmation; stop at the original long-wick candle low."""
    entry_index = confirmation_index + 1
    if entry_index >= len(candles):
        return None

    signal = candles[signal_index]
    confirmation = candles[confirmation_index]
    entry_bar = candles[entry_index]
    entry = float(entry_bar["open"])
    stop = float(signal["low"])

    if entry <= 0 or stop <= 0 or entry <= stop:
        return None

    risk = entry - stop
    risk_percent = (risk / entry) * 100.0
    if apply_risk_cap and risk_percent > MAX_INITIAL_RISK_PERCENT:
        return None

    target = entry + (target_r_multiple * risk)
    last_index = min(len(candles) - 1, entry_index + MAX_HOLDING_SESSIONS - 1)
    exit_price = None
    exit_index = None
    exit_reason = "TIME_EXIT"

    for j in range(entry_index, last_index + 1):
        bar = candles[j]
        o, h, l = float(bar["open"]), float(bar["high"]), float(bar["low"])

        # Gap handling first, then conservative stop-first intraday ordering.
        if o <= stop:
            exit_price, exit_index, exit_reason = o, j, "STOP_GAP"
            break
        if o >= target:
            exit_price, exit_index, exit_reason = target, j, "TARGET_GAP_FILLED_AT_TARGET"
            break
        if l <= stop and h >= target:
            exit_price, exit_index, exit_reason = stop, j, "STOP_AND_TARGET_SAME_DAY_STOP_FIRST"
            break
        if l <= stop:
            exit_price, exit_index, exit_reason = stop, j, "STOP_LOSS"
            break
        if h >= target:
            exit_price, exit_index, exit_reason = target, j, "TARGET"
            break

    if exit_price is None:
        exit_index = last_index
        exit_price = float(candles[last_index]["close"])

    gross_return = (exit_price / entry - 1.0) * 100.0
    net_return = gross_return - ROUND_TRIP_COST_PERCENT
    net_r = (net_return / 100.0) / (risk / entry) if risk > 0 else None
    risk_label = "MAX_5_PERCENT" if apply_risk_cap else "NO_CAP"
    variant = f"BEARISH_CONFIRM_{int(target_r_multiple)}R_{risk_label}"

    trade = {
        "strategy_variant": variant,
        "target_R": target_r_multiple,
        "risk_filter": risk_label,
        "symbol": symbol,
        "signal_date": signal["date"].date().isoformat(),
        "confirmation_date": confirmation["date"].date().isoformat(),
        "confirmation_open": float(confirmation["open"]),
        "confirmation_high": float(confirmation["high"]),
        "confirmation_low": float(confirmation["low"]),
        "confirmation_close": float(confirmation["close"]),
        "entry_date": entry_bar["date"].date().isoformat(),
        "entry_price": entry,
        "signal_close": float(signal["close"]),
        "signal_high": float(signal["high"]),
        "signal_low": float(signal["low"]),
        "stop_loss": stop,
        "target_price": target,
        "initial_risk_per_share": risk,
        "risk_percent": risk_percent,
        "exit_date": candles[exit_index]["date"].date().isoformat(),
        "exit_price": exit_price,
        "exit_reason": exit_reason,
        "holding_sessions": exit_index - entry_index + 1,
        "exit_index_internal": exit_index,
        "gross_return_percent": gross_return,
        "estimated_cost_percent": ROUND_TRIP_COST_PERCENT,
        "net_return_percent": net_return,
        "net_R_multiple": net_r,
        "experimental_score": signal_result["experimental_score"],
        "legacy_score": signal_result["score"],
        "wick_percent": signal_result["wick_percent"],
        "rsi": signal_result["rsi"],
        "support": signal_result["support"],
        "support_from_ltp_percent": signal_result["support_from_ltp_percent"],
        "resistance": signal_result["resistance"],
        "resistance_room_percent": signal_result["resistance_room_percent"],
        "atr14": signal_result["atr14"],
        "volume_ratio": signal_result["volume_ratio"],
        "weekly_bars": signal_result.get("weekly_bars"),
        "weekly_close": signal_result.get("weekly_close"),
        "weekly_ema20": signal_result.get("weekly_ema20"),
        "weekly_ema50": signal_result.get("weekly_ema50"),
        "weekly_ema50_4w_ago": signal_result.get("weekly_ema50_4w_ago"),
        "weekly_swing_high": signal_result.get("weekly_swing_high"),
        "weekly_previous_swing_high": signal_result.get("weekly_previous_swing_high"),
        "weekly_swing_low": signal_result.get("weekly_swing_low"),
        "weekly_previous_swing_low": signal_result.get("weekly_previous_swing_low"),
        "weekly_uptrend": signal_result.get("weekly_uptrend"),
        "experimental_reasons": signal_result["experimental_reasons"],
    }
    return trade


def write_csv(path, rows, fields=None):
    if fields is None:
        fields=list(rows[0].keys()) if rows else ["message"]
    with path.open("w",newline="",encoding="utf-8-sig") as f:
        w=csv.DictWriter(f,fieldnames=fields,extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow(row)


def build_summary(trades):
    if not trades:
        return [{"metric": "Total trades", "value": 0}]

    wins = [t for t in trades if t["net_return_percent"] > 0]
    losses = [t for t in trades if t["net_return_percent"] <= 0]
    gross_profit = sum(t["net_return_percent"] for t in trades if t["net_return_percent"] > 0)
    gross_loss = abs(sum(t["net_return_percent"] for t in trades if t["net_return_percent"] < 0))
    values = [t["net_return_percent"] for t in trades]
    avg_return = sum(values) / len(values)
    expectancy_r = sum((t["net_R_multiple"] or 0) for t in trades) / len(trades)

    # Sequential trade equity is only a rough statistic, not portfolio drawdown.
    equity = peak = 1.0
    max_drawdown = 0.0
    for ret in values:
        equity *= 1.0 + ret / 100.0
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * 100.0)

    profit_factor = gross_profit / gross_loss if gross_loss > 0 else ("INF" if gross_profit else 0)
    target_exits = sum(t["exit_reason"].startswith("TARGET") for t in trades)
    stop_exits = sum(t["exit_reason"].startswith("STOP") or "STOP_AND_TARGET" in t["exit_reason"] for t in trades)
    time_exits = sum(t["exit_reason"] == "TIME_EXIT" for t in trades)

    rows = [
        ("Total trades", len(trades)),
        ("Winning trades", len(wins)),
        ("Losing trades", len(losses)),
        ("Win rate %", len(wins) / len(trades) * 100.0),
        ("Average net return %", avg_return),
        ("Median net return %", sorted(values)[len(values) // 2] if len(values) % 2 else (sorted(values)[len(values)//2-1] + sorted(values)[len(values)//2]) / 2),
        ("Profit factor", profit_factor),
        ("Expectancy (R)", expectancy_r),
        ("Max drawdown % (sequential trade equity; not portfolio DD)", max_drawdown),
        ("Target exits", target_exits),
        ("Stop exits", stop_exits),
        ("Time exits", time_exits),
        ("Average experimental score", sum(t["experimental_score"] for t in trades) / len(trades)),
        ("Average initial risk %", sum(t["risk_percent"] for t in trades) / len(trades)),
        ("Round-trip cost assumption %", ROUND_TRIP_COST_PERCENT),
        ("Maximum holding sessions", MAX_HOLDING_SESSIONS),
    ]
    return [{"metric": k, "value": v} for k, v in rows]


def build_score_buckets(trades):
    buckets = [(0, 39), (40, 49), (50, 59), (60, 69), (70, 79), (80, 89), (90, 100)]
    rows = []
    variants = sorted({t["strategy_variant"] for t in trades})
    for variant in variants:
        variant_trades = [t for t in trades if t["strategy_variant"] == variant]
        for lo, hi in buckets:
            group = [t for t in variant_trades if lo <= t["experimental_score"] <= hi]
            if not group:
                rows.append({"strategy_variant": variant, "score_range": f"{lo}-{hi}",
                             "trades": 0, "win_rate_percent": "",
                             "average_net_return_percent": "", "profit_factor": ""})
                continue
            winners = [t for t in group if t["net_return_percent"] > 0]
            gp = sum(t["net_return_percent"] for t in group if t["net_return_percent"] > 0)
            gl = abs(sum(t["net_return_percent"] for t in group if t["net_return_percent"] < 0))
            rows.append({
                "strategy_variant": variant,
                "score_range": f"{lo}-{hi}",
                "trades": len(group),
                "win_rate_percent": len(winners) / len(group) * 100.0,
                "average_net_return_percent": sum(t["net_return_percent"] for t in group) / len(group),
                "profit_factor": gp / gl if gl else ("INF" if gp else 0),
            })
    return rows


def candle_metrics(candle):

    open_price = candle["open"]
    high = candle["high"]
    low = candle["low"]
    close = candle["close"]

    full_range = max(high - low, 0.0)

    body = abs(close - open_price)

    lower_wick = min(
        open_price,
        close
    ) - low

    upper_wick = high - max(
        open_price,
        close
    )

    wick_percent = (
        lower_wick / full_range * 100
        if full_range > 0
        else 0
    )

    wick_body_ratio = (
        lower_wick / body
        if body > 0
        else (999.0 if lower_wick > 0 else 0.0)
    )

    close_position = (
        (close - low) / full_range
        if full_range > 0
        else 0
    )

    return {
        "range": full_range,
        "body": body,
        "lower_wick": lower_wick,
        "upper_wick": upper_wick,
        "wick_percent": wick_percent,
        "wick_body_ratio": wick_body_ratio,
        "close_position": close_position
    }

def count_previous_red_candles(
    candles,
    candidate_index
):

    count = 0

    index = candidate_index - 1

    while index >= 0:

        candle = candles[index]

        if candle["close"] < candle["open"]:
            count += 1
            index -= 1
        else:
            break

    return count

def ema(values, period):

    if len(values) < period:
        return None

    multiplier = 2 / (period + 1)

    current = sum(values[:period]) / period

    for value in values[period:]:

        current = (
            (value - current) * multiplier
            + current
        )

    return current

def build_completed_weekly_candles(daily_candles, signal_date):
    """Aggregate daily candles into completed weekly candles only.

    A week is considered complete when a later ISO week has begun, or when
    the signal itself is on Friday. This is conservative for holiday-shortened
    weeks and prevents an unfinished weekly candle from entering the filter.
    """
    signal_day = signal_date.date() if isinstance(signal_date, datetime) else signal_date
    signal_iso = signal_day.isocalendar()
    signal_week = (signal_iso.year, signal_iso.week)
    include_current_week = signal_day.weekday() == 4  # Friday

    grouped = {}
    for candle in daily_candles:
        candle_day = candle["date"].date() if isinstance(candle["date"], datetime) else candle["date"]
        iso = candle_day.isocalendar()
        week_key = (iso.year, iso.week)
        if week_key > signal_week:
            continue
        if week_key == signal_week and not include_current_week:
            continue

        if week_key not in grouped:
            grouped[week_key] = {
                "date": candle_day,
                "open": float(candle["open"]),
                "high": float(candle["high"]),
                "low": float(candle["low"]),
                "close": float(candle["close"]),
                "volume": float(candle.get("volume", 0) or 0),
            }
        else:
            bar = grouped[week_key]
            bar["high"] = max(bar["high"], float(candle["high"]))
            bar["low"] = min(bar["low"], float(candle["low"]))
            bar["close"] = float(candle["close"])
            bar["volume"] += float(candle.get("volume", 0) or 0)
            bar["date"] = candle_day

    return [grouped[key] for key in sorted(grouped)]


def get_confirmed_weekly_swings(weekly_candles):
    """Return confirmed weekly swing highs/lows (two bars on each side)."""
    swing_highs, swing_lows = [], []
    for i in range(2, len(weekly_candles) - 2):
        current = weekly_candles[i]
        left = weekly_candles[i - 2:i]
        right = weekly_candles[i + 1:i + 3]
        if (current["high"] > max(x["high"] for x in left)
                and current["high"] >= max(x["high"] for x in right)):
            swing_highs.append(current["high"])
        if (current["low"] < min(x["low"] for x in left)
                and current["low"] <= min(x["low"] for x in right)):
            swing_lows.append(current["low"])
    return swing_highs, swing_lows


def strict_weekly_uptrend(daily_candles, signal_date):
    """Mandatory Option A weekly structure filter.

    Pass conditions:
      1) Weekly EMA20 > EMA50
      2) Last completed weekly close > EMA50
      3) EMA50 > its value four completed weeks earlier
      4) Latest confirmed swing high and low are not both declining

    Insufficient weekly history or insufficient confirmed swing pivots fails
    closed (the stock is not admitted without evidence of the required trend).
    """
    weekly = build_completed_weekly_candles(daily_candles, signal_date)
    result = {
        "weekly_bars": len(weekly),
        "weekly_close": None,
        "weekly_ema20": None,
        "weekly_ema50": None,
        "weekly_ema50_4w_ago": None,
        "weekly_swing_high": None,
        "weekly_previous_swing_high": None,
        "weekly_swing_low": None,
        "weekly_previous_swing_low": None,
        "weekly_ema_condition": False,
        "weekly_close_condition": False,
        "weekly_ema50_rising": False,
        "weekly_swing_condition": False,
        "weekly_uptrend": False,
    }

    # 54 weeks: 50-period EMA plus four completed weeks for slope comparison.
    if len(weekly) < 54:
        return False, result

    closes = [bar["close"] for bar in weekly]
    ema20_value = ema(closes, 20)
    ema50_value = ema(closes, 50)
    ema50_four_weeks_ago = ema(closes[:-4], 50)
    latest_close = closes[-1]

    ema_condition = ema20_value is not None and ema50_value is not None and ema20_value > ema50_value
    close_condition = ema50_value is not None and latest_close > ema50_value
    ema50_rising = (ema50_value is not None and ema50_four_weeks_ago is not None
                    and ema50_value > ema50_four_weeks_ago)

    swing_highs, swing_lows = get_confirmed_weekly_swings(weekly)
    swing_condition = False
    if len(swing_highs) >= 2 and len(swing_lows) >= 2:
        previous_high, latest_high = swing_highs[-2], swing_highs[-1]
        previous_low, latest_low = swing_lows[-2], swing_lows[-1]
        both_declining = latest_high < previous_high and latest_low < previous_low
        swing_condition = not both_declining
        result.update({
            "weekly_swing_high": latest_high,
            "weekly_previous_swing_high": previous_high,
            "weekly_swing_low": latest_low,
            "weekly_previous_swing_low": previous_low,
        })

    result.update({
        "weekly_close": latest_close,
        "weekly_ema20": ema20_value,
        "weekly_ema50": ema50_value,
        "weekly_ema50_4w_ago": ema50_four_weeks_ago,
        "weekly_ema_condition": ema_condition,
        "weekly_close_condition": close_condition,
        "weekly_ema50_rising": ema50_rising,
        "weekly_swing_condition": swing_condition,
    })
    result["weekly_uptrend"] = (
        ema_condition and close_condition and ema50_rising and swing_condition
    )
    return result["weekly_uptrend"], result


def rsi_wilder(values, period=14):

    if len(values) <= period:
        return [None] * len(values)

    result = [None] * len(values)

    gains = []
    losses = []

    for i in range(1, period + 1):

        change = values[i] - values[i - 1]

        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    def calculate_rsi(gain, loss):

        if loss == 0:
            return 100.0

        rs = gain / loss

        return 100 - (100 / (1 + rs))

    result[period] = calculate_rsi(
        avg_gain,
        avg_loss
    )

    for i in range(period + 1, len(values)):

        change = values[i] - values[i - 1]

        gain = max(change, 0)
        loss = max(-change, 0)

        avg_gain = (
            (avg_gain * (period - 1)) + gain
        ) / period

        avg_loss = (
            (avg_loss * (period - 1)) + loss
        ) / period

        result[i] = calculate_rsi(
            avg_gain,
            avg_loss
        )

    return result

def stage1_candidate(candles):

    if len(candles) < REQUIRED_PREVIOUS_RED_CANDLES + 1:
        return None

    index = len(candles) - 1

    candidate = candles[index]

    metrics = candle_metrics(candidate)

    red_count = count_previous_red_candles(
        candles,
        index
    )

    if candidate["close"] < MIN_PRICE:
        return None

    if red_count < REQUIRED_PREVIOUS_RED_CANDLES:
        return None

    if metrics["wick_percent"] < MIN_LOWER_WICK_PERCENT:
        return None

    if metrics["wick_body_ratio"] < MIN_WICK_BODY_RATIO:
        return None

    if metrics["close_position"] < MIN_CLOSE_POSITION:
        return None

    return {
        "candidate": candidate,
        "metrics": metrics,
        "red_count": red_count
    }

def average_true_range(candles, period=14):
    """Simple ATR using only candles available through the candidate candle."""
    if len(candles) < period + 1:
        return None
    true_ranges = []
    for i in range(1, len(candles)):
        current = candles[i]
        previous_close = candles[i - 1]["close"]
        true_ranges.append(max(
            current["high"] - current["low"],
            abs(current["high"] - previous_close),
            abs(current["low"] - previous_close)
        ))
    recent = true_ranges[-period:]
    return sum(recent) / len(recent) if recent else None

def calculate_mode_support_resistance(candles, ltp):
    """Find the most frequent OHLC price zones below and above LTP.

    OHLC values from historical candles are grouped into adaptive price bins.
    The candidate candle is excluded by the caller to avoid allowing its own
    OHLC values to determine the levels being tested.
    """
    if not candles or ltp is None or ltp <= 0:
        return None, None, 0, 0, None

    # A 0.25% LTP-wide bin, rounded to the common NSE tick increment.
    # This avoids exact-float modes, which are uncommon in OHLC data.
    bin_width = max(0.05, round((ltp * 0.0025) / 0.05) * 0.05)

    frequencies = {}
    for candle in candles:
        for field in ("open", "high", "low", "close"):
            price = candle.get(field)
            if price is None or price <= 0:
                continue
            bin_index = int(price // bin_width)
            frequencies[bin_index] = frequencies.get(bin_index, 0) + 1

    if not frequencies:
        return None, None, 0, 0, bin_width

    # Use each bin's midpoint as its representative price level.
    below = []
    above = []
    for bin_index, count in frequencies.items():
        level = (bin_index + 0.5) * bin_width
        item = (count, abs(level - ltp), level)
        if level < ltp:
            below.append(item)
        elif level > ltp:
            above.append(item)

    # Highest frequency wins; ties go to the zone closest to LTP.
    support_item = max(below, key=lambda item: (item[0], -item[1])) if below else None
    resistance_item = max(above, key=lambda item: (item[0], -item[1])) if above else None

    support = support_item[2] if support_item else None
    resistance = resistance_item[2] if resistance_item else None
    support_frequency = support_item[0] if support_item else 0
    resistance_frequency = resistance_item[0] if resistance_item else 0
    return support, resistance, support_frequency, resistance_frequency, bin_width

def stage2_analysis(candles, candidate_date):

    if len(candles) < 55:
        return None

    matching = [i for i, candle in enumerate(candles) if candle["date"] == candidate_date]
    if not matching:
        return None

    candidate_index = matching[-1]
    candidate = candles[candidate_index]
    history = candles[:candidate_index + 1]
    prior = candles[:candidate_index]
    metrics = candle_metrics(candidate)

    red_count = count_previous_red_candles(candles, candidate_index)
    if red_count < REQUIRED_PREVIOUS_RED_CANDLES:
        return None

    closes = [c["close"] for c in history]
    volumes = [c["volume"] for c in history]
    current_rsi_series = rsi_wilder(closes, 14)
    current_rsi = current_rsi_series[-1]

    ema20 = ema(closes, 20)
    ema50 = ema(closes, 50)
    ema20_prev5 = ema(closes[:-5], 20) if len(closes) > 25 else None
    ema20_rising = ema20 is not None and ema20_prev5 is not None and ema20 > ema20_prev5
    above_ema20 = ema20 is not None and candidate["close"] > ema20
    ema20_above_ema50 = ema20 is not None and ema50 is not None and ema20 > ema50

    previous_volumes = volumes[max(0, candidate_index - 20):candidate_index]
    average_volume = sum(previous_volumes) / len(previous_volumes) if previous_volumes else 0
    volume_ratio = candidate["volume"] / average_volume if average_volume > 0 else 0

    # Keep the original 20-candle extremes for CSV comparison only.
    prior_20 = prior[-20:]
    support_20c = min((c["low"] for c in prior_20), default=None)
    resistance_20c = max((c["high"] for c in prior_20), default=None)
    support_20c_from_ltp = (
        ((candidate["close"] - support_20c) / candidate["close"]) * 100
        if support_20c is not None and candidate["close"] > 0 else None
    )
    resistance_20c_room = (
        ((resistance_20c - candidate["close"]) / candidate["close"]) * 100
        if resistance_20c is not None and candidate["close"] > 0 else None
    )

    # Frequency-based OHLC mode levels from all available candles before the candidate.
    (support, resistance, support_mode_frequency,
     resistance_mode_frequency, mode_bin_width) = calculate_mode_support_resistance(
        prior, candidate["close"]
    )
    support_distance = None
    if support is not None and support > 0:
        # Positive means the candidate low remains above the mode support zone.
        support_distance = ((candidate["low"] - support) / support) * 100
    support_from_ltp = (
        ((candidate["close"] - support) / candidate["close"]) * 100
        if support is not None and candidate["close"] > 0 else None
    )
    near_support = support_distance is not None and 0 <= support_distance <= 1.5
    resistance_room = (
        ((resistance - candidate["close"]) / candidate["close"]) * 100
        if resistance is not None and candidate["close"] > 0 else None
    )

    # RSI divergence heuristic: lower price low with a higher RSI reading.
    bullish_divergence = False
    if candidate_index >= 20 and current_rsi is not None:
        start_idx = candidate_index - 20
        prior_low_index = min(range(start_idx, candidate_index), key=lambda i: candles[i]["low"])
        prior_low_rsi = current_rsi_series[prior_low_index]
        bullish_divergence = (
            prior_low_rsi is not None
            and candidate["low"] < candles[prior_low_index]["low"]
            and current_rsi >= prior_low_rsi + 3
        )

    # Own-stock 5/20-candle price strength proxy. This is NOT benchmark-relative strength.
    return_5 = ((closes[-1] / closes[-6]) - 1) * 100 if len(closes) >= 6 and closes[-6] else None
    return_20 = ((closes[-1] / closes[-21]) - 1) * 100 if len(closes) >= 21 and closes[-21] else None

    # Momentum direction: RSI improvement over the last three available candles.
    rsi_3ago = current_rsi_series[-4] if len(current_rsi_series) >= 4 else None
    rsi_improving = current_rsi is not None and rsi_3ago is not None and current_rsi > rsi_3ago

    # Experimental score: 100 points. Missing inputs receive no points, not assumed points.
    experimental_score = 0
    experimental_reasons = []

    # 1) Reversal candle quality: 25
    candle_points = 0
    if metrics["wick_percent"] >= 65:
        candle_points += 10
        experimental_reasons.append("Lower wick >=65% (+10)")
    elif metrics["wick_percent"] >= 55:
        candle_points += 7
        experimental_reasons.append("Lower wick 55-64.9% (+7)")
    elif metrics["wick_percent"] >= 50:
        candle_points += 4
        experimental_reasons.append("Lower wick 50-54.9% (+4)")
    if metrics["close_position"] >= 0.75:
        candle_points += 10
        experimental_reasons.append("Close in top 25% of candle (+10)")
    elif metrics["close_position"] >= 0.60:
        candle_points += 7
        experimental_reasons.append("Close in upper 40% of candle (+7)")
    elif metrics["close_position"] >= 0.50:
        candle_points += 4
        experimental_reasons.append("Close in upper half of candle (+4)")
    body_ratio = metrics["body"] / metrics["range"] if metrics["range"] > 0 else 0
    if body_ratio <= 0.25:
        candle_points += 5
        experimental_reasons.append("Small real body / rejection structure (+5)")
    experimental_score += min(candle_points, 25)

    # 2) Trend quality: 15
    trend_points = 0
    if above_ema20:
        trend_points += 5
        experimental_reasons.append("Close above EMA20 (+5)")
    if ema20_above_ema50:
        trend_points += 5
        experimental_reasons.append("EMA20 above EMA50 (+5)")
    if ema20_rising:
        trend_points += 5
        experimental_reasons.append("EMA20 rising over 5 candles (+5)")
    experimental_score += trend_points

    # 3) Relative/price strength proxy: 15 (not benchmark-relative)
    strength_points = 0
    if return_5 is not None and return_5 > 0:
        strength_points += 7
        experimental_reasons.append("Positive 5-candle return (+7)")
    if return_20 is not None and return_20 > 0:
        strength_points += 8
        experimental_reasons.append("Positive 20-candle return (+8)")
    experimental_score += strength_points

    # 4) Support and overhead room: 15
    structure_points = 0
    if near_support:
        structure_points += 8
        experimental_reasons.append("Low retesting frequency-based OHLC support (+8)")
    elif support_distance is not None and support_distance < 0:
        experimental_reasons.append("Below frequency-based OHLC support (breakdown risk)")
    if resistance_room is not None and resistance_room >= 5:
        structure_points += 7
        experimental_reasons.append("At least 5% room to frequency-based resistance (+7)")
    elif resistance_room is not None and resistance_room >= 2:
        structure_points += 4
        experimental_reasons.append("2-4.9% room to frequency-based resistance (+4)")
    experimental_score += structure_points

    # 5) Volume quality: 10. High volume only scores when candle closes well.
    volume_points = 0
    if volume_ratio >= 1.5 and metrics["close_position"] >= 0.60:
        volume_points = 10
        experimental_reasons.append("High volume with strong close (+10)")
    elif volume_ratio >= 1.2 and metrics["close_position"] >= 0.60:
        volume_points = 6
        experimental_reasons.append("Above-average volume with strong close (+6)")
    elif volume_ratio >= 1.5:
        experimental_reasons.append("High volume but weak close (no volume points)")
    experimental_score += volume_points

    # 6) Selling pressure / prior decline: 10
    selling_points = 0
    if red_count >= 5:
        selling_points += 6
        experimental_reasons.append("5+ consecutive preceding red candles (+6)")
    elif red_count >= 3:
        selling_points += 4
        experimental_reasons.append("3-4 consecutive preceding red candles (+4)")
    if return_5 is not None and return_5 <= -3:
        selling_points += 4
        experimental_reasons.append("At least 3% decline over 5 candles (+4)")
    experimental_score += min(selling_points, 10)

    # 7) Momentum: 10
    momentum_points = 0
    if bullish_divergence:
        momentum_points += 6
        experimental_reasons.append("Bullish RSI divergence (+6)")
    if rsi_improving:
        momentum_points += 4
        experimental_reasons.append("RSI improving over 3 candles (+4)")
    experimental_score += min(momentum_points, 10)

    atr14 = average_true_range(history, 14)
    suggested_stop = (candidate["low"] - (0.5 * atr14)) if atr14 is not None else None
    risk_percent = ((candidate["close"] - suggested_stop) / candidate["close"] * 100) if suggested_stop is not None and candidate["close"] > 0 else None
    reward_risk = None
    if suggested_stop is not None and resistance is not None:
        risk = candidate["close"] - suggested_stop
        reward = resistance - candidate["close"]
        if risk > 0 and reward > 0:
            reward_risk = reward / risk

    # Original score retained for side-by-side comparison; corrected display max is 110.
    legacy_score = 0
    legacy_reasons = []
    if red_count >= 6:
        legacy_score += 20; legacy_reasons.append(f"{red_count} previous red candles (+20)")
    elif red_count >= 4:
        legacy_score += 15; legacy_reasons.append(f"{red_count} previous red candles (+15)")
    else:
        legacy_score += 10; legacy_reasons.append(f"{red_count} previous red candles (+10)")
    if metrics["wick_percent"] > 60:
        legacy_score += 20; legacy_reasons.append("Lower wick above 60% (+20)")
    else:
        legacy_score += 10; legacy_reasons.append("Lower wick 50-60% (+10)")
    if volume_ratio >= 1.5:
        legacy_score += 20; legacy_reasons.append("Volume >= 1.5x average (+20)")
    if bullish_divergence:
        legacy_score += 20; legacy_reasons.append("Bullish RSI divergence (+20)")
    if near_support:
        legacy_score += 20; legacy_reasons.append("Near frequency-based OHLC support (+20)")
    if above_ema20:
        legacy_score += 10; legacy_reasons.append("Close above EMA20 (+10)")

    return {
        "date": candidate["date"],
        "candle_status": "LIVE / FORMING" if candidate.get("is_live") else "LATEST AVAILABLE",
        "close": candidate["close"],
        "low": candidate["low"],
        "red_candles": red_count,
        "wick_percent": metrics["wick_percent"],
        "wick_body_ratio": metrics["wick_body_ratio"],
        "close_position": metrics["close_position"],
        "volume": candidate["volume"],
        "average_volume": average_volume,
        "volume_ratio": volume_ratio,
        "rsi": current_rsi,
        "ema20": ema20,
        "ema50": ema50,
        "above_ema20": above_ema20,
        "ema20_above_ema50": ema20_above_ema50,
        "ema20_rising": ema20_rising,
        "return_5_candles_percent": return_5,
        "return_20_candles_percent": return_20,
        "support": support,
        "support_distance_percent": support_distance,
        "support_from_ltp_percent": support_from_ltp,
        "support_mode_frequency": support_mode_frequency,
        "resistance": resistance,
        "resistance_room_percent": resistance_room,
        "resistance_mode_frequency": resistance_mode_frequency,
        "mode_bin_width": mode_bin_width,
        "support_20c": support_20c,
        "support_20c_from_ltp_percent": support_20c_from_ltp,
        "resistance_20c": resistance_20c,
        "resistance_20c_room_percent": resistance_20c_room,
        "bullish_rsi_divergence": bullish_divergence,
        "atr14": atr14,
        "suggested_stop": suggested_stop,
        "risk_percent": risk_percent,
        "reward_risk_to_resistance": reward_risk,
        "score": legacy_score,
        "reasons": "; ".join(legacy_reasons),
        "experimental_score": experimental_score,
        "experimental_reasons": "; ".join(experimental_reasons),
    }


def main():
    started = time.perf_counter()
    end_date = date.today() - timedelta(days=1)  # exclude today's incomplete candle
    test_start = end_date - timedelta(days=365 * BACKTEST_YEARS)
    data_start = test_start - timedelta(days=WARMUP_CALENDAR_DAYS)

    print("=" * 78)
    print("WICK STRATEGY BACKTESTER | STRICT BEARISH CONFIRMATION | NIFTY 200 | 1D")
    print(f"Signal window: {test_start} to {end_date}")
    print("Confirmation: bearish candle closing above signal candle HIGH and CLOSE")
    print("Entry: next session open | Stop: original signal candle LOW")
    print("Targets: 2R and 3R | Risk variants: no cap and max 5%")
    print("=" * 78)

    kite = connect_kite()
    symbols = read_symbols()
    instruments = load_instruments(symbols)
    if not instruments:
        raise RuntimeError("No matching NSE EQ instruments. Check nifty200_symbols.txt and nse_instruments.csv")

    all_trades = []
    errors = []
    variant_specs = [
        (target_r, risk_cap)
        for target_r in TARGET_MULTIPLES
        for risk_cap in (False, True)
    ]

    for n, (symbol, token) in enumerate(sorted(instruments.items()), 1):
        print(f"[{n}/{len(instruments)}] {symbol} ...", end=" ", flush=True)
        try:
            candles = fetch_daily_history(kite, token, symbol, data_start, end_date)
            if len(candles) < 60:
                print(f"SKIP (only {len(candles)} daily candles)")
                continue

            symbol_trades = []
            first_signal_index = next(
                (i for i, c in enumerate(candles) if c["date"].date() >= test_start),
                len(candles)
            )
            last_exit_by_variant = {
                f"BEARISH_CONFIRM_{int(target_r)}R_{'MAX_5_PERCENT' if cap else 'NO_CAP'}": -1
                for target_r, cap in variant_specs
            }

            # i = signal candle; i+1 = confirmation; i+2 = entry session.
            for i in range(max(55, first_signal_index), len(candles) - 2):
                prefix = candles[:i + 1]
                candidate_match = stage1_candidate(prefix)
                if not candidate_match:
                    continue

                # Mandatory strict weekly uptrend filter, evaluated on signal date.
                weekly_pass, weekly_details = strict_weekly_uptrend(prefix, candles[i]["date"])
                if not weekly_pass:
                    continue

                # Original Stage 2 score is calculated on the signal candle only.
                scored = stage2_analysis(prefix, candles[i]["date"])
                if not scored:
                    continue
                scored.update(weekly_details)

                confirmation = candles[i + 1]
                if not is_bearish_confirmation(candles[i], confirmation):
                    continue

                for target_r, apply_risk_cap in variant_specs:
                    risk_label = "MAX_5_PERCENT" if apply_risk_cap else "NO_CAP"
                    variant = f"BEARISH_CONFIRM_{int(target_r)}R_{risk_label}"
                    if i <= last_exit_by_variant[variant]:
                        continue

                    trade = simulate_trade(
                        candles, i, i + 1, scored, symbol, target_r, apply_risk_cap
                    )
                    if trade:
                        trade.update(score_category_points(scored, candles[i]))
                        last_exit_by_variant[variant] = trade["exit_index_internal"]
                        symbol_trades.append(trade)

            all_trades.extend(symbol_trades)
            print(f"{len(candles)} candles | {len(symbol_trades)} variant-trades")

        except Exception as exc:
            errors.append({"symbol": symbol, "error": str(exc)})
            print(f"ERROR: {exc}")

    all_trades.sort(key=lambda t: (t["entry_date"], t["symbol"], t["strategy_variant"]))
    for trade in all_trades:
        trade.pop("exit_index_internal", None)

    stamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    trades_path = BASE_DIR / f"bearish_confirmation_trades_{TIMEFRAME}_{stamp}.csv"
    summary_path = BASE_DIR / f"bearish_confirmation_summary_{TIMEFRAME}_{stamp}.csv"
    buckets_path = BASE_DIR / f"bearish_confirmation_score_buckets_{TIMEFRAME}_{stamp}.csv"
    errors_path = BASE_DIR / f"bearish_confirmation_errors_{TIMEFRAME}_{stamp}.csv"

    write_csv(trades_path, all_trades)
    summary_rows = []
    all_variant_names = [
        f"BEARISH_CONFIRM_{int(target_r)}R_{'MAX_5_PERCENT' if cap else 'NO_CAP'}"
        for target_r, cap in variant_specs
    ]
    for variant in all_variant_names:
        summary_rows.append({"strategy_variant": variant, "metric": "---", "value": "---"})
        for row in build_summary([t for t in all_trades if t["strategy_variant"] == variant]):
            summary_rows.append({"strategy_variant": variant, **row})
    if not summary_rows:
        summary_rows = [{"strategy_variant": "ALL", "metric": "Total trades", "value": 0}]
    write_csv(summary_path, summary_rows, ["strategy_variant", "metric", "value"])
    write_csv(buckets_path, build_score_buckets(all_trades))
    if errors:
        write_csv(errors_path, errors)

    print("\n" + "=" * 78)
    print("BEARISH CONFIRMATION BACKTEST COMPLETE")
    print("=" * 78)
    print(f"Stocks processed: {len(instruments)}")
    print(f"Total variant-trades: {len(all_trades)}")
    for variant in all_variant_names:
        group = [t for t in all_trades if t["strategy_variant"] == variant]
        if not group:
            print(f"{variant}: 0 trades")
            continue
        wins = sum(t["net_return_percent"] > 0 for t in group)
        avg = sum(t["net_return_percent"] for t in group) / len(group)
        gp = sum(t["net_return_percent"] for t in group if t["net_return_percent"] > 0)
        gl = abs(sum(t["net_return_percent"] for t in group if t["net_return_percent"] < 0))
        pf = gp / gl if gl else (float("inf") if gp else 0)
        print(f"{variant}: {len(group)} trades | Win rate {wins/len(group)*100:.2f}% | "
              f"Avg net {avg:.3f}% | PF {pf:.3f}")

    print(f"Trades: {trades_path.name}")
    print(f"Summary: {summary_path.name}")
    print(f"Score buckets: {buckets_path.name}")
    if errors:
        print(f"Errors: {errors_path.name} ({len(errors)} stocks)")
    print(f"Elapsed: {time.perf_counter() - started:.1f}s")


if __name__=="__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nBacktest interrupted by user.")
    except Exception as exc:
        print(f"\nBACKTEST ERROR: {exc}")
    input("\nPress Enter to exit...")
