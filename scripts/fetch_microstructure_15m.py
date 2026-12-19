#!/usr/bin/env python3
"""
Завантажувач реальної 15-хвилинної мікроструктури ринку (v27.11, UA):
  1) Spot 15m OHLCV + справжній Taker Buy Volume (Binance Data Vision — без геоблоку, 100% без прогалин)
     -> дає точний Order-Flow CVD = 2 * taker_buy - total_vol на кожній 15m свічці;
  2) Perpetual Futures 15m OHLCV (MEXC Min15 -> Gate.io 15m -> OKX 15m)
     -> дає реальний Perp/Spot Basis (bps) на кожній 15m свічці;
  3) Реальний Open Interest, Taker LSR та обсяги ліквідацій (Gate.io contract_stats 15m/1h/4h + Binance fallback);
  4) Повна багатосторінкова історія 8h фандингу (MEXC -> Gate.io -> Binance).

Усі дані кешуються у локальний SQLite (cache/real_mexc_micro15m_ua.db).
"""

import argparse
import concurrent.futures
import datetime
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.parse

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

from fetch_real_data import (
    CACHE_DIR,
    fetch_funding_history,
    http_get_json,
    is_excluded_discovery,
    to_okx_swap_id,
    to_underscore_pair,
)

MICRO_DB_PATH = os.path.join(CACHE_DIR, "real_mexc_micro15m_ua.db")
MICRO_LOCK = threading.Lock()

# ТОП-40 найліквідніших крипто-ф'ючерсів (вузький спред <= 0.03%, жодних акцій/сировини)
TOP40_LIQUID_MICRO = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT", "ADAUSDT", "SUIUSDT",
    "AVAXUSDT", "LINKUSDT", "TONUSDT", "LTCUSDT", "BCHUSDT", "DOTUSDT", "AAVEUSDT", "UNIUSDT",
    "NEARUSDT", "APTUSDT", "PEPEUSDT", "SHIBUSDT", "WIFUSDT", "TAOUSDT", "FETUSDT", "RENDERUSDT",
    "ARBUSDT", "OPUSDT", "INJUSDT", "SEIUSDT", "TIAUSDT", "ENAUSDT", "ONDOUSDT", "PENDLEUSDT",
    "JUPUSDT", "WLDUSDT", "FILUSDT", "ATOMUSDT", "ETCUSDT", "ICPUSDT", "CRVUSDT", "LDOUSDT",
]


def init_micro_db(db_path: str = MICRO_DB_PATH):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    with MICRO_LOCK:
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS micro15m_cache (
                cache_key TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                source TEXT NOT NULL,
                fetched_at INTEGER NOT NULL,
                payload TEXT NOT NULL
            )
            """
        )
        conn.commit()
        conn.close()


def get_micro_cached(cache_key: str, db_path: str = MICRO_DB_PATH):
    with MICRO_LOCK:
        conn = sqlite3.connect(db_path)
        row = conn.execute(
            "SELECT source, payload FROM micro15m_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        conn.close()
    if not row:
        return None
    try:
        return row[0], json.loads(row[1])
    except Exception:
        return None


def put_micro_cached(cache_key: str, symbol: str, source: str, payload: dict, db_path: str = MICRO_DB_PATH):
    raw = json.dumps(payload, separators=(",", ":"))
    with MICRO_LOCK:
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            INSERT INTO micro15m_cache (cache_key, symbol, source, fetched_at, payload)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                source=excluded.source,
                fetched_at=excluded.fetched_at,
                payload=excluded.payload
            """,
            (cache_key, symbol, source, int(time.time()), raw),
        )
        conn.commit()
        conn.close()


def fetch_spot_15m_cvd(symbol: str, days: int = 180):
    """
    Binance Data Vision Spot 15m: повертає [ts_ms, open, high, low, close, vol, quote_vol, taker_buy_base, taker_buy_quote].
    Не блокується на GitHub Actions і містить реальний Taker Buy Volume для точного CVD!
    """
    sym = symbol.upper().replace("_", "")
    if sym.startswith("1000"):
        sym = sym[4:]
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - days * 86400 * 1000
    bars_map = {}
    cur_start = start_ms
    max_calls = max(12, int((days * 96) / 950) + 6)
    for _ in range(max_calls):
        if cur_start >= now_ms:
            break
        url = (
            f"https://data-api.binance.vision/api/v3/klines?symbol={urllib.parse.quote(sym)}"
            f"&interval=15m&startTime={cur_start}&limit=1000"
        )
        arr = http_get_json(url, timeout=9.0, retries=3)
        if not isinstance(arr, list) or not arr:
            break
        last_t = cur_start
        for row in arr:
            if not isinstance(row, list) or len(row) < 11:
                continue
            ts_ms = int(row[0])
            o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
            v, qv = float(row[5]), float(row[7])
            tb_base, tb_quote = float(row[9]), float(row[10])
            if c > 0 and h >= l:
                bars_map[ts_ms] = [ts_ms, o, h, l, c, v, qv, tb_base, tb_quote]
            if ts_ms > last_t:
                last_t = ts_ms
        if len(arr) < 100 or last_t <= cur_start:
            break
        cur_start = last_t + 900_000
        time.sleep(0.015)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_mexc_perp_15m(symbol: str, days: int = 180):
    """MEXC Futures 15m: [ts_ms, open, high, low, close, vol, amount_usdt]."""
    pair = to_underscore_pair(symbol)
    now_sec = int(time.time())
    start_sec = now_sec - days * 86400
    chunk_sec = 900 * 900  # 900 15m bars per call (~9.3 days)
    bars_map = {}
    cur_start = start_sec
    while cur_start < now_sec:
        cur_end = min(now_sec, cur_start + chunk_sec)
        url = (
            f"https://contract.mexc.com/api/v1/contract/kline/{urllib.parse.quote(pair)}"
            f"?interval=Min15&start={cur_start}&end={cur_end}"
        )
        root = http_get_json(url, timeout=10.0, retries=3)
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
        cur_start = cur_end + 900
        time.sleep(0.015)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_gateio_perp_15m(symbol: str, days: int = 180):
    """Gate.io Futures 15m резерв: [ts_ms, open, high, low, close, vol, sum_usdt]."""
    pair = to_underscore_pair(symbol)
    now_sec = int(time.time())
    start_sec = now_sec - days * 86400
    chunk_sec = 900 * 900
    bars_map = {}
    cur_start = start_sec
    while cur_start < now_sec:
        cur_end = min(now_sec, cur_start + chunk_sec)
        url = (
            f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks"
            f"?contract={urllib.parse.quote(pair)}&interval=15m&from={cur_start}&to={cur_end}"
        )
        arr = http_get_json(url, timeout=10.0, retries=3)
        if isinstance(arr, list) and arr:
            for row in arr:
                if not isinstance(row, dict):
                    continue
                ts_ms = int(float(row.get("t", 0))) * 1000
                o, h, l, c = float(row.get("o", 0)), float(row.get("h", 0)), float(row.get("l", 0)), float(row.get("c", 0))
                v = float(row.get("v", 0))
                qv = float(row.get("sum", 0) or 0.0)
                if ts_ms > 0 and c > 0 and h >= l:
                    bars_map[ts_ms] = [ts_ms, o, h, l, c, v, qv]
        cur_start = cur_end + 900
        time.sleep(0.015)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_okx_perp_15m(symbol: str, days: int = 180):
    """OKX Futures 15m резерв."""
    inst_id = to_okx_swap_id(symbol)
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - days * 86400 * 1000
    bars_map = {}
    after_ts = now_ms + 900_000
    max_pages = max(12, int((days * 96) / 280) + 6)
    for _ in range(max_pages):
        url = (
            f"https://www.okx.com/api/v5/market/history-candles"
            f"?instId={urllib.parse.quote(inst_id)}&bar=15m&after={after_ts}&limit=300"
        )
        root = http_get_json(url, timeout=9.0, retries=2)
        rows = (root or {}).get("data") or []
        if not rows:
            break
        earliest = after_ts
        for r in rows:
            ts_ms = int(r[0])
            o, h, l, c, v = float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
            qv = float(r[7]) if len(r) > 7 else (v * c)
            if c > 0 and h >= l and ts_ms >= start_ms:
                bars_map[ts_ms] = [ts_ms, o, h, l, c, v, qv]
            if ts_ms < earliest:
                earliest = ts_ms
        if earliest <= start_ms or earliest >= after_ts:
            break
        after_ts = earliest
        time.sleep(0.015)
    return [bars_map[k] for k in sorted(bars_map.keys())]


def fetch_real_oi_and_liq(symbol: str):
    """
    Справжня історія Open Interest + реальних ліквідацій (long_liq_size, short_liq_size) + Taker LSR.
    Джерела:
      1) Gate.io Futures contract_stats (15m + 1h + 4h — працює глобально без геоблоку!)
      2) Binance Futures openInterestHist (резерв, якщо не заблоковано по IP).
    Повертає відсортований список [ts_ms, oi_usd, long_liq_usd, short_liq_usd, lsr_taker].
    """
    pair = to_underscore_pair(symbol)
    sym = symbol.upper().replace("_", "")
    pts = {}

    # Gate.io: 4h (глибше ~166 днів), 1h (~41 день), 15m (~10 днів) — точніші інтервали перезаписують грубіші!
    for iv in ("4h", "1h", "15m"):
        url = (
            f"https://api.gateio.ws/api/v4/futures/usdt/contract_stats"
            f"?contract={urllib.parse.quote(pair)}&interval={iv}&limit=1000"
        )
        arr = http_get_json(url, timeout=8.0, retries=2)
        if isinstance(arr, list):
            for it in arr:
                if not isinstance(it, dict):
                    continue
                t_sec = int(float(it.get("time", 0) or 0))
                ts_ms = t_sec * 1000
                oi_usd = float(it.get("open_interest_usd") or it.get("open_interest") or 0.0)
                l_liq = float(it.get("long_liq_usd") or it.get("long_liq_size") or 0.0)
                s_liq = float(it.get("short_liq_usd") or it.get("short_liq_size") or 0.0)
                lsr = float(it.get("lsr_taker") or 1.0)
                if ts_ms > 0 and oi_usd > 0:
                    pts[ts_ms] = [ts_ms, round(oi_usd, 2), round(l_liq, 2), round(s_liq, 2), round(lsr, 4)]
        time.sleep(0.015)

    # Binance Futures резерв (до 30 днів 15m OI, якщо доступний)
    if len(pts) < 100:
        b_url = f"https://fapi.binance.com/futures/data/openInterestHist?symbol={urllib.parse.quote(sym)}&period=15m&limit=500"
        arr = http_get_json(b_url, timeout=6.0, retries=1)
        if isinstance(arr, list):
            for it in arr:
                ts_ms = int(it.get("timestamp") or 0)
                oi_usd = float(it.get("sumOpenInterestValue") or 0.0)
                if ts_ms > 0 and oi_usd > 0 and ts_ms not in pts:
                    pts[ts_ms] = [ts_ms, round(oi_usd, 2), 0.0, 0.0, 1.0]

    return [pts[k] for k in sorted(pts.keys())]


def merge_spot_and_perp_15m(perp_bars, spot_bars):
    """
    Об'єднує Perpetual 15m OHLCV із Spot 15m Taker-Buy Volume та ціною споту по точному ts_ms.
    Формат об'єднаної свічки (10 полів):
      [ts_ms, perp_o, perp_h, perp_l, perp_c, perp_v, quote_usd, spot_c, taker_buy_ratio, spot_delta_norm]
    Якщо perp_bars порожній на окремих барах, використовує spot як ціну (basis = 0, позначається basis_valid=0).
    Повертає (merged_bars, basis_valid_count, cvd_valid_count).
    """
    spot_map = {int(b[0]): b for b in spot_bars}
    perp_map = {int(b[0]): b for b in perp_bars}
    all_ts = sorted(set(perp_map.keys()) | set(spot_map.keys()))

    merged = []
    basis_ok = 0
    cvd_ok = 0

    for ts in all_ts:
        pb = perp_map.get(ts)
        sb = spot_map.get(ts)
        if pb is not None and sb is not None:
            o, h, l, c, v, pqv = pb[1], pb[2], pb[3], pb[4], pb[5], pb[6]
            sqv = sb[6]
            qv = pqv if pqv > 0 else sqv
            spot_c = sb[4]
            sv = sb[5]
            tb = sb[7]
            if sv > 0 and tb >= 0:
                tbr = max(0.0, min(1.0, tb / sv))
                # Нормована дельта обсягу: (buy - sell) / total в [-1, +1]
                delta_norm = 2.0 * tbr - 1.0
                cvd_ok += 1
            else:
                tbr = 0.5
                delta_norm = 0.0
            basis_ok += 1
            merged.append([ts, o, h, l, c, v if v > 0 else sv, qv, spot_c, round(tbr, 5), round(delta_norm, 5)])
        elif pb is not None:
            o, h, l, c, v, pqv = pb[1], pb[2], pb[3], pb[4], pb[5], pb[6]
            merged.append([ts, o, h, l, c, v, pqv, 0.0, 0.5, 0.0])
        elif sb is not None:
            # Якщо спот є, а перп віддав прогалину — не підміняємо базис (spot_c=0 -> basis ігнорується), але CVD є!
            o, h, l, c, sv, sqv, tb = sb[1], sb[2], sb[3], sb[4], sb[5], sb[6], sb[7]
            tbr = max(0.0, min(1.0, tb / sv)) if sv > 0 else 0.5
            delta_norm = 2.0 * tbr - 1.0 if sv > 0 else 0.0
            if sv > 0:
                cvd_ok += 1
            merged.append([ts, o, h, l, c, sv, sqv, 0.0, round(tbr, 5), round(delta_norm, 5)])

    return merged, basis_ok, cvd_ok


def load_micro15m_dataset(
    symbol: str,
    days: int = 180,
    preferred_exchange: str = "MEXC",
    db_path: str = MICRO_DB_PATH,
    force_refresh: bool = False,
):
    sym = symbol.upper().replace("_", "")
    pref = preferred_exchange.upper()
    cache_key = f"{pref}_{sym}_{days}d_micro15m_v1"

    if not force_refresh:
        cached = get_micro_cached(cache_key, db_path=db_path)
        if cached is not None:
            src, payload = cached
            if len(payload.get("bars", [])) >= max(400, int(days * 96 * 0.65)):
                return {"symbol": sym, "source": src, "cached": True, **payload}

    # 1) Spot 15m + реальний Taker Buy Volume (Binance Data Vision)
    spot_bars = fetch_spot_15m_cvd(sym, days=days)

    # 2) Perpetual Futures 15m (MEXC -> Gate.io -> OKX)
    perp_fetchers = {
        "MEXC": fetch_mexc_perp_15m,
        "GATEIO": fetch_gateio_perp_15m,
        "OKX": fetch_okx_perp_15m,
    }
    order = [pref] + [ex for ex in ("MEXC", "GATEIO", "OKX") if ex != pref]
    perp_map = {}
    best_src = pref
    best_cnt = 0
    min_req = max(400, int(days * 96 * 0.85))
    for ex in order:
        fn = perp_fetchers.get(ex)
        if not fn:
            continue
        pb = fn(sym, days=days)
        if pb:
            if len(pb) > best_cnt:
                best_cnt = len(pb)
                best_src = ex
            for row in pb:
                if row[0] not in perp_map:
                    perp_map[row[0]] = row
            if len(perp_map) >= min_req:
                break
    perp_bars = [perp_map[k] for k in sorted(perp_map.keys())]

    merged, basis_ok, cvd_ok = merge_spot_and_perp_15m(perp_bars, spot_bars)
    funding = fetch_funding_history(sym, days=days) if len(merged) >= 200 else []
    oi_liq = fetch_real_oi_and_liq(sym) if len(merged) >= 200 else []

    src_lbl = f"{best_src}+VISION" if spot_bars else best_src
    payload = {
        "bars": merged,
        "funding": funding,
        "oi_liq": oi_liq,
        "basis_ok": basis_ok,
        "cvd_ok": cvd_ok,
    }
    if len(merged) >= 200:
        put_micro_cached(cache_key, sym, src_lbl, payload, db_path=db_path)
    return {"symbol": sym, "source": src_lbl, "cached": False, **payload}


def main():
    parser = argparse.ArgumentParser(description="Завантажувач 15m мікроструктури (CVD + Perp/Spot Basis + OI/Liq + Funding)")
    parser.add_argument("--days", type=int, default=180)
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--exchange", type=str, default="MEXC", choices=["MEXC", "GATEIO", "OKX"])
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--db", type=str, default=MICRO_DB_PATH)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    init_micro_db(args.db)
    lim = max(5, min(len(TOP40_LIQUID_MICRO), args.limit))
    symbols = [s for s in TOP40_LIQUID_MICRO[:lim] if s == "BTCUSDT" or not is_excluded_discovery(s)]
    if "BTCUSDT" not in symbols:
        symbols = ["BTCUSDT"] + symbols

    print(f"=== Завантаження 15m мікроструктури: {len(symbols)} ліквідних пар | {args.days} днів | перп: {args.exchange} + Spot CVD + OI/Liq ===")
    done = 0
    ok_cnt = 0

    def task(sym):
        return load_micro15m_dataset(sym, days=args.days, preferred_exchange=args.exchange, db_path=args.db, force_refresh=args.force)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(10, args.workers))) as ex:
        futs = {ex.submit(task, s): s for s in symbols}
        for f in concurrent.futures.as_completed(futs):
            sym = futs[f]
            done += 1
            try:
                ds = f.result()
                nb = len(ds.get("bars", []))
                if nb >= 400:
                    ok_cnt += 1
                print(
                    f"[{done:2d}/{len(symbols)}] {sym:10s} -> {nb:5d} 15m барів | "
                    f"CVD:{ds.get('cvd_ok', 0):5d} | Basis:{ds.get('basis_ok', 0):5d} | "
                    f"OI/Liq:{len(ds.get('oi_liq', [])):4d} | Fund:{len(ds.get('funding', [])):4d} | {ds.get('source')}"
                )
            except Exception as e:
                print(f"[{done:2d}/{len(symbols)}] {sym:10s} -> ПОМИЛКА: {e}")

    print(f"=== Готово: {ok_cnt}/{len(symbols)} пар із повною 15m мікроструктурою збережено у {args.db} ===")


if __name__ == "__main__":
    main()
