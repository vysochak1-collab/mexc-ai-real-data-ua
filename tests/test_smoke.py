#!/usr/bin/env python3
"""
Автоматичний димовий тест (unit-test) для Раунду 10 (v27.11):
  - перевірка merge_spot_and_perp_15m (CVD + Perp/Spot Basis) та SQLite кешу micro15m_cache
  - перевірка 10 стратегій на 15m, стрес-тесту комісій та 24/7 проти нічного сну.
"""

import math
import os
import sys
import tempfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

from fetch_microstructure_15m import (
    TOP40_LIQUID_MICRO,
    init_micro_db,
    merge_spot_and_perp_15m,
    put_micro_cached,
)
from microstructure_15m_lab import (
    format_micro_md,
    precompute_micro15m_series,
    run_micro15m_lab,
)


def make_micro_bars(seed_shift: float, count: int = 1200):
    base_ts = 1765497600000 - count * 900_000
    px = 100.0 + seed_shift * 15.0
    perp, spot, oi_liq = [], [], []
    for i in range(count):
        wave = math.sin((i + seed_shift) / 14.0) * 0.008 + math.cos((i + seed_shift) / 37.0) * 0.005
        op = px
        cl = max(1.0, op * (1.0 + wave))
        hi = max(op, cl) * 1.006
        lo = min(op, cl) * 0.994
        vol = 5000.0 + abs(wave) * 180000.0
        ts = base_ts + i * 900_000
        # Штучний базис коливається ±35 bps для перевірки M3/M4
        basis_frac = math.sin(i / 25.0 + seed_shift) * 0.0038
        sp_c = cl / (1.0 + basis_frac)
        tb = vol * (0.5 + 0.35 * math.sin(i / 6.0 + seed_shift))
        perp.append([ts, op, hi, lo, cl, vol, vol * cl])
        spot.append([ts, op, hi, lo, sp_c, vol, vol * sp_c, tb, tb * sp_c])
        if i % 4 == 0:
            oi_liq.append([ts, 50_000_000.0 * (1.0 + 0.03 * math.cos(i / 18.0)), 80_000.0 if wave < -0.009 else 0.0, 0.0, 1.0])
        px = cl
    merged, b_ok, c_ok = merge_spot_and_perp_15m(perp, spot)
    assert b_ok == count and c_ok == count
    return merged, oi_liq


def main():
    assert len(TOP40_LIQUID_MICRO) == 40
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "micro.db")
        init_micro_db(db_path)
        btc_bars, btc_oi = make_micro_bars(0.0, 1200)
        put_micro_cached("TEST_BTC_15m", "BTCUSDT", "TEST", {"bars": btc_bars, "funding": [], "oi_liq": btc_oi}, db_path=db_path)
        btc_s = precompute_micro15m_series(btc_bars, [], btc_oi)

        coin_models = []
        for idx, sym in enumerate(["ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "SUIUSDT"], 1):
            mb, moi = make_micro_bars(float(idx), 1200)
            coin_models.append({"symbol": sym, "source": "TEST", "s": precompute_micro15m_series(mb, [], moi)})

        solo, ports, risks, mext, _ = run_micro15m_lab(btc_s, coin_models, days=12, deposit=1000.0, risk_pct=1.50)
        assert len(solo) == 10, f"Очікувалося 10 соло-стратегій, отримано {len(solo)}"
        assert len(ports) == 4, f"Очікувалося 4 портфелі/стреси, отримано {len(ports)}"
        assert len(risks) == 6, f"Очікувалося 6 профілів ризику, отримано {len(risks)}"
        md = format_micro_md(
            solo, ports, risks,
            {"біржа": "MEXC", "днів": 12, "днів_факт": 12, "період_btc": "test", "свічок_btc": 1200,
             "запитано_монет": 5, "активних_монет": 5, "усього_свічок": 7200,
             "cvd_pct": 100.0, "basis_pct": 100.0, "oi_pct": 100.0},
            mext,
        )
        assert "Раунд 10 (v27.11)" in md and "M3_BASIS_SNAPBACK" in md and "MICRO-C" in md
    print("OK: Усі димові тести Раунду 10 (v27.11: 15m CVD + Basis + Real OI/Liq + 24/7 Бот + Стрес комісій) пройшли без помилок!")


if __name__ == "__main__":
    main()
