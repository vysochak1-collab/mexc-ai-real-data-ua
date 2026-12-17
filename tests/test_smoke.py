#!/usr/bin/env python3
"""
Автоматичний димовий тест (unit-test) для перевірки бази SQLite,
блокування сировини (UKOIL, NGASUSDT) та Раунду 7 (v27.8: FVG 1H + S1 SHORT аудит).
"""

import math
import os
import sys
import tempfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

from fetch_real_data import init_db, is_excluded_discovery, load_coins_config, put_cached
from fvg_entry_lab import format_fvg_md, run_fvg_lab
from run_backtest import is_excluded_tradfi, precompute_series
from trend_lab import sliding_max_prev, sliding_min_prev


def make_test_bars(seed_shift: float, count: int = 420):
    base_ts = 1765497600000
    px = 100.0 + seed_shift * 10.0
    bars = []
    for i in range(count):
        wave = math.sin((i + seed_shift) / 8.0) * 0.016 + math.cos((i + seed_shift) / 21.0) * 0.011
        op = px
        cl = max(1.0, op * (1.0 + wave))
        hi = max(op, cl) * 1.009
        lo = min(op, cl) * 0.991
        vol = 1000.0 + abs(wave) * 90000.0
        bars.append([base_ts + i * 3_600_000, op, hi, lo, cl, vol])
        px = cl
    return bars


def main():
    cfg_coins = load_coins_config()
    assert len(cfg_coins["усі_100"]) == 100
    assert len(cfg_coins["усі_250"]) == 250
    for bad in ("UKOILUSDT", "NGASUSDT", "NATGASUSDT", "SAMSUNGSTOCKUSDT", "NVIDIAUSDT"):
        assert is_excluded_tradfi(bad) and is_excluded_discovery(bad), f"Не заблоковано {bad}"
    assert not is_excluded_tradfi("ORDIUSDT") and not is_excluded_discovery("ORDIUSDT")

    arr = [3.0, 1.0, 5.0, 2.0, 8.0, 4.0, 6.0, 2.0, 1.0]
    smax = sliding_max_prev(arr, 3)
    smin = sliding_min_prev(arr, 3)
    for i in range(1, len(arr)):
        win = arr[max(0, i - 3) : i]
        assert smax[i] == max(win) and smin[i] == min(win)

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test.db")
        init_db(db_path)
        btc_bars = make_test_bars(0.0, 420)
        put_cached("MEXC_BTCUSDT_30d_ua_v2", "TEST", {"bars": btc_bars, "funding": []}, db_path=db_path)
        btc_s = precompute_series(btc_bars, [])
        coin_models = []
        for idx, sym in enumerate(cfg_coins["усі_250"][:10], 1):
            b = make_test_bars(float(idx), 420)
            coin_models.append({"symbol": sym, "source": "TEST", "s": precompute_series(b, [])})

        rows, r_rows, win, _ = run_fvg_lab(btc_s, coin_models, days=30, deposit=1000.0, risk_pct=1.50)
        assert len(rows) == 12, f"Очікувалося 12 конфігурацій, отримано {len(rows)}"
        assert len(r_rows) == 9, f"Очікувалося 9 ризик-профілів, отримано {len(r_rows)}"
        md = format_fvg_md(
            rows, r_rows, win,
            {"біржа": "MEXC", "днів": 30, "період_btc": "2026-11-16 .. 2026-12-16", "свічок_btc": 420, "місяців_btc": 2,
             "запитано_монет": 250, "активних_монет": 10, "усього_свічок": 420 * 11},
        )
        assert "Раунд 7 (v27.8)" in md and "S1S-B" in md
    print("OK: Усі димові тести Раунду 7 (v27.8: 12 конфігурацій FVG + S1 SHORT, 9 ризиків, блок NGASUSDT) пройшли без помилок!")


if __name__ == "__main__":
    main()
