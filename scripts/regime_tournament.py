#!/usr/bin/env python3
"""
Раунд 4 — Турнір 13 стратегій по 4 станах ринку + Авто-Роутер на 250 реальних монетах (UA).
Виключено все збиткове з попередніх раундів:
  - видалено старе синтетичне ядро brain_v26_6.json;
  - видалено NY_PM пробої для T1 (-19.1R на 242 монетах);
  - видалено M2 у трендовому режимі (перенесено суто у боковик SIDEWAYS_CHOP);
  - видалено сировинні та фондові контракти (UKOIL, USOIL, *STOCKUSDT, *ETFUSDT);
  - збережено суворі захисти: max_same=2, ATR<=3.2%, нічна пауза 00:00–08:00 EET, реальний 8h фандинг, MEXC 0%/0.02%.

Усі 13 стратегій тестуються кожна окремо у своєму стані ринку (Таблиця 1),
після чого Авто-Роутер автоматично відбирає лише прибуткових лідерів (по 1 на режим)
та збирає їх у єдину систему перемикання режимів (Таблиця 2).
"""

import argparse
import csv
import datetime
import json
import math
import os
import sqlite3
import sys
from collections import deque

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT_DIR, "scripts"))

from fetch_real_data import (
    DEFAULT_DB_PATH,
    init_db,
    load_active_universe,
    load_coins_config,
    load_symbol_dataset,
)
from run_backtest import (
    REPORTS_DIR,
    detect_session,
    is_excluded_tradfi,
    is_macro_blackout,
    iso_week_key,
    precompute_series,
)
from trend_lab import quarter_key, sliding_max_prev, sliding_min_prev


def precompute_coin_features(s):
    """O(n) індикатори на 1H та агрегованому 4H (без заглядання у майбутнє)."""
    n = s["n"]
    ts, op, hi, lo, cl, vo = s["ts"], s["open"], s["high"], s["low"], s["close"], s["vol"]
    atr = s["atr14"]

    don_hi24 = sliding_max_prev(hi, 24)
    don_lo24 = sliding_min_prev(lo, 24)
    don_hi48 = sliding_max_prev(hi, 48)
    don_lo48 = sliding_min_prev(lo, 48)
    don_hi72 = sliding_max_prev(hi, 72)
    don_lo72 = sliding_min_prev(lo, 72)
    don_hi96 = sliding_max_prev(hi, 96)
    don_lo96 = sliding_min_prev(lo, 96)

    # O(n) VWAP 48h і стандартне відхилення
    vwap48 = [0.0] * n
    vwap_sd48 = [0.0] * n
    pref_pxv = [0.0] * (n + 1)
    pref_v = [0.0] * (n + 1)
    pref_c = [0.0] * (n + 1)
    pref_c2 = [0.0] * (n + 1)
    for i in range(n):
        tp = (hi[i] + lo[i] + cl[i]) / 3.0
        v = max(vo[i], 1e-3)
        pref_pxv[i + 1] = pref_pxv[i] + tp * v
        pref_v[i + 1] = pref_v[i] + v
        pref_c[i + 1] = pref_c[i] + cl[i]
        pref_c2[i + 1] = pref_c2[i] + cl[i] * cl[i]
        left = max(0, i - 47)
        cnt = i - left + 1
        sv = pref_v[i + 1] - pref_v[left]
        vw = (pref_pxv[i + 1] - pref_pxv[left]) / sv if sv > 0 else cl[i]
        vwap48[i] = vw
        if cnt >= 12:
            mc = (pref_c[i + 1] - pref_c[left]) / cnt
            var = max(0.0, (pref_c2[i + 1] - pref_c2[left]) / cnt - mc * mc)
            vwap_sd48[i] = max(math.sqrt(var + (mc - vw) * (mc - vw)), atr[i] * 0.5)
        else:
            vwap_sd48[i] = max(atr[i], cl[i] * 0.005)

    # Лог-дохідності для відносної сили та Lead-Lag
    r1 = [0.0] * n
    r2 = [0.0] * n
    r24 = [0.0] * n
    r120 = [0.0] * n
    for i in range(1, n):
        r1[i] = math.log(cl[i] / max(cl[i - 1], 1e-9))
        if i >= 2:
            r2[i] = math.log(cl[i] / max(cl[i - 2], 1e-9))
        if i >= 24:
            r24[i] = math.log(cl[i] / max(cl[i - 24], 1e-9))
        if i >= 120:
            r120[i] = math.log(cl[i] / max(cl[i - 120], 1e-9))

    # Агреговані строго каузальні 4H індикатори (оновлюються лише на закритті 4H свічки: hour % 4 == 3)
    h4_is_close = [False] * n
    h4_open = [0.0] * n
    h4_high = [0.0] * n
    h4_low = [0.0] * n
    h4_close = [0.0] * n
    h4_ema20 = [0.0] * n
    h4_ema50 = [0.0] * n
    h4_ema200 = [0.0] * n
    h4_atr14 = [0.0] * n
    h4_prev_hi = [0.0] * n
    h4_prev_lo = [0.0] * n
    h4_sqz_bars = [0] * n  # скільки 4H барів поспіль BB усередині Keltner (стиснення)
    h4_don_hi12 = [0.0] * n
    h4_don_lo12 = [0.0] * n
    h4_vol_z = [0.0] * n

    b_o = op[0]; b_h = hi[0]; b_l = lo[0]; b_v = 0.0
    e20 = e50 = e200 = cl[0]
    a14 = max(hi[0] - lo[0], cl[0] * 0.008)
    prev_c4 = cl[0]
    prev_h4 = hi[0]
    prev_l4 = lo[0]
    c4_hist = deque(maxlen=20)
    h4_hist = deque(maxlen=12)
    l4_hist = deque(maxlen=12)
    v4_hist = deque(maxlen=20)
    sqz_cnt = 0
    k20, k50, k200 = 2.0 / 21.0, 2.0 / 51.0, 2.0 / 201.0
    last_bucket = -1

    for i in range(n):
        bucket = ts[i] // 14_400_000
        if bucket != last_bucket:
            b_o = op[i]; b_h = hi[i]; b_l = lo[i]; b_v = vo[i]
            last_bucket = bucket
        else:
            if hi[i] > b_h: b_h = hi[i]
            if lo[i] < b_l: b_l = lo[i]
            b_v += vo[i]

        next_bucket = (ts[i + 1] // 14_400_000) if (i + 1 < n) else (bucket + 1)
        is_end = (next_bucket != bucket)
        if is_end:
            c4 = cl[i]
            if len(c4_hist) == 0:
                e20 = e50 = e200 = c4
                a14 = max(b_h - b_l, c4 * 0.008)
            else:
                e20 = c4 * k20 + e20 * (1.0 - k20)
                e50 = c4 * k50 + e50 * (1.0 - k50)
                e200 = c4 * k200 + e200 * (1.0 - k200)
                tr4 = max(b_h - b_l, abs(b_h - prev_c4), abs(b_l - prev_c4))
                a14 = (a14 * 13.0 + tr4) / 14.0

            h4_prev_hi[i] = prev_h4
            h4_prev_lo[i] = prev_l4
            h4_don_hi12[i] = max(h4_hist) if h4_hist else b_h
            h4_don_lo12[i] = min(l4_hist) if l4_hist else b_l

            # 4H Vol Z-score
            if len(v4_hist) >= 10:
                mv = sum(v4_hist) / len(v4_hist)
                sv = math.sqrt(sum((x - mv) ** 2 for x in v4_hist) / len(v4_hist))
                h4_vol_z[i] = max(-3.0, min(5.0, (b_v - mv) / max(sv, mv * 0.1, 1e-6)))

            # 4H Squeeze: BB(20, 2.0) всередині Keltner(EMA20, 1.5*ATR14)
            c4_hist.append(c4)
            if len(c4_hist) >= 16:
                mc4 = sum(c4_hist) / len(c4_hist)
                sd4 = math.sqrt(sum((x - mc4) ** 2 for x in c4_hist) / len(c4_hist))
                in_sqz = (2.0 * sd4) < (1.55 * a14)
                sqz_cnt = (sqz_cnt + 1) if in_sqz else 0

            h4_is_close[i] = True
            h4_open[i] = b_o; h4_high[i] = b_h; h4_low[i] = b_l; h4_close[i] = c4
            h4_ema20[i] = e20; h4_ema50[i] = e50; h4_ema200[i] = e200; h4_atr14[i] = a14
            h4_sqz_bars[i] = sqz_cnt

            h4_hist.append(b_h); l4_hist.append(b_l); v4_hist.append(b_v)
            prev_c4 = c4; prev_h4 = b_h; prev_l4 = b_l
        else:
            h4_ema20[i] = e20; h4_ema50[i] = e50; h4_ema200[i] = e200; h4_atr14[i] = a14
            h4_sqz_bars[i] = sqz_cnt

    s.update({
        "don_hi24": don_hi24, "don_lo24": don_lo24,
        "don_hi48": don_hi48, "don_lo48": don_lo48,
        "don_hi72": don_hi72, "don_lo72": don_lo72,
        "don_hi96": don_hi96, "don_lo96": don_lo96,
        "vwap48": vwap48, "vwap_sd48": vwap_sd48,
        "r1": r1, "r2": r2, "r24": r24, "r120": r120,
        "h4_is_close": h4_is_close, "h4_open": h4_open, "h4_high": h4_high,
        "h4_low": h4_low, "h4_close": h4_close, "h4_ema20": h4_ema20,
        "h4_ema50": h4_ema50, "h4_ema200": h4_ema200, "h4_atr14": h4_atr14,
        "h4_prev_hi": h4_prev_hi, "h4_prev_lo": h4_prev_lo, "h4_sqz_bars": h4_sqz_bars,
        "h4_don_hi12": h4_don_hi12, "h4_don_lo12": h4_don_lo12, "h4_vol_z": h4_vol_z,
    })
    return s


def precompute_market_regimes(btc_s, coin_models):
    """
    Роутер 4 станів ринку на реальних даних BTC + 250-монетній ширині (строго каузально):
      - STORM_PANIC       : екстремальний імпульс BTC / топ-15% волатильності / масове вимивання >= 8 монет
      - SQUEEZE_TRANSITION: стиснення волатильності BTC (нижні 25% за 60д)
      - BULL_TREND / BEAR_TREND : чіткий тренд BTC + не боковик (Kaufman ER 72h >= 0.14)
      - SIDEWAYS_CHOP     : боковик / літня пила
    Також будує матрицю швидкого доступу idx_mat[b_idx] для миттєвої симуляції 250 монет.
    """
    n = btc_s["n"]
    ts = btc_s["ts"]
    cl, hi, lo, atr = btc_s["close"], btc_s["high"], btc_s["low"], btc_s["atr14"]
    e50, e200 = btc_s["ema50"], btc_s["ema200"]
    hi24 = sliding_max_prev(hi, 24)
    lo24 = sliding_min_prev(lo, 24)

    bull = [False] * n
    bear = [False] * n
    r1 = [0.0] * n
    r2 = [0.0] * n
    r3 = [0.0] * n
    r6 = [0.0] * n
    r24 = [0.0] * n
    is_chop = [False] * n
    btc_vol_pct = [0.5] * n
    btc_er72 = [0.5] * n
    regime = ["SIDEWAYS_CHOP"] * n
    flush_cnt = [0] * n
    breadth = [0.5] * n

    # Швидкий розрахунок ширини ринку та кількості одночасних вимивань (<= -2.3 ATR)
    for cm in coin_models:
        s = cm["s"]
        s_ts = s["ts"]
        s_op = s["open"]
        s_cl = s["close"]
        s_e50 = s["ema50"]
        s_atr = s["atr14"]
        b_map = btc_s["ts_to_idx"]
        for j in range(20, s["n"]):
            bi = b_map.get(s_ts[j])
            if bi is None:
                continue
            if s_cl[j] > s_e50[j]:
                breadth[bi] += 1.0
            a = max(s_atr[j], s_cl[j] * 0.004)
            if (s_cl[j] - s_op[j]) / a <= -2.3:
                flush_cnt[bi] += 1

    # Нормалізація breadth
    n_coins = max(1, len(coin_models))
    for i in range(n):
        breadth[i] = min(1.0, breadth[i] / n_coins)

    # Ковзна 24h волатильність BTC та її 60-денний перцентиль
    rv24 = [0.0] * n
    for i in range(1, n):
        r1[i] = math.log(cl[i] / max(cl[i - 1], 1e-9))
        if i >= 2: r2[i] = math.log(cl[i] / max(cl[i - 2], 1e-9))
        if i >= 3: r3[i] = math.log(cl[i] / max(cl[i - 3], 1e-9))
        if i >= 6: r6[i] = math.log(cl[i] / max(cl[i - 6], 1e-9))
        if i >= 24: r24[i] = math.log(cl[i] / max(cl[i - 24], 1e-9))
        if i >= 24:
            w = r1[i - 23 : i + 1]
            m = sum(w) / 24.0
            rv24[i] = math.sqrt(sum((x - m) ** 2 for x in w) / 24.0)

    # Каузальний стан ринку + м'який гістерезис
    cur_reg = "SIDEWAYS_CHOP"
    pend_reg = "SIDEWAYS_CHOP"
    pend_cnt = 0
    for i in range(n):
        c = cl[i]
        bull[i] = c > e200[i] and c > e50[i]
        bear[i] = c < e200[i] and c < e50[i]
        if i >= 200:
            hist = rv24[max(24, i - 1440) : i]
            if hist:
                cur_v = rv24[i]
                btc_vol_pct[i] = sum(1 for x in hist if x < cur_v) / len(hist)

        dist_e50 = abs(c - e50[i]) / max(atr[i], c * 0.003)
        rng24_p = (hi24[i] - lo24[i]) / max(c, 1e-9)
        er72 = 0.5
        if i >= 72:
            net_m = abs(c - cl[i - 72])
            path = sum(abs(cl[k] - cl[k - 1]) for k in range(i - 71, i + 1))
            er72 = net_m / max(path, 1e-9)
        btc_er72[i] = er72
        is_chop[i] = (dist_e50 < 0.85 and rng24_p < 0.022) or (er72 < 0.12)

        # Визначення режиму
        storm_now = (flush_cnt[i] >= 8) or (abs(r3[i]) >= 0.024) or (abs(r6[i]) >= 0.036) or (btc_vol_pct[i] >= 0.88)
        sqz_now = (btc_vol_pct[i] <= 0.25) and (rng24_p < 0.020)
        if storm_now:
            # Шторм вмикається миттєво без затримки
            cur_reg = "STORM_PANIC"
            pend_reg = cur_reg; pend_cnt = 0
        else:
            raw_reg = (
                "SQUEEZE_TRANSITION" if sqz_now
                else "BULL_TREND" if (bull[i] and not is_chop[i])
                else "BEAR_TREND" if (bear[i] and not is_chop[i])
                else "SIDEWAYS_CHOP"
            )
            if raw_reg == cur_reg:
                pend_cnt = 0
            else:
                if raw_reg == pend_reg:
                    pend_cnt += 1
                else:
                    pend_reg = raw_reg; pend_cnt = 1
                # Перемикання тренд/боковик/стиснення після 4 годин підтвердження (1 свічка 4H)
                if pend_cnt >= 4 or cur_reg == "STORM_PANIC":
                    cur_reg = raw_reg; pend_cnt = 0
        regime[i] = cur_reg

    btc_s.update({
        "bull": bull, "bear": bear, "r1": r1, "r2": r2, "r3": r3, "r6": r6, "r24": r24,
        "is_chop": is_chop, "vol_pct": btc_vol_pct, "er72": btc_er72,
        "regime": regime, "flush_cnt": flush_cnt, "breadth": breadth,
    })
    return btc_s


def eval_single_strategy(st_id, s, i, btc_s, b_idx, sess, cur_reg):
    """Оцінка 1 з 13 режимних стратегій (суворо каузально, без NY_PM для пробоїв, ATR <= 3.2%)."""
    c = s["close"][i]
    atr = max(s["atr14"][i], c * 0.004)
    atr_pct = atr / max(c, 1e-9)
    if atr_pct > 0.032 or atr_pct < 0.0035:
        return None

    o, h, l = s["open"][i], s["high"][i], s["low"][i]
    rng = max(h - l, 1e-9)
    body = abs(c - o)
    body_r = body / rng
    b_lo, b_hi = (o, c) if o < c else (c, o)
    lo_w = (b_lo - l) / rng
    up_w = (h - b_hi) / rng

    e20, e50, e200 = s["ema20"][i], s["ema50"][i], s["ema200"][i]
    rsi = s["rsi14"][i]
    vz = s["volZ"][i]
    fbps = s["fund"][i]
    btc_bull = btc_s["bull"][b_idx]
    btc_bear = btc_s["bear"][b_idx]
    btc_r3 = btc_s["r3"][b_idx]
    rs24 = s["r24"][i] - btc_s["r24"][b_idx]

    def safe_sl(mult, cap=0.032):
        return max(c * 0.0115, min(c * cap, atr * mult))

    # ==================== РЕЖИМ 1: ТРЕНД ====================
    if st_id == "T1_96H_CLEAN":
        # Еталон з Раунду 3: T1 96H + BTC Chop Guard + виключено збитковий NY_PM (-19.1R)
        if sess == "NY_PM" or btc_s["is_chop"][b_idx]:
            return None
        if c > s["don_hi96"][i] and c > e50 > e200 and vz >= 1.2 and body_r >= 0.45 and not btc_bear and btc_r3 > -0.012:
            sl_d = safe_sl(2.0)
            entry = c * 0.9992
            return {"direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.2, "exit_mode": "TRAIL", "fill_ttl": 1, "max_hold": 192, "rank": vz + rs24 * 10}
        if c < s["don_lo96"][i] and c < e50 < e200 and vz >= 1.2 and body_r >= 0.45 and not btc_bull and btc_r3 < 0.012:
            sl_d = safe_sl(2.0)
            entry = c * 1.0008
            return {"direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.2, "exit_mode": "TRAIL", "fill_ttl": 1, "max_hold": 192, "rank": vz - rs24 * 10}
        return None

    if st_id == "T2_RETEST_MAKER":
        # Пробій 72H/96H з об'ємом + лімітка на ретест пробитої межі каналу (TTL = 8h, 0% Maker!)
        if sess == "NY_PM" or btc_s["is_chop"][b_idx]:
            return None
        dh, dl = s["don_hi96"][i], s["don_lo96"][i]
        if c > dh and c > e50 > e200 and vz >= 1.3 and body_r >= 0.45 and not btc_bear and btc_r3 > -0.012:
            entry = dh * 1.0010
            if entry >= c: entry = c * 0.9985
            sl_d = safe_sl(1.85)
            return {"direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.2, "exit_mode": "TRAIL", "fill_ttl": 8, "max_hold": 192, "rank": vz + rs24 * 10}
        if c < dl and c < e50 < e200 and vz >= 1.3 and body_r >= 0.45 and not btc_bull and btc_r3 < 0.012:
            entry = dl * 0.9990
            if entry <= c: entry = c * 1.0015
            sl_d = safe_sl(1.85)
            return {"direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.2, "exit_mode": "TRAIL", "fill_ttl": 8, "max_hold": 192, "rank": vz - rs24 * 10}
        return None

    if st_id == "T3_4H_PULLBACK":
        # Старший ТФ 4H: відкат до EMA20 (4H) по тренду EMA50/200 (4H) + підтвердження закриття 4H свічки + вільний трейл
        if not s["h4_is_close"][i] or btc_s["is_chop"][b_idx]:
            return None
        c4, o4, h4, l4 = s["h4_close"][i], s["h4_open"][i], s["h4_high"][i], s["h4_low"][i]
        e20_4, e50_4, e200_4 = s["h4_ema20"][i], s["h4_ema50"][i], s["h4_ema200"][i]
        a4 = max(s["h4_atr14"][i], c4 * 0.008)
        rng4 = max(h4 - l4, 1e-9)
        br4 = abs(c4 - o4) / rng4
        sl_d = max(c * 0.0130, min(c * 0.036, a4 * 1.35))
        if e50_4 > e200_4 and c4 > e50_4 and l4 <= e20_4 * 1.004 and c4 > o4 and br4 >= 0.40 and c4 > s["h4_prev_hi"][i] * 0.996 and not btc_bear:
            entry = c * 0.9992
            return {"direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.6, "exit_mode": "TRAIL", "fill_ttl": 2, "max_hold": 240, "rank": br4 + max(0.0, rs24 * 10)}
        if e50_4 < e200_4 and c4 < e50_4 and h4 >= e20_4 * 0.996 and c4 < o4 and br4 >= 0.40 and c4 < s["h4_prev_lo"][i] * 1.004 and not btc_bull:
            entry = c * 1.0008
            return {"direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.6, "exit_mode": "TRAIL", "fill_ttl": 2, "max_hold": 240, "rank": br4 + max(0.0, -rs24 * 10)}
        return None

    if st_id == "T4_FUND_SQUEEZE":
        # Фандинг-сквіз ПО ТРЕНДУ: мінусовий фандинг + пробій 24H high -> LONG; перегрітий +фандинг + пробій 24H low -> SHORT
        if sess == "NY_PM" or btc_s["is_chop"][b_idx]:
            return None
        if fbps <= -1.20 and c > s["don_hi24"][i] and c > e20 and vz >= 1.0 and body_r >= 0.45 and not btc_bear:
            sl_d = safe_sl(1.90)
            entry = c * 0.9992
            return {"direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.2, "exit_mode": "TRAIL", "fill_ttl": 1, "max_hold": 144, "rank": abs(fbps) + vz}
        if fbps >= 2.00 and c < s["don_lo24"][i] and c < e20 and vz >= 1.0 and body_r >= 0.45 and not btc_bull:
            sl_d = safe_sl(1.90)
            entry = c * 1.0008
            return {"direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.2, "exit_mode": "TRAIL", "fill_ttl": 1, "max_hold": 144, "rank": fbps + vz}
        return None

    if st_id == "T5_BTC_LEADLAG":
        # Наздоганяння імпульсу BTC: BTC дав >= 1.1% за 2h, а ліквідний альт відстав > 1.1 ATR
        br2 = btc_s["r2"][b_idx]
        if abs(br2) < 0.011:
            return None
        lag = (br2 - s["r2"][i]) / max(atr_pct, 0.005)
        sl_d = safe_sl(1.35, 0.025)
        if br2 >= 0.011 and lag >= 1.10 and c > e50 and rsi < 66.0:
            entry = c * 0.9992
            return {"direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": entry + sl_d * 1.5, "trail_atr": 0.0, "exit_mode": "FIXED", "fill_ttl": 1, "max_hold": 6, "rank": lag}
        if br2 <= -0.011 and lag <= -1.10 and c < e50 and rsi > 34.0:
            entry = c * 1.0008
            return {"direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": entry - sl_d * 1.5, "trail_atr": 0.0, "exit_mode": "FIXED", "fill_ttl": 1, "max_hold": 6, "rank": -lag}
        return None

    # ==================== РЕЖИМ 2: БОКОВИК (SIDEWAYS_CHOP) ====================
    if st_id == "R2_VWAP_CHOP":
        # Повернення до VWAP 48h ВИКЛЮЧНО в режимі боковику BTC!
        if cur_reg != "SIDEWAYS_CHOP" or s["park"][i] > 1.55:
            return None
        z_vw = (c - s["vwap48"][i]) / max(s["vwap_sd48"][i], 1e-9)
        sl_d = safe_sl(1.45, 0.024)
        if c > e200 and z_vw <= -1.85 and rsi <= 36.0 and lo_w >= 0.30:
            entry = c * 0.9988
            return {"direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": entry + sl_d * 1.8, "trail_atr": 0.0, "exit_mode": "FIXED", "fill_ttl": 1, "max_hold": 24, "rank": -z_vw}
        if c < e200 and z_vw >= 1.85 and rsi >= 64.0 and up_w >= 0.30:
            entry = c * 1.0012
            return {"direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": entry - sl_d * 1.8, "trail_atr": 0.0, "exit_mode": "FIXED", "fill_ttl": 1, "max_hold": 24, "rank": z_vw}
        return None

    if st_id == "R3_RANGE_SFP":
        # Хибний винос 48H меж (SFP) ВИКЛЮЧНО в боковику!
        if cur_reg != "SIDEWAYS_CHOP":
            return None
        if h > s["don_hi48"][i] and c < s["don_hi48"][i] and up_w >= 0.42 and vz >= 1.0:
            sl_d = max(c * 0.0115, min(c * 0.026, (h - c) + atr * 0.35))
            entry = c * 1.0010
            return {"direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": entry - sl_d * 1.8, "trail_atr": 0.0, "exit_mode": "FIXED", "fill_ttl": 1, "max_hold": 24, "rank": up_w + vz * 0.4}
        if l < s["don_lo48"][i] and c > s["don_lo48"][i] and lo_w >= 0.42 and vz >= 1.0:
            sl_d = max(c * 0.0115, min(c * 0.026, (c - l) + atr * 0.35))
            entry = c * 0.9990
            return {"direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": entry + sl_d * 1.8, "trail_atr": 0.0, "exit_mode": "FIXED", "fill_ttl": 1, "max_hold": 24, "rank": lo_w + vz * 0.4}
        return None

    if st_id == "R4_FUND_CARRY":
        # Фандинг-керрі біля меж 48H діапазону ВИКЛЮЧНО в боковику!
        if cur_reg != "SIDEWAYS_CHOP":
            return None
        r48 = max(s["don_hi48"][i] - s["don_lo48"][i], atr)
        pos48 = (c - s["don_lo48"][i]) / r48
        sl_d = safe_sl(1.50, 0.025)
        if fbps >= 2.0 and pos48 >= 0.78 and (up_w >= 0.30 or c < o):
            entry = c * 1.0010
            return {"direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": entry - sl_d * 1.8, "trail_atr": 0.0, "exit_mode": "FIXED", "fill_ttl": 1, "max_hold": 24, "rank": fbps + pos48}
        if -6.0 <= fbps <= -2.0 and pos48 <= 0.22 and (lo_w >= 0.30 and c > o):
            entry = c * 0.9990
            return {"direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": entry + sl_d * 1.8, "trail_atr": 0.0, "exit_mode": "FIXED", "fill_ttl": 1, "max_hold": 24, "rank": abs(fbps) + (1.0 - pos48)}
        return None

    # ==================== РЕЖИМ 3: СТИСНЕННЯ / НАКОПИЧЕННЯ ====================
    if st_id == "S1_4H_SQUEEZE":
        # 4H Bollinger-inside-Keltner Squeeze Breakout (>=4 барів 4H стиснення + пробій на об'ємі + вільний трейл)
        if not s["h4_is_close"][i] or i < 5:
            return None
        prev_sqz = s["h4_sqz_bars"][i - 4] if i >= 4 else 0
        if prev_sqz < 4 or s["h4_vol_z"][i] < 1.2:
            return None
        c4, o4, h4, l4 = s["h4_close"][i], s["h4_open"][i], s["h4_high"][i], s["h4_low"][i]
        a4 = max(s["h4_atr14"][i], c4 * 0.008)
        br4 = abs(c4 - o4) / max(h4 - l4, 1e-9)
        if br4 < 0.50:
            return None
        sl_d = max(c * 0.0130, min(c * 0.036, a4 * 1.45))
        if c4 > o4 and c4 > s["h4_don_hi12"][i] and c4 > s["h4_ema50"][i] and not btc_bear:
            entry = c * 0.9992
            return {"direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.6, "exit_mode": "TRAIL", "fill_ttl": 2, "max_hold": 240, "rank": s["h4_vol_z"][i] + prev_sqz * 0.2}
        if c4 < o4 and c4 < s["h4_don_lo12"][i] and c4 < s["h4_ema50"][i] and not btc_bull:
            entry = c * 1.0008
            return {"direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.6, "exit_mode": "TRAIL", "fill_ttl": 2, "max_hold": 240, "rank": s["h4_vol_z"][i] + prev_sqz * 0.2}
        return None

    if st_id == "S2_SILENT_ACCUM":
        # Тихе накопичення: 3 попередні бари вузькі (<0.8 ATR) зі зростаючим об'ємом, поточний пробиває 24H екстремум
        if sess == "NY_PM" or i < 4 or vz < 1.3 or body_r < 0.50:
            return None
        vo = s["vol"]
        quiet_3 = (
            (s["high"][i - 1] - s["low"][i - 1]) < atr * 0.95
            and (s["high"][i - 2] - s["low"][i - 2]) < atr * 0.95
            and (s["high"][i - 3] - s["low"][i - 3]) < atr * 0.95
            and vo[i - 1] > vo[i - 2] > vo[i - 3]
        )
        if not quiet_3:
            return None
        sl_d = safe_sl(1.85)
        if c > s["don_hi24"][i] and c > e50 > e200 and not btc_bear:
            entry = c * 0.9992
            return {"direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.2, "exit_mode": "TRAIL", "fill_ttl": 1, "max_hold": 168, "rank": vz + rs24 * 8}
        if c < s["don_lo24"][i] and c < e50 < e200 and not btc_bull:
            entry = c * 1.0008
            return {"direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.2, "exit_mode": "TRAIL", "fill_ttl": 1, "max_hold": 168, "rank": vz - rs24 * 8}
        return None

    # ==================== РЕЖИМ 4: ШТОРМ / ПАНІКА (STORM_PANIC) ====================
    if st_id == "P1_MASS_FLUSH":
        # Масове вимивання: >= 8 монет пролилися одночасно + падіння свічки <= -2.3 ATR + об'єм + поглинання, вихід 24h
        if btc_s["flush_cnt"][b_idx] < 8:
            return None
        drop_atr = (c - o) / atr
        if drop_atr <= -2.30 and vz >= 2.2 and lo_w >= 0.22 and c >= l + rng * 0.30:
            sl_d = safe_sl(2.0, 0.036)
            entry = c * 0.9995
            return {"direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 0.0, "exit_mode": "TIME_24H", "fill_ttl": 1, "max_hold": 24, "rank": -drop_atr + vz * 0.5}
        return None

    if st_id == "P2_DEADCAT_SHORT":
        # Післяшоковий шорт відскоку («дохлої кішки»): після обвалу BTC <= -2.5% за 6h, альт відскочив до EMA20 під EMA50
        if btc_s["r6"][b_idx] > -0.025 and btc_s["r24"][b_idx] > -0.035:
            return None
        if c < e50 and h >= e20 * 0.995 and c < e20 and (up_w >= 0.32 or (c < o and body_r >= 0.45)):
            sl_d = safe_sl(1.65, 0.030)
            entry = c * 1.0008
            return {"direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / entry,
                    "tp_price": 0.0, "trail_atr": 2.0, "exit_mode": "TRAIL", "fill_ttl": 1, "max_hold": 48, "rank": up_w + abs(btc_s["r6"][b_idx]) * 20}
        return None

    return None


ALL_REGIME_STRATEGIES = [
    ("T1_96H_CLEAN",    "ТРЕНД",    "T1: 96H Donchian + Chop-фільтр (без NY_PM)"),
    ("T2_RETEST_MAKER", "ТРЕНД",    "T2: Пробій 96H + лімітний ретест (0% Maker)"),
    ("T3_4H_PULLBACK",  "ТРЕНД",    "T3: Відкат 4H до EMA20 по тренду + трейл"),
    ("T4_FUND_SQUEEZE", "ТРЕНД",    "T4: Фандинг-сквіз по тренду (пробій 24H)"),
    ("T5_BTC_LEADLAG",  "ТРЕНД",    "T5: Наздоганяння імпульсу BTC (Lead-Lag 6h)"),
    ("R1_PAIR_MOMENTUM","БОКОВИК",  "R1: Парний Лонг-лідер / Шорт-аутсайдер (боковик)"),
    ("R2_VWAP_CHOP",    "БОКОВИК",  "R2: Повернення до VWAP 48h (суто в боковику)"),
    ("R3_RANGE_SFP",    "БОКОВИК",  "R3: Хибний винос 48H меж SFP (суто в боковику)"),
    ("R4_FUND_CARRY",   "БОКОВИК",  "R4: Фандинг-керрі на межах 48H (суто в боковику)"),
    ("S1_4H_SQUEEZE",   "СТИСНЕННЯ","S1: 4H Bollinger/Keltner Squeeze Breakout"),
    ("S2_SILENT_ACCUM", "СТИСНЕННЯ","S2: Тихе накопичення 3H + пробій 24H"),
    ("P1_MASS_FLUSH",   "ШТОРМ",    "P1: Масове вимивання >=8 монет (вихід 24h)"),
    ("P2_DEADCAT_SHORT","ШТОРМ",    "P2: Післяшоковий шорт відскоку (Dead-Cat)"),
]


def simulate_regime_system(
    btc_s,
    coin_models,
    strat_ids,
    label,
    regime_tag="ALL",
    days=365,
    deposit=1000.0,
    risk_pct=1.50,
    reinvest_mode="FIXED",
    reinvest_share=0.0,
    max_slots=4,
    max_same=2,
    daily_cap=4,
    sleep_guard=True,
    maker_fee=0.0,
    taker_fee=0.0002,
    entry_slip=0.0002,
    stop_slip=0.0005,
    return_trades=False,
):
    """Швидкий чесний симулятор 1 стратегії або мульти-режимного Роутера на 250 реальних монетах."""
    equity = deposit
    base_dep = deposit
    peak_eq = deposit
    max_dd_pct = 0.0
    cum_r = 0.0
    tot_cost_r = 0.0
    tot_fund_r = 0.0

    open_pos = {}
    cooldown = {}
    daily_cnt = {}
    closed_trades = []
    monthly_r = {}
    by_strat_r = {}

    start_bar = max(210, btc_s["n"] - days * 24)
    mid_ts = btc_s["ts"][start_bar + (btc_s["n"] - start_bar) // 2]
    dt0 = datetime.datetime.fromtimestamp(btc_s["ts"][start_bar] / 1000.0, tz=datetime.timezone.utc)
    last_period = iso_week_key(btc_s["ts"][start_bar]) if reinvest_mode == "WEEKLY" else quarter_key(dt0)
    per_start_eq = deposit
    has_pair_mom = "R1_PAIR_MOMENTUM" in strat_ids
    non_pair_ids = [x for x in strat_ids if x != "R1_PAIR_MOMENTUM"]

    for b_idx in range(start_bar, btc_s["n"]):
        now_ts = btc_s["ts"][b_idx]
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        day_k = dt.strftime("%Y-%m-%d")
        mon_k = dt.strftime("%Y-%m")
        cur_reg = btc_s["regime"][b_idx]

        if reinvest_mode != "FIXED" and reinvest_share > 0.0:
            cur_per = iso_week_key(now_ts) if reinvest_mode == "WEEKLY" else quarter_key(dt)
            if cur_per != last_period:
                if equity > per_start_eq:
                    base_dep += (equity - per_start_eq) * reinvest_share
                else:
                    base_dep = min(base_dep, max(equity, base_dep * 0.90))
                per_start_eq = equity
                last_period = cur_per

        is_fund_h = (dt.hour % 8) == 0

        # 1. Супровід відкритих позицій
        for sym in list(open_pos.keys()):
            pos = open_pos[sym]
            cm = pos["cm"]
            ci = cm["s"]["ts_to_idx"].get(now_ts)
            if ci is None:
                continue
            s = cm["s"]
            hi, lo, cl = s["high"][ci], s["low"][ci], s["close"][ci]
            atr_c = max(s["atr14"][ci], cl * 0.004)
            is_l = pos["direction"] == "LONG"

            if not pos["filled"]:
                filled = (lo <= pos["entry"]) if is_l else (hi >= pos["entry"])
                if not filled:
                    pos["wait_bars"] += 1
                    if pos["wait_bars"] >= pos["fill_ttl"]:
                        del open_pos[sym]
                    continue
                pos["filled"] = True
                pos["filled_ts"] = now_ts

            if is_fund_h and now_ts > pos["filled_ts"]:
                fb = s["fund"][ci] / 10000.0
                signed_f = -fb if is_l else fb
                pos["fund_r"] += signed_f / pos["sl_frac"]

            hit_sl = (lo <= pos["active_sl"]) if is_l else (hi >= pos["active_sl"])
            exit_px = 0.0
            reason = ""
            is_taker = True

            if hit_sl:
                exit_px = pos["active_sl"]
                reason = "Трейл" if pos["trailed"] else ("БУ" if pos["be_hit"] else "SL")
                is_taker = not (pos["trailed"] or pos["be_hit"])
            elif pos["exit_mode"] == "FIXED":
                hit_tp = (hi >= pos["tp"]) if is_l else (lo <= pos["tp"])
                if hit_tp:
                    exit_px = pos["tp"]; reason = "TP"; is_taker = False
                elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                    exit_px = cl; reason = "Timeout"; is_taker = True
            elif pos["exit_mode"] == "TIME_24H":
                if now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                    exit_px = cl; reason = "24h Exit"; is_taker = True
                else:
                    fav_r = ((hi - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - lo) / pos["sl_dist"])
                    if fav_r >= 2.0 and not pos["be_hit"]:
                        pos["active_sl"] = pos["entry"] * (1.0006 if is_l else 0.9994)
                        pos["be_hit"] = True
            else:
                # Вільний трейл без стелі тейка
                if now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                    exit_px = cl; reason = f"Timeout {pos['max_hold']}h"; is_taker = True
                else:
                    tr_lvl = (cl - atr_c * pos["trail_atr"]) if is_l else (cl + atr_c * pos["trail_atr"])
                    if is_l and tr_lvl > pos["active_sl"] and tr_lvl < cl:
                        pos["active_sl"] = tr_lvl; pos["trailed"] = True
                    elif (not is_l) and tr_lvl < pos["active_sl"] and tr_lvl > cl:
                        pos["active_sl"] = tr_lvl; pos["trailed"] = True

            if exit_px > 0.0:
                gross_r = ((exit_px - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - exit_px) / pos["sl_dist"])
                fee_frac = (maker_fee + taker_fee) if is_taker else (2.0 * maker_fee)
                fee_r = fee_frac / pos["sl_frac"]
                # Лімітний ретест має менше прослизання на вході (0.0001)
                e_slip = 0.0001 if pos["fill_ttl"] > 1 else entry_slip
                slip_frac = e_slip + (stop_slip if is_taker else 0.0)
                slip_r = slip_frac / pos["sl_frac"]
                net_r = gross_r + pos["fund_r"] - fee_r - slip_r
                net_usd = pos["risk_usd"] * net_r

                equity = max(10.0, equity + net_usd)
                cum_r += net_r
                tot_cost_r += (fee_r + slip_r)
                tot_fund_r += pos["fund_r"]
                monthly_r[mon_k] = monthly_r.get(mon_k, 0.0) + net_r
                st_stat = by_strat_r.setdefault(pos["st_id"], [0, 0.0])
                st_stat[0] += 1; st_stat[1] += net_r

                if equity > peak_eq:
                    peak_eq = equity
                dd_p = (peak_eq - equity) / peak_eq * 100.0 if peak_eq > 0 else 0.0
                if dd_p > max_dd_pct:
                    max_dd_pct = dd_p

                closed_trades.append({
                    "time_utc": dt.strftime("%Y-%m-%d %H:%M"),
                    "half": "H1" if now_ts < mid_ts else "H2",
                    "symbol": sym,
                    "strategy": pos["st_id"],
                    "regime": pos["entry_reg"],
                    "direction": pos["direction"],
                    "entry": round(pos["entry"], 6),
                    "exit": round(exit_px, 6),
                    "reason": reason,
                    "net_r": round(net_r, 4),
                    "net_usd": round(net_usd, 2),
                    "equity_after": round(equity, 2),
                })
                del open_pos[sym]
                cooldown[sym] = now_ts + 8 * 3_600_000

        # 2. Пошук нових входів
        is_sleep = sleep_guard and (dt.hour >= 22 or dt.hour < 6)
        if (not is_sleep) and len(open_pos) < max_slots and daily_cnt.get(day_k, 0) < daily_cap:
            if not is_macro_blackout(now_ts):
                sess = detect_session(now_ts)

                # Спеціальний крос-секційний генератор для R1_PAIR_MOMENTUM (раз на 12h у боковику: о 08:00 та 16:00 UTC)
                if has_pair_mom and cur_reg == "SIDEWAYS_CHOP" and dt.hour in (8, 16) and len(open_pos) <= max_slots - 2:
                    ranked_mom = []
                    for cm in coin_models:
                        sym = cm["symbol"]
                        if is_excluded_tradfi(sym) or sym in open_pos or cooldown.get(sym, 0) > now_ts:
                            continue
                        ci = cm["s"]["ts_to_idx"].get(now_ts)
                        if ci is None or ci < 170:
                            continue
                        s = cm["s"]
                        c = s["close"][ci]
                        ap = max(s["atr14"][ci], c * 0.004) / max(c, 1e-9)
                        if ap > 0.030 or ap < 0.004:
                            continue
                        # 5-денний risk-adjusted momentum
                        score = s["r120"][ci] / ap
                        ranked_mom.append((score, cm, ci, c, ap))
                    if len(ranked_mom) >= 20:
                        ranked_mom.sort(key=lambda x: x[0])
                        # Беремо 1 найслабшу (SHORT) і 1 найсильнішу (LONG) одночасно для нейтральності до BTC!
                        bot_sc, bot_cm, bot_ci, bot_c, bot_ap = ranked_mom[0]
                        top_sc, top_cm, top_ci, top_c, top_ap = ranked_mom[-1]
                        if top_sc >= 3.0 and bot_sc <= -3.0:
                            for d_p, p_cm, p_c, p_ap in [("LONG", top_cm, top_c, top_ap), ("SHORT", bot_cm, bot_c, bot_ap)]:
                                if len(open_pos) >= max_slots or daily_cnt.get(day_k, 0) >= daily_cap:
                                    break
                                sl_d = max(p_c * 0.014, min(p_c * 0.032, p_c * p_ap * 2.0))
                                ent = p_c * (0.9992 if d_p == "LONG" else 1.0008)
                                sl_px = ent - sl_d if d_p == "LONG" else ent + sl_d
                                open_pos[p_cm["symbol"]] = {
                                    "cm": p_cm, "st_id": "R1_PAIR_MOMENTUM", "entry_reg": cur_reg,
                                    "direction": d_p, "entry": ent, "active_sl": sl_px,
                                    "sl_dist": sl_d, "sl_frac": sl_d / ent, "tp": 0.0,
                                    "trail_atr": 2.2, "exit_mode": "TRAIL", "fill_ttl": 1, "wait_bars": 0,
                                    "max_hold": 36, "risk_usd": base_dep * (risk_pct / 100.0),
                                    "filled": False, "filled_ts": 0, "trailed": False, "be_hit": False, "fund_r": 0.0,
                                }
                                daily_cnt[day_k] = daily_cnt.get(day_k, 0) + 1

                # Звичайний перебір активних стратегій для поточного стану ринку
                if non_pair_ids and len(open_pos) < max_slots and daily_cnt.get(day_k, 0) < daily_cap:
                    # Швидкий пре-фільтр: пропускаємо перебір 250 монет, якщо жодна зі стратегій не активна в цьому барі
                    active_now = []
                    for st_id in non_pair_ids:
                        if st_id in ("R2_VWAP_CHOP", "R3_RANGE_SFP", "R4_FUND_CARRY") and cur_reg != "SIDEWAYS_CHOP":
                            continue
                        if st_id == "P1_MASS_FLUSH" and btc_s["flush_cnt"][b_idx] < 8:
                            continue
                        if st_id == "P2_DEADCAT_SHORT" and (btc_s["r6"][b_idx] > -0.025 and btc_s["r24"][b_idx] > -0.035):
                            continue
                        if st_id == "T5_BTC_LEADLAG" and abs(btc_s["r2"][b_idx]) < 0.011:
                            continue
                        if st_id in ("T1_96H_CLEAN", "T2_RETEST_MAKER", "T4_FUND_SQUEEZE") and (sess == "NY_PM" or btc_s["is_chop"][b_idx]):
                            continue
                        if st_id == "T3_4H_PULLBACK" and btc_s["is_chop"][b_idx]:
                            continue
                        active_now.append(st_id)

                    if active_now:
                        cands = []
                        for cm in coin_models:
                            sym = cm["symbol"]
                            if is_excluded_tradfi(sym) or sym in open_pos or cooldown.get(sym, 0) > now_ts:
                                continue
                            ci = cm["s"]["ts_to_idx"].get(now_ts)
                            if ci is None or ci < 170:
                                continue
                            for st_id in active_now:
                                sig = eval_single_strategy(st_id, cm["s"], ci, btc_s, b_idx, sess, cur_reg)
                                if sig:
                                    cands.append((cm, st_id, sig))
                                    break
                        if cands:
                            cands.sort(key=lambda x: x[2]["rank"], reverse=True)
                            l_cnt = sum(1 for p in open_pos.values() if p["direction"] == "LONG")
                            s_cnt = sum(1 for p in open_pos.values() if p["direction"] == "SHORT")
                            for cm, st_id, sig in cands:
                                if len(open_pos) >= max_slots or daily_cnt.get(day_k, 0) >= daily_cap:
                                    break
                                d = sig["direction"]
                                if d == "LONG" and l_cnt >= max_same:
                                    continue
                                if d == "SHORT" and s_cnt >= max_same:
                                    continue
                                open_pos[cm["symbol"]] = {
                                    "cm": cm, "st_id": st_id, "entry_reg": cur_reg,
                                    "direction": d, "entry": sig["entry"], "active_sl": sig["sl_price"],
                                    "sl_dist": sig["sl_dist"], "sl_frac": sig["sl_frac"],
                                    "tp": sig["tp_price"], "trail_atr": sig["trail_atr"],
                                    "exit_mode": sig["exit_mode"], "fill_ttl": sig["fill_ttl"],
                                    "wait_bars": 0, "max_hold": sig["max_hold"],
                                    "risk_usd": base_dep * (risk_pct / 100.0),
                                    "filled": False, "filled_ts": 0, "trailed": False, "be_hit": False, "fund_r": 0.0,
                                }
                                daily_cnt[day_k] = daily_cnt.get(day_k, 0) + 1
                                if d == "LONG": l_cnt += 1
                                else: s_cnt += 1

    # Метрики
    n = len(closed_trades)
    w_list = [t["net_r"] for t in closed_trades if t["net_r"] > 0]
    l_list = [abs(t["net_r"]) for t in closed_trades if t["net_r"] <= 0]
    gw, gl = sum(w_list), sum(l_list)
    wr = (len(w_list) / n * 100.0) if n else 0.0
    avg_w = (gw / len(w_list)) if w_list else 0.0
    avg_l = (gl / len(l_list)) if l_list else 0.0
    real_rr = (avg_w / avg_l) if avg_l > 0 else 0.0
    pf = (gw / gl) if gl > 0 else (9.99 if gw > 0 else 0.0)
    h1_r = sum(t["net_r"] for t in closed_trades if t["half"] == "H1")
    h2_r = sum(t["net_r"] for t in closed_trades if t["half"] == "H2")
    l_r = sum(t["net_r"] for t in closed_trades if t["direction"] == "LONG")
    s_r = sum(t["net_r"] for t in closed_trades if t["direction"] == "SHORT")
    roi_pct = (equity - deposit) / deposit * 100.0
    calmar = (roi_pct / max_dd_pct) if max_dd_pct > 0.1 else 0.0
    green_m = sum(1 for v in monthly_r.values() if v > 0)

    sorted_r = sorted((t["net_r"] for t in closed_trades), reverse=True)
    top1_r = sorted_r[0] if len(sorted_r) >= 1 else 0.0
    no_top1_r = cum_r - top1_r
    no_top3_r = cum_r - sum(sorted_r[:3])

    out = {
        "id": "+".join(strat_ids),
        "режим": regime_tag,
        "назва": label,
        "угод": n,
        "winrate_pct": round(wr, 1),
        "real_rr": round(real_rr, 2),
        "profit_factor": round(pf, 2),
        "net_r": round(cum_r, 1),
        "без_топ1_r": round(no_top1_r, 1),
        "без_топ3_r": round(no_top3_r, 1),
        "h1_r": round(h1_r, 1),
        "h2_r": round(h2_r, 1),
        "long_r": round(l_r, 1),
        "short_r": round(s_r, 1),
        "зелених_міс": f"{green_m}/{len(monthly_r)}",
        "фінал_usd": round(equity, 2),
        "roi_pct": round(roi_pct, 1),
        "макс_dd_pct": round(-max_dd_pct, 1),
        "roi_dd": round(calmar, 2),
        "стабільна_h1_h2": (h1_r > 0.0 and h2_r > 0.0 and n >= 15),
        "внесок_стратегій": {k: {"угод": v[0], "net_r": round(v[1], 1)} for k, v in sorted(by_strat_r.items())},
        "місяці": {k: round(v, 2) for k, v in sorted(monthly_r.items())},
    }
    if return_trades:
        out["trades"] = closed_trades
    return out


def run_regime_tournament(btc_s, coin_models, days=365, deposit=1000.0, risk_pct=1.50):
    if "regime" not in btc_s:
        precompute_market_regimes(btc_s, coin_models)
    for cm in coin_models:
        if "don_hi96" not in cm["s"]:
            precompute_coin_features(cm["s"])

    # Частина 1: прогін усіх 13 стратегій окремо за однакових умов (фікс 1.50%, 4 слоти, max_same=2)
    single_rows = []
    for st_id, reg_tag, lbl in ALL_REGIME_STRATEGIES:
        r = simulate_regime_system(
            btc_s, coin_models, [st_id], lbl, regime_tag=reg_tag,
            days=days, deposit=deposit, risk_pct=risk_pct,
            reinvest_mode="FIXED", reinvest_share=0.0,
            max_slots=4, max_same=2, daily_cap=4,
        )
        single_rows.append(r)

    # Авто-відбір: беремо по 1 найкращій плюсовій стратегії з кожного режиму (PF >= 1.05, Net R > 0, N >= 15)
    chosen_ids = []
    for reg_tag in ("ТРЕНД", "БОКОВИК", "СТИСНЕННЯ", "ШТОРМ"):
        cands = [r for r in single_rows if r["режим"] == reg_tag and r["net_r"] > 0.0 and r["profit_factor"] >= 1.05 and r["угод"] >= 15]
        cands.sort(key=lambda x: (x["стабільна_h1_h2"], x["roi_dd"], x["net_r"]), reverse=True)
        if cands:
            chosen_ids.append(cands[0]["id"])
    if not chosen_ids:
        chosen_ids = ["T1_96H_CLEAN"]

    short_tag = " + ".join(x.split("_")[0] for x in chosen_ids)

    # Частина 2: Порівняння Авто-Роутера (з різних ризиків) проти чистого еталону T1_96H_CLEAN
    router_presets = [
        (f"🏆 АВТО-РОУТЕР ({short_tag}) • Фікс 1.50%",              chosen_ids,       1.50, "FIXED",     0.00, 5, 2, 5, True),
        (f"🏆 АВТО-РОУТЕР ({short_tag}) • Квартал 25% (1.50%)",     chosen_ids,       1.50, "QUARTERLY", 0.25, 5, 2, 5, False),
        (f"🏆 АВТО-РОУТЕР ({short_tag}) • Фікс 1.25% (спокійний)",  chosen_ids,       1.25, "FIXED",     0.00, 5, 2, 5, False),
        (f"🏆 АВТО-РОУТЕР ({short_tag}) • Фікс 1.75% (динамічний)", chosen_ids,       1.75, "FIXED",     0.00, 5, 2, 5, False),
        ("Еталон: Лише T1_96H_CLEAN (без NY_PM) • Фікс 1.50%",      ["T1_96H_CLEAN"], 1.50, "FIXED",     0.00, 4, 2, 4, False),
    ]

    router_rows = []
    best_trades = []
    for p_lbl, p_ids, rp, rm, rs, msl, msm, dcp, keep_tr in router_presets:
        res = simulate_regime_system(
            btc_s, coin_models, p_ids, p_lbl, regime_tag="РОУТЕР",
            days=days, deposit=deposit, risk_pct=rp,
            reinvest_mode=rm, reinvest_share=rs,
            max_slots=msl, max_same=msm, daily_cap=dcp,
            return_trades=keep_tr,
        )
        if keep_tr:
            best_trades = res.pop("trades", [])
        router_rows.append(res)

    single_rows.sort(key=lambda x: (x["режим"], -x["net_r"]))
    # Підрахунок частки часу кожного режиму
    start_bar = max(210, btc_s["n"] - days * 24)
    reg_slice = btc_s["regime"][start_bar:]
    reg_dist = {}
    for rk in ("BULL_TREND", "BEAR_TREND", "SIDEWAYS_CHOP", "SQUEEZE_TRANSITION", "STORM_PANIC"):
        cnt = sum(1 for x in reg_slice if x == rk)
        reg_dist[rk] = round(cnt / max(1, len(reg_slice)) * 100.0, 1)

    return single_rows, router_rows, chosen_ids, reg_dist, best_trades


def format_regime_md(single_rows, router_rows, chosen_ids, reg_dist, meta):
    lines = [
        f"# Раунд 4 — Турнір 13 стратегій по 4 станах ринку ({meta['активних_монет']} монет, {meta['днів']} днів)",
        "",
        f"- **Активних монет:** `{meta['активних_монет']} / {meta['запитано_монет']}` | **Усього реальних 1H свічок:** `{meta['усього_свічок']:,}`",
        f"- **Частка станів ринку за рік:** `BULL {reg_dist.get('BULL_TREND',0)}%` • `BEAR {reg_dist.get('BEAR_TREND',0)}%` • `БОКОВИК {reg_dist.get('SIDEWAYS_CHOP',0)}%` • `СТИСНЕННЯ {reg_dist.get('SQUEEZE_TRANSITION',0)}%` • `ШТОРМ {reg_dist.get('STORM_PANIC',0)}%`",
        "- **Умови:** MEXC `0% Maker / 0.02% Taker`, прослизання `0.02% / 0.05%`, реальний `8h` фандинг, нічний сон `00:00–08:00 EET`, `max_same=2`, `ATR<=3.2%`, фіксований ризик `1.50%`.",
        "",
        "## 1. Результати всіх 13 стратегій окремо (кожна працює у своєму стані ринку)",
        "",
        "| Режим | Стратегія | Угод | WR% | Реал. R:R | PF | Net R | Без ТОП-1 / ТОП-3 | H1 / H2 | LONG / SHORT | Міс.+ | Фінал $ | Макс. DD | ROI/DD |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in single_rows:
        st = "✅" if r["стабільна_h1_h2"] else ("➖" if r["угод"] < 15 else "⚠️")
        lines.append(
            f"| `{r['режим']}` | **{r['назва']}** | {r['угод']} | {r['winrate_pct']:.1f}% | `1:{r['real_rr']:.2f}` | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | `{r['без_топ1_r']:+.1f} / {r['без_топ3_r']:+.1f}` | {st} `{r['h1_r']:+.1f} / {r['h2_r']:+.1f}` | "
            f"`{r['long_r']:+.1f} / {r['short_r']:+.1f}` | {r['зелених_міс']} | **${r['фінал_usd']:,.2f}** | `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        f"## 2. Зведена робота Авто-Роутера (відібрано: `{', '.join(chosen_ids)}`) vs чистий еталон",
        "",
        "| Портфель / Режим ризику (старт `$1,000`) | Угод | WR% | PF | Net R | Без ТОП-1 | H1 / H2 | Міс.+ | Фінал $ | ROI % | Макс. DD | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in router_rows:
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | {r['winrate_pct']:.1f}% | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | `{r['без_топ1_r']:+.1f}R` | `{r['h1_r']:+.1f} / {r['h2_r']:+.1f}` | {r['зелених_міс']} | "
            f"**${r['фінал_usd']:,.2f}** | `{r['roi_pct']:+.1f}%` | `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    primary = router_rows[0]
    if primary.get("внесок_стратегій"):
        lines += [
            "",
            "## 3. Внесок кожної стратегії всередині Авто-Роутера (`Фікс 1.50%`)",
            "",
            "| Стратегія | Угод | Net R |",
            "| :--- | :---: | :---: |",
        ]
        for sk, sv in primary["внесок_стратегій"].items():
            lines.append(f"| `{sk}` | {sv['угод']} | `{sv['net_r']:+.1f}R` |")

    if primary.get("місяці"):
        lines += [
            "",
            "## 4. Помісячний результат Авто-Роутера (`Фікс 1.50%`)",
            "",
            "| Місяць | Net R |",
            "| :--- | :---: |",
        ]
        for mk, mv in primary["місяці"].items():
            em = "🟢" if mv > 0 else "🔴"
            lines.append(f"| `{mk}` | {em} `{mv:+.2f}R` |")

    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Раунд 4: Турнір 13 стратегій по 4 станах ринку (UA)")
    parser.add_argument("--days", type=int, default=365)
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
    if len(btc_ds.get("bars", [])) < 220:
        print("ПОМИЛКА: недостатньо реальних свічок для BTCUSDT.")
        sys.exit(1)

    btc_s = precompute_series(btc_ds["bars"], btc_ds.get("funding", []))
    coin_models = []
    sources = {btc_ds["source"]: 1}
    total_bars = btc_s["n"]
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

    if not coin_models:
        print("ПОМИЛКА: не знайдено альткоїн-пар із реальними свічками у базі.")
        sys.exit(1)

    meta = {
        "біржа": args.exchange,
        "днів": args.days,
        "запитано_монет": len(coins),
        "активних_монет": len(coin_models),
        "усього_свічок": total_bars,
        "джерела": sources,
    }
    single_rows, router_rows, chosen_ids, reg_dist, best_trades = run_regime_tournament(
        btc_s, coin_models, days=args.days, deposit=args.deposit, risk_pct=args.risk
    )
    md = format_regime_md(single_rows, router_rows, chosen_ids, reg_dist, meta)

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "regime_tournament_ua.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(args.out, "regime_tournament_ua.json"), "w", encoding="utf-8") as f:
        json.dump(
            {"мета": meta, "стани_ринку_pct": reg_dist, "відібрано": chosen_ids, "стратегії": single_rows, "роутер": router_rows},
            f, ensure_ascii=False, indent=2,
        )
    if best_trades:
        cols = ["time_utc", "half", "symbol", "strategy", "regime", "direction", "entry", "exit", "reason", "net_r", "net_usd", "equity_after"]
        with open(os.path.join(args.out, "regime_best_trades.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for tr in best_trades:
                w.writerow(tr)
    print(md)


if __name__ == "__main__":
    main()
