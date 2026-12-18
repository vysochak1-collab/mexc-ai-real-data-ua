#!/usr/bin/env python3
"""
Раунд 9 (v27.10) — ВЕЛИКИЙ ТУРНІР УСІХ 16 ІДЕЙ (3 роки, до 250 монет, MEXC, UA).

Усі 12 незалежних стратегій, 4 портфельні бустери та 2 режими роботи вільного кешу
перевіряються строго каузально (без заглядання вперед) на реальних 1H свічках + повному 8h фандингу
+ ковзному фільтрі обороту >= $2M/24h + 0 акцій/сировини:

  Таблиця 1 (12 соло-стратегій):
    1. S1_SHORT           — База (S1_4H_SQUEEZE SHORT + піраміда +0.5R)
    2. B1_BULL_ALT_GATE   — Бичий тренд LONG ТОП-20 + фільтр альтсезону (BTC > EMA50_1D і ETH/BTC або SOL/BTC > EMA20_1D)
    3. FLAG_CONT_4H       — Прапор продовження LONG (ТОП-30, імпульс +9% -> суха консолідація 12-36h -> пробій)
    4. B2_FLUSH_TOP60     — Розширена капітуляція LONG (ТОП-60 >= $5M, вихід 24h)
    5. LS1_PAIR_SPREAD    — Парний спред Сильний LONG / Слабкий SHORT (ринково-нейтральний, RS_7D, 72h)
    6. POST_LISTING_SHORT — Шорт нових лістингів після першого зламу (вік 72h..600h, трейл 3.0 ATR)
    7. WEEKEND_CME_GAP    — Недільний CME-геп на BTC/ETH/SOL (>= 1.8% від п'ятниці 21:00 UTC)
    8. F1_FUND_EXTREME    — Екстремуми реального 8h фандингу (<= -3.5bp LONG / >= +4.5bp SHORT)
    9. UPTHRUST_4H_SHORT  — Хибний пробій 7-денного хаю (168H High + верхній хвіст >= 35% -> SHORT)
   10. LIQ_WICK_SNIPER    — 0% Maker підбір шпильок ліквідацій на ТОП-10 (пролив >= 2.6 ATR -> відскок 8h)
   11. SECTOR_LAG_ROT     — Наздоганяння всередині сектору (AI / DeFi / Memes / L1, вихід 24h)
   12. NY_JUDAS_SWING     — Сесійна пастка відкриття США 13:00-15:00 UTC на ТОП-6 (ТОП-6 ліквідних)

  Таблиця 2 (4 портфельні бустери на базі S1_SHORT):
    - BE_SLOT_UNLOCK      (позиція в БУ звільняє слот ризику)
    - PYRAMID_2STEP       (2-ступенева піраміда: +0.5R на +1.8R і ще +0.5R на +3.5R)
    - HALF_RISK_CUT       (зріз ризику до -0.4R при досягненні +1.2R)
    - ALL_3_BOOSTERS      (усі 3 разом)

  Таблиця 3 (6 Мега-портфелів):
    - MEGA_A: Авто-відбір усіх прибуткових стратегій (PF >= 1.12, Net R >= +8R)
    - MEGA_B: MEGA_A + найкращі бустери + асиметричний ризик
    - MEGA_C: MEGA_B + REGIME_DYNAMIC_RISK (автоперекидання ризику під фазу BTC)
    - MEGA_D: MEGA_C + IDLE_CAPITAL_BARBELL (50% вільних у споті BTC/ETH/SOL при BTC>EMA50_1D, інакше Earn 10%)
    - MEGA_E: MEGA_C + FUNDING_CARRY (50% вільних у дельта-нейтральному фандинг-кері, інакше Earn 8%)
    - MEGA_F: MEGA_C + Гібрид вільного кешу (35% спот-штанга + 25% фандинг-кері)
"""

import argparse
import csv
import datetime
import json
import math
import os
import sqlite3
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

from fetch_real_data import (
    DEFAULT_DB_PATH,
    init_db,
    load_active_universe,
    load_coins_config,
    load_symbol_dataset,
)
from final_router_test import eval_v275_strategy
from multi_engine_lab import (
    TOP20_BULL_LEADERS,
    TOP50_LIQUID_RANGE,
    precompute_btc_daily_bull,
    precompute_multi_features,
)
from regime_tournament import precompute_market_regimes
from run_backtest import (
    REPORTS_DIR,
    detect_session,
    is_excluded_tradfi,
    is_macro_blackout,
    precompute_series,
)
from trend_lab import sliding_max_prev, sliding_min_prev

TOP6_JUDAS = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "SUIUSDT"}
TOP10_WICK = {"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT", "SUIUSDT", "AAVEUSDT", "LINKUSDT", "ADAUSDT"}
TOP30_FLAG = TOP20_BULL_LEADERS | {"SHIBUSDT", "ARBUSDT", "OPUSDT", "INJUSDT", "RENDERUSDT", "FETUSDT", "WIFUSDT", "TRXUSDT", "XLMUSDT", "HBARUSDT"}
TOP60_FLUSH = TOP50_LIQUID_RANGE | {"ORDIUSDT", "JTOUSDT", "EIGENUSDT", "STRKUSDT", "ZKUSDT", "ZROUSDT", "PENDLEUSDT", "PYTHUSDT", "DYDXUSDT", "GMXUSDT"}
CME_COINS = {"BTCUSDT", "ETHUSDT", "SOLUSDT"}

SECTORS = {
    "AI":    ["TAOUSDT", "FETUSDT", "RENDERUSDT", "WLDUSDT", "ARKMUSDT", "VIRTUALUSDT", "GRASSUSDT"],
    "DEFI":  ["AAVEUSDT", "UNIUSDT", "CRVUSDT", "LDOUSDT", "PENDLEUSDT", "ENAUSDT", "ONDOUSDT", "LINKUSDT"],
    "MEMES": ["DOGEUSDT", "PEPEUSDT", "SHIBUSDT", "WIFUSDT", "BONKUSDT", "FLOKIUSDT", "PENGUUSDT", "TURBOUSDT"],
    "L1":    ["SOLUSDT", "SUIUSDT", "AVAXUSDT", "NEARUSDT", "APTUSDT", "TONUSDT", "SEIUSDT", "INJUSDT", "ADAUSDT"],
}
SYM_TO_SECTOR = {}
for _sec, _lst in SECTORS.items():
    for _sym in _lst:
        SYM_TO_SECTOR[_sym] = _sec


def precompute_altseason_gate(btc_s, coin_by_sym):
    """
    Каузальний фільтр альтсезону: перевіряє на закритих 1D барах, чи ETH/BTC або SOL/BTC
    перебуває вище своєї EMA20_1D.
    """
    n = btc_s["n"]
    ts = btc_s["ts"]
    bcl = btc_s["close"]
    alt_bull = [False] * n
    eth_cm = coin_by_sym.get("ETHUSDT")
    sol_cm = coin_by_sym.get("SOLUSDT")

    def build_ratio_bull(cm):
        arr = [False] * n
        if cm is None:
            return arr
        s = cm["s"]
        m = s["ts_to_idx"]
        ema20 = 0.0
        k20 = 2.0 / 21.0
        cur_day = None
        last_ratio = 0.0
        dcnt = 0
        ok = False
        for i in range(n):
            ci = m.get(ts[i])
            if ci is None or bcl[i] <= 0:
                arr[i] = ok
                continue
            r = s["close"][ci] / bcl[i]
            dk = ts[i] // 86_400_000
            if cur_day is not None and dk != cur_day and last_ratio > 0:
                dcnt += 1
                ema20 = last_ratio if dcnt == 1 else (last_ratio * k20 + ema20 * (1.0 - k20))
                ok = (dcnt >= 15) and (last_ratio > ema20)
            cur_day = dk
            last_ratio = r
            arr[i] = ok and (ema20 > 0) and (r > ema20)
        return arr

    eb = build_ratio_bull(eth_cm)
    sb = build_ratio_bull(sol_cm)
    for i in range(n):
        alt_bull[i] = eb[i] or sb[i]
    btc_s["alt_rot_bull"] = alt_bull


def precompute_extra_coin_features(s, btc_start_ts):
    """Додає 168H High (для UPTHRUST) та ознаку свіжого лістингу (для POST_LISTING_SHORT)."""
    precompute_multi_features(s)
    if "don_hi168" in s:
        return
    hi = s["high"]
    lo = s["low"]
    cl = s["close"]
    n = s["n"]
    s["don_hi168"] = sliding_max_prev(hi, 168)
    s["don_lo24"] = sliding_min_prev(lo, 24)
    s["is_new_listing"] = (n > 0) and (s["ts"][0] >= btc_start_ts + 21 * 86_400_000)
    # Ковзний максимум від лістингу (для визначення першого пампу нового лістингу)
    run_max = [0.0] * n
    rm = 0.0
    for i in range(n):
        if hi[i] > rm:
            rm = hi[i]
        run_max[i] = rm
    s["max_since_start"] = run_max


def build_candidate_timeline(btc_s, coin_models, start_bar, min_vol24_usd=2_000_000.0):
    """
    Один строго каузальний прохід по всіх барах [start_bar .. n-1] для генерації
    кандидатів по ВСІХ 12 стратегіях. Прискорює 27 симуляцій у ~20 разів без жодного заглядання вперед!
    """
    btc_ts = btc_s["ts"]
    btc_n = btc_s["n"]
    coin_by_sym = {cm["symbol"]: cm for cm in coin_models}
    # Також додаємо BTC як віртуальну монету для CME_GAP, LIQ_WICK_SNIPER, NY_JUDAS_SWING!
    btc_cm = {"symbol": "BTCUSDT", "source": "BTC", "s": btc_s}
    all_scan_models = [btc_cm] + coin_models

    # Для WEEKEND_CME_GAP запам'ятовуємо п'ятничне закриття (21:00 UTC) для BTC/ETH/SOL
    fri_close = {}
    # Для NY_JUDAS_SWING запам'ятовуємо Asia+London High/Low (00:00..12:00 UTC) поточного дня
    sess_hl = {}

    signals_by_bidx = {}  # b_idx -> list of signal dicts

    for b_idx in range(start_bar, btc_n):
        now_ts = btc_ts[b_idx]
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        hr = dt.hour
        wd = dt.weekday()  # 0=Mon .. 4=Fri, 5=Sat, 6=Sun
        day_k = dt.strftime("%Y-%m-%d")
        sess = detect_session(now_ts)
        cur_reg = btc_s["regime"][b_idx]
        btc_daily_bull = btc_s["daily_bull"][b_idx]
        alt_rot_bull = btc_s["alt_rot_bull"][b_idx]
        btc_r3 = btc_s["r3"][b_idx]
        btc_r168 = math.log(btc_s["close"][b_idx] / max(btc_s["close"][max(0, b_idx - 168)], 1e-6))

        # Оновлюємо п'ятничне закриття CME (п'ятниця 21:00 UTC)
        if wd == 4 and hr == 21:
            for sym_c in CME_COINS:
                cm_c = btc_cm if sym_c == "BTCUSDT" else coin_by_sym.get(sym_c)
                if cm_c is not None:
                    ci_c = cm_c["s"]["ts_to_idx"].get(now_ts)
                    if ci_c is not None:
                        fri_close[sym_c] = cm_c["s"]["close"][ci_c]

        # Оновлюємо Asia+London High/Low для NY_JUDAS_SWING (00:00..12:00 UTC)
        if 0 <= hr <= 12:
            for sym_j in TOP6_JUDAS:
                cm_j = btc_cm if sym_j == "BTCUSDT" else coin_by_sym.get(sym_j)
                if cm_j is None:
                    continue
                ci_j = cm_j["s"]["ts_to_idx"].get(now_ts)
                if ci_j is None:
                    continue
                sj = cm_j["s"]
                key_j = (day_k, sym_j)
                if key_j not in sess_hl:
                    sess_hl[key_j] = [sj["high"][ci_j], sj["low"][ci_j], 1]
                else:
                    if sj["high"][ci_j] > sess_hl[key_j][0]: sess_hl[key_j][0] = sj["high"][ci_j]
                    if sj["low"][ci_j] < sess_hl[key_j][1]: sess_hl[key_j][1] = sj["low"][ci_j]
                    sess_hl[key_j][2] += 1

        if is_macro_blackout(now_ts):
            continue

        bar_sigs = []

        # Для крос-секційних стратегій (LS1_PAIR_SPREAD та SECTOR_LAG_ROT) збираємо 8h / 168h ретурни
        rs7d_pool = []
        sec_ret8 = {}  # sec -> list of (sym, cm, ci, ret8, vz, c, atr)

        for cm in all_scan_models:
            sym = cm["symbol"]
            is_btc_sym = (sym == "BTCUSDT")
            if (not is_btc_sym) and is_excluded_tradfi(sym):
                continue
            s = cm["s"]
            ci = s["ts_to_idx"].get(now_ts)
            if ci is None or ci < 75:
                continue

            # Ковзний фільтр обороту >= $2M/24h (крім BTC)
            v24 = s["vol24_usd"][ci] if s.get("has_qv") else 1e9
            if (not is_btc_sym) and min_vol24_usd > 0.0 and v24 < min_vol24_usd:
                continue

            c = s["close"][ci]
            o = s["open"][ci]
            h = s["high"][ci]
            l = s["low"][ci]
            atr = max(s["atr14"][ci], c * 0.004)
            atr_pct = atr / max(c, 1e-9)
            vz = s["volZ"][ci]
            rng = max(h - l, 1e-9)
            fbps = s["fund"][ci]

            # Збір даних для LS1 (раз на добу о 08:00 UTC) та SECTOR_LAG (кожні 2h)
            if (not is_btc_sym) and hr == 8 and ci >= 170 and v24 >= 5_000_000.0 and atr_pct <= 0.035:
                r168 = math.log(c / max(s["close"][ci - 168], 1e-6))
                rs7d = r168 - btc_r168
                rs7d_pool.append((rs7d, sym, cm, ci, c, atr))

            if (not is_btc_sym) and (sym in SYM_TO_SECTOR) and ci >= 60 and v24 >= 3_000_000.0:
                ret8 = (c - s["close"][ci - 8]) / max(s["close"][ci - 8], 1e-9)
                sec_ret8.setdefault(SYM_TO_SECTOR[sym], []).append((sym, cm, ci, ret8, vz, c, atr))

            # --- 1) S1_SHORT (База) ---
            if (not is_btc_sym) and ci >= 170:
                raw_s1 = eval_v275_strategy("S1_4H_SQUEEZE", s, ci, btc_s, b_idx, sess, cur_reg)
                if raw_s1 and raw_s1["direction"] == "SHORT":
                    bar_sigs.append({
                        "symbol": sym, "cm": cm, "engine": "S1_SHORT", "direction": "SHORT",
                        "entry": raw_s1["entry"], "is_market": False,
                        "sl_price": raw_s1["sl_price"], "sl_dist": raw_s1["sl_dist"], "sl_frac": raw_s1["sl_frac"],
                        "exit_style": "TRAIL", "trail_atr": raw_s1["trail_atr"], "max_hold": raw_s1["max_hold"],
                        "pyramid": True, "rank": raw_s1["rank"],
                    })

            # --- 2) B1_BULL_ALT_GATE (Бичий тренд LONG ТОП-20 + фільтр альтсезону ETH/BTC або SOL/BTC) ---
            if (sym in TOP20_BULL_LEADERS) and btc_daily_bull and alt_rot_bull and ci >= 170 and s["h4_b1_close_flag"][ci]:
                if 0.003 <= atr_pct <= 0.036:
                    c4, o4, h4, l4 = s["h4_b1_close"][ci], s["h4_b1_open"][ci], s["h4_b1_high"][ci], s["h4_b1_low"][ci]
                    don24 = s["h4_b1_don_hi24"][ci]
                    e50_4h = s["h4_ema50"][ci]
                    a14_4h = max(s["h4_atr14"][ci], c * 0.008)
                    vz4 = s["h4_b1_volz"][ci]
                    br4 = abs(c4 - o4) / max(h4 - l4, 1e-9)
                    if c4 > o4 and c4 > don24 and c4 > e50_4h and br4 >= 0.45 and vz4 >= 0.9:
                        sl_d = max(c * 0.016, min(c * 0.045, a14_4h * 1.85))
                        e_px = c * 0.9994
                        bar_sigs.append({
                            "symbol": sym, "cm": cm, "engine": "B1_BULL_ALT_GATE", "direction": "LONG",
                            "entry": e_px, "is_market": True,
                            "sl_price": e_px - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / e_px,
                            "exit_style": "TRAIL", "trail_atr": 3.2, "max_hold": 360,
                            "pyramid": True, "rank": 10.0 + vz4 + br4,
                        })

            # --- 3) FLAG_CONT_4H (Прапор продовження LONG на ТОП-30) ---
            if (sym in TOP30_FLAG) and (not btc_s["bear"][b_idx]) and ci >= 80 and 0.004 <= atr_pct <= 0.035:
                if c > o and vz >= 1.0 and c > s["ema50"][ci] and ((c - o) / rng) >= 0.45:
                    # Попередня суха консолідація [ci-16 .. ci-1] після сильного імпульсу [ci-40 .. ci-16]
                    flag_hi = max(s["high"][ci - 16 : ci])
                    flag_lo = min(s["low"][ci - 16 : ci])
                    imp_lo = min(s["low"][ci - 40 : ci - 16])
                    imp_move = (flag_hi - imp_lo) / max(imp_lo, 1e-9)
                    pullback_frac = (flag_hi - flag_lo) / max(flag_hi - imp_lo, 1e-9)
                    if c > flag_hi and imp_move >= 0.09 and 0.08 <= pullback_frac <= 0.42:
                        sl_d = max(c * 0.013, min(c * 0.036, (c - flag_lo) + atr * 0.35))
                        e_px = c * 0.9994
                        bar_sigs.append({
                            "symbol": sym, "cm": cm, "engine": "FLAG_CONT_4H", "direction": "LONG",
                            "entry": e_px, "is_market": True,
                            "sl_price": e_px - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / e_px,
                            "exit_style": "TRAIL", "trail_atr": 2.8, "max_hold": 240,
                            "pyramid": True, "rank": 12.0 + imp_move * 30.0 + vz,
                        })

            # --- 4) B2_FLUSH_TOP60 (Розширена капітуляція LONG ТОП-60 >= $5M, вихід 24h) ---
            if (sym in TOP60_FLUSH) and ci >= 75 and v24 >= 5_000_000.0:
                drop72 = (c - s["close"][ci - 72]) / max(s["close"][ci - 72], 1e-9)
                drop24 = (c - s["close"][ci - 24]) / max(s["close"][ci - 24], 1e-9)
                if drop72 <= -0.16 or drop24 <= -0.10:
                    wick_l = (min(o, c) - l) / rng
                    c_pos = (c - l) / rng
                    bar_drop = (h - l) / atr
                    if vz >= 1.8 and bar_drop >= 2.0 and (wick_l >= 0.25 or c_pos >= 0.35):
                        sl_d = max(c * 0.045, min(c * 0.085, atr * 2.6))
                        bar_sigs.append({
                            "symbol": sym, "cm": cm, "engine": "B2_FLUSH_TOP60", "direction": "LONG",
                            "entry": c, "is_market": True,
                            "sl_price": c - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                            "exit_style": "FLUSH_24H", "trail_atr": 1.6, "max_hold": 24,
                            "pyramid": False, "rank": 20.0 + abs(drop24) * 50.0 + vz,
                        })

            # --- 6) POST_LISTING_SHORT (Шорт свіжих лістингів після першого зламу, вік 72h..600h) ---
            if (not is_btc_sym) and s["is_new_listing"] and (72 <= ci <= 600) and s["h4_b1_close_flag"][ci]:
                first_op = max(s["open"][0], 1e-9)
                peak_so_far = s["max_since_start"][ci]
                c4, o4, h4, l4 = s["h4_b1_close"][ci], s["h4_b1_open"][ci], s["h4_b1_high"][ci], s["h4_b1_low"][ci]
                br4 = abs(c4 - o4) / max(h4 - l4, 1e-9)
                if peak_so_far >= first_op * 1.12 and c4 <= peak_so_far * 0.90 and c4 < o4 and br4 >= 0.45:
                    if c4 < s["don_lo24"][ci] and c4 < s["ema20"][ci] and (not btc_s["bull"][b_idx]):
                        sl_d = max(c * 0.025, min(c * 0.065, atr * 2.8))
                        bar_sigs.append({
                            "symbol": sym, "cm": cm, "engine": "POST_LISTING_SHORT", "direction": "SHORT",
                            "entry": c, "is_market": True,
                            "sl_price": c + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                            "exit_style": "TRAIL", "trail_atr": 3.0, "max_hold": 240,
                            "pyramid": True, "rank": 15.0 + br4 * 5.0,
                        })

            # --- 7) WEEKEND_CME_GAP (Неділя 21:00 UTC на BTC/ETH/SOL, відрив >= 1.8% від п'ятниці) ---
            if (sym in CME_COINS) and wd == 6 and hr == 21 and (sym in fri_close):
                f_px = fri_close[sym]
                gap_pct = (c - f_px) / max(f_px, 1e-9)
                if abs(gap_pct) >= 0.018:
                    d_gap = "SHORT" if gap_pct > 0 else "LONG"
                    is_l = d_gap == "LONG"
                    gap_abs = abs(c - f_px)
                    tp_px = (c + 0.85 * gap_abs) if is_l else (c - 0.85 * gap_abs)
                    sl_d = max(c * 0.018, min(c * 0.050, gap_abs * 1.25))
                    bar_sigs.append({
                        "symbol": sym, "cm": cm, "engine": "WEEKEND_CME_GAP", "direction": d_gap,
                        "entry": c, "is_market": True,
                        "sl_price": (c - sl_d) if is_l else (c + sl_d), "sl_dist": sl_d, "sl_frac": sl_d / c,
                        "tp_final": tp_px, "exit_style": "FIXED_TP", "trail_atr": 0.0, "max_hold": 30,
                        "pyramid": False, "rank": 18.0 + abs(gap_pct) * 100.0,
                    })

            # --- 8) F1_FUND_EXTREME (Екстремуми реального 8h фандингу) ---
            if (not is_btc_sym) and ci >= 170 and s["h4_b1_close_flag"][ci] and 0.004 <= atr_pct <= 0.032:
                c4, o4, h4, l4 = s["h4_b1_close"][ci], s["h4_b1_open"][ci], s["h4_b1_high"][ci], s["h4_b1_low"][ci]
                br4 = abs(c4 - o4) / max(h4 - l4, 1e-9)
                vz4 = s["h4_b1_volz"][ci]
                if fbps <= -3.5 and c4 > o4 and br4 >= 0.45 and vz4 >= 1.2 and (not btc_s["bear"][b_idx]):
                    sl_d = max(c * 0.015, min(c * 0.038, atr * 2.2))
                    bar_sigs.append({
                        "symbol": sym, "cm": cm, "engine": "F1_FUND_EXTREME", "direction": "LONG",
                        "entry": c, "is_market": True,
                        "sl_price": c - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                        "exit_style": "TRAIL", "trail_atr": 2.4, "max_hold": 96,
                        "pyramid": False, "rank": 14.0 + abs(fbps) + vz4,
                    })
                elif fbps >= 4.5 and c4 < o4 and br4 >= 0.45 and vz4 >= 1.2 and (not btc_s["bull"][b_idx]):
                    sl_d = max(c * 0.015, min(c * 0.038, atr * 2.2))
                    bar_sigs.append({
                        "symbol": sym, "cm": cm, "engine": "F1_FUND_EXTREME", "direction": "SHORT",
                        "entry": c, "is_market": True,
                        "sl_price": c + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                        "exit_style": "TRAIL", "trail_atr": 2.4, "max_hold": 96,
                        "pyramid": False, "rank": 14.0 + abs(fbps) + vz4,
                    })

            # --- 9) UPTHRUST_4H_SHORT (Хибний пробій 7-денного хаю 168H High) ---
            if (not is_btc_sym) and ci >= 175 and 0.004 <= atr_pct <= 0.032 and (not btc_daily_bull):
                dh168 = s["don_hi168"][ci]
                up_wick = (h - max(o, c)) / rng
                if dh168 > 0 and h > dh168 * 1.002 and c < dh168 and c < o and up_wick >= 0.35 and vz >= 1.6:
                    sl_d = max(c * 0.013, min(c * 0.036, (h - c) + atr * 0.45))
                    bar_sigs.append({
                        "symbol": sym, "cm": cm, "engine": "UPTHRUST_4H_SHORT", "direction": "SHORT",
                        "entry": c * 1.0005, "is_market": False,
                        "sl_price": c + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                        "exit_style": "TRAIL", "trail_atr": 2.4, "max_hold": 144,
                        "pyramid": True, "rank": 13.0 + vz + up_wick * 3.0,
                    })

            # --- 10) LIQ_WICK_SNIPER (0% Maker каскад на шпильках ліквідацій ТОП-10) ---
            if (sym in TOP10_WICK) and ci >= 60:
                bar_rng_atr = (h - l) / atr
                if c < o and bar_rng_atr >= 2.6 and vz >= 1.8 and (o - c) >= atr * 1.3:
                    mk_px = c - atr * 0.55
                    sl_d = max(mk_px * 0.012, min(mk_px * 0.035, atr * 1.8))
                    tp_px = mk_px + atr * 1.4
                    bar_sigs.append({
                        "symbol": sym, "cm": cm, "engine": "LIQ_WICK_SNIPER", "direction": "LONG",
                        "entry": mk_px, "is_market": False,
                        "sl_price": mk_px - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / mk_px,
                        "tp_final": tp_px, "exit_style": "FIXED_TP", "trail_atr": 0.0, "max_hold": 8,
                        "pyramid": False, "rank": 16.0 + bar_rng_atr + vz,
                    })

            # --- 12) NY_JUDAS_SWING (Пастка відкриття США 13:00-15:00 UTC на ТОП-6) ---
            if (sym in TOP6_JUDAS) and hr in (13, 14, 15):
                hl_rec = sess_hl.get((day_k, sym))
                if hl_rec and hl_rec[2] >= 6:
                    s_hi, s_lo = hl_rec[0], hl_rec[1]
                    up_w = (h - max(o, c)) / rng
                    lo_w = (min(o, c) - l) / rng
                    if h > s_hi + atr * 0.20 and c < s_hi and up_w >= 0.35:
                        sl_d = max(c * 0.008, min(c * 0.024, (h - c) + atr * 0.25))
                        bar_sigs.append({
                            "symbol": sym, "cm": cm, "engine": "NY_JUDAS_SWING", "direction": "SHORT",
                            "entry": c, "is_market": True,
                            "sl_price": c + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                            "tp_final": c - sl_d * 2.0, "exit_style": "FIXED_TP", "trail_atr": 0.0, "max_hold": 8,
                            "pyramid": False, "rank": 14.0 + up_w * 4.0,
                        })
                    elif l < s_lo - atr * 0.20 and c > s_lo and lo_w >= 0.35:
                        sl_d = max(c * 0.008, min(c * 0.024, (c - l) + atr * 0.25))
                        bar_sigs.append({
                            "symbol": sym, "cm": cm, "engine": "NY_JUDAS_SWING", "direction": "LONG",
                            "entry": c, "is_market": True,
                            "sl_price": c - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                            "tp_final": c + sl_d * 2.0, "exit_style": "FIXED_TP", "trail_atr": 0.0, "max_hold": 8,
                            "pyramid": False, "rank": 14.0 + lo_w * 4.0,
                        })

        # --- 5) LS1_PAIR_SPREAD (Парний ринково-нейтральний спред о 08:00 UTC) ---
        if len(rs7d_pool) >= 20:
            rs7d_pool.sort(key=lambda x: x[0], reverse=True)
            top_l = rs7d_pool[0]   # (rs7d, sym, cm, ci, c, atr)
            bot_s = rs7d_pool[-1]
            spread_diff = top_l[0] - bot_s[0]
            if spread_diff >= 0.14 and top_l[1] != bot_s[1]:
                bar_sigs.append({
                    "symbol": f"{top_l[1]}/{bot_s[1]}",
                    "cm": top_l[2], "cm_short": bot_s[2],
                    "engine": "LS1_PAIR_SPREAD", "direction": "PAIR",
                    "entry": top_l[4], "entry_short": bot_s[4], "is_market": True,
                    "sl_price": 0.0, "sl_dist": 0.045, "sl_frac": 0.045,
                    "exit_style": "PAIR_72H", "trail_atr": 0.0, "max_hold": 72,
                    "pyramid": False, "rank": 15.0 + spread_diff * 10.0,
                })

        # --- 11) SECTOR_LAG_ROTATION (Наздоганяння всередині сектору) ---
        if btc_r3 > -0.015:
            for sec_name, lst in sec_ret8.items():
                if len(lst) < 2:
                    continue
                lst.sort(key=lambda x: x[3], reverse=True)
                leader = lst[0]
                if leader[3] >= 0.075 and leader[4] >= 1.4:
                    for peer in lst[1:]:
                        psym, pcm, pci, pret8, pvz, pc, patr = peer
                        if -0.010 <= pret8 <= 0.025 and pc > pcm["s"]["ema50"][pci]:
                            sl_d = max(pc * 0.015, min(pc * 0.036, patr * 1.9))
                            bar_sigs.append({
                                "symbol": psym, "cm": pcm, "engine": "SECTOR_LAG_ROT", "direction": "LONG",
                                "entry": pc, "is_market": True,
                                "sl_price": pc - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / pc,
                                "exit_style": "FLUSH_24H", "trail_atr": 1.8, "max_hold": 24,
                                "pyramid": False, "rank": 12.0 + leader[3] * 40.0,
                            })
                            break

        if bar_sigs:
            signals_by_bidx[b_idx] = bar_sigs

    return signals_by_bidx, coin_by_sym


def simulate_fast(
    btc_s,
    coin_models,
    coin_by_sym,
    signals_by_bidx,
    start_bar,
    cfg,
    deposit=1000.0,
    base_risk_pct=1.50,
    reinvest_mode="MONTHLY_CLEAN",
    sleep_guard=True,
    maker_fee=0.0,
    taker_fee=0.0002,
    entry_slip=0.0002,
    mkt_slip=0.0005,
    stop_slip=0.0005,
    return_trades=False,
):
    """
    Надшвидкий симулятор портфеля поверх прекомп'ючених каузальних сигналів.
    Підтримує:
      - одиночні та парні (LS1_PAIR_SPREAD) позиції;
      - BE_SLOT_UNLOCK, PYRAMID_2STEP, HALF_RISK_CUT;
      - асиметричний ризик по двигунах та REGIME_DYNAMIC_RISK;
      - роботу вільного кешу (IDLE_CAPITAL_BARBELL та FUNDING_CARRY).
    """
    key = cfg["key"]
    label = cfg["label"]
    engines = set(cfg["engines"])
    max_risk_slots = cfg.get("max_slots", 4)
    max_per_eng = cfg.get("max_per_engine", 2)
    daily_cap = cfg.get("daily_cap", 6)
    be_unlock = cfg.get("be_slot_unlock", False)
    pyr_2step = cfg.get("pyramid_2step", False)
    half_cut = cfg.get("half_risk_cut", False)
    regime_turbo = cfg.get("regime_turbo", False)
    risk_mult_map = cfg.get("risk_mult_map", {})
    spot_barbell_w = cfg.get("spot_barbell_w", 0.0)     # e.g. 0.50 (50% idle cash in spot BTC/ETH/SOL when BTC>EMA50_1D else 10% Earn)
    fund_carry_w = cfg.get("fund_carry_w", 0.0)         # e.g. 0.50 (50% idle cash in delta-neutral funding carry when >=2bp else 8% Earn)

    equity = deposit
    base_dep = deposit
    peak_eq = deposit
    max_dd_pct = 0.0
    cum_r = 0.0
    peak_r = 0.0
    max_dd_r = 0.0
    tot_fund_r = 0.0
    tot_cost_r = 0.0
    idle_usd_pnl = 0.0

    open_pos = {}
    cooldown = {}
    daily_cnt = {}
    closed_trades = []
    monthly_r = {}
    monthly_eq = {}
    by_engine = {}

    btc_ts = btc_s["ts"]
    btc_n = btc_s["n"]
    dt0 = datetime.datetime.fromtimestamp(btc_ts[start_bar] / 1000.0, tz=datetime.timezone.utc)
    last_month = dt0.strftime("%Y-%m")

    eth_s = coin_by_sym["ETHUSDT"]["s"] if "ETHUSDT" in coin_by_sym else None
    sol_s = coin_by_sym["SOLUSDT"]["s"] if "SOLUSDT" in coin_by_sym else None
    # Кеш 30 найбільш ліквідних пар для швидкого розрахунку FUNDING_CARRY (о 00/08/16 UTC)
    carry_pool = [cm["s"] for cm in coin_models if cm["symbol"] in TOP30_FLAG]

    for b_idx in range(start_bar, btc_n):
        now_ts = btc_ts[b_idx]
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        day_k = dt.strftime("%Y-%m-%d")
        mon_k = dt.strftime("%Y-%m")
        btc_bull_d = btc_s["daily_bull"][b_idx]

        if reinvest_mode == "CONTINUOUS":
            base_dep = equity
        elif reinvest_mode == "MONTHLY_CLEAN" and mon_k != last_month:
            base_dep = equity
            last_month = mon_k

        is_fund_h = (dt.hour % 8) == 0

        # 0. Дохід вільного кешу (IDLE_CAPITAL_BARBELL та/або FUNDING_CARRY)
        if spot_barbell_w > 0.0 and b_idx > start_bar:
            if btc_bull_d:
                # Рівноваговий спот-кошик BTC/ETH/SOL (без плеча!)
                r_list = [math.log(btc_s["close"][b_idx] / max(btc_s["close"][b_idx - 1], 1e-6))]
                for alt_s in (eth_s, sol_s):
                    if alt_s is not None:
                        ai = alt_s["ts_to_idx"].get(now_ts)
                        if ai is not None and ai > 0:
                            r_list.append(math.log(alt_s["close"][ai] / max(alt_s["close"][ai - 1], 1e-6)))
                avg_ret = sum(r_list) / len(r_list)
                d_usd = equity * spot_barbell_w * (math.exp(avg_ret) - 1.0)
            else:
                # USDT Earn 10% річних (~0.10 / 8760 за годину)
                d_usd = equity * spot_barbell_w * (0.10 / 8760.0)
            equity = max(10.0, equity + d_usd)
            idle_usd_pnl += d_usd

        if fund_carry_w > 0.0 and is_fund_h and b_idx > start_bar:
            # Дельта-нейтральний фандинг-кері на ТОП-3 позитивних ставках (>= +2.0 bps/8h), інакше Earn 8%
            top_f = []
            for cs in carry_pool:
                ci_c = cs["ts_to_idx"].get(now_ts)
                if ci_c is not None and cs["fund"][ci_c] >= 2.0:
                    top_f.append(cs["fund"][ci_c])
            if top_f:
                top_f.sort(reverse=True)
                avg_bps = sum(top_f[:3]) / min(3, len(top_f))
                # 50% йде в спот, 50% у 1x шорт -> на весь виділений капітал капає 0.5 * funding_rate (мінус мікро-ребаланс)
                d_usd = equity * fund_carry_w * 0.5 * (avg_bps / 10000.0)
            else:
                d_usd = equity * fund_carry_w * (0.08 / 1095.0)
            equity = max(10.0, equity + d_usd)
            idle_usd_pnl += d_usd

        # 1. Супровід відкритих позицій
        for pkey in list(open_pos.keys()):
            pos = open_pos[pkey]
            style = pos["exit_style"]

            if style == "PAIR_72H":
                s_l = pos["cm"]["s"]
                s_s = pos["cm_short"]["s"]
                il = s_l["ts_to_idx"].get(now_ts)
                is_ = s_s["ts_to_idx"].get(now_ts)
                if il is None or is_ is None:
                    continue
                if not pos["filled"]:
                    pos["entry"] = s_l["open"][il]
                    pos["entry_short"] = s_s["open"][is_]
                    pos["filled"] = True
                    pos["filled_ts"] = now_ts
                if is_fund_h and now_ts > pos["filled_ts"]:
                    fl = -s_l["fund"][il] / 10000.0
                    fs = +s_s["fund"][is_] / 10000.0
                    pos["fund_r"] += (0.5 * (fl + fs)) / pos["sl_frac"]
                ret_l = (s_l["close"][il] - pos["entry"]) / max(pos["entry"], 1e-9)
                ret_s = (pos["entry_short"] - s_s["close"][is_]) / max(pos["entry_short"], 1e-9)
                spread_ret = 0.5 * (ret_l + ret_s)
                cur_r = spread_ret / pos["sl_frac"]
                if cur_r > pos["peak_pair_r"]:
                    pos["peak_pair_r"] = cur_r
                hit_sl = cur_r <= -1.0 or (pos["peak_pair_r"] >= 1.5 and cur_r <= pos["peak_pair_r"] - 0.85)
                expired = (now_ts - pos["filled_ts"]) >= pos["max_hold"] * 3_600_000
                if hit_sl or expired:
                    gross_r = max(-1.15, cur_r)
                    cost_r = (2.0 * taker_fee + mkt_slip + stop_slip) / pos["sl_frac"]
                    net_r = gross_r + pos["fund_r"] - cost_r
                    net_usd = pos["risk_usd"] * net_r
                    equity = max(10.0, equity + net_usd)
                    cum_r += net_r; tot_fund_r += pos["fund_r"]; tot_cost_r += cost_r
                    monthly_r[mon_k] = monthly_r.get(mon_k, 0.0) + net_r
                    monthly_eq[mon_k] = round(equity, 2)
                    em = by_engine.setdefault(pos["engine"], [0, 0, 0.0, 0.0, 0.0])
                    em[0] += 1
                    if net_r > 0: em[1] += 1; em[2] += net_r
                    else: em[3] += abs(net_r)
                    em[4] += net_r
                    if equity > peak_eq: peak_eq = equity
                    dd_p = (peak_eq - equity) / peak_eq * 100.0 if peak_eq > 0 else 0.0
                    if dd_p > max_dd_pct: max_dd_pct = dd_p
                    if cum_r > peak_r: peak_r = cum_r
                    if peak_r - cum_r > max_dd_r: max_dd_r = peak_r - cum_r
                    closed_trades.append({
                        "time_utc": dt.strftime("%Y-%m-%d %H:%M"), "symbol": pkey, "engine": pos["engine"],
                        "direction": "PAIR", "entry": round(pos["entry"], 6), "exit": round(s_l["close"][il], 6),
                        "pyramided": 0, "fund_r": round(pos["fund_r"], 4), "cost_r": round(-cost_r, 4),
                        "reason": "Pair SL/Trail" if hit_sl else "Pair 72h", "net_r": round(net_r, 4),
                        "net_usd": round(net_usd, 2), "equity_after": round(equity, 2),
                    })
                    del open_pos[pkey]
                    cooldown[pkey] = now_ts + 24 * 3_600_000
                continue

            s = pos["cm"]["s"]
            ci = s["ts_to_idx"].get(now_ts)
            if ci is None:
                continue
            op_b, hi, lo, cl = s["open"][ci], s["high"][ci], s["low"][ci], s["close"][ci]
            atr_c = max(s["atr14"][ci], cl * 0.004)
            is_l = pos["direction"] == "LONG"

            if not pos["filled"]:
                if pos["is_market"]:
                    pos["entry"] = op_b
                    pos["filled"] = True
                    pos["filled_ts"] = now_ts
                else:
                    hit_in = (lo <= pos["entry"]) if is_l else (hi >= pos["entry"])
                    if hit_in:
                        pos["filled"] = True
                        pos["filled_ts"] = now_ts
                    else:
                        pos["wait"] += 1
                        if pos["wait"] >= 2:
                            del open_pos[pkey]
                        continue

            if is_fund_h and now_ts > pos["filled_ts"]:
                fb = s["fund"][ci] / 10000.0
                signed_f = -fb if is_l else fb
                pos["fund_r"] += (signed_f / pos["sl_frac"]) * (1.0 + pos["add1_w"] + pos["add2_w"])

            hit_sl = (lo <= pos["active_sl"]) if is_l else (hi >= pos["active_sl"])
            exit_px = 0.0
            reason = ""
            is_taker_exit = True

            if style == "FIXED_TP":
                hit_tp = (hi >= pos["tp_final"]) if is_l else (lo <= pos["tp_final"])
                if hit_sl:
                    exit_px = pos["active_sl"]; reason = "SL"; is_taker_exit = True
                elif hit_tp:
                    exit_px = pos["tp_final"]; reason = "TP"; is_taker_exit = False
                elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                    exit_px = cl; reason = f"Timeout {pos['max_hold']}h"; is_taker_exit = True

            elif style == "FLUSH_24H":
                if hit_sl:
                    exit_px = pos["active_sl"]; reason = "Flush SL"; is_taker_exit = True
                elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                    exit_px = cl; reason = "Flush 24h"; is_taker_exit = True
                else:
                    cur_r = ((cl - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - cl) / pos["sl_dist"])
                    if cur_r >= 1.8:
                        tr_l = cl - atr_c * pos["trail_atr"]
                        if tr_l > pos["active_sl"] and tr_l < cl:
                            pos["active_sl"] = tr_l; pos["trailed"] = True

            else:  # TRAIL
                if hit_sl:
                    exit_px = pos["active_sl"]
                    reason = "Трейл+Пір" if (pos["trailed"] and (pos["add1_w"] > 0 or pos["add2_w"] > 0)) else ("Трейл" if pos["trailed"] else "SL")
                    is_taker_exit = not pos["trailed"]
                elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                    exit_px = cl; reason = f"Timeout {pos['max_hold']}h"; is_taker_exit = True
                else:
                    # HALF_RISK_CUT booster: на +1.2R пересуваємо SL з -1.0R до -0.4R
                    cur_r = ((cl - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - cl) / pos["sl_dist"])
                    if half_cut and (not pos["half_cut_done"]) and cur_r >= 1.20:
                        hc_sl = (pos["entry"] - pos["sl_dist"] * 0.40) if is_l else (pos["entry"] + pos["sl_dist"] * 0.40)
                        if (is_l and hc_sl > pos["active_sl"]) or ((not is_l) and hc_sl < pos["active_sl"]):
                            pos["active_sl"] = hc_sl
                            pos["half_cut_done"] = True

                    tr_lvl = (cl - atr_c * pos["trail_atr"]) if is_l else (cl + atr_c * pos["trail_atr"])
                    if is_l and tr_lvl > pos["active_sl"] and tr_lvl < cl:
                        pos["active_sl"] = tr_lvl; pos["trailed"] = True
                    elif (not is_l) and tr_lvl < pos["active_sl"] and tr_lvl > cl:
                        pos["active_sl"] = tr_lvl; pos["trailed"] = True

                    in_be = (pos["active_sl"] >= pos["entry"]) if is_l else (pos["active_sl"] <= pos["entry"])
                    if in_be:
                        pos["in_be"] = True

                    # Піраміда крок 1 (+0.5R на +1.8R, коли трейл у БУ)
                    if pos["pyramid"] and pos["add1_w"] == 0.0 and cur_r >= 1.80 and in_be:
                        pos["add1_w"] = 0.50
                        pos["add1_entry"] = cl * (1.0002 if is_l else 0.9998)

                    # Піраміда крок 2 (+0.5R на +3.5R, коли трейл уже >= +1.2R)
                    if pyr_2step and pos["pyramid"] and pos["add1_w"] > 0.0 and pos["add2_w"] == 0.0 and cur_r >= 3.50:
                        sl_r_now = ((pos["active_sl"] - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - pos["active_sl"]) / pos["sl_dist"])
                        if sl_r_now >= 1.20:
                            pos["add2_w"] = 0.50
                            pos["add2_entry"] = cl * (1.0002 if is_l else 0.9998)

            if exit_px > 0.0:
                gross_r = ((exit_px - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - exit_px) / pos["sl_dist"])
                if pos["add1_w"] > 0.0:
                    g1 = ((exit_px - pos["add1_entry"]) / pos["sl_dist"]) if is_l else ((pos["add1_entry"] - exit_px) / pos["sl_dist"])
                    gross_r += pos["add1_w"] * g1
                if pos["add2_w"] > 0.0:
                    g2 = ((exit_px - pos["add2_entry"]) / pos["sl_dist"]) if is_l else ((pos["add2_entry"] - exit_px) / pos["sl_dist"])
                    gross_r += pos["add2_w"] * g2

                in_fee = taker_fee if pos["is_market"] else maker_fee
                out_fee = taker_fee if is_taker_exit else maker_fee
                in_sl = mkt_slip if pos["is_market"] else entry_slip
                out_sl = stop_slip if is_taker_exit else 0.0
                adds_w = pos["add1_w"] + pos["add2_w"]
                fee_w = (in_fee + out_fee) + (taker_fee + out_fee) * adds_w
                slip_w = (in_sl + out_sl) + (mkt_slip + out_sl) * adds_w
                cost_r = (fee_w + slip_w) / pos["sl_frac"]

                net_r = gross_r + pos["fund_r"] - cost_r
                net_usd = pos["risk_usd"] * net_r

                equity = max(10.0, equity + net_usd)
                cum_r += net_r; tot_fund_r += pos["fund_r"]; tot_cost_r += cost_r
                monthly_r[mon_k] = monthly_r.get(mon_k, 0.0) + net_r
                monthly_eq[mon_k] = round(equity, 2)

                em = by_engine.setdefault(pos["engine"], [0, 0, 0.0, 0.0, 0.0])
                em[0] += 1
                if net_r > 0: em[1] += 1; em[2] += net_r
                else: em[3] += abs(net_r)
                em[4] += net_r

                if equity > peak_eq: peak_eq = equity
                dd_p = (peak_eq - equity) / peak_eq * 100.0 if peak_eq > 0 else 0.0
                if dd_p > max_dd_pct: max_dd_pct = dd_p
                if cum_r > peak_r: peak_r = cum_r
                if peak_r - cum_r > max_dd_r: max_dd_r = peak_r - cum_r

                closed_trades.append({
                    "time_utc": dt.strftime("%Y-%m-%d %H:%M"), "symbol": pkey, "engine": pos["engine"],
                    "direction": pos["direction"], "entry": round(pos["entry"], 6), "exit": round(exit_px, 6),
                    "pyramided": (1 if pos["add1_w"] > 0 else 0) + (1 if pos["add2_w"] > 0 else 0),
                    "fund_r": round(pos["fund_r"], 4), "cost_r": round(-cost_r, 4),
                    "reason": reason, "net_r": round(net_r, 4),
                    "net_usd": round(net_usd, 2), "equity_after": round(equity, 2),
                })
                del open_pos[pkey]
                cooldown[pkey] = now_ts + (12 if style == "FLUSH_24H" else 8) * 3_600_000

        # Оновлюємо DD навіть якщо цього бару закриття не було, але змінився спот-баланс
        if equity > peak_eq: peak_eq = equity
        dd_p = (peak_eq - equity) / peak_eq * 100.0 if peak_eq > 0 else 0.0
        if dd_p > max_dd_pct: max_dd_pct = dd_p

        # 2. Відкриття нових позицій із прекомп'ючених кандидатів
        bar_cands = signals_by_bidx.get(b_idx)
        if not bar_cands:
            continue
        is_sleep = sleep_guard and (dt.hour >= 22 or dt.hour < 6)
        if is_sleep or daily_cnt.get(day_k, 0) >= daily_cap:
            continue

        # Рахуємо зайняті ризикові слоти (якщо be_unlock=True, позиція в БУ не займає слот ризику!)
        hard_cap = max_risk_slots + (3 if be_unlock else 0)
        at_risk_total = sum(1 for p in open_pos.values() if not (be_unlock and p["in_be"]))
        if len(open_pos) >= hard_cap or at_risk_total >= max_risk_slots:
            continue

        filtered = [s for s in bar_cands if s["engine"] in engines and s["symbol"] not in open_pos and cooldown.get(s["symbol"], 0) <= now_ts]
        if not filtered:
            continue
        filtered.sort(key=lambda x: x["rank"], reverse=True)

        for sig in filtered:
            at_risk_total = sum(1 for p in open_pos.values() if not (be_unlock and p["in_be"]))
            if len(open_pos) >= hard_cap or at_risk_total >= max_risk_slots or daily_cnt.get(day_k, 0) >= daily_cap:
                break
            eng = sig["engine"]
            eff_eng_cap = max_per_eng + (1 if (regime_turbo and eng == "S1_SHORT" and not btc_bull_d) else 0)
            eng_risk_cnt = sum(1 for p in open_pos.values() if p["engine"] == eng and not (be_unlock and p["in_be"]))
            if eng_risk_cnt >= eff_eng_cap:
                continue

            # Динамічний / асиметричний розрахунок ризику
            rmult = risk_mult_map.get(eng, 1.0)
            if regime_turbo:
                if sig["direction"] == "SHORT":
                    rmult *= (1.30 if not btc_bull_d else 0.75)
                elif sig["direction"] == "LONG":
                    rmult *= (1.25 if btc_bull_d else 0.70)
            risk_usd = base_dep * (base_risk_pct / 100.0) * rmult

            open_pos[sig["symbol"]] = {
                "cm": sig["cm"], "cm_short": sig.get("cm_short"),
                "engine": eng, "direction": sig["direction"],
                "entry": sig["entry"], "entry_short": sig.get("entry_short", 0.0),
                "is_market": sig["is_market"],
                "sl_orig": sig["sl_price"], "active_sl": sig["sl_price"],
                "sl_dist": sig["sl_dist"], "sl_frac": sig["sl_frac"],
                "tp_final": sig.get("tp_final", 0.0),
                "exit_style": sig["exit_style"], "trail_atr": sig["trail_atr"],
                "max_hold": sig["max_hold"], "pyramid": sig["pyramid"],
                "risk_usd": risk_usd, "filled": False, "filled_ts": 0, "wait": 0,
                "trailed": False, "in_be": False, "half_cut_done": False,
                "add1_w": 0.0, "add1_entry": 0.0, "add2_w": 0.0, "add2_entry": 0.0,
                "peak_pair_r": 0.0, "fund_r": 0.0,
            }
            daily_cnt[day_k] = daily_cnt.get(day_k, 0) + 1

    n = len(closed_trades)
    w_list = [t["net_r"] for t in closed_trades if t["net_r"] > 0]
    l_list = [abs(t["net_r"]) for t in closed_trades if t["net_r"] <= 0]
    gw, gl = sum(w_list), sum(l_list)
    wr = (len(w_list) / n * 100.0) if n else 0.0
    avg_w = (gw / len(w_list)) if w_list else 0.0
    avg_l = (gl / len(l_list)) if l_list else 0.0
    real_rr = (avg_w / avg_l) if avg_l > 0 else 0.0
    pf = (gw / gl) if gl > 0 else (9.99 if gw > 0 else 0.0)
    roi_pct = (equity - deposit) / deposit * 100.0
    calmar = (roi_pct / max_dd_pct) if max_dd_pct > 0.1 else 0.0

    yrs_r = {}
    for mk, mv in monthly_r.items():
        y = mk[:4]
        yrs_r[y] = round(yrs_r.get(y, 0.0) + mv, 1)

    sorted_r = sorted((t["net_r"] for t in closed_trades), reverse=True)
    no_top3 = cum_r - sum(sorted_r[:3])
    span_months = max(1.0, (btc_ts[-1] - btc_ts[start_bar]) / (30.4375 * 86_400_000.0))
    cagr = (((equity / deposit) ** (12.0 / span_months)) - 1.0) * 100.0 if equity > 0 else -99.0

    eng_summary = {}
    for ek, v in by_engine.items():
        epf = (v[2] / v[3]) if v[3] > 0 else (9.99 if v[2] > 0 else 0.0)
        eng_summary[ek] = {"угод": v[0], "wr": round(v[1] / v[0] * 100.0, 1) if v[0] else 0.0, "pf": round(epf, 2), "net_r": round(v[4], 1)}

    out = {
        "key": key,
        "назва": label,
        "угод": n,
        "winrate_pct": round(wr, 1),
        "real_rr": round(real_rr, 2),
        "profit_factor": round(pf, 2),
        "net_r": round(cum_r, 1),
        "фандинг_r": round(tot_fund_r, 1),
        "без_топ3_r": round(no_top3, 1),
        "роки": yrs_r,
        "idle_usd": round(idle_usd_pnl, 2),
        "cagr_pct": round(cagr, 1),
        "фінал_usd": round(equity, 2),
        "roi_pct": round(roi_pct, 1),
        "макс_dd_r": round(-max_dd_r, 1),
        "макс_dd_pct": round(-max_dd_pct, 1),
        "roi_dd": round(calmar, 2),
        "двигуни": eng_summary,
    }
    if return_trades:
        out["trades"] = closed_trades
    return out


SOLO_SPECS = [
    ("S1_SHORT",           "1. S1_SHORT (База • 4H стиснення вниз + піраміда)"),
    ("B1_BULL_ALT_GATE",   "2. B1_BULL_ALT_GATE (Бик ТОП-20 + фільтр ETH/BTC & SOL/BTC)"),
    ("FLAG_CONT_4H",       "3. FLAG_CONT_4H (Прапор продовження LONG • ТОП-30)"),
    ("B2_FLUSH_TOP60",     "4. B2_FLUSH_TOP60 (Капітуляція LONG ТОП-60 >=$5M • 24h)"),
    ("LS1_PAIR_SPREAD",    "5. LS1_PAIR_SPREAD (Парний спред Сильний LONG / Слабкий SHORT)"),
    ("POST_LISTING_SHORT", "6. POST_LISTING_SHORT (Шорт нових лістингів після зламу)"),
    ("WEEKEND_CME_GAP",    "7. WEEKEND_CME_GAP (Недільний CME-геп BTC/ETH/SOL)"),
    ("F1_FUND_EXTREME",    "8. F1_FUND_EXTREME (Екстремуми реального 8h фандингу)"),
    ("UPTHRUST_4H_SHORT",  "9. UPTHRUST_4H_SHORT (Хибний пробій 7-денного хаю 168H)"),
    ("LIQ_WICK_SNIPER",    "10. LIQ_WICK_SNIPER (0% Maker відкуп шпильок на ТОП-10)"),
    ("SECTOR_LAG_ROT",     "11. SECTOR_LAG_ROT (Наздоганяння всередині сектору AI/DeFi/Meme/L1)"),
    ("NY_JUDAS_SWING",     "12. NY_JUDAS_SWING (Пастка відкриття США 13-15 UTC • ТОП-6)"),
]


def run_grand_alpha_lab(btc_s, coin_models, days=1095, deposit=1000.0, risk_pct=1.50):
    if "regime" not in btc_s:
        precompute_market_regimes(btc_s, coin_models)
    precompute_btc_daily_bull(btc_s)
    coin_by_sym = {cm["symbol"]: cm for cm in coin_models}
    precompute_altseason_gate(btc_s, coin_by_sym)

    btc_start_ts = btc_s["ts"][0]
    precompute_extra_coin_features(btc_s, btc_start_ts)
    for cm in coin_models:
        precompute_extra_coin_features(cm["s"], btc_start_ts)

    start_bar = max(210, btc_s["n"] - days * 24)
    signals_by_bidx, _ = build_candidate_timeline(btc_s, coin_models, start_bar, min_vol24_usd=2_000_000.0)

    # 1. Соло-іспит усіх 12 стратегій
    solo_rows = []
    solo_map = {}
    for eng, lbl in SOLO_SPECS:
        c = {"key": f"SOLO_{eng}", "label": lbl, "engines": [eng], "max_slots": 2, "max_per_engine": 2, "daily_cap": 4}
        r = simulate_fast(btc_s, coin_models, coin_by_sym, signals_by_bidx, start_bar, c, deposit=deposit, base_risk_pct=risk_pct)
        solo_rows.append(r)
        solo_map[eng] = r
    solo_rows.sort(key=lambda x: (x["profit_factor"], x["net_r"]), reverse=True)

    # 2. A/B-тест 4 портфельних бустерів на базі S1_SHORT
    booster_cfgs = [
        {"key": "BOOST_0_BASE",      "label": "B0: База S1_SHORT (2 слоти, 1-крок піраміда)",              "engines": ["S1_SHORT"], "max_slots": 2, "max_per_engine": 2},
        {"key": "BOOST_1_BE_UNLOCK", "label": "B1: S1_SHORT + BE_SLOT_UNLOCK (БУ звільняє слот)",            "engines": ["S1_SHORT"], "max_slots": 2, "max_per_engine": 2, "be_slot_unlock": True},
        {"key": "BOOST_2_PYR2",      "label": "B2: S1_SHORT + PYRAMID_2STEP (+0.5R на 1.8R і 3.5R)",         "engines": ["S1_SHORT"], "max_slots": 2, "max_per_engine": 2, "pyramid_2step": True},
        {"key": "BOOST_3_HALFCUT",   "label": "B3: S1_SHORT + HALF_RISK_CUT (SL→-0.4R на +1.2R)",            "engines": ["S1_SHORT"], "max_slots": 2, "max_per_engine": 2, "half_risk_cut": True},
        {"key": "BOOST_4_ALL3",      "label": "B4: S1_SHORT + Усі 3 бустери (BE_UNLOCK + PYR2 + HALFCUT)",   "engines": ["S1_SHORT"], "max_slots": 2, "max_per_engine": 2, "be_slot_unlock": True, "pyramid_2step": True, "half_risk_cut": True},
    ]
    booster_rows = [
        simulate_fast(btc_s, coin_models, coin_by_sym, signals_by_bidx, start_bar, c, deposit=deposit, base_risk_pct=risk_pct)
        for c in booster_cfgs
    ]
    b0_r = booster_rows[0]
    use_be_unlock = booster_rows[1]["roi_dd"] > b0_r["roi_dd"]
    use_pyr2 = booster_rows[2]["roi_dd"] > b0_r["roi_dd"]
    use_halfcut = booster_rows[3]["roi_dd"] > b0_r["roi_dd"]

    # 3. Авто-відбір усіх перевірених плюсових двигунів (PF >= 1.12 та Net R >= +8R)
    proven_engines = ["S1_SHORT"]
    for eng, _ in SOLO_SPECS:
        if eng == "S1_SHORT":
            continue
        sr = solo_map[eng]
        if sr["угод"] >= 20 and sr["profit_factor"] >= 1.12 and sr["net_r"] >= 8.0:
            proven_engines.append(eng)

    # Асиметричні множники ризику за PF і DD
    asym_map = {}
    for eng in proven_engines:
        sr = solo_map[eng]
        if sr["profit_factor"] >= 1.35 and abs(sr["макс_dd_r"]) <= 18.0:
            asym_map[eng] = 1.45
        elif sr["profit_factor"] >= 1.25:
            asym_map[eng] = 1.15
        else:
            asym_map[eng] = 0.85

    base_slots = min(6, max(3, len(proven_engines) + 1))
    eng_lbl = " + ".join(proven_engines)

    mega_cfgs = [
        {"key": "MEGA_A_AUTO_PROVEN",   "label": f"MEGA-A: Авто-відбір прибуткових ({len(proven_engines)} двигунів, рівний ризик)",
         "engines": proven_engines, "max_slots": base_slots, "max_per_engine": 2, "daily_cap": 8},
        {"key": "MEGA_B_ASYM_BOOST",    "label": "MEGA-B: MEGA-A + Виграшні бустери + Асиметричний ризик",
         "engines": proven_engines, "max_slots": base_slots, "max_per_engine": 2, "daily_cap": 8,
         "be_slot_unlock": use_be_unlock, "pyramid_2step": use_pyr2, "half_risk_cut": use_halfcut, "risk_mult_map": asym_map},
        {"key": "MEGA_C_REGIME_TURBO",  "label": "MEGA-C: MEGA-B + REGIME_DYNAMIC_RISK (турбо під фазу BTC)",
         "engines": proven_engines, "max_slots": base_slots, "max_per_engine": 2, "daily_cap": 8,
         "be_slot_unlock": use_be_unlock, "pyramid_2step": use_pyr2, "half_risk_cut": use_halfcut, "risk_mult_map": asym_map, "regime_turbo": True},
        {"key": "MEGA_D_SPOT_BARBELL",  "label": "MEGA-D: MEGA-C + Спот-штанга 50% (BTC/ETH/SOL при бику / Earn 10%)",
         "engines": proven_engines, "max_slots": base_slots, "max_per_engine": 2, "daily_cap": 8,
         "be_slot_unlock": use_be_unlock, "pyramid_2step": use_pyr2, "half_risk_cut": use_halfcut, "risk_mult_map": asym_map, "regime_turbo": True,
         "spot_barbell_w": 0.50},
        {"key": "MEGA_E_FUND_CARRY",    "label": "MEGA-E: MEGA-C + Фандинг-кері 50% (Спот+1xШорт / Earn 8%)",
         "engines": proven_engines, "max_slots": base_slots, "max_per_engine": 2, "daily_cap": 8,
         "be_slot_unlock": use_be_unlock, "pyramid_2step": use_pyr2, "half_risk_cut": use_halfcut, "risk_mult_map": asym_map, "regime_turbo": True,
         "fund_carry_w": 0.50},
        {"key": "MEGA_F_FULL_STACK",    "label": "MEGA-F: MEGA-C + Повний стек кешу (35% Спот-штанга + 25% Кері)",
         "engines": proven_engines, "max_slots": base_slots, "max_per_engine": 2, "daily_cap": 8,
         "be_slot_unlock": use_be_unlock, "pyramid_2step": use_pyr2, "half_risk_cut": use_halfcut, "risk_mult_map": asym_map, "regime_turbo": True,
         "spot_barbell_w": 0.35, "fund_carry_w": 0.25},
    ]

    mega_rows = [
        simulate_fast(btc_s, coin_models, coin_by_sym, signals_by_bidx, start_bar, c, deposit=deposit, base_risk_pct=risk_pct)
        for c in mega_cfgs
    ]
    mega_map = {c["key"]: c for c in mega_cfgs}
    mega_rows.sort(key=lambda x: (x["roi_dd"], x["cagr_pct"]), reverse=True)
    winner = mega_rows[0]
    w_cfg = mega_map[winner["key"]]

    # 4. Матриця прогнозу 2027 (ризик 1.0% / 1.5% / 2.0% / 2.5%) на переможці та MEGA_C (чисті ф'ючерси)
    risk_rows = []
    best_trades = []
    presets = [
        (f"1. Переможець ({winner['key']}) • Місяць 1.00%",  w_cfg,                              1.00, False),
        (f"2. Переможець ({winner['key']}) • Місяць 1.50%",  w_cfg,                              1.50, True),
        (f"3. Переможець ({winner['key']}) • Місяць 2.00%",  w_cfg,                              2.00, False),
        (f"4. Переможець ({winner['key']}) • Місяць 2.50%",  w_cfg,                              2.50, False),
        ("5. Чисті ф'ючерси (MEGA_C_REGIME_TURBO) • 1.50%",  mega_map["MEGA_C_REGIME_TURBO"],    1.50, False),
        ("6. Чисті ф'ючерси (MEGA_C_REGIME_TURBO) • 2.00%",  mega_map["MEGA_C_REGIME_TURBO"],    2.00, False),
    ]
    for lbl, c_obj, rp, keep_tr in presets:
        c2 = dict(c_obj)
        c2["label"] = lbl
        res = simulate_fast(
            btc_s, coin_models, coin_by_sym, signals_by_bidx, start_bar, c2,
            deposit=deposit, base_risk_pct=rp, return_trades=keep_tr,
        )
        if keep_tr:
            best_trades = res.pop("trades", [])
        risk_rows.append(res)

    meta_extra = {
        "відібрані_двигуни": proven_engines,
        "виграшні_бустери": {"be_slot_unlock": use_be_unlock, "pyramid_2step": use_pyr2, "half_risk_cut": use_halfcut},
        "асиметрія": asym_map,
    }
    return solo_rows, booster_rows, mega_rows, risk_rows, winner, meta_extra, best_trades


def format_grand_md(solo_rows, booster_rows, mega_rows, risk_rows, winner, meta, meta_extra):
    def fmt_y(yd):
        return " / ".join(f"{y}:{v:+.1f}" for y, v in sorted(yd.items())) if yd else "—"

    lines = [
        f"# Раунд 9 (v27.10) — Великий Турнір Усіх 16 Ідей ({meta['активних_монет']} монет, {meta['біржа']})",
        "",
        f"- **Період BTCUSDT:** `{meta['період_btc']}` (`{meta['свічок_btc']:,}` 1H свічок, `{meta['місяців_btc']}` міс. — без прогалин!)",
        f"- **Активних монет:** `{meta['активних_монет']} / {meta['запитано_монет']}` | **Усього реальних 1H свічок:** `{meta['усього_свічок']:,}` | **Сер. 8h фандинг:** `{meta['сер_фандинг_точок']}` виплат/монету",
        f"- **Авто-відібрані прибуткові двигуни (`PF>=1.12, NetR>=+8R`):** `{', '.join(meta_extra['відібрані_двигуни'])}`",
        f"- **Виграшні бустери:** `BE_UNLOCK={meta_extra['виграшні_бустери']['be_slot_unlock']}`, `PYR2={meta_extra['виграшні_бустери']['pyramid_2step']}`, `HALFCUT={meta_extra['виграшні_бустери']['half_risk_cut']}`",
        "",
        "## 1. Окремий іспит усіх 12 незалежних ідей (Соло, `2` слоти, Місяць `1.50%`, фільтр `>=$2M`, 0 TradFi)",
        "",
        "| Стратегія / Ідея | Угод | WR% | R:R | PF | Net R | Фанд. R | Без ТОП-3 | По роках (R) | Фінал $ | CAGR %/рік | Макс. DD (`R / %`) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in solo_rows:
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | {r['winrate_pct']:.1f}% | `1:{r['real_rr']:.2f}` | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | `{r['фандинг_r']:+.1f}R` | `{r['без_топ3_r']:+.1f}R` | `{fmt_y(r['роки'])}` | "
            f"**${r['фінал_usd']:,.2f}** | `{r['cagr_pct']:+.1f}%` | `{r['макс_dd_r']:.1f}R` / `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        "## 2. A/B-тест 4 портфельних бустерів на перевіреній базі `S1_SHORT` (Місяць `1.50%`)",
        "",
        "| Бустер | Угод | WR% | PF | Net R | Без ТОП-3 | По роках (R) | Фінал $ | CAGR %/рік | Макс. DD (`R / %`) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in booster_rows:
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | {r['winrate_pct']:.1f}% | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | `{r['без_топ3_r']:+.1f}R` | `{fmt_y(r['роки'])}` | "
            f"**${r['фінал_usd']:,.2f}** | `{r['cagr_pct']:+.1f}%` | `{r['макс_dd_r']:.1f}R` / `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        "## 3. Мега-портфелі: Поєднання переможців + Режимний турбо + Робота вільного кешу (Місяць `1.50%`)",
        "",
        "| Мега-портфель | Угод | WR% | PF | Net R | Вільн. кеш $ | По роках (R) | Фінал за 3р. | **CAGR %/рік** | Макс. DD (`%`) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in mega_rows:
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | {r['winrate_pct']:.1f}% | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | `+${r['idle_usd']:,.0f}` | `{fmt_y(r['роки'])}` | "
            f"**${r['фінал_usd']:,.2f}** | **{r['cagr_pct']:+.1f}%** | `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        f"## 4. Прогноз на 2027 рік із `$1,000`: Переможець (`{winner['key']}`) vs Чисті ф'ючерси (`MEGA_C`)",
        "",
        "| Профіль ризику | Угод | Net R | Фінал за 3р. | **CAGR %/рік** | **Прогноз 1 рік із `$1,000`** | Макс. DD (`%`) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in risk_rows:
        proj1 = 1000.0 * (1.0 + r["cagr_pct"] / 100.0)
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | `{r['net_r']:+.1f}R` | **${r['фінал_usd']:,.2f}** | "
            f"**{r['cagr_pct']:+.1f}%** | **${proj1:,.0f}** | `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        f"## 5. Внесок кожного двигуна у переможці (`{winner['key']}`)",
        "",
        "| Двигун | Угод | WR% | PF | Net R |",
        "| :--- | :---: | :---: | :---: | :---: |",
    ]
    for ek, ev in sorted(winner["двигуни"].items(), key=lambda x: -x[1]["net_r"]):
        lines.append(f"| `{ek}` | {ev['угод']} | {ev['wr']:.1f}% | **{ev['pf']:.2f}** | `{ev['net_r']:+.1f}R` |")

    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Раунд 9 (v27.10): Великий Турнір Усіх 16 Ідей (3 роки, 250 монет, UA)")
    parser.add_argument("--days", type=int, default=1095)
    parser.add_argument("--limit", type=int, default=250)
    parser.add_argument("--exchange", type=str, default="MEXC")
    parser.add_argument("--deposit", type=float, default=1000.0)
    parser.add_argument("--risk", type=float, default=1.50)
    parser.add_argument("--db", type=str, default=DEFAULT_DB_PATH)
    parser.add_argument("--out", type=str, default=REPORTS_DIR)
    parser.add_argument("--no-fetch", action="store_true")
    args = parser.parse_args()

    init_db(args.db)
    coins_cfg = load_coins_config()
    lim = max(1, min(300, args.limit))
    coins = load_active_universe(limit=lim)

    def get_ds(sym):
        if args.no_fetch:
            conn = sqlite3.connect(args.db)
            row = conn.execute(
                "SELECT source, payload FROM kline_cache WHERE cache_key LIKE ? ORDER BY fetched_at DESC LIMIT 1",
                (f"%_{sym}_%",),
            ).fetchone()
            conn.close()
            if not row:
                return {"symbol": sym, "source": "NONE", "bars": [], "funding": []}
            p = json.loads(row[1])
            return {"symbol": sym, "source": row[0], "bars": p.get("bars", []), "funding": p.get("funding", [])}
        return load_symbol_dataset(sym, days=args.days, preferred_exchange=args.exchange, db_path=args.db)

    btc_ds = get_ds(coins_cfg["орієнтир"])
    btc_bars = btc_ds.get("bars", [])
    if len(btc_bars) < 220:
        print("ПОМИЛКА: недостатньо реальних свічок для BTCUSDT.")
        sys.exit(1)

    dt_first = datetime.datetime.fromtimestamp(btc_bars[0][0] / 1000.0, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
    dt_last = datetime.datetime.fromtimestamp(btc_bars[-1][0] / 1000.0, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
    btc_months = len(set(datetime.datetime.fromtimestamp(b[0] / 1000.0, tz=datetime.timezone.utc).strftime("%Y-%m") for b in btc_bars))

    btc_s = precompute_series(btc_bars, btc_ds.get("funding", []))
    coin_models = []
    sources = {btc_ds["source"]: 1}
    total_bars = btc_s["n"]
    fund_pts = []
    for sym in coins:
        if is_excluded_tradfi(sym):
            continue
        ds = get_ds(sym)
        if len(ds.get("bars", [])) < 220:
            continue
        ser = precompute_series(ds["bars"], ds.get("funding", []))
        coin_models.append({"symbol": sym, "source": ds["source"], "s": ser})
        sources[ds["source"]] = sources.get(ds["source"], 0) + 1
        total_bars += ser["n"]
        fund_pts.append(len(ds.get("funding", [])))

    if not coin_models:
        print("ПОМИЛКА: не знайдено альткоїн-пар із реальними свічками у базі.")
        sys.exit(1)

    meta = {
        "біржа": args.exchange,
        "днів": args.days,
        "період_btc": f"{dt_first} .. {dt_last}",
        "свічок_btc": len(btc_bars),
        "місяців_btc": btc_months,
        "запитано_монет": len(coins),
        "активних_монет": len(coin_models),
        "усього_свічок": total_bars,
        "сер_фандинг_точок": int(sum(fund_pts) / max(1, len(fund_pts))),
        "джерела": sources,
    }

    solo_rows, booster_rows, mega_rows, risk_rows, winner, meta_extra, best_trades = run_grand_alpha_lab(
        btc_s, coin_models, days=args.days, deposit=args.deposit, risk_pct=args.risk
    )
    md = format_grand_md(solo_rows, booster_rows, mega_rows, risk_rows, winner, meta, meta_extra)

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "grand_alpha_v27_10_ua.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(args.out, "grand_alpha_v27_10_ua.json"), "w", encoding="utf-8") as f:
        json.dump(
            {"мета": meta, "додатково": meta_extra, "переможець": winner, "соло": solo_rows, "бустери": booster_rows, "мега": mega_rows, "ризики": risk_rows},
            f, ensure_ascii=False, indent=2,
        )
    if best_trades:
        cols = ["time_utc", "symbol", "engine", "direction", "entry", "exit", "pyramided", "fund_r", "cost_r", "reason", "net_r", "net_usd", "equity_after"]
        with open(os.path.join(args.out, "grand_alpha_v27_10_trades.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for tr in best_trades:
                w.writerow(tr)
    print(md)


if __name__ == "__main__":
    main()
