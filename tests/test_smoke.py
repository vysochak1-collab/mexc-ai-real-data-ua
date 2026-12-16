#!/usr/bin/env python3
"""
Автоматичний димовий тест (unit-test) для перевірки бази SQLite,
пулу 250 монет, O(n) Donchian-каналів та Раунду 3 (trend_lab.py).
"""

import json
import math
import os
import sys
import tempfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

from fetch_real_data import init_db, is_excluded_discovery, load_coins_config, put_cached
from run_backtest import is_excluded_tradfi, precompute_series
from trend_lab import (
    format_trend_lab_md,
    run_trend_lab,
    sliding_max_prev,
    sliding_min_prev,
)


def make_test_bars(seed_shift: float, count: int = 360):
    base_ts = 1765497600000
    px = 100.0 + seed_shift * 10.0
    bars = []
    for i in range(count):
        wave = math.sin((i + seed_shift) / 8.0) * 0.015 + math.cos((i + seed_shift) / 21.0) * 0.010
        op = px
        cl = max(1.0, op * (1.0 + wave))
        hi = max(op, cl) * 1.008
        lo = min(op, cl) * 0.992
        vol = 1000.0 + abs(wave) * 90000.0
        bars.append([base_ts + i * 3_600_000, op, hi, lo, cl, vol])
        px = cl
    return bars


def main():
    cfg_coins = load_coins_config()
    assert len(cfg_coins["усі_100"]) == 100, "У coins_100.json має бути 100 монет"
    assert len(cfg_coins["усі_250"]) == 250, "У coins_250.json має бути 250 монет"
    assert len(set(cfg_coins["усі_250"])) == 250, "Усі 250 монет мають бути унікальними"
    assert is_excluded_tradfi("SAMSUNGSTOCKUSDT") and is_excluded_discovery("NVIDIAUSDT") and is_excluded_discovery("BTCUSDT")
    assert not is_excluded_tradfi("ORDIUSDT") and not is_excluded_discovery("ORDIUSDT")

    arr = [3.0, 1.0, 5.0, 2.0, 8.0, 4.0, 6.0, 2.0, 1.0]
    smax = sliding_max_prev(arr, 3)
    smin = sliding_min_prev(arr, 3)
    for i in range(1, len(arr)):
        win = arr[max(0, i - 3) : i]
        assert smax[i] == max(win), f"smax mismatch at {i}: {smax[i]} vs {max(win)}"
        assert smin[i] == min(win), f"smin mismatch at {i}: {smin[i]} vs {min(win)}"

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test.db")
        init_db(db_path)
        btc_bars = make_test_bars(0.0, 320)
        put_cached("MEXC_BTCUSDT_30d_ua_v1", "TEST", {"bars": btc_bars, "funding": []}, db_path=db_path)
        btc_s = precompute_series(btc_bars, [])
        coin_models = []
        for idx, sym in enumerate(cfg_coins["усі_250"][:8], 1):
            b = make_test_bars(float(idx), 320)
            coin_models.append({"symbol": sym, "source": "TEST", "s": precompute_series(b, [])})

        s_rows, r_rows, win, _ = run_trend_lab(btc_s, coin_models, days=30, deposit=1000.0, risk_pct=1.75)
        assert len(s_rows) == 12, f"Очікувалося 12 варіантів, отримано {len(s_rows)}"
        assert len(r_rows) == 10, f"Очікувалося 10 ризик-профілів, отримано {len(r_rows)}"
        assert "без_топ1_r" in win and "без_топ3_r" in win
        md = format_trend_lab_md(
            s_rows, r_rows, win,
            {"біржа": "MEXC", "днів": 30, "запитано_монет": 250, "активних_монет": 8, "усього_свічок": 320 * 9, "джерела": {"TEST": 9}},
        )
        assert "Раунд 3 — Контрольний тест" in md and "Без ТОП-1 / ТОП-3" in md
    print("OK: Усі димові тести (250 монет, O(n) Donchian, Раунд 3) пройшли без помилок!")


if __name__ == "__main__":
    main()
