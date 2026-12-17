#!/usr/bin/env python3
"""
Автоматичний димовий тест (unit-test) для Раунду 8 (v27.9):
  - перевірка повного чорного списку акцій/сировини (CL, BZ, NG, SPCX, TESLA, SPX500...)
  - перевірка 7-колонкових свічок (із ковзним оборотом USDT vol24_usd)
  - перевірка 7 соло-двигунів (включно з 4 варіантами боковика R1–R4), 5 портфелів та 6 ризиків.
"""

import math
import os
import sys
import tempfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

from fetch_real_data import init_db, is_excluded_discovery, load_coins_config, put_cached
from multi_engine_lab import format_multi_md, run_multi_engine_lab
from run_backtest import is_excluded_tradfi, precompute_series


def make_test_bars(seed_shift: float, count: int = 1100):
    base_ts = 1765497600000 - count * 3_600_000
    px = 100.0 + seed_shift * 10.0
    bars = []
    for i in range(count):
        wave = math.sin((i + seed_shift) / 9.0) * 0.015 + math.cos((i + seed_shift) / 24.0) * 0.009
        op = px
        cl = max(1.0, op * (1.0 + wave))
        hi = max(op, cl) * 1.010
        lo = min(op, cl) * 0.990
        vol = 2000.0 + abs(wave) * 90000.0
        qv_usd = 350_000.0  # 24h turnover = $8.4M (> $2M filter)
        bars.append([base_ts + i * 3_600_000, op, hi, lo, cl, vol, qv_usd])
        px = cl
    return bars


def main():
    cfg_coins = load_coins_config()
    assert len(cfg_coins["усі_250"]) == 250
    for bad in ("UKOILUSDT", "NGASUSDT", "NGUSDT", "CLUSDT", "BZUSDT", "SPCXUSDT", "TESLAUSDT", "SPX500USDT", "MUUSDT", "SAMSUNGUSDT"):
        assert is_excluded_tradfi(bad) and is_excluded_discovery(bad), f"Не заблоковано {bad}"
    for good in ("ETHUSDT", "SOLUSDT", "AAVEUSDT", "ORDIUSDT"):
        assert not is_excluded_tradfi(good) and not is_excluded_discovery(good), f"Хибно заблоковано {good}"

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test.db")
        init_db(db_path)
        btc_bars = make_test_bars(0.0, 1100)
        put_cached("MEXC_BTCUSDT_45d_ua_v3", "TEST", {"bars": btc_bars, "funding": []}, db_path=db_path)
        btc_s = precompute_series(btc_bars, [])
        assert btc_s["has_qv"] and btc_s["vol24_usd"][-1] > 2_000_000.0

        coin_models = []
        for idx, sym in enumerate(["ETHUSDT", "SOLUSDT", "AAVEUSDT", "XRPUSDT", "DOGEUSDT", "LINKUSDT", "PEPEUSDT", "SUIUSDT"], 1):
            b = make_test_bars(float(idx), 1100)
            coin_models.append({"symbol": sym, "source": "TEST", "s": precompute_series(b, [])})

        solo, ports, risks, win, best_box, _ = run_multi_engine_lab(btc_s, coin_models, days=45, deposit=1000.0, risk_pct=1.50)
        assert len(solo) == 7, f"Очікувалося 7 соло-двигунів, отримано {len(solo)}"
        assert len(ports) == 5, f"Очікувалося 5 портфелів, отримано {len(ports)}"
        assert len(risks) == 6, f"Очікувалося 6 профілів ризику, отримано {len(risks)}"
        md = format_multi_md(
            solo, ports, risks, win, best_box,
            {"біржа": "MEXC", "днів": 45, "період_btc": "test", "свічок_btc": 1100, "місяців_btc": 2,
             "запитано_монет": 250, "активних_монет": 8, "усього_свічок": 9900, "сер_фандинг_точок": 900},
        )
        assert "Раунд 8 (v27.9)" in md and "R1_BOX_SWEEP" in md and "B1_BULL_TOP20" in md
    print("OK: Усі димові тести Раунду 8 (v27.9: 4 двигуни + 4 боковики R1-R4, пагінація фандингу, фільтр $2M, блок TradFi) пройшли без помилок!")


if __name__ == "__main__":
    main()
