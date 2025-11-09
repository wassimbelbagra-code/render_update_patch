#!/usr/bin/env python3
# XAU/USD Signals Bot — Sachs/Morgan enhanced, real-time via Twelve Data
# Spot-style signals. 1 active trade at a time (advisory), no artificial cooldowns.

import math
import os
import time
import json
import threading
from datetime import datetime, timedelta, timezone, date
from typing import List, Optional, Dict, Tuple
import requests

# ========== CONFIG ==========
# Keys (set as env vars or paste here)
TWELVE_API_KEY   = os.getenv("TWELVE_API_KEY",   "00cc655b55244a88ba51c7d05c422f4a")
TELEGRAM_TOKEN   = os.getenv("TELEGRAM_TOKEN",   "7799746677:AAFnA-YB5d1EumsXI7QuZHv2XVTryIpkNJ4")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "-1002553044771")

SYMBOL           = "XAU/USD"
INTERVAL         = "15min"           # 15min is a sweet spot for intraday gold
CANDLES_LIMIT    = 500

ACCOUNT_USD      = 10_000.0
DAILY_TARGET_USD = 100.0             # can exceed
RISK_PCT         = 0.01              # ~1% risk/trade baseline (adjust freely)

ONE_LOT_USD_PER_1USD_MOVE = 100.0    # typical XAUUSD CFD: 1 lot = 100 oz -> $1 move = $100/lot
LOT_CAP          = 1.0               # never suggest more than 1 lot in this bot
LOT_MIN          = 0.1               # minimum suggestion

# Sachs/Morgan math
SEED_SACHS   = 1800.0
SEED_MORGAN  = 2427.0
K_CYCLE      = 2.0
K_INNER      = 0.25
MAX_LEVEL_STEPS = 3000

# Signal thresholds
SCORE_TO_ENTER         = 5              # raise to be stricter, lower to be looser
LEVEL_PROX_THR_ATR     = 0.5            # "near a level" = 0.5 × ATR
STOP_ATR_MULT          = 1.0            # SL distance
TP_ATR_MULT            = 1.2            # base TP distance before snapping to level
CONF_STRONG            = 6              # confidence bump thresholds
CONF_VSTRONG           = 7

# News blackout windows (UTC) — add tuples (start, end) as ISO strings
NEWS_BLACKOUT: List[Tuple[str, str]] = [
    # ("2025-11-10T13:25:00Z","2025-11-10T14:00:00Z"),  # example (CPI)
]

# ========== UTILITIES ==========
def utcnow():
    return datetime.now(timezone.utc)

def is_market_open(now_utc: datetime) -> bool:
    # Gold trades ~24/5. Simple rule: close from Friday 22:00 UTC until Sunday 22:00 UTC.
    wd = now_utc.weekday()  # 0=Mon ... 6=Sun
    hour = now_utc.hour
    if wd == 5:  # Saturday always closed
        return False
    if wd == 4 and hour >= 22:  # Friday 22:00+ closed
        return False
    if wd == 6 and hour < 22:   # Sunday before 22:00 closed
        return False
    return True

def in_blackout(now_utc: datetime) -> bool:
    for start, end in NEWS_BLACKOUT:
        s = datetime.fromisoformat(start.replace("Z","+00:00"))
        e = datetime.fromisoformat(end.replace("Z","+00:00"))
        if s <= now_utc <= e:
            return True
    return False

# ========== DATA ==========
class Candle:
    __slots__ = ("time","open","high","low","close","volume")
    def __init__(self, time: datetime, open: float, high: float, low: float, close: float, volume: float = 0.0):
        self.time=time; self.open=open; self.high=high; self.low=low; self.close=close; self.volume=volume

def fetch_candles(symbol: str, interval: str, limit: int) -> List[Candle]:
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": symbol,
        "interval": interval,
        "outputsize": str(limit),
        "format": "JSON",
        "apikey": TWELVE_API_KEY,
        "timezone": "UTC",
        "order": "ASC"
    }
    r = requests.get(url, params=params, timeout=20)
    r.raise_for_status()
    data = r.json()
    if "values" not in data:
        raise RuntimeError(f"TwelveData error: {data}")
    candles = []
    for row in data["values"]:
        # fields: datetime, open, high, low, close, volume
        raw_dt = row["datetime"]
        if raw_dt.endswith("Z"):
            t = datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
        else:
            t = datetime.fromisoformat(raw_dt).replace(tzinfo=timezone.utc)
        candles.append(
            Candle(
                t,
                float(row["open"]),
                float(row["high"]),
                float(row["low"]),
                float(row["close"]),
                float(row.get("volume", 0.0)),
            )
        )
    candles.sort(key=lambda c: c.time)
    return candles

# ========== INDICATORS ==========
def ema(series: List[float], span: int) -> List[float]:
    k = 2/(span+1)
    out = []
    m = None
    for v in series:
        m = v if m is None else (v - m)*k + m
        out.append(m)
    return out

def rsi(series: List[float], period: int = 14) -> List[float]:
    gains, losses = [], []
    out = []
    prev = None
    ag = al = None
    for v in series:
        if prev is None:
            out.append(50.0)
            prev = v
            continue
        diff = v - prev
        g = max(diff,0.0)
        l = max(-diff,0.0)
        gains.append(g); losses.append(l)
        if len(gains) < period:
            out.append(50.0)
        else:
            if ag is None or al is None:
                ag = sum(gains[-period:]) / period
                al = sum(losses[-period:]) / period
            else:
                ag = (ag*(period-1) + g) / period
                al = (al*(period-1) + l) / period
            rs = (ag / al) if al > 0 else 999.0
            out.append(100 - (100/(1+rs)))
        prev = v
    return out

def atr(candles: List[Candle], period: int = 14) -> List[float]:
    trs = []
    out = []
    prev_close = None
    for c in candles:
        if prev_close is None:
            tr = (c.high - c.low)
        else:
            tr = max(c.high - c.low, abs(c.high - prev_close), abs(c.low - prev_close))
        trs.append(tr)
        if len(trs) < period:
            out.append(sum(trs)/len(trs))
        else:
            out.append(sum(trs[-period:]) / period)
        prev_close = c.close
    return out

# ========== SACHS / MORGAN LEVELS ==========
def next_level(price: float, k: float) -> float:
    return (math.sqrt(price) + k) ** 2

def build_ladder(seed: float, k: float, upto: float, steps_max: int = MAX_LEVEL_STEPS) -> List[float]:
    levels = []
    p = seed
    for _ in range(steps_max):
        p = next_level(p, k)
        levels.append(p)
        if p > upto*1.8:
            break
    return levels

def nearest_level_and_distance(price: float, levels: List[float]) -> Tuple[Optional[float], float]:
    if not levels:
        return None, float("inf")
    # assume levels are increasing
    lo, hi = 0, len(levels)-1
    if price <= levels[0]:  return levels[0], abs(levels[0]-price)
    if price >= levels[-1]: return levels[-1], abs(levels[-1]-price)
    # binary search
    while lo <= hi:
        mid = (lo+hi)//2
        if levels[mid] == price: return levels[mid], 0.0
        if levels[mid] < price:  lo = mid+1
        else:                    hi = mid-1
    # hi < price < lo
    candidates = [levels[hi], levels[lo]]
    best = min(candidates, key=lambda x: abs(x-price))
    return best, abs(best-price)

# ========== SIGNAL ENGINE ==========
def score_bar(close: float, high: float, low: float,
              ema20: float, ema50: float, rsi14: float, atr14: float,
              sachs_levels: List[float], inner_levels: List[float],
              morgan_levels: List[float], morgan_inner: List[float]) -> Tuple[int, Optional[str]]:
    score = 0
    dir_vote = 0
    if atr14 <= 0: return 0, None

    thr = LEVEL_PROX_THR_ATR * atr14

    for lvls in (sachs_levels, inner_levels, morgan_levels, morgan_inner):
        _, d = nearest_level_and_distance(close, lvls)
        if d <= thr:
            score += 1

    # Trend
    if ema20 > ema50:
        score += 1; dir_vote += 1
    elif ema20 < ema50:
        score += 1; dir_vote -= 1

    # Momentum
    if rsi14 >= 55:
        score += 1; dir_vote += 1
    elif rsi14 <= 45:
        score += 1; dir_vote -= 1

    # Rejection candle
    rng = max(high - low, 1e-9)
    pos = (close - low) / rng  # 0..1
    if pos >= 0.8:
        score += 1; dir_vote += 1
    elif pos <= 0.2:
        score += 1; dir_vote -= 1

    direction = "BUY" if dir_vote > 0 else ("SELL" if dir_vote < 0 else None)
    return score, direction

def choose_lots(score: int) -> float:
    # Tied to your style: 0.1–0.5 lots typical, <= 1.0 max.
    if score >= CONF_VSTRONG: return min(0.5, LOT_CAP)
    if score >= CONF_STRONG:  return min(0.3, LOT_CAP)
    if score >= SCORE_TO_ENTER: return max(LOT_MIN, 0.2)
    return LOT_MIN

def snap_tp(entry: float, direction: str, atr14: float,
            inner: List[float], cycles: List[float]) -> List[float]:
    """Return up to 4 TP levels (TP1..TP4)."""
    base_tp = TP_ATR_MULT * atr14
    tps: List[float] = []
    if direction == "BUY":
        candidates = [lvl for lvl in sorted(set(inner+cycles)) if lvl > entry]
        # Pick next few levels, but also ensure the first one is not too far; fall back to ATR if needed.
        for lv in candidates[:6]:
            tps.append(lv)
            if len(tps) >= 4: break
        if not tps:
            tps = [entry + base_tp]
    else:
        candidates = [lvl for lvl in sorted(set(inner+cycles), reverse=True) if lvl < entry]
        for lv in candidates[:6]:
            tps.append(lv)
            if len(tps) >= 4: break
        if not tps:
            tps = [entry - base_tp]
    # Ensure strictly monotonic in direction and unique, round to 2dp
    clean = []
    for x in tps:
        if not clean or (direction=="BUY" and x>clean[-1]) or (direction=="SELL" and x<clean[-1]):
            clean.append(round(x,2))
        if len(clean)>=4: break
    return clean

def build_signal(candles: List[Candle]) -> Optional[Dict]:
    if len(candles) < 60: return None
    closes = [c.close for c in candles]
    highs  = [c.high  for c in candles]
    lows   = [c.low   for c in candles]

    ema20 = ema(closes, 20)
    ema50 = ema(closes, 50)
    rsi14v = rsi(closes, 14)
    atr14v = atr(candles, 14)

    c = candles[-1]
    price_max = max(highs[-300:]) if len(highs) >= 300 else max(highs)
    # Build ladders up to current region
    sachs_levels   = build_ladder(SEED_SACHS,  K_CYCLE, price_max)
    inner_levels   = build_ladder(SEED_SACHS,  K_INNER, price_max)
    morgan_levels  = build_ladder(SEED_MORGAN, K_CYCLE, price_max)
    morgan_inner   = build_ladder(SEED_MORGAN, K_INNER, price_max)

    score, direction = score_bar(
        close=c.close, high=c.high, low=c.low,
        ema20=ema20[-1], ema50=ema50[-1], rsi14=rsi14v[-1], atr14=atr14v[-1],
        sachs_levels=sachs_levels, inner_levels=inner_levels,
        morgan_levels=morgan_levels, morgan_inner=morgan_inner
    )
    if direction is None or score < SCORE_TO_ENTER:
        return None

    # Entry = current price (last close). SL = ATR-based. TP snapped to levels.
    entry = c.close
    if direction == "BUY":
        sl = round(entry - STOP_ATR_MULT * atr14v[-1], 2)
    else:
        sl = round(entry + STOP_ATR_MULT * atr14v[-1], 2)

    tps = snap_tp(entry, direction, atr14v[-1], inner_levels, sachs_levels)
    lots = choose_lots(score)

    # Confidence score 0..100 (simple scaling)
    confidence = min(100, 15*score)

    return {
        "symbol": SYMBOL,
        "time": c.time.isoformat(),
        "direction": direction,
        "entry": round(entry, 2),
        "stop": sl,
        "tps": tps,
        "lots": lots,
        "confidence": confidence,
        "context": {
            "ema20": round(ema20[-1],2),
            "ema50": round(ema50[-1],2),
            "rsi14": round(rsi14v[-1],1),
            "atr14": round(atr14v[-1],2),
            "score": int(score)
        }
    }

# ========== TELEGRAM ==========
def tg_send(text: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    requests.post(url, json=payload, timeout=15)

def fmt_signal(s: Dict) -> str:
    tps_lines = "\n".join([f"• TP{i+1}: {tp:.2f}" for i, tp in enumerate(s['tps'])])
    ctx = s["context"]
    return (
        f"<b>XAU/USD — {s['direction']}</b>\n"
        f"Time (UTC): {s['time']}\n"
        f"Entry: <b>{s['entry']:.2f}</b>\n"
        f"Stop: <b>{s['stop']:.2f}</b>\n"
        f"{tps_lines}\n"
        f"Lots (suggested): <b>{s['lots']}</b>\n"
        f"Confidence: <b>{s['confidence']}%</b>  [score {ctx['score']}]\n"
        f"EMA20/50: {ctx['ema20']}/{ctx['ema50']}, RSI14: {ctx['rsi14']}, ATR14: {ctx['atr14']}\n"
        f"Risk note: ~{int(RISK_PCT*100)}% risk model; adjust to your broker's tick value."
    )

# ========== MAIN LOOP ==========
class BotState:
    def __init__(self):
        self.last_signal_bar: Optional[datetime] = None
        self.last_signal_side: Optional[str] = None
        self.active_trade: bool = False
        self.daily_pnl: float = 0.0
        self.current_day: Optional[date] = None

STATE = BotState()

def reset_daily_if_needed(now_utc: datetime):
    if STATE.current_day is None or STATE.current_day != now_utc.date():
        STATE.current_day = now_utc.date()
        STATE.daily_pnl = 0.0

def loop():
    tg_send("✅ XAU/USD bot online. Interval: 15m. Using Twelve Data + Sachs/Morgan context.")
    while True:
        try:
            now = utcnow()
            reset_daily_if_needed(now)

            if not is_market_open(now):
                time.sleep(30); continue
            if in_blackout(now):
                time.sleep(15); continue

            candles = fetch_candles(SYMBOL, INTERVAL, CANDLES_LIMIT)
            sig = build_signal(candles)
            if sig is None:
                time.sleep(15); continue

            last_bar_time = candles[-1].time
            # Avoid duplicate spam: do not repeat the same side for the same bar close
            if STATE.last_signal_bar == last_bar_time and STATE.last_signal_side == sig["direction"]:
                time.sleep(10); continue

            # Soft guard: if one active trade (you), skip new ones (advisory)
            if STATE.active_trade:
                # still send heads-up, but mark as "queued"
                tg_send("ℹ️ Signal detected but you set 1-active-trade policy. New signal queued/ignored.")
            else:
                tg_send(fmt_signal(sig))
                STATE.last_signal_bar = last_bar_time
                STATE.last_signal_side = sig["direction"]

        except Exception as e:
            try:
                tg_send(f"⚠️ Bot error: {e}")
            except Exception:
                pass
            time.sleep(20)

if __name__ == "__main__":
    loop()
