#!/usr/bin/env python3
"""
Завантажувач реальних історичних даних (свічки 1H + 8h фандинг) для 100–250 монет.
Мова інтерфейсу та логів: виключно українська (UA).
Сторонні бібліотеки не потрібні — працює на стандартній бібліотеці Python 3.10+.

Джерела даних із автоматичним резервуванням (працює і на ПК в Україні, і на серверах GitHub Actions):
  1. MEXC Futures API (contract.mexc.com) — основне джерело + автопідбір ТОП-250 ліквідних пар
  2. Gate.io Futures API (api.gateio.ws) — резерв без геоблокування США/ЄС
  3. OKX Perpetual API (www.okx.com) — глобальний резерв
  4. Binance Futures API (fapi.binance.com) — резерв для України/ЄС
  5. Bybit V5 Linear API (api.bybit.com) — резерв для України/ЄС
"""

import argparse
import concurrent.futures
import csv
import datetime
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_COINS_100 = os.path.join(ROOT_DIR, "config", "coins_100.json")
CONFIG_COINS_250 = os.path.join(ROOT_DIR, "config", "coins_250.json")
CACHE_DIR = os.path.join(ROOT_DIR, "data_cache")
DEFAULT_DB_PATH = os.path.join(CACHE_DIR, "real_candles_ua.db")
UNIVERSE_CACHE_PATH = os.path.join(CACHE_DIR, "universe_active.json")

DB_LOCK = threading.Lock()

EXCLUDED_DISCOVERY = {
    "BTCUSDT", "PAXGUSDT", "XAUTUSDT", "USDCUSDT", "FDUSDUSDT", "TUSDUSDT", "USDPUSDT",
    "DAIUSDT", "EURUSDT", "GBPUSDT", "AUDUSDT", "JPYUSDT", "XAGUSDT", "USTCUSDT",
    "SPXUSDT", "NDXUSDT", "USOILUSDT", "UKOILUSDT", "WTIUSDT", "BRENTUSDT", "XPTUSDT", "XPDUSDT", "NATGASUSDT", "NGASUSDT", "GASUSDT", "GOLDUSDT", "SILVERUSDT", "COPPERUSDT", "BTCSTUSDT", "BTCDOMUSDT", "DEFIUSDT",
    "NVIDIAUSDT", "NVDAUSDT", "TSLAUSDT", "AAPLUSDT", "MSFTUSDT", "AMZNUSDT",
    "METAUSDT", "GOOGLUSDT", "GOOGUSDT", "COINUSDT", "MSTRUSDT", "NFLXUSDT",
    "AMDUSDT", "PLTRUSDT", "QQQUSDT", "SPYUSDT", "INTCUSDT", "HOODUSDT",
    "KORUUSDT", "SOXLUSDT", "SOXSUSDT", "TQQQUSDT", "SQQQUSDT", "UVXYUSDT",
    "ANTHROPICUSDT", "OPENAIUSDT", "SPACEXUSDT", "STRIPEUSDT", "CRCLUSDT", "FIGMAUSDT",
    "CLUSDT", "BZUSDT", "NGUSDT", "NGASUSDT", "GASUSDT", "GOLDUSDT", "SILVERUSDT", "SPX500USDT", "US500USDT", "US30USDT", "NAS100USDT", "UK100USDT", "GER40USDT", "JPN225USDT", "DXYUSDT", "TESLAUSDT", "SPCXUSDT", "AAOIUSDT", "ARMUSDT", "AVGOUSDT", "MUUSDT", "ORCLUSDT", "SAMSUNGUSDT", "TSMUSDT", "ASMLUSDT", "BABAUSDT", "UBERUSDT", "JPMUSDT", "DISUSDT", "LMTUSDT", "UNHUSDT", "SNOWUSDT", "MRNAUSDT", "PFEUSDT", "BAUSDT", "GSUSDT", "VUSDT", "MAUSDT", "COSTUSDT", "WMTUSDT", "KOUSDT", "PEPUSDT", "CRWDUSDT", "PANWUSDT", "QCOMUSDT", "TXNUSDT", "IBMUSDT", "CSCOUSDT", "ADBEUSDT", "CRMUSDT", "PYPLUSDT", "SMCIUSDT", "DELLUSDT", "HPEUSDT", "RIVNUSDT", "LCIDUSDT", "NIOUSDT", "XPEVUSDT", "LIUSDT", "BIDUUSDT", "JDUSDT", 
}


def is_excluded_discovery(symbol: str) -> bool:
    s = symbol.upper().replace("_", "")
    return (
        s in EXCLUDED_DISCOVERY
        or s.endswith("STOCKUSDT")
        or s.endswith("ETFUSDT")
        or s.endswith("OILUSDT") or s.endswith("GASUSDT")
        or s.startswith(("XAU", "XAG", "USD", "EUR", "GBP", "JPY"))
        or not s.endswith("USDT")
        or len(s) < 5
    )


def load_coins_config():
    with open(CONFIG_COINS_100, "r", encoding="utf-8") as f:
        c100 = json.load(f)
    if os.path.exists(CONFIG_COINS_250):
        with open(CONFIG_COINS_250, "r", encoding="utf-8") as f:
            c250 = json.load(f)
        c100["усі_250"] = c250.get("усі_250", c100["усі_100"])
    else:
        c100["усі_250"] = c100["усі_100"]
    return c100


def init_db(db_path: str = DEFAULT_DB_PATH):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    with DB_LOCK:
        conn = sqlite3.connect(db_path)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS kline_cache (
                cache_key TEXT PRIMARY KEY,
                fetched_at INTEGER NOT NULL,
                source TEXT NOT NULL,
                payload TEXT NOT NULL
            )
        """)
        conn.commit()
        conn.close()


def get_cached(cache_key: str, db_path: str = DEFAULT_DB_PATH, max_age_sec: int = 86400 * 7):
    now = int(time.time())
    with DB_LOCK:
        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT fetched_at, source, payload FROM kline_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        conn.close()
    if not row or (now - row[0] > max_age_sec):
        return None
    try:
        return row[1], json.loads(row[2])
    except Exception:
        return None


def put_cached(cache_key: str, source: str, data: dict, db_path: str = DEFAULT_DB_PATH):
    now = int(time.time())
    raw = json.dumps(data, separators=(",", ":"))
    with DB_LOCK:
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT OR REPLACE INTO kline_cache (cache_key, fetched_at, source, payload) VALUES (?, ?, ?, ?)",
            (cache_key, now, source, raw),
        )
        conn.commit()
        conn.close()


def http_get_json(url: str, timeout: float = 11.0, retries: int = 4):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) MexcAiRealDataUA/2.6",
            "Accept": "application/json",
        },
    )
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 418, 502, 503, 504):
                time.sleep(0.85 * (attempt + 1))
                continue
            return None
        except Exception:
            time.sleep(0.45 * (attempt + 1))
    return None


def to_underscore_pair(symbol: str) -> str:
    s = symbol.upper().replace("_", "")
    if s.startswith("1000"):
        s = s[4:]
    return s[:-4] + "_USDT" if s.endswith("USDT") else s


def to_okx_swap_id(symbol: str) -> str:
    s = symbol.upper().replace("_", "")
    if s.startswith("1000"):
        s = s[4:]
    base = s[:-4] if s.endswith("USDT") else s
    return f"{base}-USDT-SWAP"


def discover_top_symbols(limit: int = 250, preferred_exchange: str = "MEXC", min_vol_usd: float = 2_000_000.0):
    """Автопідбір ТОП-N найліквідніших крипто-ф'ючерсів USDT (MEXC -> Gate.io -> Binance) + резервний пул."""
    cfg = load_coins_config()
    discovered = []
    seen = set()

    def add_sym(raw_sym: str):
        s = raw_sym.upper().replace("_", "").replace("-", "")
        if s.endswith("SWAP"):
            s = s[:-4]
        if s not in seen and not is_excluded_discovery(s):
            seen.add(s)
            discovered.append(s)

    for s in cfg["усі_100"]:
        if len(discovered) >= limit:
            break
        add_sym(s)

    if len(discovered) < limit:
        ranked = []
        if preferred_exchange.upper() == "MEXC" or not ranked:
            root = http_get_json("https://contract.mexc.com/api/v1/contract/ticker", timeout=12.0, retries=2)
            rows = (root or {}).get("data") or []
            if isinstance(rows, list) and rows:
                for r in rows:
                    sym = str(r.get("symbol") or "")
                    if not sym.endswith("_USDT"):
                        continue
                    vol_usd = float(r.get("amount24") or 0.0)
                    if vol_usd >= min_vol_usd:
                        ranked.append((vol_usd, sym.replace("_", "")))

        if len(ranked) < limit:
            arr = http_get_json("https://api.gateio.ws/api/v4/futures/usdt/tickers", timeout=12.0, retries=2)
            if isinstance(arr, list) and arr:
                for r in arr:
                    sym = str(r.get("contract") or "")
                    if not sym.endswith("_USDT"):
                        continue
                    vol_usd = float(r.get("volume_24h_settle") or r.get("volume_24h_quote") or 0.0)
                    if vol_usd >= min_vol_usd:
                        ranked.append((vol_usd, sym.replace("_", "")))

        if len(ranked) < limit:
            arr = http_get_json("https://fapi.binance.com/fapi/v1/ticker/24hr", timeout=12.0, retries=2)
            if isinstance(arr, list) and arr:
                for r in arr:
                    sym = str(r.get("symbol") or "")
                    vol_usd = float(r.get("quoteVolume") or 0.0)
                    if sym.endswith("USDT") and vol_usd >= min_vol_usd:
                        ranked.append((vol_usd, sym))

        ranked.sort(key=lambda x: -x[0])
        for _, sym in ranked:
            if len(discovered) >= limit:
                break
            add_sym(sym)

    if len(discovered) < limit:
        for s in cfg.get("усі_250", []):
            if len(discovered) >= limit:
                break
            add_sym(s)

    return discovered[:limit]


def load_active_universe(limit: int = 250):
    """Завантажує збережений активний список монет (для --no-fetch), або config/coins_250.json."""
    if os.path.exists(UNIVERSE_CACHE_PATH):
        try:
            with open(UNIVERSE_CACHE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            syms = data.get("монети") or []
            if len(syms) >= min(limit, 50):
                return syms[:limit]
        except Exception:
            pass
    cfg = load_coins_config()
    pool = cfg.get("усі_250") if limit > 100 else cfg.get("усі_100")
    return (pool or cfg["усі_100"])[:limit]


def fetch_mexc_1h(symbol: str, days: int = 365):
    pair = to_underscore_pair(symbol)
    now_sec = int(time.time())
    start_sec = now_sec - days * 86400
    chunk_sec = 900 * 3600
    bars_map = {}
    cur_start = start_sec
    while cur_start < now_sec:
        cur_end = min(now_sec, cur_start + chunk_sec)
        url = (
            f"https://contract.mexc.com/api/v1/contract/kline/{urllib.parse.quote(pair)}"
            f"?interval=Min60&start={cur_start}&end={cur_end}"
        )
        root = http_get_json(url, timeout=11.0, retries=4)
        if root and root.get("success") and isinstance(root.get("data"), dict):
            d = root["data"]
            times = d.get("time") or []
            opens = d.get("open") or []
            highs = d.get("high") or []
            lows = d.get("low") or []
            closes = d.get("close") or []
            vols = d.get("vol") or []
            amts = d.get("amount") or []
            n = min(len(times), len(opens), len(highs), len(lows), len(closes))
            for i in range(n):
                ts_ms = int(times[i]) * 1000
                o, h, l, c = float(opens[i]), float(highs[i]), float(lows[i]), float(closes[i])
                v = float(vols[i]) if i < len(vols) else 0.0
                qv = float(amts[i]) if i < len(amts) else 0.0
                if c > 0 and h >= l:
                    bars_map[ts_ms] = [ts_ms, o, h, l, c, v, qv]
        cur_start = cur_end + 3600
        time.sleep(0.02)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_gateio_1h(symbol: str, days: int = 365):
    pair = to_underscore_pair(symbol)
    now_sec = int(time.time())
    start_sec = now_sec - days * 86400
    chunk_sec = 900 * 3600
    bars_map = {}
    cur_start = start_sec
    while cur_start < now_sec:
        cur_end = min(now_sec, cur_start + chunk_sec)
        url = (
            f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks"
            f"?contract={urllib.parse.quote(pair)}&interval=1h&from={cur_start}&to={cur_end}"
        )
        arr = http_get_json(url, timeout=11.0, retries=4)
        if isinstance(arr, list) and arr:
            for row in arr:
                if not isinstance(row, dict):
                    continue
                ts_ms = int(float(row.get("t", 0))) * 1000
                o = float(row.get("o", 0))
                h = float(row.get("h", 0))
                l = float(row.get("l", 0))
                c = float(row.get("c", 0))
                v = float(row.get("v", 0))
                qv = float(row.get("sum", 0) or 0.0)
                if ts_ms > 0 and c > 0 and h >= l:
                    bars_map[ts_ms] = [ts_ms, o, h, l, c, v, qv]
        cur_start = cur_end + 3600
        time.sleep(0.02)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_okx_1h(symbol: str, days: int = 365):
    inst_id = to_okx_swap_id(symbol)
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - days * 86400 * 1000
    bars_map = {}
    after_ts = now_ms + 3_600_000
    max_pages = max(10, int((days * 24) / 280) + 4)
    for _ in range(max_pages):
        url = (
            f"https://www.okx.com/api/v5/market/history-candles"
            f"?instId={urllib.parse.quote(inst_id)}&bar=1H&after={after_ts}&limit=300"
        )
        root = http_get_json(url, timeout=9.0, retries=2)
        rows = (root or {}).get("data") or []
        if not rows:
            break
        earliest = after_ts
        for r in rows:
            ts_ms = int(r[0])
            o, h, l, c, v = float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
            if c > 0 and h >= l and ts_ms >= start_ms:
                bars_map[ts_ms] = [ts_ms, o, h, l, c, v]
            if ts_ms < earliest:
                earliest = ts_ms
        if earliest <= start_ms or earliest >= after_ts:
            break
        after_ts = earliest
        time.sleep(0.02)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_binance_1h(symbol: str, days: int = 365):
    sym = symbol.upper().replace("_", "")
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - days * 86400 * 1000
    bars_map = {}
    cur_start = start_ms
    while cur_start < now_ms:
        url = (
            f"https://fapi.binance.com/fapi/v1/klines?symbol={urllib.parse.quote(sym)}"
            f"&interval=1h&startTime={cur_start}&limit=1500"
        )
        arr = http_get_json(url, timeout=9.0, retries=2)
        if not isinstance(arr, list) or not arr:
            break
        last_t = cur_start
        for row in arr:
            if not isinstance(row, list) or len(row) < 6:
                continue
            ts_ms = int(row[0])
            o, h, l, c, v = float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])
            qv = float(row[7]) if len(row) > 7 else (v * c)
            if c > 0 and h >= l:
                bars_map[ts_ms] = [ts_ms, o, h, l, c, v, qv]
            if ts_ms > last_t:
                last_t = ts_ms
        if len(arr) < 100:
            break
        cur_start = last_t + 3_600_000
        time.sleep(0.02)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_bybit_1h(symbol: str, days: int = 365):
    sym = symbol.upper().replace("_", "")
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - days * 86400 * 1000
    bars_map = {}
    cur_end = now_ms
    while cur_end > start_ms:
        url = (
            f"https://api.bybit.com/v5/market/kline?category=linear&symbol={urllib.parse.quote(sym)}"
            f"&interval=60&end={cur_end}&limit=1000"
        )
        root = http_get_json(url, timeout=9.0, retries=2)
        lst = (((root or {}).get("result") or {}).get("list")) or []
        if not lst:
            break
        earliest = cur_end
        for row in lst:
            ts_ms = int(row[0])
            o, h, l, c, v = float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])
            qv = float(row[6]) if len(row) > 6 else (v * c)
            if c > 0 and h >= l and ts_ms >= start_ms:
                bars_map[ts_ms] = [ts_ms, o, h, l, c, v, qv]
            if ts_ms < earliest:
                earliest = ts_ms
        if len(lst) < 50 or earliest >= cur_end:
            break
        cur_end = earliest - 3_600_000
        time.sleep(0.02)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_binance_vision_1h(symbol: str, days: int = 365):
    """Публічний архів Binance Data Vision (не блокується на US-серверах GitHub Actions) — 100% без прогалин."""
    sym = symbol.upper().replace("_", "")
    if sym.startswith("1000"):
        sym = sym[4:]
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - days * 86400 * 1000
    bars_map = {}
    cur_start = start_ms
    for _ in range(max(12, int((days * 24) / 950) + 4)):
        if cur_start >= now_ms:
            break
        url = (
            f"https://data-api.binance.vision/api/v3/klines?symbol={urllib.parse.quote(sym)}"
            f"&interval=1h&startTime={cur_start}&limit=1000"
        )
        arr = http_get_json(url, timeout=9.0, retries=2)
        if not isinstance(arr, list) or not arr:
            break
        last_t = cur_start
        for row in arr:
            if not isinstance(row, list) or len(row) < 8:
                continue
            ts_ms = int(row[0])
            o, h, l, c, v, qv = float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5]), float(row[7])
            if c > 0 and h >= l:
                bars_map[ts_ms] = [ts_ms, o, h, l, c, v, qv]
            if ts_ms > last_t:
                last_t = ts_ms
        if len(arr) < 100 or last_t <= cur_start:
            break
        cur_start = last_t + 3_600_000
        time.sleep(0.015)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_funding_history(symbol: str, days: int = 365):
    """Повна багатосторінкова історія 8h фандингу (MEXC -> Gate.io -> Binance) на всю глибину days."""
    pair = to_underscore_pair(symbol)
    sym = symbol.upper().replace("_", "")
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - (days + 5) * 86400 * 1000
    out = {}

    # 1) MEXC пагінація (MEXC обмежує page_size до 100 записів на сторінку -> ~33 дні/стор.)
    max_pages = min(38, max(4, int((days * 3) / 90) + 3))
    for page in range(1, max_pages + 1):
        url = (
            f"https://contract.mexc.com/api/v1/contract/funding_rate/history"
            f"?symbol={urllib.parse.quote(pair)}&page_num={page}&page_size=100"
        )
        root = http_get_json(url, timeout=7.0, retries=2)
        if not (root and root.get("success") and isinstance(root.get("data"), dict)):
            break
        rows = root["data"].get("resultList") or []
        if not rows:
            break
        min_ts = now_ms
        added = 0
        for it in rows:
            ts = int(it.get("settleTime") or 0)
            fr = float(it.get("fundingRate") or 0.0) * 10000.0
            if ts > 0:
                if ts not in out:
                    added += 1
                out[ts] = round(fr, 4)
                if ts < min_ts:
                    min_ts = ts
        if len(rows) < 50 or min_ts <= start_ms or added == 0:
            break
        time.sleep(0.015)

    # 2) Gate.io доповнення (до 1000 записів за запит ~333 дні)
    if len(out) < min(200, days):
        cur_to = int(time.time())
        start_sec = int(start_ms / 1000)
        for _ in range(4):
            g_url = (
                f"https://api.gateio.ws/api/v4/futures/usdt/funding_rate"
                f"?contract={urllib.parse.quote(pair)}&limit=1000&to={cur_to}"
            )
            arr = http_get_json(g_url, timeout=7.0, retries=2)
            if not isinstance(arr, list) or not arr:
                break
            min_t = cur_to
            for it in arr:
                t_sec = int(float(it.get("t", 0)))
                ts = t_sec * 1000
                fr = float(it.get("r", 0.0)) * 10000.0
                if ts > 0:
                    out.setdefault(ts, round(fr, 4))
                if t_sec > 0 and t_sec < min_t:
                    min_t = t_sec
            if len(arr) < 100 or min_t <= start_sec or min_t >= cur_to:
                break
            cur_to = min_t - 1
            time.sleep(0.02)

    # 3) Binance резерв (по 1000 записів ~333 дні)
    if len(out) < min(200, days):
        cur_s = start_ms
        for _ in range(4):
            b_url = (
                f"https://fapi.binance.com/fapi/v1/fundingRate"
                f"?symbol={urllib.parse.quote(sym)}&startTime={cur_s}&limit=1000"
            )
            arr = http_get_json(b_url, timeout=7.0, retries=1)
            if not isinstance(arr, list) or not arr:
                break
            max_t = cur_s
            for it in arr:
                ts = int(it.get("fundingTime") or 0)
                fr = float(it.get("fundingRate") or 0.0) * 10000.0
                if ts > 0:
                    out.setdefault(ts, round(fr, 4))
                if ts > max_t:
                    max_t = ts
            if len(arr) < 100 or max_t <= cur_s:
                break
            cur_s = max_t + 1
            time.sleep(0.02)

    return [[k, out[k]] for k in sorted(out.keys())]


FETCHERS = {
    "MEXC": fetch_mexc_1h,
    "GATEIO": fetch_gateio_1h,
    "OKX": fetch_okx_1h,
    "BINANCE": fetch_binance_1h,
    "BYBIT": fetch_bybit_1h,
    "BINANCE_VISION": fetch_binance_vision_1h,
}


def load_symbol_dataset(
    symbol: str,
    days: int = 365,
    preferred_exchange: str = "MEXC",
    db_path: str = DEFAULT_DB_PATH,
    force_refresh: bool = False,
):
    sym = symbol.upper().replace("_", "")
    pref = preferred_exchange.upper().strip()
    cache_key = f"{pref}_{sym}_{days}d_ua_v4"
    is_btc = (sym == "BTCUSDT")
    now_ms = int(time.time() * 1000)
    fresh_cutoff_ms = now_ms - 72 * 3_600_000  # Останній бар не старший за 3 дні!

    def is_complete(bars_list):
        if not bars_list:
            return False
        req_ratio = 0.92 if is_btc else 0.80
        min_req = max(120, int(days * 24 * req_ratio))
        is_fresh = int(bars_list[-1][0]) >= fresh_cutoff_ms
        return len(bars_list) >= min_req and is_fresh

    if not force_refresh:
        cached = get_cached(cache_key, db_path=db_path)
        if cached is not None:
            source, payload = cached
            if (not is_btc) or is_complete(payload.get("bars", [])):
                return {"symbol": sym, "source": source, "cached": True, **payload}

    order = [pref] + [ex for ex in ("BINANCE_VISION", "GATEIO", "OKX", "MEXC", "BINANCE", "BYBIT") if ex != pref]
    merged_map = {}
    best_bars = []
    best_source = pref

    for ex in order:
        fn = FETCHERS.get(ex)
        if not fn:
            continue
        bars = fn(sym, days)
        if bars:
            if len(bars) > len(best_bars):
                best_bars = bars
                best_source = ex
            # Для BTC (або якщо основне джерело обрізало частину року) доповнюємо пропущені години з резерву
            for b in bars:
                if b[0] not in merged_map:
                    merged_map[b[0]] = b
            merged_sorted = [merged_map[k] for k in sorted(merged_map.keys())]
            if is_complete(best_bars):
                break
            if is_btc and is_complete(merged_sorted):
                best_bars = merged_sorted
                best_source = f"{best_source}+MERGE"
                break

    if len(merged_map) > len(best_bars) and (is_btc or len(best_bars) < int(days * 24 * 0.85)):
        best_bars = [merged_map[k] for k in sorted(merged_map.keys())]
        best_source = f"{best_source}+MERGE"

    funding = fetch_funding_history(sym, days=days) if len(best_bars) >= 60 else []
    payload = {"bars": best_bars, "funding": funding}
    if len(best_bars) >= 60:
        put_cached(cache_key, best_source, payload, db_path=db_path)
    return {"symbol": sym, "source": best_source, "cached": False, **payload}


def export_symbol_csv(out_dir: str, ds: dict):
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{ds['symbol']}_1h.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp_ms", "time_utc", "open", "high", "low", "close", "volume", "source"])
        src = ds.get("source", "")
        for b in ds.get("bars", []):
            dt_str = datetime.datetime.fromtimestamp(b[0] / 1000, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            w.writerow([b[0], dt_str, b[1], b[2], b[3], b[4], b[5], src])


def main():
    parser = argparse.ArgumentParser(description="Завантажувач реальних 1H свічок та фандингу до 250 монет (UA)")
    parser.add_argument("--days", type=int, default=365, help="Глибина історії у днях (за замовчуванням 365)")
    parser.add_argument("--limit", type=int, default=250, help="Кількість монет (від 10 до 300, за замовчуванням 250)")
    parser.add_argument("--exchange", type=str, default="MEXC", choices=["MEXC", "BINANCE", "BYBIT", "GATEIO", "OKX"])
    parser.add_argument("--workers", type=int, default=5, help="Кількість паралельних потоків завантаження")
    parser.add_argument("--min-vol-usd", type=float, default=2_000_000.0, help="Мін. добовий обсяг ($) для автопідбору")
    parser.add_argument("--db", type=str, default=DEFAULT_DB_PATH, help="Шлях до файлу SQLite кешу")
    parser.add_argument("--force", action="store_true", help="Ігнорувати кеш і завантажити наново")
    parser.add_argument("--export-csv-dir", type=str, default="", help="Папка для збереження сирих CSV свічок")
    args = parser.parse_args()

    init_db(args.db)
    cfg = load_coins_config()
    lim = max(1, min(300, args.limit))
    coins = discover_top_symbols(limit=lim, preferred_exchange=args.exchange, min_vol_usd=args.min_vol_usd)

    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(UNIVERSE_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {
                "дата_utc": datetime.datetime.now(tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                "біржа": args.exchange,
                "запитано": lim,
                "монети": coins,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    symbols = [cfg["орієнтир"]] + coins
    print(f"=== Завантаження реальних даних: {len(symbols)} пар (BTC + {len(coins)} альтів) | {args.days} днів | пріоритет: {args.exchange} ===")
    loaded_ok = 0
    total_bars = 0
    sources_stat = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(14, args.workers))) as pool:
        futs = {
            pool.submit(load_symbol_dataset, s, args.days, args.exchange, args.db, args.force): s
            for s in symbols
        }
        done = 0
        for fut in concurrent.futures.as_completed(futs):
            sym = futs[fut]
            done += 1
            try:
                ds = fut.result()
                n_bars = len(ds.get("bars", []))
                src = ds.get("source", "?")
                if n_bars >= 60:
                    loaded_ok += 1
                    total_bars += n_bars
                    sources_stat[src] = sources_stat.get(src, 0) + 1
                    if args.export_csv_dir:
                        export_symbol_csv(args.export_csv_dir, ds)
                    tag = "КЕШ" if ds.get("cached") else "API"
                    if done <= 25 or done % 10 == 0 or done == len(symbols):
                        print(f"[{done:3d}/{len(symbols)}] {sym:13s} -> {n_bars:5d} свічок 1H | фандинг: {len(ds.get('funding', [])):4d} | {src} ({tag})")
                else:
                    print(f"[{done:3d}/{len(symbols)}] {sym:13s} -> ПРОПУЩЕНО (мало свічок: {n_bars})")
            except Exception as e:
                print(f"[{done:3d}/{len(symbols)}] {sym:13s} -> ПОМИЛКА: {e}")

    print("-" * 72)
    print(f"Завершено! Завантажено пар: {loaded_ok}/{len(symbols)} | Усього реальних 1H свічок: {total_bars:,}")
    print(f"Розподіл джерел: {sources_stat}")
    print(f"Список активних пар збережено у: {UNIVERSE_CACHE_PATH}")
    print(f"База кешу SQLite: {args.db}")


if __name__ == "__main__":
    main()
