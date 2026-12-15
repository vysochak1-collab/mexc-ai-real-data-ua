#!/usr/bin/env python3
"""
Завантажувач реальних історичних даних (свічки 1H + 8h фандинг) для 100 монет.
Мова інтерфейсу та логів: виключно українська (UA).
Сторонні бібліотеки не потрібні — працює на стандартній бібліотеці Python 3.10+.

Джерела даних із автоматичним резервуванням (працює і на ПК в Україні, і на серверах GitHub Actions):
  1. MEXC Futures API (contract.mexc.com) — основне джерело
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
CONFIG_COINS = os.path.join(ROOT_DIR, "config", "coins_100.json")
CACHE_DIR = os.path.join(ROOT_DIR, "data_cache")
DEFAULT_DB_PATH = os.path.join(CACHE_DIR, "real_candles_ua.db")

DB_LOCK = threading.Lock()


def load_coins_config():
    with open(CONFIG_COINS, "r", encoding="utf-8") as f:
        return json.load(f)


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


def http_get_json(url: str, timeout: float = 12.0):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) MexcAiRealDataUA/1.0",
            "Accept": "application/json",
        },
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 418, 502, 503, 504):
                time.sleep(0.55 * (attempt + 1))
                continue
            return None
        except Exception:
            time.sleep(0.35 * (attempt + 1))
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


def fetch_mexc_1h(symbol: str, days: int = 365):
    """Завантаження реальних 1H свічок з MEXC Futures API."""
    pair = to_underscore_pair(symbol)
    now_sec = int(time.time())
    start_sec = now_sec - days * 86400
    chunk_sec = 1800 * 3600
    bars_map = {}
    cur_start = start_sec
    while cur_start < now_sec:
        cur_end = min(now_sec, cur_start + chunk_sec)
        url = (
            f"https://contract.mexc.com/api/v1/contract/kline/{urllib.parse.quote(pair)}"
            f"?interval=Min60&start={cur_start}&end={cur_end}"
        )
        root = http_get_json(url, timeout=11.0)
        if root and root.get("success") and isinstance(root.get("data"), dict):
            d = root["data"]
            times = d.get("time") or []
            opens = d.get("open") or []
            highs = d.get("high") or []
            lows = d.get("low") or []
            closes = d.get("close") or []
            vols = d.get("vol") or []
            n = min(len(times), len(opens), len(highs), len(lows), len(closes))
            for i in range(n):
                ts_ms = int(times[i]) * 1000
                o, h, l, c = float(opens[i]), float(highs[i]), float(lows[i]), float(closes[i])
                v = float(vols[i]) if i < len(vols) else 0.0
                if c > 0 and h >= l:
                    bars_map[ts_ms] = [ts_ms, o, h, l, c, v]
        cur_start = cur_end + 3600
        time.sleep(0.04)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_gateio_1h(symbol: str, days: int = 365):
    """Завантаження реальних 1H свічок з Gate.io Futures API (працює без геоблокування на GitHub Actions)."""
    pair = to_underscore_pair(symbol)
    now_sec = int(time.time())
    start_sec = now_sec - days * 86400
    chunk_sec = 1800 * 3600
    bars_map = {}
    cur_start = start_sec
    while cur_start < now_sec:
        cur_end = min(now_sec, cur_start + chunk_sec)
        url = (
            f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks"
            f"?contract={urllib.parse.quote(pair)}&interval=1h&from={cur_start}&to={cur_end}"
        )
        arr = http_get_json(url, timeout=11.0)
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
                if ts_ms > 0 and c > 0 and h >= l:
                    bars_map[ts_ms] = [ts_ms, o, h, l, c, v]
        cur_start = cur_end + 3600
        time.sleep(0.04)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_okx_1h(symbol: str, days: int = 365):
    """Завантаження реальних 1H свічок з OKX Perpetual API (по 300 свічок за запит)."""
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
        root = http_get_json(url, timeout=11.0)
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
        time.sleep(0.04)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_binance_1h(symbol: str, days: int = 365):
    """Завантаження реальних 1H свічок з Binance USDT-M Futures API (1500 свічок/сторінка)."""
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
        arr = http_get_json(url, timeout=11.0)
        if not isinstance(arr, list) or not arr:
            break
        last_t = cur_start
        for row in arr:
            if not isinstance(row, list) or len(row) < 6:
                continue
            ts_ms = int(row[0])
            o, h, l, c, v = float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])
            if c > 0 and h >= l:
                bars_map[ts_ms] = [ts_ms, o, h, l, c, v]
            if ts_ms > last_t:
                last_t = ts_ms
        if len(arr) < 100:
            break
        cur_start = last_t + 3_600_000
        time.sleep(0.03)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_bybit_1h(symbol: str, days: int = 365):
    """Завантаження реальних 1H свічок з Bybit V5 Linear API (1000 свічок/сторінка)."""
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
        root = http_get_json(url, timeout=11.0)
        lst = (((root or {}).get("result") or {}).get("list")) or []
        if not lst:
            break
        earliest = cur_end
        for row in lst:
            ts_ms = int(row[0])
            o, h, l, c, v = float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])
            if c > 0 and h >= l and ts_ms >= start_ms:
                bars_map[ts_ms] = [ts_ms, o, h, l, c, v]
            if ts_ms < earliest:
                earliest = ts_ms
        if len(lst) < 50 or earliest >= cur_end:
            break
        cur_end = earliest - 3_600_000
        time.sleep(0.03)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_funding_history(symbol: str):
    """Завантаження реальної історії 8h фандингу (у б.п.) з MEXC -> Gate.io -> Binance."""
    pair = to_underscore_pair(symbol)
    out = {}

    # 1. MEXC
    url = f"https://contract.mexc.com/api/v1/contract/funding_rate/history?symbol={urllib.parse.quote(pair)}&page_num=1&page_size=1000"
    root = http_get_json(url, timeout=10.0)
    if root and root.get("success") and isinstance(root.get("data"), dict):
        for it in (root["data"].get("resultList") or []):
            ts = int(it.get("settleTime") or 0)
            fr = float(it.get("fundingRate") or 0.0) * 10000.0
            if ts > 0:
                out[ts] = round(fr, 4)

    # 2. Gate.io резерв
    if len(out) < 50:
        g_url = f"https://api.gateio.ws/api/v4/futures/usdt/funding_rate?contract={urllib.parse.quote(pair)}&limit=1000"
        arr = http_get_json(g_url, timeout=10.0)
        if isinstance(arr, list):
            for it in arr:
                ts = int(float(it.get("t", 0))) * 1000
                fr = float(it.get("r", 0.0)) * 10000.0
                if ts > 0:
                    out[ts] = round(fr, 4)

    # 3. Binance резерв
    if len(out) < 50:
        sym = symbol.upper().replace("_", "")
        b_url = f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={urllib.parse.quote(sym)}&limit=1000"
        arr = http_get_json(b_url, timeout=10.0)
        if isinstance(arr, list):
            for it in arr:
                ts = int(it.get("fundingTime") or 0)
                fr = float(it.get("fundingRate") or 0.0) * 10000.0
                if ts > 0:
                    out[ts] = round(fr, 4)

    return [[k, out[k]] for k in sorted(out.keys())]


FETCHERS = {
    "MEXC": fetch_mexc_1h,
    "GATEIO": fetch_gateio_1h,
    "OKX": fetch_okx_1h,
    "BINANCE": fetch_binance_1h,
    "BYBIT": fetch_bybit_1h,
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
    cache_key = f"{pref}_{sym}_{days}d_ua_v1"

    if not force_refresh:
        cached = get_cached(cache_key, db_path=db_path)
        if cached is not None:
            source, payload = cached
            return {"symbol": sym, "source": source, "cached": True, **payload}

    order = [pref] + [ex for ex in ("MEXC", "GATEIO", "BINANCE", "BYBIT", "OKX") if ex != pref]
    min_bars = max(120, int(days * 24 * 0.45))
    best_bars = []
    best_source = pref

    for ex in order:
        fn = FETCHERS.get(ex)
        if not fn:
            continue
        bars = fn(sym, days)
        if len(bars) > len(best_bars):
            best_bars = bars
            best_source = ex
        if len(best_bars) >= min_bars:
            break

    funding = fetch_funding_history(sym) if len(best_bars) >= 60 else []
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
    parser = argparse.ArgumentParser(description="Завантажувач реальних 1H свічок та фандингу для 100 монет (UA)")
    parser.add_argument("--days", type=int, default=365, help="Глибина історії у днях (за замовчуванням 365)")
    parser.add_argument("--limit", type=int, default=100, help="Кількість монет із пулу 100 (за замовчуванням 100)")
    parser.add_argument("--exchange", type=str, default="MEXC", choices=["MEXC", "BINANCE", "BYBIT", "GATEIO", "OKX"])
    parser.add_argument("--workers", type=int, default=6, help="Кількість паралельних потоків завантаження")
    parser.add_argument("--db", type=str, default=DEFAULT_DB_PATH, help="Шлях до файлу SQLite кешу")
    parser.add_argument("--force", action="store_true", help="Ігнорувати кеш і завантажити наново")
    parser.add_argument("--export-csv-dir", type=str, default="", help="Папка для збереження сирих CSV свічок")
    args = parser.parse_args()

    init_db(args.db)
    cfg = load_coins_config()
    coins = cfg["усі_100"][: max(1, min(100, args.limit))]
    symbols = [cfg["орієнтир"]] + coins

    print(f"=== Завантаження реальних даних: {len(symbols)} пар | {args.days} днів | пріоритет: {args.exchange} ===")
    loaded_ok = 0
    total_bars = 0
    sources_stat = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(12, args.workers))) as pool:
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
                    print(f"[{done:3d}/{len(symbols)}] {sym:13s} -> {n_bars:5d} свічок 1H | фандинг: {len(ds.get('funding', [])):4d} | {src} ({tag})")
                else:
                    print(f"[{done:3d}/{len(symbols)}] {sym:13s} -> ПРОПУЩЕНО (недостатньо реальних свічок: {n_bars})")
            except Exception as e:
                print(f"[{done:3d}/{len(symbols)}] {sym:13s} -> ПОМИЛКА: {e}")

    print("-" * 72)
    print(f"Завершено! Завантажено пар: {loaded_ok}/{len(symbols)} | Усього реальних 1H свічок: {total_bars:,}")
    print(f"Розподіл джерел: {sources_stat}")
    print(f"База кешу SQLite: {args.db}")


if __name__ == "__main__":
    main()
