#!/usr/bin/env python3
"""
Автоматичний димовий тест (unit-test) для перевірки бази SQLite,
індикаторів, A/B-порівняння v26.6 vs v26.8 та генерації CSV/JSON/Markdown звітів.
"""

import json
import math
import os
import sys
import tempfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

from fetch_real_data import init_db, load_coins_config, put_cached
from run_backtest import CONFIG_BRAIN, is_excluded_tradfi, precompute_series, run_scenario, write_outputs
from replay_journal_ua import evaluate_record_v268


def make_test_bars(seed_shift: float, count: int = 360):
    base_ts = 1765497600000
    px = 100.0 + seed_shift * 10.0
    bars = []
    for i in range(count):
        wave = math.sin((i + seed_shift) / 8.0) * 0.012 + math.cos((i + seed_shift) / 21.0) * 0.008
        op = px
        cl = max(1.0, op * (1.0 + wave))
        hi = max(op, cl) * 1.007
        lo = min(op, cl) * 0.993
        vol = 1000.0 + abs(wave) * 90000.0
        bars.append([base_ts + i * 3_600_000, op, hi, lo, cl, vol])
        px = cl
    return bars


def main():
    cfg_coins = load_coins_config()
    assert len(cfg_coins["усі_100"]) == 100, "У конфігу має бути рівно 100 монет"
    with open(CONFIG_BRAIN, "r", encoding="utf-8") as f:
        brain = json.load(f)
    assert len(brain["longWeights"]) == 40
    assert is_excluded_tradfi("SAMSUNGSTOCKUSDT") and is_excluded_tradfi("KORUUSDT") and is_excluded_tradfi("ANTHROPICUSDT")
    assert not is_excluded_tradfi("ZECUSDT")

    # Перевірка фільтрації невалідного запису (SHORT за SL проти бичачого BTC)
    bad_rec = {
        "direction": "SHORT", "session": "NY_OPEN", "fundingBps": 0.2,
        "aiProb": 0.58, "expectedEvR": 0.05, "userEntryPrice": 1.05, "slPrice": 1.02,
        "setupValid": False,
        "features": [0.5, 3.8, 0.5, 0.02, 0.1, 0.0, 0.0, 0.0, 0.0, 0.2, -0.6, 0.4, 0.0, 0.0, 0.0, 1.0, 0.5, 0.0, 0.5, 0.0, 0, 0, 1, 0, 0.0, 0.0, 0.0, 0.0, 0.5, 0.0, 0.0, 0.0],
    }
    _, blocks = evaluate_record_v268(bad_rec)
    assert len(blocks) >= 4, f"Очікувалося блокування за кількома правилами, отримано: {blocks}"

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "test.db")
        init_db(db_path)
        btc_bars = make_test_bars(0.0, 320)
        put_cached("MEXC_BTCUSDT_30d_ua_v1", "TEST", {"bars": btc_bars, "funding": []}, db_path=db_path)
        btc_s = precompute_series(btc_bars, [])
        coin_models = []
        for idx, sym in enumerate(cfg_coins["усі_100"][:5], 1):
            b = make_test_bars(float(idx), 320)
            coin_models.append({"symbol": sym, "source": "TEST", "s": precompute_series(b, [])})

        base_cfg = {
            "days": 30, "deposit": 1000.0, "risk_pct": 1.5,
            "max_slots": 4, "daily_cap": 7, "prob_thr": 0.50, "min_ev": -0.5,
            "min_rr": 1.0, "ladder": True, "trail": True, "funding": True,
            "macro_guard": True, "btc_guard": True, "sleep_guard": False,
            "entry_slip": 0.0002, "stop_slip": 0.0005, "allowed_strategies": None,
            "maker_fee": 0.0, "taker_fee": 0.0002, "reinvest_share": 0.0,
        }
        c6 = dict(base_cfg, label="Тест v26.6", strategy_version="v26.6")
        c8 = dict(base_cfg, label="Тест v26.8", strategy_version="v26.8")
        c9 = dict(base_cfg, label="Тест v26.9 Optimal", strategy_version="v26.9", risk_pct=1.75, reinvest_share=0.25, dd_shield_at=0.20)
        c10 = dict(base_cfg, label="Тест v27.0 PRO", strategy_version="v27.0", risk_pct=1.75, reinvest_share=0.25, dd_shield_at=0.20, prob_thr=0.59, daily_cap=4, max_slots=4)
        r6 = run_scenario(btc_s, coin_models, brain, c6)
        r8 = run_scenario(btc_s, coin_models, brain, c8)
        r9 = run_scenario(btc_s, coin_models, brain, c9)
        r10 = run_scenario(btc_s, coin_models, brain, c10)
        rep = {
            "мета": {
                "версія": "test-ab", "дата_utc": "2026-12-13 00:00:00 UTC", "біржа": "MEXC",
                "днів": 30, "запитано_монет": 5, "активних_монет": 5,
                "усього_свічок": 320 * 6, "джерела": {"TEST": 6},
            },
            "основний_сценарій": r10,
            "порівняння_сценаріїв": [
                {k: v for k, v in r10.items() if k not in ("угоди", "тижні")},
                {k: v for k, v in r9.items() if k not in ("угоди", "тижні")},
                {k: v for k, v in r8.items() if k not in ("угоди", "тижні")},
                {k: v for k, v in r6.items() if k not in ("угоди", "тижні")},
            ],
        }
        md = write_outputs(rep, tmp)
        assert os.path.exists(os.path.join(tmp, "latest_report.json"))
        assert os.path.exists(os.path.join(tmp, "trades_real.csv"))
        assert os.path.exists(os.path.join(tmp, "weekly_real.csv"))
        assert os.path.exists(os.path.join(tmp, "summary_ua.md"))
        assert "v27.0 vs v26.9 vs v26.8 vs v26.6" in md and "Розбивка по напрямках" in md and "Розбивка по сесіях" in md
    print("OK: Усі димові та A/B тести (v27.0 PRO vs v26.9 vs v26.8 vs v26.6) пройшли без помилок!")


if __name__ == "__main__":
    main()
