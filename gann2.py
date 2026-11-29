import os, json, re, math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests

KEY = os.environ["TWELVE_API_KEY"].strip()
TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()
ADMIN_ID = 8933066024          # only this Telegram user can send commands

STEP = 1.0 / 24.0              # 15 degree step on the Square of 9 (in square root units)
MAX_LEVELS = 20
CANDLE_MIN = 3                 # strategy timeframe in minutes
HISTORY_BARS = 360             # 1-min bars per call = 120 candles of 3 minutes (EMA warm-up)
ALERT_MAX_AGE_MIN = 20         # never send an alert for a candle older than this
SOFT_LIMIT = 700               # after this many Twelve Data calls/day, slow down
HARD_LIMIT = 780               # after this, stop price checks until next UTC day
SLOW_GAP_MIN = 14              # minutes between price checks in slow mode
OPEN_MAX_TRIES = 8             # tries to fetch the daily open
STATE_FILE = "gann2_state.json"
OLD_STATE_FILE = "levels_state.json"   # used once, to carry over offset, levels and call count

UTC = timezone.utc
IST = ZoneInfo("Asia/Kolkata")
NY = ZoneInfo("America/New_York")
TG = f"https://api.telegram.org/bot{TOKEN}"

CMD = re.compile(
    r"^/?(add|remove|list|clear)(?:@\w+)?(?:\s+([\d,]+(?:\.\d+)?))?\s*$", re.I)
POS = re.compile(
    r"^(?:([\d,]+(?:\.\d+)?)\s+entered\s+(buy|sell)|entered\s+(buy|sell)\s+([\d,]+(?:\.\d+)?))\s*$",
    re.I)
POSCMD = re.compile(r"^/?(exit|position)(?:@\w+)?\s*$", re.I)


# ---------------- basics ----------------
def tg_send(text):
    try:
        r = requests.post(f"{TG}/sendMessage",
                          data={"chat_id": CHAT_ID, "text": text}, timeout=15)
        print("Telegram:", r.status_code)
        return r.ok
    except Exception as e:
        print("Telegram exception:", e)
        return False


def load_state():
    st = {"offset": None, "webhook_cleared": False, "levels": [],
          "calls": {"date": "", "n": 0}, "last_call": "", "limit_notice": "",
          "last_bucket": None, "setup": None, "position": None,
          "open_info": None, "open_tries": None}
    src = None
    if os.path.exists(STATE_FILE):
        src = STATE_FILE
    elif os.path.exists(OLD_STATE_FILE):
        src = OLD_STATE_FILE
    if src:
        try:
            data = json.load(open(src))
            for k in st:
                if k in data:
                    st[k] = data[k]
        except Exception:
            pass
    return st


def save_state(st):
    json.dump(st, open(STATE_FILE, "w"))


def today_calls(st, now):
    d = now.strftime("%Y-%m-%d")
    if st["calls"].get("date") != d:
        st["calls"] = {"date": d, "n": 0}
    return st["calls"]["n"]


def td_get(st, now, params):
    """One Twelve Data request. Every request is counted."""
    n = today_calls(st, now)
    st["calls"]["n"] = n + 1
    st["last_call"] = now.isoformat()
    p = {"symbol": "XAU/USD", "interval": "1min", "timezone": "UTC", "apikey": KEY}
    p.update(params)
    try:
        r = requests.get("https://api.twelvedata.com/time_series", params=p, timeout=30)
        d = r.json()
    except Exception as e:
        print("Twelve Data exception:", e)
        return None
    if d.get("status") == "error":
        print("Twelve Data error:", d.get("code"), d.get("message"))
        return None
    bars = []
    for v in d.get("values", []):
        bars.append({
            "dt": datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC),
            "open": float(v["open"]), "high": float(v["high"]),
            "low": float(v["low"]), "close": float(v["close"])})
    bars.sort(key=lambda b: b["dt"])
    return bars


# ---------------- market clock ----------------
def anchor_utc(now):
    """Daily open = 6:00 PM New York time. That is 04:30 AM IST in winter and
    03:30 AM IST in summer, so daylight saving is handled automatically."""
    ny = now.astimezone(NY)
    a = ny.replace(hour=18, minute=0, second=0, microsecond=0)
    if ny < a:
        a -= timedelta(days=1)
    return a.astimezone(UTC)


def market_closed(now):
    """Weekend closure: Friday 5 PM to Sunday 6 PM New York time."""
    ny = now.astimezone(NY)
    wd = ny.weekday()              # Monday = 0 ... Sunday = 6
    if wd == 5:
        return True
    if wd == 4 and ny.hour >= 17:
        return True
    if wd == 6 and ny.hour < 18:
        return True
    return False


# ---------------- Telegram commands ----------------
def handle_commands(st, now):
    if not st["webhook_cleared"]:
        r = requests.get(f"{TG}/deleteWebhook", timeout=15)
        print("deleteWebhook:", r.status_code)
        if r.ok:
            st["webhook_cleared"] = True

    params = {"timeout": 0, "allowed_updates": json.dumps(["message"])}
    if st["offset"] is not None:
        params["offset"] = st["offset"]
    r = requests.get(f"{TG}/getUpdates", params=params, timeout=20)
    if r.status_code == 409:
        st["webhook_cleared"] = False
        print("getUpdates conflict (webhook), will retry next run")
        return
    data = r.json()
    if not data.get("ok"):
        print("getUpdates error:", data.get("description"))
        return

    first_run = st["offset"] is None
    for u in data.get("result", []):
        st["offset"] = u["update_id"] + 1
        if first_run:
            continue                     # ignore old messages on the very first run
        m = u.get("message")
        if not m:
            continue
        if m.get("from", {}).get("id") != ADMIN_ID:
            continue
        if str(m.get("chat", {}).get("id")) != CHAT_ID:
            continue
        text = (m.get("text") or "").strip()

        # --- entered buy / entered sell ---
        mp = POS.match(text)
        if mp:
            num = mp.group(1) or mp.group(4)
            side = (mp.group(2) or mp.group(3)).lower()
            p = float(num.replace(",", ""))
            if not (1000 <= p <= 20000):
                tg_send(f"Invalid price: {p}")
                continue
            st["position"] = {"side": side, "price": p,
                              "entered_at": int(m.get("date") or now.timestamp())}
            tg_send(f"Position saved: {side} at {p:.2f}. Exit alert is active.")
            continue

        # --- Exit / Position ---
        mc = POSCMD.match(text)
        if mc:
            pos = st.get("position")
            if mc.group(1).lower() == "exit":
                if pos:
                    st["position"] = None
                    tg_send("Position cleared.")
                else:
                    tg_send("No active position.")
            else:
                if pos:
                    tg_send(f"Active position: {pos['side']} at {pos['price']:.2f}.")
                else:
                    tg_send("No active position.")
            continue

        # --- Add / Remove / List / Clear ---
        mt = CMD.match(text)
        if not mt:
            continue
        cmd, num = mt.group(1).lower(), mt.group(2)
        levels = st["levels"]

        if cmd in ("add", "remove"):
            if not num:
                tg_send(f"Usage: {cmd.capitalize()} 4096")
                continue
            p = float(num.replace(",", ""))
            if not (1000 <= p <= 20000):
                tg_send(f"Invalid price: {p}")
                continue
            if cmd == "add":
                if any(abs(l["price"] - p) < 0.005 for l in levels):
                    tg_send(f"Level {p:.2f} is already active.")
                elif len(levels) >= MAX_LEVELS:
                    tg_send(f"Maximum {MAX_LEVELS} levels reached.")
                else:
                    levels.append({"price": p, "added": now.isoformat()})
                    tg_send(f"Level added: {p:.2f}. Active levels: {len(levels)}")
            else:
                before = len(levels)
                st["levels"] = [l for l in levels if abs(l["price"] - p) >= 0.005]
                if len(st["levels"]) < before:
                    tg_send(f"Level removed: {p:.2f}. Active levels: {len(st['levels'])}")
                else:
                    tg_send(f"Level {p:.2f} not found.")
        elif cmd == "list":
            if levels:
                tg_send("Active levels: " + ", ".join(
                    f"{l['price']:.2f}" for l in sorted(levels, key=lambda x: x["price"])))
            else:
                tg_send("No active levels.")
        elif cmd == "clear":
            st["levels"] = []
            tg_send("All levels cleared.")

    if first_run:
        if st["offset"] is None:
            st["offset"] = 0
        tg_send("Bot is ready. Commands: Add 4096, Remove 4096, List, Clear, "
                "3591 entered buy, 3591 entered sell, Exit, Position")


# ---------------- daily open and Gann ladder ----------------
def ensure_open(st, now):
    """Returns today's open (4:30 AM IST in winter) or None if not available yet."""
    anchor = anchor_utc(now)
    key = anchor.astimezone(IST).strftime("%Y-%m-%d %H:%M")
    info = st.get("open_info") or {}
    if info.get("key") == key:
        return info["open"]
    if now < anchor + timedelta(minutes=1):
        return None
    tries = st.get("open_tries") or {}
    if tries.get("key") != key:
        tries = {"key": key, "n": 0}
    if tries["n"] < OPEN_MAX_TRIES:
        tries["n"] += 1
        st["open_tries"] = tries
        bars = td_get(st, now, {
            "start_date": anchor.strftime("%Y-%m-%d %H:%M:%S"),
            "end_date": (anchor + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"),
            "outputsize": 10})
        if bars:
            bar = next((b for b in bars if b["dt"] == anchor), None)
            if bar is None and now >= anchor + timedelta(minutes=6):
                bar = next((b for b in bars if b["dt"] >= anchor), None)
            if bar:
                st["open_info"] = {"key": key, "open": bar["open"]}
                st["setup"] = None            # levels changed, drop old setup
                return bar["open"]
        return None
    prev = info.get("open")
    if prev:
        tg_send("Today's open price could not be fetched. "
                "The previous open is being used for levels.")
        st["open_info"] = {"key": key, "open": prev, "fallback": True}
        st["setup"] = None
        return prev
    return None


def level(root, n):
    return (root + n * STEP) ** 2


def two_levels(root, price, side):
    """First and second Gann level beyond price (above for buy, below for sell)."""
    x = math.sqrt(price)
    if side == "buy":
        n = math.floor((x - root) / STEP) - 1
        while level(root, n) <= price:
            n += 1
        return level(root, n), level(root, n + 1)
    n = math.ceil((x - root) / STEP) + 1
    while level(root, n) >= price:
        n -= 1
    return level(root, n), level(root, n - 1)


# ---------------- candles and EMA ----------------
def get_candles(bars, now):
    """Build finished 3-minute candles from 1-minute bars."""
    done = [b for b in bars if b["dt"] + timedelta(minutes=1) <= now]
    if not done:
        return []
    last_dt = done[-1]["dt"]
    size = CANDLE_MIN * 60
    buckets = {}
    for b in done:
        s = int(b["dt"].timestamp()) // size * size
        buckets.setdefault(s, []).append(b)
    out = []
    for s in sorted(buckets):
        bs = buckets[s]
        start = datetime.fromtimestamp(s, UTC)
        if last_dt < start + timedelta(minutes=CANDLE_MIN - 1):
            continue                     # candle is not finished yet
        out.append({"ts": s, "start": start,
                    "end": start + timedelta(minutes=CANDLE_MIN),
                    "open": bs[0]["open"], "high": max(b["high"] for b in bs),
                    "low": min(b["low"] for b in bs), "close": bs[-1]["close"]})
    return out


def ema(vals, n):
    a = 2.0 / (n + 1)
    out, e = [], None
    for v in vals:
        e = v if e is None else a * v + (1 - a) * e
        out.append(e)
    return out


# ---------------- strategy ----------------
def run_strategy(st, now, candles, root):
    if len(candles) < 30:
        return
    closes = [c["close"] for c in candles]
    e9, e20 = ema(closes, 9), ema(closes, 20)
    anchor_ts = int(anchor_utc(now).timestamp())
    init = st.get("last_bucket") is None
    last = anchor_ts - CANDLE_MIN * 60 if init else st["last_bucket"]

    for i in range(1, len(candles)):
        c = candles[i]
        if c["ts"] <= last:
            continue
        prev_d = e9[i - 1] - e20[i - 1]
        d = e9[i] - e20[i]
        up = prev_d <= 0 < d
        down = prev_d >= 0 > d
        fresh = (not init) and (now - c["end"]) <= timedelta(minutes=ALERT_MAX_AGE_MIN)
        t_ist = c["end"].astimezone(IST)
        setup, pos = st.get("setup"), st.get("position")
        msg = None

        if up or down:
            side = "buy" if up else "sell"
            if pos and pos["side"] != side and c["end"].timestamp() > pos["entered_at"]:
                word = "above" if up else "below"
                msg = (f"XAUUSD exit. EMA 9 crossed {word} EMA 20. "
                       f"Price {c['close']:.2f}. Time: {t_ist:%I:%M %p} IST")
                pos = None
            _, second = two_levels(root, c["close"], side)
            setup = {"side": side, "cross_ts": c["ts"], "target": second}
        elif setup and c["ts"] > setup["cross_ts"]:
            if setup["side"] == "buy" and c["close"] > setup["target"]:
                msg = (f"XAUUSD closed above {setup['target']:.2f}. "
                       f"Close {c['close']:.2f}. Time: {t_ist:%I:%M %p} IST")
                setup = None
            elif setup["side"] == "sell" and c["close"] < setup["target"]:
                msg = (f"XAUUSD closed below {setup['target']:.2f}. "
                       f"Close {c['close']:.2f}. Time: {t_ist:%I:%M %p} IST")
                setup = None

        if msg and fresh:
            if not tg_send(msg):
                break                    # state not committed, retry next run
        st["setup"], st["position"] = setup, pos
        last = c["ts"]
        st["last_bucket"] = last

    if init and st.get("last_bucket") is None:
        st["last_bucket"] = last


# ---------------- price level touch alerts ----------------
def check_levels(st, now, bars):
    levels = st["levels"]
    if not levels:
        return
    price = bars[-1]["close"]
    remaining = []
    for lv in levels:
        p = lv["price"]
        added = datetime.fromisoformat(lv["added"])
        start = added.replace(second=0, microsecond=0) + timedelta(minutes=1)
        hit = any(b["dt"] >= start and b["low"] <= p <= b["high"] for b in bars)
        if hit:
            sent = tg_send(f"XAUUSD level {p:.2f} hit. Price now {price:.2f}. "
                           f"Time: {now.astimezone(IST):%I:%M %p} IST")
            if not sent:
                remaining.append(lv)      # retry next run
        else:
            remaining.append(lv)
    st["levels"] = remaining


# ---------------- limit guard and main market step ----------------
def call_allowed(st, now):
    n = today_calls(st, now)
    day = now.strftime("%Y-%m-%d")
    if n >= HARD_LIMIT:
        if st["limit_notice"] != day + "-hard":
            tg_send(f"Twelve Data daily limit reached ({n} calls). "
                    "Price checks are paused until the next UTC day.")
            st["limit_notice"] = day + "-hard"
        return False
    if n >= SOFT_LIMIT:
        if st["limit_notice"] not in (day, day + "-hard"):
            tg_send(f"Twelve Data usage is high ({n} calls today). "
                    f"Price checks are slowed to every {SLOW_GAP_MIN} minutes.")
            st["limit_notice"] = day
        if st["last_call"]:
            last = datetime.fromisoformat(st["last_call"])
            if now - last < timedelta(minutes=SLOW_GAP_MIN):
                return False
    return True


def check_market(st, now):
    if market_closed(now):
        return
    if not call_allowed(st, now):
        return
    open_price = ensure_open(st, now)
    bars = td_get(st, now, {"outputsize": HISTORY_BARS})
    if not bars:
        return
    check_levels(st, now, bars)
    if open_price:
        run_strategy(st, now, get_candles(bars, now), open_price ** 0.5)


def main():
    st = load_state()
    now = datetime.now(UTC)
    for name, fn in (("commands", handle_commands), ("market", check_market)):
        try:
            fn(st, now)
        except Exception as e:
            print(name, "error:", repr(e))
    save_state(st)


if __name__ == "__main__":
    main()
