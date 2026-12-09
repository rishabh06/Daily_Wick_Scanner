
"""
DAILY WICK SCANNER
==================
1. Uses 15-minute historical candles for prior sessions.
2. During market hours, incrementally fetches today's 1-minute candles.
3. Builds today's 15-minute candles and all higher timeframes locally.
4. After market close, uses completed 15-minute historical candles only.
5. Stage 1 screens NIFTY 500 for a long-wick signal plus its immediate low-retest confirmation.
6. Strict uptrend and all indicators are calculated on the selected scan timeframe.
7. Stage 2 downloads longer history only for shortlisted stocks.
8. Caches historical and intraday data to speed up repeated scans.

Required files in the same folder:
    .env
    access_token.txt
    nse_instruments.csv
    nifty500_symbols.txt

.env:
    KITE_API_KEY=your_api_key

Install:
    python -m pip install kiteconnect python-dotenv
"""

import csv
import os
import re
import time
from datetime import datetime, timedelta, date, time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

from kiteconnect import KiteConnect

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None


# ============================================================
# CONFIGURATION
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

CACHE_DIR = BASE_DIR / "cache"
RESULTS_FILE_PREFIX = "wick_scanner_results"

INSTRUMENTS_FILE = BASE_DIR / "nse_instruments.csv"
SYMBOLS_FILE = BASE_DIR / "nifty500_symbols.txt"
TOKEN_FILE = BASE_DIR / "access_token.txt"
ENV_FILE = BASE_DIR / ".env"

IST = ZoneInfo("Asia/Kolkata")

# Mandatory candle filters
MIN_PRICE = 50.0
MIN_LOWER_WICK_PERCENT = 50.0
MIN_WICK_BODY_RATIO = 2.0
MIN_CLOSE_POSITION = 0.70
REQUIRED_PREVIOUS_RED_CANDLES = 2

# Stage 2 history
# Stage 2 must have enough selected-timeframe bars for the strict trend filter
# (80 bars minimum) plus confirmed swing pivots and indicator warm-up.
STAGE2_HISTORY_DAYS = 300
STAGE2_HISTORY_DAYS_BY_TIMEFRAME = {
    "1W": 1000  # ~142 weeks; enough for 80 weekly bars plus swing confirmation
}

# Stage 1 recent history by selected timeframe
STAGE1_DAYS = {
    "15m": 3,
    "30m": 5,
    "45m": 7,
    "60m": 7,
    "75m": 9,
    "90m": 10,
    "2h": 12,
    "1D": 15,
    "1W": 65
}

# Delays are applied only after an actual API request, not after cache hits.
HISTORICAL_REQUEST_DELAY_SECONDS = 0.35
QUOTE_BATCH_DELAY_SECONDS = 0.25
QUOTE_BATCH_SIZE = 200
CACHE_KEEP_DAYS = 1100

# Runtime state shared by Stage 1 and Stage 2 in one scanner run.
LIVE_MODE = False
LIVE_QUOTES = {}
INTRADAY_MINUTE_MEMORY = {}
API_STATS = {"quote_batches": 0, "historical_15m": 0, "historical_1m": 0}

TIMEFRAME_OPTIONS = {
    "1": ("15m", "15-minute"),
    "2": ("30m", "30-minute"),
    "3": ("45m", "45-minute"),
    "4": ("60m", "1-hour"),
    "5": ("75m", "75-minute"),
    "6": ("90m", "90-minute"),
    "7": ("2h", "2-hour"),
    "8": ("1D", "Daily"),
    "9": ("1W", "Weekly")
}

# Number of 15-minute candles per aggregated candle
INTRADAY_GROUP_SIZE = {
    "15m": 1,
    "30m": 2,
    "45m": 3,
    "60m": 4,
    "75m": 5,
    "90m": 6,
    "2h": 8
}


# ============================================================
# ENVIRONMENT AND CONNECTION
# ============================================================

def now_ist():
    return datetime.now(IST)


def to_naive_ist(value):
    if value.tzinfo is not None:
        value = value.astimezone(IST).replace(tzinfo=None)
    return value


def parse_datetime(value):
    if isinstance(value, datetime):
        return to_naive_ist(value)

    return to_naive_ist(datetime.fromisoformat(str(value)))


def safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def load_environment():

    if not ENV_FILE.exists():
        raise FileNotFoundError(
            f".env file not found:\n{ENV_FILE}"
        )

    if load_dotenv:
        load_dotenv(
            dotenv_path=ENV_FILE,
            override=True
        )
    else:
        with ENV_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()

                if not line or line.startswith("#"):
                    continue

                if "=" in line:
                    key, value = line.split("=", 1)
                    os.environ[key.strip()] = (
                        value.strip().strip('"').strip("'")
                    )

    api_key = (
        os.getenv("KITE_API_KEY")
        or os.getenv("API_KEY")
        or os.getenv("api_key")
    )

    if not api_key:
        raise ValueError(
            "KITE_API_KEY not found in .env file."
        )

    return api_key.strip()


def connect_kite():

    api_key = load_environment()

    if not TOKEN_FILE.exists():
        raise FileNotFoundError(
            "access_token.txt not found. "
            "Run login.py first."
        )

    access_token = TOKEN_FILE.read_text(
        encoding="utf-8"
    ).strip()

    if not access_token:
        raise ValueError(
            "access_token.txt is empty. Run login.py again."
        )

    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)

    profile = kite.profile()

    print(
        "Successfully connected to Zerodha:",
        profile.get("user_name", "Kite user")
    )

    return kite


# ============================================================
# LOAD NIFTY 500 INSTRUMENTS
# ============================================================

def load_nifty500_symbols():

    if not SYMBOLS_FILE.exists():
        raise FileNotFoundError(
            "nifty500_symbols.txt not found."
        )

    symbols = set()

    with SYMBOLS_FILE.open(
        "r",
        encoding="utf-8-sig"
    ) as f:

        for line in f:

            text = line.strip().upper()

            if not text or text.startswith("#"):
                continue

            first = re.split(r"[,;\t ]+", text)[0]
            first = first.strip().strip('"')

            if first in {
                "SYMBOL",
                "TRADINGSYMBOL",
                "COMPANY"
            }:
                continue

            if first:
                symbols.add(first)

    return symbols


def load_nse_instruments(target_symbols):

    if not INSTRUMENTS_FILE.exists():
        raise FileNotFoundError(
            "nse_instruments.csv not found. "
            "Run download_instruments.py first."
        )

    selected = {}

    with INSTRUMENTS_FILE.open(
        "r",
        newline="",
        encoding="utf-8-sig"
    ) as f:

        reader = csv.DictReader(f)

        required = {
            "instrument_token",
            "tradingsymbol",
            "exchange",
            "segment",
            "instrument_type"
        }

        if not reader.fieldnames or not required.issubset(
            set(reader.fieldnames)
        ):
            raise ValueError(
                "Unexpected nse_instruments.csv format."
            )

        for row in reader:

            symbol = (
                row.get("tradingsymbol") or ""
            ).strip().upper()

            if (
                symbol in target_symbols
                and row.get("exchange", "").upper() == "NSE"
                and row.get("segment", "").upper() == "NSE"
                and row.get("instrument_type", "").upper() == "EQ"
            ):

                try:
                    selected[symbol] = int(
                        row["instrument_token"]
                    )
                except (TypeError, ValueError):
                    continue

    print(
        f"Loaded {len(selected)} NIFTY 500 NSE equity instruments."
    )

    if len(selected) < 450:
        print(
            "WARNING: Fewer than 450 instruments matched. "
            "Check your NIFTY 500 symbol list."
        )

    return selected


# ============================================================
# LOCAL 15-MINUTE DATA CACHE
# ============================================================

def cache_path_for(token):

    return CACHE_DIR / f"{token}_15minute.csv"


def load_cached_candles(token):

    path = cache_path_for(token)

    if not path.exists():
        return {}

    candles = {}

    try:

        with path.open(
            "r",
            newline="",
            encoding="utf-8"
        ) as f:

            reader = csv.DictReader(f)

            for row in reader:

                try:

                    stamp = parse_datetime(row["date"])

                    candles[stamp] = {
                        "date": stamp,
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": float(row["volume"])
                    }

                except (KeyError, TypeError, ValueError):
                    continue

    except OSError:
        return {}

    return candles


def save_cached_candles(token, candles):

    CACHE_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    cutoff = datetime.now() - timedelta(
        days=CACHE_KEEP_DAYS
    )

    rows = [
        candle
        for stamp, candle in candles.items()
        if stamp >= cutoff
    ]

    rows.sort(key=lambda x: x["date"])

    with cache_path_for(token).open(
        "w",
        newline="",
        encoding="utf-8"
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=[
                "date",
                "open",
                "high",
                "low",
                "close",
                "volume"
            ]
        )

        writer.writeheader()

        for candle in rows:

            writer.writerow({
                "date": candle["date"].isoformat(sep=" "),
                "open": candle["open"],
                "high": candle["high"],
                "low": candle["low"],
                "close": candle["close"],
                "volume": candle["volume"]
            })


def metadata_path_for(token):
    return CACHE_DIR / f"{token}_15minute_meta.txt"


def load_cache_metadata(token):
    path = metadata_path_for(token)
    if not path.exists():
        return {}
    try:
        values = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
        return values
    except OSError:
        return {}


def save_cache_metadata(token, refresh_date, mode):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    metadata_path_for(token).write_text(
        f"refresh_date={refresh_date.isoformat()}\nmode={mode}\n",
        encoding="utf-8"
    )


def minute_cache_path_for(token, session_date):
    folder = CACHE_DIR / "intraday_1m" / session_date.strftime("%Y%m%d")
    return folder / f"{token}.csv"


def load_minute_cache(token, session_date):
    path = minute_cache_path_for(token, session_date)
    if not path.exists():
        return {}
    candles = {}
    try:
        with path.open("r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    stamp = parse_datetime(row["date"])
                    candles[stamp] = {
                        "date": stamp,
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": float(row["volume"])
                    }
                except (KeyError, TypeError, ValueError):
                    continue
    except OSError:
        return {}
    return candles


def save_minute_cache(token, session_date, candles):
    path = minute_cache_path_for(token, session_date)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=["date", "open", "high", "low", "close", "volume"]
        )
        writer.writeheader()
        for candle in sorted(candles.values(), key=lambda x: x["date"]):
            writer.writerow({
                "date": candle["date"].isoformat(sep=" "),
                "open": candle["open"],
                "high": candle["high"],
                "low": candle["low"],
                "close": candle["close"],
                "volume": candle["volume"]
            })


def is_regular_market_window(current_time=None):
    current_time = to_naive_ist(current_time or now_ist())
    return (
        current_time.weekday() < 5
        and dt_time(9, 15) <= current_time.time() < dt_time(15, 30)
    )


def fetch_live_quotes(kite, symbols):
    """Fetch quotes in batches rather than making one quote request per stock."""
    quotes = {}
    keys = [f"NSE:{symbol}" for symbol, _ in symbols]
    for offset in range(0, len(keys), QUOTE_BATCH_SIZE):
        batch = keys[offset:offset + QUOTE_BATCH_SIZE]
        try:
            result = kite.quote(batch)
            quotes.update(result or {})
            API_STATS["quote_batches"] += 1
        except Exception as exc:
            print(f"Warning: quote batch {offset // QUOTE_BATCH_SIZE + 1} failed: {exc}")
        if offset + QUOTE_BATCH_SIZE < len(keys):
            time.sleep(QUOTE_BATCH_DELAY_SECONDS)
    return quotes


def quote_is_from_today(quote, current_time):
    value = quote.get("last_trade_time") or quote.get("timestamp")
    if not value:
        return False
    try:
        return parse_datetime(value).date() == current_time.date()
    except Exception:
        return False


def fetch_today_1m_data(kite, token, symbol, current_time):
    """Incrementally refresh today's 1-minute cache; repeated scans fetch only the tail."""
    if token in INTRADAY_MINUTE_MEMORY:
        cache = INTRADAY_MINUTE_MEMORY[token]
    else:
        cache = load_minute_cache(token, current_time.date())

    session_start = datetime.combine(current_time.date(), dt_time(9, 15))
    if cache:
        latest = max(cache)
        fetch_start = max(session_start, latest - timedelta(minutes=2))
    else:
        fetch_start = session_start

    try:
        data = kite.historical_data(
            instrument_token=token,
            from_date=fetch_start,
            to_date=current_time,
            interval="minute",
            continuous=False,
            oi=False
        )
        API_STATS["historical_1m"] += 1
        for item in data:
            stamp = parse_datetime(item["date"])
            cache[stamp] = {
                "date": stamp,
                "open": safe_float(item.get("open")),
                "high": safe_float(item.get("high")),
                "low": safe_float(item.get("low")),
                "close": safe_float(item.get("close")),
                "volume": safe_float(item.get("volume"))
            }
        save_minute_cache(token, current_time.date(), cache)
        time.sleep(HISTORICAL_REQUEST_DELAY_SECONDS)
    except Exception as exc:
        if not cache:
            raise RuntimeError(f"{symbol}: 1-minute data error: {exc}")
        print(f"  Warning: {symbol} 1-minute refresh failed; using cached intraday data.")

    INTRADAY_MINUTE_MEMORY[token] = cache
    return sorted(cache.values(), key=lambda x: x["date"])


def build_today_15m_from_minutes(minute_data, current_time, quote=None):
    """Aggregate today's 1-minute bars into 15-minute bars, including the forming bucket."""
    session_start = datetime.combine(current_time.date(), dt_time(9, 15))
    session_end = datetime.combine(current_time.date(), dt_time(15, 30))
    current_bucket_start = None
    if is_regular_market_window(current_time):
        elapsed = int((current_time - session_start).total_seconds() // 60)
        current_bucket_start = session_start + timedelta(minutes=(elapsed // 15) * 15)

    buckets = {}
    for candle in minute_data:
        stamp = candle["date"]
        if stamp.date() != current_time.date() or not (session_start <= stamp < session_end):
            continue
        if stamp > current_time:
            continue
        elapsed = int((stamp - session_start).total_seconds() // 60)
        bucket_start = session_start + timedelta(minutes=(elapsed // 15) * 15)
        buckets.setdefault(bucket_start, []).append(candle)

    result = []
    quote = quote or {}
    last_price = safe_float(quote.get("last_price"))

    for bucket_start, group in sorted(buckets.items()):
        group.sort(key=lambda x: x["date"])
        is_current_bucket = bucket_start == current_bucket_start
        high = max(c["high"] for c in group)
        low = min(c["low"] for c in group)
        close = group[-1]["close"]
        volume = sum(c["volume"] for c in group)

        if is_current_bucket:
            if last_price > 0:
                high = max(high, last_price)
                low = min(low, last_price)
                close = last_price
            day_volume = safe_float(quote.get("volume"))
            if day_volume > 0:
                earlier_volume = sum(
                    c["volume"] for c in minute_data
                    if c["date"].date() == current_time.date() and c["date"] < bucket_start
                )
                volume = max(0.0, day_volume - earlier_volume)

        result.append({
            "date": bucket_start,
            "open": group[0]["open"],
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
            "is_live": is_current_bucket
        })

    # If the current 15-minute interval has not produced a minute bar yet,
    # use the quote as a provisional one-price candle.
    if current_bucket_start is not None and last_price > 0 and current_bucket_start not in buckets:
        result.append({
            "date": current_bucket_start,
            "open": last_price,
            "high": last_price,
            "low": last_price,
            "close": last_price,
            "volume": 0.0,
            "is_live": True
        })

    return result


def fetch_15m_history(kite, token, symbol, days, current_time=None):
    """Load cached prior-session 15m data and refresh only when coverage/day requires it."""
    current_time = to_naive_ist(current_time or now_ist())
    live_window = LIVE_MODE and is_regular_market_window(current_time)
    target_mode = "intraday" if live_window else "postmarket"
    desired_start = current_time - timedelta(days=days)
    cache = load_cached_candles(token)
    metadata = load_cache_metadata(token)

    # During market hours today's bars are rebuilt from 1-minute data.
    # Therefore the 15-minute historical request stops before today's session.
    if live_window:
        historical_end = datetime.combine(current_time.date(), dt_time(9, 15)) - timedelta(seconds=1)
    else:
        historical_end = current_time

    oldest = min(cache) if cache else None
    latest = max(cache) if cache else None
    needs_coverage = (not cache) or (oldest > desired_start + timedelta(days=1))
    refreshed_today = metadata.get("refresh_date") == current_time.date().isoformat()
    mode_needs_refresh = metadata.get("mode") != target_mode
    should_refresh = needs_coverage or not refreshed_today or mode_needs_refresh

    if should_refresh and historical_end >= desired_start:
        if needs_coverage:
            fetch_start = desired_start
        elif latest:
            fetch_start = max(desired_start, latest - timedelta(days=1))
        else:
            fetch_start = desired_start

        try:
            # Kite limits a single historical-data request to 200 days.
            # Split longer lookbacks (e.g. the 300-day weekly Stage 2 window)
            # into safe, non-overlapping chunks and merge by candle timestamp.
            chunk_start = fetch_start
            fetched_any = False
            while chunk_start <= historical_end:
                chunk_end = min(chunk_start + timedelta(days=199), historical_end)
                data = kite.historical_data(
                    instrument_token=token,
                    from_date=chunk_start,
                    to_date=chunk_end,
                    interval="15minute",
                    continuous=False,
                    oi=False
                )
                API_STATS["historical_15m"] += 1
                fetched_any = True
                for item in data:
                    stamp = parse_datetime(item["date"])
                    cache[stamp] = {
                        "date": stamp,
                        "open": safe_float(item.get("open")),
                        "high": safe_float(item.get("high")),
                        "low": safe_float(item.get("low")),
                        "close": safe_float(item.get("close")),
                        "volume": safe_float(item.get("volume"))
                    }
                chunk_start = chunk_end + timedelta(seconds=1)
                if chunk_start <= historical_end:
                    time.sleep(HISTORICAL_REQUEST_DELAY_SECONDS)

            if fetched_any:
                save_cached_candles(token, cache)
                save_cache_metadata(token, current_time.date(), target_mode)
        except Exception as exc:
            if not cache:
                raise RuntimeError(f"{symbol}: Kite 15-minute data error: {exc}")
            print(f"  Warning: {symbol} 15-minute refresh failed; using cache. Details: {exc}")

    # Keep historical bars strictly before today during live mode; today's
    # complete and forming 15-minute bars are derived from 1-minute data.
    result = [
        candle.copy() for stamp, candle in cache.items()
        if stamp >= desired_start and (not live_window or stamp.date() < current_time.date())
    ]
    result.sort(key=lambda x: x["date"])

    if live_window:
        minute_data = fetch_today_1m_data(kite, token, symbol, current_time)
        quote = LIVE_QUOTES.get(f"NSE:{symbol}", {})
        today_bars = build_today_15m_from_minutes(minute_data, current_time, quote)
        result.extend(today_bars)
        result.sort(key=lambda x: x["date"])

    return result


# ============================================================
# TIMEFRAME CONSTRUCTION
# ============================================================

def aggregate_group(candles, label):

    ordered = sorted(
        candles,
        key=lambda x: x["date"]
    )

    return {
        "date": ordered[0]["date"],
        "label": label,
        "open": ordered[0]["open"],
        "high": max(c["high"] for c in ordered),
        "low": min(c["low"] for c in ordered),
        "close": ordered[-1]["close"],
        "volume": sum(c["volume"] for c in ordered),
        "source_count": len(ordered),
        "is_live": any(c.get("is_live", False) for c in ordered)
    }


def completed_15m_candles(
    candles,
    current_time=None
):

    current_time = (
        current_time
        or now_ist().replace(tzinfo=None)
    )

    # Keep all candles whose start time is not later than the scan time.
    # During market hours the current 15-minute bar is built from 1-minute data.
    return [
        candle for candle in candles
        if candle["date"] <= current_time
    ]


def build_intraday_timeframe(
    candles,
    timeframe,
    current_time=None
):

    current_time = (
        current_time
        or now_ist().replace(tzinfo=None)
    )

    group_size = INTRADAY_GROUP_SIZE[timeframe]

    base = completed_15m_candles(
        candles,
        current_time
    )

    buckets = {}

    for candle in base:

        stamp = candle["date"]
        session_start = datetime.combine(
            stamp.date(), dt_time(9, 15)
        )
        minutes_from_open = int(
            (stamp - session_start).total_seconds() // 60
        )

        if minutes_from_open < 0 or stamp.time() >= dt_time(15, 30):
            continue

        bucket_number = minutes_from_open // (15 * group_size)
        key = (stamp.date(), bucket_number)
        buckets.setdefault(key, []).append(candle)

    result = []

    for (session_date, bucket_number), group in sorted(buckets.items()):

        group = sorted(group, key=lambda x: x["date"])
        expected_start = (
            datetime.combine(session_date, dt_time(9, 15))
            + timedelta(minutes=bucket_number * 15 * group_size)
        )

        # A normal bucket has group_size 15-minute bars. The final
        # bucket of a trading session may be shorter, and today's
        # currently forming bucket is intentionally partial.
        expected_times = [
            expected_start + timedelta(minutes=15 * i)
            for i in range(group_size)
            if (expected_start + timedelta(minutes=15 * i)).time() < dt_time(15, 30)
        ]

        if not expected_times:
            continue

        if session_date == current_time.date() and current_time.time() < dt_time(15, 30):
            expected_times = [stamp for stamp in expected_times if stamp <= current_time]

        actual_times = [c["date"] for c in group]

        # Require every 15-minute slot that should have started by now.
        if actual_times != expected_times:
            continue

        result.append(aggregate_group(group, timeframe))

    return result


def build_daily_timeframe(
    candles,
    current_time=None
):

    current_time = (
        current_time
        or now_ist().replace(tzinfo=None)
    )

    groups = {}

    for candle in completed_15m_candles(
        candles,
        current_time
    ):

        groups.setdefault(
            candle["date"].date(),
            []
        ).append(candle)

    result = []

    for session_date, group in sorted(groups.items()):

        # Include today's developing daily candle during market hours.
        if group:
            result.append(
                aggregate_group(group, "1D")
            )

    return result


def build_weekly_timeframe(
    candles,
    current_time=None
):

    current_time = (
        current_time
        or now_ist().replace(tzinfo=None)
    )

    groups = {}

    for candle in completed_15m_candles(
        candles,
        current_time
    ):

        iso = candle["date"].date().isocalendar()

        key = (iso.year, iso.week)

        groups.setdefault(key, []).append(candle)

    result = []

    for (year, week), group in sorted(groups.items()):

        # Include the current week's developing candle.
        if group:
            result.append(
                aggregate_group(group, "1W")
            )

    return result


def build_timeframe(
    candles,
    timeframe,
    current_time=None
):

    if timeframe in INTRADAY_GROUP_SIZE:

        return build_intraday_timeframe(
            candles,
            timeframe,
            current_time
        )

    if timeframe == "1D":

        return build_daily_timeframe(
            candles,
            current_time
        )

    if timeframe == "1W":

        return build_weekly_timeframe(
            candles,
            current_time
        )

    raise ValueError(
        f"Unsupported timeframe: {timeframe}"
    )


def get_candle_status(candle, timeframe, current_time, live_mode):
    if live_mode and candle.get("is_live"):
        return "LIVE / FORMING"
    if timeframe == "1W":
        candle_week = candle["date"].date().isocalendar()[:2]
        current_week = current_time.date().isocalendar()[:2]
        week_still_forming = (
            current_time.weekday() < 4
            or (current_time.weekday() == 4 and current_time.time() < dt_time(15, 30))
        )
        if candle_week == current_week and week_still_forming:
            return "WEEK IN PROGRESS"
    return "CONFIRMED"


# ============================================================
# CANDLE ANALYSIS
# ============================================================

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


# ============================================================
# RSI AND EMA
# ============================================================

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



def get_confirmed_timeframe_swings(candles):
    """Confirmed swing pivots requiring two bars on each side."""
    swing_highs, swing_lows = [], []
    for i in range(2, len(candles) - 2):
        current = candles[i]
        left = candles[i - 2:i]
        right = candles[i + 1:i + 3]
        if (current["high"] > max(x["high"] for x in left)
                and current["high"] >= max(x["high"] for x in right)):
            swing_highs.append(current["high"])
        if (current["low"] < min(x["low"] for x in left)
                and current["low"] <= min(x["low"] for x in right)):
            swing_lows.append(current["low"])
    return swing_highs, swing_lows


def strict_timeframe_uptrend(candles, signal_date, timeframe):
    """Backtest's strict uptrend, calculated only on the selected timeframe.

    Conditions are identical to the backtest: EMA20 > EMA50, signal close >
    EMA50, EMA50 above its value 20 selected-timeframe bars earlier, and the
    latest confirmed swing high/low are not both declining. Requires 80 bars.
    """
    signal_day = signal_date.date() if isinstance(signal_date, datetime) else signal_date
    history = [c for c in candles
               if (c["date"].date() if isinstance(c["date"], datetime) else c["date"]) <= signal_day]
    prefix = timeframe.lower().replace(' ', '_')
    result = {
        "trend_timeframe": timeframe,
        "trend_bars": len(history),
        "trend_close": None,
        "trend_ema20": None,
        "trend_ema50": None,
        "trend_ema50_20_bars_ago": None,
        "trend_latest_swing_high": None,
        "trend_previous_swing_high": None,
        "trend_latest_swing_low": None,
        "trend_previous_swing_low": None,
        "trend_ema_condition": False,
        "trend_close_condition": False,
        "trend_ema50_rising": False,
        "trend_swing_condition": False,
        "strict_uptrend": False,
    }
    if len(history) < 80:
        return False, result

    closes = [float(c["close"]) for c in history]
    ema20_value = ema(closes, 20)
    ema50_value = ema(closes, 50)
    ema50_20_ago = ema(closes[:-20], 50)
    ema_condition = ema20_value is not None and ema50_value is not None and ema20_value > ema50_value
    close_condition = ema50_value is not None and closes[-1] > ema50_value
    ema50_rising = ema50_value is not None and ema50_20_ago is not None and ema50_value > ema50_20_ago

    swing_highs, swing_lows = get_confirmed_timeframe_swings(history)
    swing_condition = False
    if len(swing_highs) >= 2 and len(swing_lows) >= 2:
        previous_high, latest_high = swing_highs[-2], swing_highs[-1]
        previous_low, latest_low = swing_lows[-2], swing_lows[-1]
        swing_condition = not (latest_high < previous_high and latest_low < previous_low)
        result.update({
            "trend_latest_swing_high": latest_high,
            "trend_previous_swing_high": previous_high,
            "trend_latest_swing_low": latest_low,
            "trend_previous_swing_low": previous_low,
        })

    result.update({
        "trend_close": closes[-1],
        "trend_ema20": ema20_value,
        "trend_ema50": ema50_value,
        "trend_ema50_20_bars_ago": ema50_20_ago,
        "trend_ema_condition": ema_condition,
        "trend_close_condition": close_condition,
        "trend_ema50_rising": ema50_rising,
        "trend_swing_condition": swing_condition,
    })
    result["strict_uptrend"] = ema_condition and close_condition and ema50_rising and swing_condition
    return result["strict_uptrend"], result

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


# ============================================================
# STAGE 1: QUICK LONG-WICK SCREENING
# ============================================================

def is_valid_confirmation(signal_candle, confirmation_candle):
    """Immediate next candle: low below signal body bottom, above signal low.

    Candle colour is irrelevant. The confirmation candle may still be forming;
    its current live low is used as-is.
    """
    body_bottom = min(signal_candle["open"], signal_candle["close"])
    confirmation_low = confirmation_candle["low"]
    return (
        confirmation_low < body_bottom
        and confirmation_low > signal_candle["low"]
    )


def stage1_candidate(candles):
    """Evaluate the penultimate candle as the signal and latest as confirmation."""
    if len(candles) < REQUIRED_PREVIOUS_RED_CANDLES + 2:
        return None

    signal_index = len(candles) - 2
    signal = candles[signal_index]
    confirmation = candles[-1]

    if not is_valid_confirmation(signal, confirmation):
        return None

    metrics = candle_metrics(signal)
    red_count = count_previous_red_candles(candles, signal_index)

    if signal["close"] < MIN_PRICE:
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
        "candidate": signal,
        "confirmation": confirmation,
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


def stage2_analysis(candles, candidate_date, confirmation_candle, timeframe, current_time, live_mode):

    matching = [i for i, candle in enumerate(candles) if candle["date"] == candidate_date]
    if not matching:
        return None

    candidate_index = matching[-1]
    candidate = candles[candidate_index]
    history = candles[:candidate_index + 1]
    prior = candles[:candidate_index]

    # Mandatory strict uptrend on the SAME timeframe selected for this scan.
    uptrend_pass, trend_metrics = strict_timeframe_uptrend(
        candles, candidate_date, timeframe
    )
    if not uptrend_pass:
        return None

    if len(history) < 80:
        return None

    # The live confirmation can change while Stage 1/Stage 2 are running.
    # Revalidate against the freshest Stage 2 data before reporting a match.
    if not is_valid_confirmation(candidate, confirmation_candle):
        return None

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

    # Provisional trade levels use the latest confirmation close as a reference.
    # The backtest's actual entry is the NEXT candle open, so these levels must
    # be recalculated when that opening price is known.
    reference_entry = float(confirmation_candle["close"])
    strategy_stop = float(candidate["low"])
    reference_risk = reference_entry - strategy_stop
    reference_risk_percent = (
        (reference_risk / reference_entry) * 100
        if reference_entry > strategy_stop and reference_entry > 0 else None
    )
    max_entry_for_5pct = strategy_stop / 0.95 if strategy_stop > 0 else None
    target_2r_reference = reference_entry + (2.0 * reference_risk) if reference_risk > 0 else None
    target_3r_reference = reference_entry + (3.0 * reference_risk) if reference_risk > 0 else None
    atr_trailing_distance = 2.0 * atr14 if atr14 is not None else None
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
        "candle_status": "CONFIRMED SIGNAL CANDLE",
        "confirmation_date": confirmation_candle["date"],
        "confirmation_candle_status": get_candle_status(
            confirmation_candle, timeframe, current_time, live_mode
        ),
        "confirmation_open": confirmation_candle["open"],
        "confirmation_high": confirmation_candle["high"],
        "confirmation_low": confirmation_candle["low"],
        "confirmation_close": confirmation_candle["close"],
        "confirmation_body_bottom": min(candidate["open"], candidate["close"]),
        "confirmation_rule_passed": is_valid_confirmation(candidate, confirmation_candle),
        "entry_timing": "NEXT SELECTED-TIMEFRAME CANDLE OPEN",
        "strategy_initial_stop_loss": candidate["low"],
        "reference_entry_price_confirmation_close": reference_entry,
        "reference_initial_risk_percent": reference_risk_percent,
        "max_entry_price_for_5pct_risk": max_entry_for_5pct,
        "five_percent_risk_cap_eligible_at_reference": (
            reference_risk_percent is not None and reference_risk_percent <= 5.0
        ),
        "indicative_target_2R": target_2r_reference,
        "indicative_target_3R": target_3r_reference,
        "atr_trailing_distance_2x": atr_trailing_distance,
        **trend_metrics,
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


# ============================================================
# USER TIMEFRAME SELECTION
# ============================================================

def choose_timeframe():

    print("\nSELECT SCANNER TIMEFRAME")
    print("-" * 40)

    for key, (timeframe, label) in TIMEFRAME_OPTIONS.items():

        print(
            f"{key}. {label} ({timeframe})"
        )

    while True:

        choice = input(
            "\nEnter option (1-9): "
        ).strip()

        if choice in TIMEFRAME_OPTIONS:

            return TIMEFRAME_OPTIONS[choice][0]

        print("Invalid selection. Enter 1-9.")


# ============================================================
# SAVE RESULTS
# ============================================================

def write_results(rows, timeframe):

    # Generate filename using timeframe and timestamp
    timestamp = now_ist().strftime("%Y%m%d_%H%M%S")

    filename = (
        f"{RESULTS_FILE_PREFIX}_{timeframe}_{timestamp}.csv"
    )

    results_file = BASE_DIR / filename

    fieldnames = [
        "symbol",
        "timeframe",
        "date",
        "candle_status",
        "confirmation_date",
        "confirmation_candle_status",
        "confirmation_open",
        "confirmation_high",
        "confirmation_low",
        "confirmation_close",
        "confirmation_body_bottom",
        "confirmation_rule_passed",
        "entry_timing",
        "strategy_initial_stop_loss",
        "reference_entry_price_confirmation_close",
        "reference_initial_risk_percent",
        "max_entry_price_for_5pct_risk",
        "five_percent_risk_cap_eligible_at_reference",
        "indicative_target_2R",
        "indicative_target_3R",
        "atr_trailing_distance_2x",
        "trend_timeframe",
        "trend_bars",
        "trend_close",
        "trend_ema20",
        "trend_ema50",
        "trend_ema50_20_bars_ago",
        "trend_latest_swing_high",
        "trend_previous_swing_high",
        "trend_latest_swing_low",
        "trend_previous_swing_low",
        "trend_ema_condition",
        "trend_close_condition",
        "trend_ema50_rising",
        "trend_swing_condition",
        "strict_uptrend",
        "close",
        "low",
        "red_candles",
        "wick_percent",
        "wick_body_ratio",
        "close_position",
        "volume",
        "average_volume",
        "volume_ratio",
        "rsi",
        "ema20",
        "ema50",
        "above_ema20",
        "ema20_above_ema50",
        "ema20_rising",
        "return_5_candles_percent",
        "return_20_candles_percent",
        "support",
        "support_distance_percent",
        "support_from_ltp_percent",
        "support_mode_frequency",
        "resistance",
        "resistance_room_percent",
        "resistance_mode_frequency",
        "mode_bin_width",
        "support_20c",
        "support_20c_from_ltp_percent",
        "resistance_20c",
        "resistance_20c_room_percent",
        "bullish_rsi_divergence",
        "atr14",
        "suggested_stop",
        "risk_percent",
        "reward_risk_to_resistance",
        "score",
        "reasons",
        "experimental_score",
        "experimental_reasons"
    ]

    with results_file.open(
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=fieldnames
        )

        writer.writeheader()

        for row in rows:

            output = dict(row)

            output["timeframe"] = timeframe

            if isinstance(output.get("date"), datetime):

                output["date"] = output["date"].strftime(
                    "%Y-%m-%d %H:%M"
                )

            writer.writerow({
                key: output.get(key, "")
                for key in fieldnames
            })

    return results_file

# ============================================================
# MAIN SCANNER
# ============================================================

def run_scanner():
    global LIVE_MODE, LIVE_QUOTES, INTRADAY_MINUTE_MEMORY, API_STATS

    total_start = time.perf_counter()
    API_STATS = {"quote_batches": 0, "historical_15m": 0, "historical_1m": 0}
    LIVE_QUOTES = {}
    INTRADAY_MINUTE_MEMORY = {}

    timeframe = choose_timeframe()
    kite = connect_kite()
    target_symbols = load_nifty500_symbols()
    instruments = load_nse_instruments(target_symbols)
    if not instruments:
        raise RuntimeError("No matching NIFTY 500 instruments found.")

    symbols = sorted(instruments.items())
    scan_time = now_ist().replace(tzinfo=None)
    LIVE_MODE = is_regular_market_window(scan_time)

    # Batch quote request: outside market hours we make no quote calls.
    if LIVE_MODE:
        quote_start = time.perf_counter()
        LIVE_QUOTES = fetch_live_quotes(kite, symbols)
        # On holidays or inactive sessions, stale quotes should not trigger
        # per-stock 1-minute downloads or be represented as live candles.
        has_today_quote = any(
            quote_is_from_today(q, scan_time) for q in LIVE_QUOTES.values()
        )
        LIVE_MODE = has_today_quote
        print(f"Quote batches completed in {time.perf_counter() - quote_start:.1f}s.")
        if not LIVE_MODE:
            print("No current-session quotes detected; switching to completed historical data mode.")
            LIVE_QUOTES = {}

    mode_label = "LIVE / FORMING (1-minute intraday data)" if LIVE_MODE else "POST-MARKET / HISTORICAL (completed 15-minute data)"

    print("\n" + "=" * 70)
    print(f"SCANNER MODE: {mode_label}")
    print(f"TIMEFRAME: {timeframe}")
    print(f"STOCKS TO SCAN: {len(symbols)}")
    print("=" * 70)

    # --------------------------------------------------------
    # STAGE 1
    # --------------------------------------------------------
    stage1_start = time.perf_counter()
    stage1_matches = []
    stage1_days = STAGE1_DAYS[timeframe]

    print("\nSTAGE 1: QUICK SCREENING")
    for count, (symbol, token) in enumerate(symbols, start=1):
        print(f"[Stage 1: {count}/{len(symbols)}] {symbol}", end="")
        try:
            raw = fetch_15m_history(kite, token, symbol, stage1_days, scan_time)
            candles = build_timeframe(raw, timeframe, scan_time)
            match = stage1_candidate(candles)
            if match:
                item = {
                    "symbol": symbol,
                    "token": token,
                    "candidate_date": match["candidate"]["date"],
                    "confirmation": match["confirmation"],
                    "confirmation_date": match["confirmation"]["date"],
                    "candle_status": "CONFIRMED SIGNAL CANDLE",
                    "confirmation_status": get_candle_status(match["confirmation"], timeframe, scan_time, LIVE_MODE),
                    "candidate_close": match["candidate"]["close"],
                    "candidate_low": match["candidate"]["low"],
                    "red_count": match["red_count"],
                    "wick_percent": match["metrics"]["wick_percent"]
                }
                stage1_matches.append(item)
                print(f"  MATCH | Confirmation: {item['confirmation_status']} | Wick: {item['wick_percent']:.1f}% | Red candles: {item['red_count']}")
            else:
                print("  - No match")
        except Exception as exc:
            print(f"  - ERROR: {exc}")

    stage1_elapsed = time.perf_counter() - stage1_start
    print(f"\nSTAGE 1 COMPLETE: {len(stage1_matches)} shortlisted / {len(symbols)} stocks in {stage1_elapsed:.1f}s")

    if not stage1_matches:
        results_file = write_results([], timeframe)
        print(f"No stocks matched. Results saved to {results_file}")
        print_execution_summary(total_start, stage1_elapsed, 0.0)
        return

    # --------------------------------------------------------
    # STAGE 2
    # --------------------------------------------------------
    stage2_start = time.perf_counter()
    final_results = []
    print("\nSTAGE 2: DETAILED ANALYSIS")
    print(f"Shortlisted stocks: {len(stage1_matches)}")

    for count, item in enumerate(stage1_matches, start=1):
        symbol = item["symbol"]
        token = item["token"]
        print(f"[Stage 2: {count}/{len(stage1_matches)}] {symbol}", end="")
        try:
            stage2_days = STAGE2_HISTORY_DAYS_BY_TIMEFRAME.get(timeframe, STAGE2_HISTORY_DAYS)
            raw = fetch_15m_history(kite, token, symbol, stage2_days, scan_time)
            candles = build_timeframe(raw, timeframe, scan_time)
            confirmation_matches = [c for c in candles if c["date"] == item["confirmation_date"]]
            if not confirmation_matches:
                print(
                    f"  - Confirmation candle unavailable in Stage 2 history "
                    f"(Stage 2 bars={len(candles)}, expected date={item['confirmation_date']})"
                )
                continue

            candidate_matches = [i for i, c in enumerate(candles) if c["date"] == item["candidate_date"]]
            if not candidate_matches:
                print(
                    f"  - Signal candle unavailable in Stage 2 history "
                    f"(Stage 2 bars={len(candles)}, expected date={item['candidate_date']})"
                )
                continue

            candidate_index = candidate_matches[-1]
            candidate_candle = candles[candidate_index]
            history_count = candidate_index + 1
            uptrend_pass, trend_debug = strict_timeframe_uptrend(
                candles, item["candidate_date"], timeframe
            )
            confirmation_candle = confirmation_matches[-1]
            confirmation_pass = is_valid_confirmation(candidate_candle, confirmation_candle)
            red_count_stage2 = count_previous_red_candles(candles, candidate_index)

            analysis = stage2_analysis(
                candles, item["candidate_date"], confirmation_candle,
                timeframe, scan_time, LIVE_MODE
            )
            if analysis is None:
                if history_count < 80:
                    print(
                        f"  - Insufficient {timeframe} history: {history_count}/80 bars "
                        f"available before/including signal candle; Stage 2 total={len(candles)}"
                    )
                elif not uptrend_pass:
                    failed = []
                    if not trend_debug.get("trend_ema_condition"):
                        failed.append("EMA20 <= EMA50")
                    if not trend_debug.get("trend_close_condition"):
                        failed.append("signal close <= EMA50")
                    if not trend_debug.get("trend_ema50_rising"):
                        failed.append("EMA50 not rising vs 20 bars earlier")
                    if not trend_debug.get("trend_swing_condition"):
                        failed.append("confirmed swing structure failed/insufficient pivots")
                    print(
                        f"  - Strict {timeframe} uptrend FAILED: {', '.join(failed)} "
                        f"(trend bars={trend_debug.get('trend_bars')})"
                    )
                elif not confirmation_pass:
                    body_bottom = min(candidate_candle["open"], candidate_candle["close"])
                    print(
                        f"  - Live confirmation condition no longer holds: "
                        f"confirmation low={confirmation_candle['low']:.2f}, "
                        f"signal body bottom={body_bottom:.2f}, "
                        f"signal low={candidate_candle['low']:.2f}"
                    )
                elif red_count_stage2 < REQUIRED_PREVIOUS_RED_CANDLES:
                    print(
                        f"  - Previous-red-candle filter failed in Stage 2: "
                        f"{red_count_stage2}/{REQUIRED_PREVIOUS_RED_CANDLES}"
                    )
                else:
                    print("  - Stage 2 rejected candidate; inspect the preceding diagnostics and data values")
            else:
                result = {"symbol": symbol, **analysis}
                final_results.append(result)
                print(f"  EXPERIMENTAL: {analysis['experimental_score']}/100 | Legacy: {analysis['score']}/110 | Confirmation: {analysis['confirmation_candle_status']} | Strict {timeframe} uptrend: PASS")
        except Exception as exc:
            print(f"  - ERROR: {exc}")

    stage2_elapsed = time.perf_counter() - stage2_start
    final_results.sort(
        key=lambda row: (row.get("experimental_score", 0), row.get("wick_percent", 0), row.get("red_candles", 0)),
        reverse=True
    )
    results_file = write_results(final_results, timeframe)

    print("\n" + "=" * 70)
    print("SCAN COMPLETE")
    print("=" * 70)
    print(f"Timeframe: {timeframe}")
    print(f"Mode: {mode_label}")
    print(f"Stage 1 matches: {len(stage1_matches)}")
    print(f"Stage 2 analysed: {len(final_results)}")
    print(f"Results file: {results_file}")
    print(f"Cache folder: {CACHE_DIR}")

    if final_results:
        print("\nTOP RESULTS (RANKED BY EXPERIMENTAL SCORE)")
        print("-" * 70)
        for row in final_results[:20]:
            rsi_value = f"{row['rsi']:.1f}" if row["rsi"] is not None else "N/A"
            support_value = (
                f"{row['support_from_ltp_percent']:.2f}% (x{row.get('support_mode_frequency', 0)})"
                if row.get("support_from_ltp_percent") is not None else "N/A"
            )
            resistance_value = (
                f"{row['resistance_room_percent']:.2f}% (x{row.get('resistance_mode_frequency', 0)})"
                if row.get("resistance_room_percent") is not None else "N/A"
            )
            rr_value = (
                f"1:{row['reward_risk_to_resistance']:.2f}"
                if row.get("reward_risk_to_resistance") is not None else "N/A"
            )
            print(
                f"{row['symbol']:15s} Experimental: {row['experimental_score']:3d}/100"
                f" | Legacy: {row['score']:3d}/110"
                f" | Wick: {row['wick_percent']:5.1f}%"
                f" | RSI: {rsi_value}"
                f" | Support: {support_value}"
                f" | Resistance: {resistance_value}"
                f" | R:R: {rr_value}"
            )
    else:
        print("No shortlisted stocks passed detailed analysis.")

    print_execution_summary(total_start, stage1_elapsed, stage2_elapsed)


def print_execution_summary(total_start, stage1_elapsed, stage2_elapsed):
    total_elapsed = time.perf_counter() - total_start
    print("\nEXECUTION SUMMARY")
    print("-" * 50)
    print(f"Stage 1 time: {stage1_elapsed:.1f}s")
    print(f"Stage 2 time: {stage2_elapsed:.1f}s")
    print(f"Total elapsed: {total_elapsed:.1f}s")
    print(f"Quote batches: {API_STATS['quote_batches']}")
    print(f"15-minute history requests: {API_STATS['historical_15m']}")
    print(f"1-minute history requests: {API_STATS['historical_1m']}")


# ============================================================
# ENTRY POINT
# ============================================================

def main():

    try:

        run_scanner()

    except KeyboardInterrupt:

        print("\nScanner stopped by user.")

    except Exception as exc:

        print(f"\nSCANNER ERROR: {exc}")

    finally:

        input("\nPress Enter to exit...")


if __name__ == "__main__":

    main()
