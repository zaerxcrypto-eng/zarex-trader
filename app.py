from __future__ import annotations

import math
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple

from risk_engine import (
    calculate_long_position_size, daily_loss_limit_breached,
    find_bracket_exit, is_candle_fresh,
)

import numpy as np
import pandas as pd
import requests
import streamlit as st

try:
    import yfinance as yf
except Exception:
    yf = None

APP_DIR = Path(__file__).resolve().parent


def get_data_dir() -> Path:
    """Return a writable, persistent directory with owner-only permissions where supported."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        data_dir = base / "ZAREX_TRADER"
    elif sys.platform == "darwin":
        data_dir = Path.home() / "Library" / "Application Support" / "ZAREX_TRADER"
    else:
        data_dir = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "zarex_trader"
    data_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            data_dir.chmod(0o700)
        except OSError:
            pass
    return data_dir


DB_PATH = get_data_dir() / "zarex_paper.db"

# Conservative simulation assumptions. These are estimates, not actual venue fees.
PAPER_FEE_RATE = 0.0010       # 0.10% each side
PAPER_SLIPPAGE_RATE = 0.0005  # 0.05% each side
INITIAL_CASH_USD = 10_000.0
MAX_OPEN_POSITIONS = 2
MAX_DAILY_LOSS_FRACTION = 0.02
MAX_TOTAL_ALLOCATION_FRACTION = 0.50
CANDLE_INTERVAL_MINUTES = 15
MAX_CANDLE_AGE_MINUTES = 45

ASSETS = {
    "BTC/USD": {"kind": "crypto", "provider_symbol": "BTC/USD", "label": "Bitcoin", "venue": "Kraken public market data"},
    "ETH/USD": {"kind": "crypto", "provider_symbol": "ETH/USD", "label": "Ethereum", "venue": "Kraken public market data"},
    "XAUUSD": {"kind": "gold", "provider_symbol": "XAUUSD=X", "label": "Gold / USD", "venue": "Yahoo Finance indicative reference"},
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level="DEFERRED")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=FULL")
    if os.name != "nt":
        try:
            Path(DB_PATH).chmod(0o600)
        except OSError:
            pass
    return conn


def init_db() -> None:
    with db_connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""CREATE TABLE IF NOT EXISTS account (
            id INTEGER PRIMARY KEY CHECK (id = 1), cash REAL NOT NULL, created_at TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS positions (
            asset TEXT PRIMARY KEY, qty REAL NOT NULL CHECK(qty > 0), entry_price REAL NOT NULL CHECK(entry_price > 0),
            entry_fee REAL NOT NULL CHECK(entry_fee >= 0), stop_price REAL NOT NULL CHECK(stop_price > 0),
            target_price REAL NOT NULL CHECK(target_price > 0), opened_at TEXT NOT NULL,
            last_checked_candle TEXT NOT NULL DEFAULT ''
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, asset TEXT NOT NULL,
            side TEXT NOT NULL CHECK(side IN ('BUY','SELL')), qty REAL NOT NULL CHECK(qty > 0),
            price REAL NOT NULL CHECK(price > 0), fee REAL NOT NULL CHECK(fee >= 0),
            reason TEXT NOT NULL, realized_pnl REAL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS daily_risk (
            day_utc TEXT PRIMARY KEY, start_equity REAL NOT NULL CHECK(start_equity > 0),
            created_at TEXT NOT NULL
        )""")
        # Forward-compatible migration for databases created by earlier builds.
        position_columns = {row["name"] for row in conn.execute("PRAGMA table_info(positions)")}
        if "last_checked_candle" not in position_columns:
            conn.execute("ALTER TABLE positions ADD COLUMN last_checked_candle TEXT NOT NULL DEFAULT ''")
        conn.execute("INSERT OR IGNORE INTO account(id, cash, created_at) VALUES(1, ?, ?)",
                     (INITIAL_CASH_USD, utc_now()))


def reset_paper_account() -> None:
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM positions")
        conn.execute("DELETE FROM trades")
        conn.execute("DELETE FROM daily_risk")
        conn.execute("UPDATE account SET cash = ?, created_at = ? WHERE id = 1",
                     (INITIAL_CASH_USD, utc_now()))


def get_account() -> Tuple[float, Dict[str, sqlite3.Row], pd.DataFrame]:
    with db_connect() as conn:
        account = conn.execute("SELECT cash FROM account WHERE id=1").fetchone()
        positions = {r["asset"]: r for r in conn.execute("SELECT * FROM positions").fetchall()}
        trades = pd.read_sql_query("SELECT * FROM trades ORDER BY id DESC LIMIT 200", conn)
    return float(account["cash"]), positions, trades


def get_crypto_data(symbol: str, limit: int = 240) -> pd.DataFrame:
    """Fetch public 15-minute OHLC candles from Kraken without a third-party exchange SDK."""
    pair = {"BTC/USD": "XBTUSD", "ETH/USD": "ETHUSD"}.get(symbol)
    if pair is None:
        raise ValueError(f"نماد پشتیبانی نمی‌شود: {symbol}")
    response = requests.get(
        "https://api.kraken.com/0/public/OHLC",
        params={"pair": pair, "interval": 15},
        timeout=(5, 20),
    )
    response.raise_for_status()
    payload = response.json()
    errors = payload.get("error", [])
    if errors:
        raise RuntimeError("Kraken API: " + "; ".join(str(error) for error in errors))
    result = payload.get("result")
    if not isinstance(result, dict):
        raise RuntimeError("پاسخ Kraken ساختار معتبری ندارد.")
    series_key = next((key for key in result if key != "last"), None)
    rows = result.get(series_key) if series_key else None
    if not isinstance(rows, list) or not rows:
        raise RuntimeError(f"برای {symbol} داده‌ای از Kraken دریافت نشد.")
    df = pd.DataFrame(
        rows,
        columns=["timestamp", "Open", "High", "Low", "Close", "VWAP", "Volume", "Count"],
    )
    df["Date"] = pd.to_datetime(df["timestamp"], unit="s", utc=True).dt.tz_convert(None)
    for column in ["Open", "High", "Low", "Close", "Volume"]:
        df[column] = pd.to_numeric(df[column], errors="coerce")
    return df[["Date", "Open", "High", "Low", "Close", "Volume"]].tail(limit).dropna()


def get_gold_data(period: str = "60d") -> Tuple[pd.DataFrame, str]:
    if yf is None:
        raise RuntimeError("کتابخانهٔ yfinance نصب نیست. دستور نصب requirements.txt را اجرا کنید.")
    last_error = None
    # XAUUSD=X is preferred; GC=F is a futures reference fallback and is labeled accordingly.
    for ticker, label in [("XAUUSD=X", "Yahoo Finance · XAUUSD reference"),
                          ("GC=F", "Yahoo Finance · Gold futures reference (GC=F)")]:
        try:
            raw = yf.download(ticker, period=period, interval="15m", progress=False,
                              auto_adjust=False, threads=False)
            if raw is None or raw.empty:
                continue
            if isinstance(raw.columns, pd.MultiIndex):
                raw.columns = raw.columns.get_level_values(0)
            raw = raw.reset_index()
            date_col = "Datetime" if "Datetime" in raw.columns else "Date"
            if date_col not in raw.columns:
                continue
            raw = raw.rename(columns={date_col: "Date"})
            required = ["Open", "High", "Low", "Close"]
            if not all(c in raw.columns for c in required):
                continue
            if "Volume" not in raw.columns:
                raw["Volume"] = 0.0
            raw["Date"] = pd.to_datetime(raw["Date"], errors="coerce").dt.tz_localize(None)
            raw = raw[["Date", "Open", "High", "Low", "Close", "Volume"]].dropna(subset=required)
            if len(raw) >= 70:
                return raw, label
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"دادهٔ مرجع طلا دریافت نشد. {last_error or ''}")


def sanitize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
    """Validate external OHLCV data and remove incomplete 15-minute candles."""
    required = ["Date", "Open", "High", "Low", "Close", "Volume"]
    if df is None or df.empty or not all(col in df.columns for col in required):
        raise RuntimeError("ساختار دادهٔ بازار معتبر نیست.")
    out = df[required].copy()
    out["Date"] = pd.to_datetime(out["Date"], errors="coerce", utc=True)
    for col in ["Open", "High", "Low", "Close", "Volume"]:
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=required).drop_duplicates(subset=["Date"], keep="last")
    numeric = out[["Open", "High", "Low", "Close", "Volume"]].to_numpy(dtype=float)
    if not np.isfinite(numeric).all():
        raise RuntimeError("دادهٔ بازار شامل مقدار نامعتبر است.")
    valid_ohlc = (
        (out["High"] >= out[["Open", "Close", "Low"]].max(axis=1))
        & (out["Low"] <= out[["Open", "Close", "High"]].min(axis=1))
        & (out["Volume"] >= 0)
        & (out[["Open", "High", "Low", "Close"]] > 0).all(axis=1)
    )
    out = out.loc[valid_ohlc].copy()
    now_utc = pd.Timestamp.now(tz="UTC")
    completed_at = out["Date"] + pd.Timedelta(minutes=CANDLE_INTERVAL_MINUTES)
    out = out.loc[completed_at <= now_utc].copy()
    out["Date"] = out["Date"].dt.tz_convert(None)
    out = out.sort_values("Date").reset_index(drop=True)
    if len(out) < 70:
        raise RuntimeError("پس از اعتبارسنجی، تعداد کندل‌های کامل برای تحلیل کافی نیست.")
    return out


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy().sort_values("Date").reset_index(drop=True)
    close = out["Close"].astype(float)
    high = out["High"].astype(float)
    low = out["Low"].astype(float)

    out["EMA21"] = close.ewm(span=21, adjust=False).mean()
    out["EMA55"] = close.ewm(span=55, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    rs = gain / loss.replace(0, np.nan)
    out["RSI14"] = (100 - (100 / (1 + rs))).fillna(50)

    prev_close = close.shift(1)
    true_range = pd.concat([(high - low), (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    out["ATR14"] = true_range.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    out["MACD_Hist"] = macd - macd.ewm(span=9, adjust=False).mean()
    out = out.replace([np.inf, -np.inf], np.nan).dropna(subset=["EMA21", "EMA55", "ATR14"])
    return out


def analyze(df: pd.DataFrame, asset: str) -> Dict[str, object]:
    row = df.iloc[-1]
    price = float(row["Close"])
    atr = float(row["ATR14"])
    rsi = float(row["RSI14"])
    ema21 = float(row["EMA21"])
    ema55 = float(row["EMA55"])
    macd_hist = float(row["MACD_Hist"])
    atr_pct = atr / price if price else 0.0

    layers = {
        "روند EMA21 بالاتر از EMA55": ema21 > ema55,
        "مومنتوم RSI در محدودهٔ سالم": 50 <= rsi <= 68,
        "تأیید قیمت بالاتر از EMA21": price > ema21,
        "تأیید MACD مثبت": macd_hist > 0,
    }
    max_vol = 0.035 if ASSETS[asset]["kind"] == "crypto" else 0.020
    volatility_ok = 0.0003 <= atr_pct <= max_vol
    score = sum(bool(v) for v in layers.values())

    if not volatility_ok:
        signal = "HOLD"
        reason = "فیلتر نوسان اجازهٔ ورود نمی‌دهد."
    elif score >= 3 and rsi < 70:
        signal = "BUY"
        reason = "حداقل سه لایه از چهار لایه هم‌جهت هستند."
    elif ema21 < ema55 or rsi < 42:
        signal = "EXIT"
        reason = "روند یا مومنتوم تضعیف شده است."
    else:
        signal = "HOLD"
        reason = "تأیید کافی برای ورود یا خروج وجود ندارد."

    return {
        "price": price, "open": float(row["Open"]), "high": float(row["High"]),
        "low": float(row["Low"]), "atr": atr, "atr_pct": atr_pct, "rsi": rsi,
        "ema21": ema21, "ema55": ema55, "macd_hist": macd_hist,
        "layers": layers, "score": score, "volatility_ok": volatility_ok,
        "signal": signal, "reason": reason,
        "confidence": round(score / 4 * 100),
        "candle_time": str(row["Date"]),
    }


def portfolio_equity_snapshot(market_prices: Dict[str, float]) -> Dict[str, object]:
    """Value the paper portfolio; do not establish/update daily baseline on stale marks."""
    cash, positions, _ = get_account()
    equity = cash
    marks_complete = True
    for asset, pos in positions.items():
        mark = market_prices.get(asset)
        if mark is None or not math.isfinite(float(mark)) or float(mark) <= 0:
            marks_complete = False
            mark = float(pos["entry_price"])  # display-only fallback; never use for risk checks
        equity += float(pos["qty"]) * float(mark)

    day = datetime.now(timezone.utc).date().isoformat()
    baseline = None
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT start_equity FROM daily_risk WHERE day_utc=?", (day,)).fetchone()
        if row is not None:
            baseline = float(row["start_equity"])
        elif marks_complete and math.isfinite(equity) and equity > 0:
            baseline = equity
            conn.execute("INSERT INTO daily_risk(day_utc,start_equity,created_at) VALUES(?,?,?)",
                         (day, baseline, utc_now()))

    daily_pnl = equity - baseline if baseline is not None and marks_complete else None
    return {
        "equity": equity, "start_equity": baseline, "daily_pnl": daily_pnl,
        "valuation_complete": marks_complete,
    }


def paper_execute(asset: str, analysis: Dict[str, object], risk_pct: float,
                  max_allocation_pct: float, market_prices: Dict[str, float],
                  market_frame: pd.DataFrame) -> str:
    """Paper-only long/flat engine with fresh-data checks and atomic risk enforcement."""
    if asset not in ASSETS:
        return "دارایی ناشناخته است؛ سفارشی ثبت نشد."
    if not is_candle_fresh(str(analysis.get("candle_time", "")),
                           max_age_minutes=MAX_CANDLE_AGE_MINUTES):
        return f"دادهٔ {asset} تازه نیست؛ برای ایمنی معامله‌ای انجام نشد."

    try:
        price = float(analysis["price"])
        atr = float(analysis["atr"])
        candle_open = float(analysis["open"])
        candle_high = float(analysis["high"])
        candle_low = float(analysis["low"])
        signal = str(analysis["signal"])
        if not all(math.isfinite(v) and v > 0 for v in
                   (price, atr, candle_open, candle_high, candle_low)):
            raise ValueError("قیمت یا ATR معتبر نیست.")
        if candle_high < max(candle_open, price, candle_low) or candle_low > min(candle_open, price, candle_high):
            raise ValueError("OHLC نامعتبر است.")
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return f"ورودی معامله معتبر نیست؛ سفارشی ثبت نشد ({exc})."

    required_frame_columns = {"Date", "Open", "High", "Low", "Close"}
    if market_frame is None or market_frame.empty or not required_frame_columns.issubset(market_frame.columns):
        return f"سری کندل معتبر برای {asset} موجود نیست؛ معامله‌ای انجام نشد."

    conn = db_connect()
    try:
        # Serializes concurrent Streamlit sessions before reading account state.
        conn.execute("BEGIN IMMEDIATE")
        account = conn.execute("SELECT cash FROM account WHERE id=1").fetchone()
        if account is None:
            raise RuntimeError("حساب آزمایشی مقداردهی نشده است.")
        cash = float(account["cash"])
        positions = {r["asset"]: r for r in conn.execute("SELECT * FROM positions").fetchall()}
        position = positions.get(asset)

        # Preserve the pre-trade daily equity reference even when this cycle closes a position.
        all_marks_fresh = all(
            open_asset in market_prices
            and math.isfinite(float(market_prices[open_asset]))
            and float(market_prices[open_asset]) > 0
            for open_asset in positions
        )
        day = datetime.now(timezone.utc).date().isoformat()
        day_row = conn.execute("SELECT start_equity FROM daily_risk WHERE day_utc=?", (day,)).fetchone()
        if day_row is None and all_marks_fresh:
            pretrade_equity = cash + sum(
                float(pos["qty"]) * float(market_prices[open_asset])
                for open_asset, pos in positions.items()
            )
            if math.isfinite(pretrade_equity) and pretrade_equity > 0:
                conn.execute("INSERT INTO daily_risk(day_utc,start_equity,created_at) VALUES(?,?,?)",
                             (day, pretrade_equity, utc_now()))

        exit_reason: Optional[str] = None
        raw_exit = price
        if position:
            last_checked = str(position["last_checked_candle"] or position["opened_at"])
            candles = []
            after_dt = pd.to_datetime(last_checked, utc=True, errors="coerce")
            frame_times = pd.to_datetime(market_frame["Date"], utc=True, errors="coerce")
            if pd.isna(after_dt) or frame_times.isna().any():
                conn.commit()
                return "زمان‌بندی کندل‌ها معتبر نیست؛ مدیریت موقعیت برای ایمنی متوقف شد."
            unseen = market_frame.loc[frame_times > after_dt].sort_values("Date")
            for row in unseen.itertuples(index=False):
                candles.append({
                    "time": str(row.Date), "open": float(row.Open),
                    "high": float(row.High), "low": float(row.Low), "close": float(row.Close),
                })
            try:
                bracket = find_bracket_exit(
                    candles, stop_price=float(position["stop_price"]),
                    target_price=float(position["target_price"]),
                )
            except (TypeError, ValueError, OverflowError) as exc:
                conn.commit()
                return f"کندل‌های پس از ورود معتبر نیستند؛ خروج/ورود جدید متوقف شد ({exc})."

            if bracket:
                if bracket["reason"] == "stop":
                    exit_reason = "حد ضرر آزمایشی (تمام کندل‌های دیده‌نشده)"
                else:
                    exit_reason = "حد سود آزمایشی (تمام کندل‌های دیده‌نشده)"
                raw_exit = float(bracket["price"])
            elif signal == "EXIT":
                exit_reason = "خروج بر اساس سیگنال"
                raw_exit = price
            else:
                # Persist the latest fully processed candle to avoid missing or reprocessing bars.
                latest_time = pd.to_datetime(market_frame["Date"], utc=True).max().isoformat()
                conn.execute("UPDATE positions SET last_checked_candle=? WHERE asset=?",
                             (latest_time, asset))

        if position and exit_reason:
            qty = float(position["qty"])
            fill = raw_exit * (1.0 - PAPER_SLIPPAGE_RATE)
            fee = qty * fill * PAPER_FEE_RATE
            proceeds = qty * fill - fee
            pnl = ((fill - float(position["entry_price"])) * qty
                   - float(position["entry_fee"]) - fee)
            conn.execute("UPDATE account SET cash = cash + ? WHERE id=1", (proceeds,))
            conn.execute("DELETE FROM positions WHERE asset=?", (asset,))
            conn.execute("INSERT INTO trades(ts,asset,side,qty,price,fee,reason,realized_pnl) VALUES(?,?,?,?,?,?,?,?)",
                         (utc_now(), asset, "SELL", qty, fill, fee, exit_reason, pnl))
            conn.commit()
            return f"موقعیت {asset} در حالت آزمایشی بسته شد؛ دلیل: {exit_reason}؛ سود/زیان خالص: ${pnl:,.2f}."

        if signal != "BUY" or position:
            conn.commit()
            return f"برای {asset} سفارشی ثبت نشد؛ وضعیت: {signal}."

        # Require a fresh mark for every currently open position before sizing another trade.
        if any(open_asset not in market_prices for open_asset in positions):
            conn.commit()
            return "قیمت تازهٔ همهٔ موقعیت‌های باز در دسترس نیست؛ ورود جدید متوقف شد."

        equity = cash + sum(float(pos["qty"]) * float(market_prices[open_asset])
                            for open_asset, pos in positions.items())
        day_row = conn.execute("SELECT start_equity FROM daily_risk WHERE day_utc=?", (day,)).fetchone()
        if day_row is None:
            # This occurs only if a mark was unavailable before; we only reach here once all open marks are fresh.
            start_equity = equity
            if not math.isfinite(start_equity) or start_equity <= 0:
                conn.commit()
                return "ارزش حساب برای ایجاد مبنای ریسک معتبر نیست؛ ورود متوقف شد."
            conn.execute("INSERT INTO daily_risk(day_utc,start_equity,created_at) VALUES(?,?,?)",
                         (day, start_equity, utc_now()))
        else:
            start_equity = float(day_row["start_equity"])
        if daily_loss_limit_breached(start_equity, equity, MAX_DAILY_LOSS_FRACTION):
            conn.commit()
            return "ترمز زیان روزانه فعال است (شامل سود/زیان تحقق‌یافته و باز)؛ ورود جدید متوقف شد."

        if len(positions) >= MAX_OPEN_POSITIONS:
            conn.commit()
            return "حداکثر تعداد موقعیت‌های باز آزمایشی پر شده است."

        try:
            sizing = calculate_long_position_size(
                cash=cash, equity=equity, market_price=price, atr=atr,
                risk_pct=float(risk_pct), max_allocation_pct=float(max_allocation_pct),
                fee_rate=PAPER_FEE_RATE, slippage_rate=PAPER_SLIPPAGE_RATE,
            )
        except (ValueError, TypeError, OverflowError) as exc:
            conn.commit()
            return f"کنترل ریسک اجازهٔ ورود نداد: {exc}."

        existing_exposure = sum(float(pos["qty"]) * float(market_prices[open_asset])
                                for open_asset, pos in positions.items())
        remaining_portfolio_cap = equity * MAX_TOTAL_ALLOCATION_FRACTION - existing_exposure
        qty_by_portfolio_cap = max(0.0, remaining_portfolio_cap / sizing["entry_price"])
        qty = min(sizing["quantity"], qty_by_portfolio_cap)
        if not math.isfinite(qty) or qty <= 0:
            conn.commit()
            return "سقف تخصیص کل پرتفوی اجازهٔ ورود جدید نمی‌دهد."
        notional = qty * sizing["entry_price"]
        fee = notional * PAPER_FEE_RATE
        required_cash = notional + fee
        if required_cash > cash + 1e-8:
            conn.commit()
            return "موجودی آزمایشی کافی نیست؛ سفارش ثبت نشد."

        updated = conn.execute("UPDATE account SET cash=cash-? WHERE id=1 AND cash>=?",
                               (required_cash, required_cash)).rowcount
        if updated != 1:
            conn.rollback()
            return "موجودی حساب هم‌زمان تغییر کرد؛ سفارش ثبت نشد، دوباره چرخه را اجرا کنید."
        conn.execute("INSERT INTO positions(asset,qty,entry_price,entry_fee,stop_price,target_price,opened_at,last_checked_candle) VALUES(?,?,?,?,?,?,?,?)",
                     (asset, qty, sizing["entry_price"], fee, sizing["stop_price"],
                      sizing["target_price"], utc_now(), str(analysis["candle_time"])))
        conn.execute("INSERT INTO trades(ts,asset,side,qty,price,fee,reason,realized_pnl) VALUES(?,?,?,?,?,?,?,NULL)",
                     (utc_now(), asset, "BUY", qty, sizing["entry_price"], fee,
                      "ورود آزمایشی؛ اندازه‌گذاری با ریسک و هزینهٔ برآوردی"))
        conn.commit()
        return (f"خرید آزمایشی {asset}: مقدار {qty:.6f} با قیمت حدود "
                f"${sizing['entry_price']:,.4f}؛ زیان برآوردی در حد ضرر با هزینه‌ها: "
                f"${qty * sizing['loss_per_unit']:,.2f}.")
    except sqlite3.IntegrityError:
        conn.rollback()
        return "ثبت معامله به‌دلیل تعارض داده انجام نشد؛ وضعیت حساب را دوباره بررسی کنید."
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def money(value: float) -> str:
    return f"${value:,.2f}"


st.set_page_config(page_title="ZAREX TRADER | آزمایشگاه معاملات ZAREX", page_icon="📈", layout="wide")
init_db()

st.title("ZAREX TRADER")
st.caption("آزمایشگاه تحلیل چندلایه و معاملات شبیه‌سازی‌شدهٔ کریپتو و طلا")

with st.sidebar:
    st.subheader("کنترل ریسک")
    risk_pct = st.slider("ریسک هر معامله از ارزش حساب (%)", 0.1, 1.0, 0.5, 0.1)
    allocation_pct = st.slider("حداکثر تخصیص هر دارایی (%)", 5, 25, 15, 1)
    execute_paper = st.toggle("اجرای شبیه‌سازی هنگام اجرای چرخه", value=False)
    st.caption("با زدن دکمهٔ اجرای چرخه، سیگنال‌ها فقط در حساب آزمایشی بررسی/ثبت می‌شوند؛ پایش ۲۴ساعته و اتصال به حساب واقعی وجود ندارد.")
    confirm_reset = st.checkbox("بازنشانی، تمام تاریخچهٔ حساب آزمایشی را پاک می‌کند.")
    if st.button("بازنشانی حساب آزمایشی", type="secondary", use_container_width=True,
                 disabled=not confirm_reset):
        reset_paper_account()
        st.success("حساب آزمایشی بازنشانی شد.")
        st.rerun()
    st.divider()
    st.caption("بازارها: BTC/USD · ETH/USD · XAUUSD")
    st.caption("تایم‌فریم تحلیل: ۱۵ دقیقه · فقط دادهٔ کندل کامل")

if st.button("دریافت داده، تحلیل و اجرای چرخه", type="primary", use_container_width=True):
    st.session_state["run_cycle"] = True

run_cycle = st.session_state.pop("run_cycle", False)
if "market_cache" not in st.session_state:
    st.session_state["market_cache"] = {}

if run_cycle or not st.session_state["market_cache"]:
    fresh: Dict[str, Dict[str, object]] = {}
    for asset, meta in ASSETS.items():
        try:
            if meta["kind"] == "crypto":
                raw = get_crypto_data(meta["provider_symbol"])
                source = meta["venue"]
            else:
                raw, source = get_gold_data()
            raw = sanitize_ohlcv(raw)
            frame = add_indicators(raw)
            result = analyze(frame, asset)
            fresh[asset] = {"frame": frame, "analysis": result, "source": source, "error": None}
        except Exception as exc:
            old = st.session_state["market_cache"].get(asset)
            fresh[asset] = {"frame": old.get("frame") if old else None,
                            "analysis": old.get("analysis") if old else None,
                            "source": old.get("source") if old else meta["venue"],
                            "error": str(exc)}
    st.session_state["market_cache"] = fresh

cache = st.session_state["market_cache"]
fresh_prices: Dict[str, float] = {}
for asset, item in cache.items():
    analysis = item.get("analysis")
    if (analysis and not item.get("error")
            and is_candle_fresh(str(analysis.get("candle_time", "")),
                                max_age_minutes=MAX_CANDLE_AGE_MINUTES)):
        fresh_prices[asset] = float(analysis["price"])

if run_cycle and execute_paper:
    for asset, item in cache.items():
        if item.get("analysis") and not item.get("error") and asset in fresh_prices:
            st.info(paper_execute(asset, item["analysis"], risk_pct, allocation_pct, fresh_prices, item["frame"]))
        elif item.get("analysis"):
            st.warning(f"{asset}: به‌دلیل خطا یا کهنگی داده، چرخهٔ خودکار برای این دارایی اجرا نشد.")

daily_snapshot = portfolio_equity_snapshot(fresh_prices)

# Portfolio valuation uses only fresh market marks; otherwise it falls back to entry price.
cash, positions, trades = get_account()
market_values = {}
for asset, pos in positions.items():
    mark = fresh_prices.get(asset, float(pos["entry_price"]))
    market_values[asset] = (float(pos["qty"]) * mark, mark)
equity = cash + sum(v[0] for v in market_values.values())
open_pnl = sum((mark - float(positions[a]["entry_price"])) * float(positions[a]["qty"])
               for a, (_, mark) in market_values.items())

m1, m2, m3, m4, m5 = st.columns(5)
m1.metric("ارزش حساب آزمایشی", money(equity))
m2.metric("وجه نقد", money(cash))
m3.metric("سود/زیان باز", money(open_pnl))
m4.metric("موقعیت‌های باز", str(len(positions)))
m5.metric("سود/زیان روزانه", money(daily_snapshot["daily_pnl"]) if daily_snapshot["daily_pnl"] is not None else "نامشخص")
if not daily_snapshot["valuation_complete"]:
    st.warning("برای حداقل یک موقعیت قیمت تازه نداریم؛ ارزش پرتفوی در صفحه با قیمت ورود برآورد شده و سود/زیان روزانه نامشخص است. ورود جدید تا دریافت قیمت تازهٔ همهٔ موقعیت‌ها مسدود می‌ماند.")

st.subheader("نمای بازار و تحلیل چندلایه")
columns = st.columns(3)
for i, (asset, meta) in enumerate(ASSETS.items()):
    item = cache.get(asset, {})
    analysis = item.get("analysis")
    with columns[i]:
        st.markdown(f"#### {meta['label']} · `{asset}`")
        if item.get("error") and analysis is None:
            st.error(f"دریافت داده ناموفق بود: {item['error']}")
            continue
        if analysis is None:
            st.warning("دادهٔ کافی در دسترس نیست.")
            continue
        st.metric("آخرین قیمت مرجع", money(float(analysis["price"])))
        signal = str(analysis["signal"])
        if signal == "BUY":
            st.success("سیگنال تحلیلی: BUY")
        elif signal == "EXIT":
            st.error("سیگنال تحلیلی: EXIT")
        else:
            st.info("سیگنال تحلیلی: HOLD")
        st.progress(int(analysis["confidence"]))
        st.caption(f"توافق لایه‌ها: {analysis['score']}/4 · قدرت تأیید: {analysis['confidence']}٪")
        st.write(f"RSI(14): **{analysis['rsi']:.1f}**")
        st.write(f"ATR(14): **{analysis['atr']:.4f}** ({analysis['atr_pct']*100:.2f}٪ قیمت)")
        st.write(f"منبع داده: {item.get('source', meta['venue'])}")
        st.caption(str(analysis["reason"]))
        with st.expander("جزئیات چهار لایه"):
            for name, passed in analysis["layers"].items():
                st.write(("✅ " if passed else "— ") + name)
            st.write(("✅ " if analysis["volatility_ok"] else "⛔ ") + "فیلتر نوسان")
        if item.get("error"):
            st.warning("آخرین به‌روزرسانی با خطا روبه‌رو شد؛ دادهٔ نمایشی ممکن است از حافظهٔ قبلی باشد.")

st.divider()
left, right = st.columns([1.25, 1])
with left:
    st.subheader("نمودار روند")
    chart_asset = st.selectbox("انتخاب دارایی", list(ASSETS.keys()), format_func=lambda x: ASSETS[x]["label"])
    chart_item = cache.get(chart_asset, {})
    frame = chart_item.get("frame")
    if frame is not None and not frame.empty:
        chart_df = frame.tail(120).set_index("Date")[["Close", "EMA21", "EMA55"]]
        st.line_chart(chart_df, height=330)
    else:
        st.info("برای نمایش نمودار، ابتدا دادهٔ بازار را دریافت کنید.")
with right:
    st.subheader("موقعیت‌های باز")
    if positions:
        rows = []
        for asset, pos in positions.items():
            current = market_values.get(asset, (0.0, float(pos["entry_price"])))[1]
            rows.append({"دارایی": asset, "مقدار": float(pos["qty"]),
                         "ورود": float(pos["entry_price"]), "قیمت مرجع": current,
                         "حد ضرر": float(pos["stop_price"]), "هدف": float(pos["target_price"]),
                         "سود/زیان باز": (current - float(pos["entry_price"])) * float(pos["qty"])})
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
    else:
        st.info("هنوز موقعیت آزمایشی بازی وجود ندارد.")

st.subheader("دفتر معاملات آزمایشی")
if not trades.empty:
    view = trades.copy()
    view["ts"] = pd.to_datetime(view["ts"], errors="coerce", utc=True).dt.strftime("%Y-%m-%d %H:%M UTC")
    view = view.rename(columns={"ts": "زمان", "asset": "دارایی", "side": "سمت", "qty": "مقدار",
                                "price": "قیمت اجرا", "fee": "کارمزد فرضی", "reason": "دلیل",
                                "realized_pnl": "سود/زیان تحقق‌یافته"})
    st.dataframe(view[["زمان", "دارایی", "سمت", "مقدار", "قیمت اجرا", "کارمزد فرضی", "دلیل", "سود/زیان تحقق‌یافته"]],
                 use_container_width=True, hide_index=True)
else:
    st.info("معامله‌ای ثبت نشده است.")

with st.expander("منطق، محدودیت‌ها و ایمنی"):
    st.markdown("""
    **لایه‌های تصمیم‌گیری فعلی:** روند EMA21/EMA55، مومنتوم RSI، جایگاه قیمت نسبت به EMA21 و تأیید MACD؛ سپس فیلتر نوسان ATR.

    **کنترل‌های ریسک شبیه‌سازی:** ریسک هر معامله ۰٫۱ تا ۱٪، سقف تخصیص هر دارایی ۵ تا ۲۵٪، سقف تخصیص کل ۵۰٪، حداکثر دو موقعیت باز، حد ضرر ۲×ATR، هدف ۳×ATR و ترمز ورود روزانه بر مبنای افت ارزش کل حساب از اولین ارزش‌گذاری کامل ثبت‌شده در همان روز UTC (شامل سود/زیان باز و بسته؛ الزاماً از نیمه‌شب شروع نمی‌شود). کارمزد و لغزش فرضی در اندازه‌گذاری ریسک منظور می‌شوند؛ جهش قیمت و شکاف بازار همچنان می‌توانند زیان بیشتری ایجاد کنند.

    **محدودیت‌های مهم:** این موتور فقط موقعیت خرید/خروج (Long/Flat) دارد و فروش استقراضی/Short را پشتیبانی نمی‌کند. تایم‌فریم ۱۵ دقیقه است و فقط کندل‌های کامل و تازه برای اجرای شبیه‌سازی پذیرفته می‌شوند. اجرای چرخه دستی است؛ برنامه در پس‌زمینه ۲۴ساعته بازار را پایش نمی‌کند، بنابراین نباید آن را نگهبان دائمی حدضرر تلقی کرد. دادهٔ طلا از Yahoo Finance فقط مرجع تحلیلی است و قیمت اجرایی کارگزاری نیست؛ دادهٔ بازار ممکن است با تأخیر یا قطعی همراه باشد. این نسخه خبر، تقویم اقتصادی، دفتر سفارش، فاندینگ، آن‌چین یا مدل یادگیری ماشین را تحلیل نمی‌کند. امتیاز لایه‌ها احتمال سود را نشان نمی‌دهد. کارمزد و لغزش قیمت صرفاً فرض شبیه‌سازی هستند.

    **ایمنی:** هیچ کلید API، رمز حساب یا مجوز برداشت در این برنامه دریافت نمی‌شود. پایگاه دادهٔ محلی در سیستم‌عامل‌های شبه‌یونیکس با مجوز محدود ذخیره می‌شود. این نسخه هیچ سفارش واقعی ارسال نمی‌کند. برای اتصال زنده، ابتدا باید کارگزار/صرافی مجاز، نوع محصول، نماد دقیق، شرایط حساب، مجوز API و الزامات قانونی مشخص شود.
    """)

st.caption("ZAREX TRADER · نسخهٔ آزمایشی 0.1 · فقط Paper Trading · بدون تضمین سود")
