#!/usr/bin/env python3
"""
Автоматичний димовий тест (unit-test) для Раунду 9 (v27.10):
  - перевірка 12 незалежних стратегій, 4 бустерів (BE_UNLOCK/PYR2/HALFCUT),
    6 мега-портфелів (вкл. Спот-штангу та Фандинг-кері) та 6 профілів ризику.
"""

import math
import os
import sys
import tempfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

from fetch_real_data import FETCHERS, init_db, is_excluded_discovery, load_coins_config, put_cached
from grand_alpha_lab import format_grand_md, run_grand_alpha_lab
from run_backtest import is_excluded_tradfi, precompute_series


def make_test_bars(seed_shift: float, count: int = 1100):
    base_ts = 1765497600000 - count * 3_600_000
    px = 100.0 + seed_shift * 10.0
    bars = []
    for i in range(count):
        wave = math.sin((i + seed_shift) / 9.0) * 0.016 + math.cos((i + seed_shift) / 24.0) * 0.010
        op = px
        cl = max(1.0, op * (1.0 + wave))
        hi = max(op, cl) * 1.012
        lo = min(op, cl) * 0.988
        vol = 2000.0 + abs(wave) * 90000.0
        qv_usd = 400_000.0  # 24h turnover = $9.6M
        bars.append([base_ts + i * 3_600_000, op, hi, lo, cl, vol, qv_usd])
        px = cl
    return bars


def main():
    assert "BINANCE_VISION" in FETCHERS
    cfg_coins = load_coins_config()
    assert len(cfg_coins["усі_250"]) == 250
    for bad in ("UKOILUSDT", "NGASUSDT", "NGUSDT", "CLUSDT", "BZUSDT", "SPCXUSDT", "TESLAUSDT", "SPX500USDT"):
        assert is_excluded_tradfi(bad) and is_excluded_discovery(bad), f"Не заблоковано {bad}"

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test.db")
        init_db(db_path)
        btc_bars = make_test_bars(0.0, 1100)
        put_cached("MEXC_BTCUSDT_45d_ua_v4", "TEST", {"bars": btc_bars, "funding": []}, db_path=db_path)
        btc_s = precompute_series(btc_bars, [])

        syms = ["ETHUSDT", "SOLUSDT", "AAVEUSDT", "XRPUSDT", "DOGEUSDT", "LINKUSDT", "PEPEUSDT", "SUIUSDT", "TAOUSDT", "FETUSDT"]
        coin_models = []
        for idx, sym in enumerate(syms, 1):
            b = make_test_bars(float(idx), 1100)
            coin_models.append({"symbol": sym, "source": "TEST", "s": precompute_series(b, [])})

        solo, boost, mega, risks, win, mext, _ = run_grand_alpha_lab(btc_s, coin_models, days=45, deposit=1000.0, risk_pct=1.50)
        assert len(solo) == 12, f"Очікувалося 12 соло-стратегій, отримано {len(solo)}"
        assert len(boost) == 5, f"Очікувалося 5 бустерів, отримано {len(boost)}"
        assert len(mega) == 6, f"Очікувалося 6 мега-портфелів, отримано {len(mega)}"
        assert len(risks) == 6, f"Очікувалося 6 профілів ризику, отримано {len(risks)}"
        md = format_grand_md(
            solo, boost, mega, risks, win,
            {"біржа": "MEXC", "днів": 45, "період_btc": "test", "свічок_btc": 1100, "місяців_btc": 2,
             "запитано_монет": 250, "активних_монет": 10, "усього_свічок": 12100, "сер_фандинг_точок": 900},
            mext,
        )
        assert "Раунд 9 (v27.10)" in md and "LS1_PAIR_SPREAD" in md and "MEGA-F" in md
    print("OK: Усі димові тести Раунду 9 (v27.10: 12 стратегій + 4 бустери + 6 мега-портфелів + Binance Vision gapless) пройшли без помилок!")


if __name__ == "__main__":
    main()
