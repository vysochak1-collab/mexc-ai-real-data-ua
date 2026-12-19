#!/usr/bin/env python3
"""
Раунд 10 (v27.11) — Лабораторія 15m Мікроструктури:
  Реальний Taker-Buy CVD + Perp/Spot Basis + Open Interest/Ліквідації + 24/7 API-бот (без нічної паузи, UA).

Усі 10 стратегій перевіряються строго каузально (без заглядання вперед) на реальних 15m барах:
  Таблиця 1 (10 соло-стратегій, 24/7, MEXC 0% Maker / 0.02% Taker, Місяць 1.50%):
    1. M1_CVD_ABSORPTION    — 15m поглинання по реальному Taker-Buy CVD (винос 6h low/high + дивергенція/викуп CVD, 0% Maker)
    2. M2_CVD_BREAKOUT      — 15m пробій 12h Donchian із агресивним потоком CVD_Z >= 1.8 по 4H EMA50 (трейл 2.6 ATR)
    3. M3_BASIS_SNAPBACK    — 15m арбітраж базису Perp↔Spot (|basis| >= 25bp та |basis_z| >= 2.4, 0% Maker, повернення до середнього)
    4. M4_BASIS_EXTREME_40  — 15m жорсткий базис-снапбек (|basis| >= 40bp та |basis_z| >= 2.8, вища точність)
    5. M5_OI_LIQ_FLUSH      — Справжній OI + Ліквідації + CVD викуп (спрацьовує ТІЛЬКИ на барах із реальними даними OI/Liq!)
    6. M6_FUND_PRE_SETTLE   — Передвиплатний шорт-сквіз / перегрів за 1-3h до 8h фандингу + розворот CVD
    7. M7_S1_4H_SLEEP       — Еталон S1_4H_SQUEEZE SHORT із нічною паузою 00:00-08:00 (ручний режим)
    8. M8_S1_4H_24_7        — S1_4H_SQUEEZE SHORT 24/7 БЕЗ нічної паузи + BE_SLOT_UNLOCK (API-бот!)
    9. M9_S1_MTF_2H_4H_24_7 — Мульти-таймфреймовий 2H + 4H стиск SHORT 24/7 + BE_SLOT_UNLOCK
   10. M10_S1_4H_CVD_FILTER — S1_4H_SQUEEZE SHORT 24/7 із фільтром реального від'ємного CVD на пробої

  Таблиця 2 (Портфелі + Жорсткий стрес-тест комісій):
    - MICRO_A_ONLY_15M      — Авто-відбір усіх прибуткових 15m мікроструктурних модулів (PF >= 1.12, NetR >= +8R)
    - MICRO_B_24_7_PRO      — Повний 24/7 API-бот: S1_4H_24_7 + усі прибуткові 15m модулі (MEXC 0% / 0.02%)
    - MICRO_C_STRESS_FEES   — Той самий MICRO_B під платними комісіями 0.02% Maker / 0.05% Taker і 2× прослизанням
    - MICRO_D_MANUAL_SLEEP  — Той самий MICRO_B, але з нічною паузою 00:00-08:00 (ціна сну в R і $)

  Таблиця 3 (Прогноз на 2027 рік із $1,000 при ризиках 1.0%, 1.5%, 2.0%, 2.5% + DD-Brake).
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

from fetch_microstructure_15m import (
    MICRO_DB_PATH,
    TOP40_LIQUID_MICRO,
    init_micro_db,
    load_micro15m_dataset,
)
from run_backtest import REPORTS_DIR, is_macro_blackout
from trend_lab import sliding_max_prev, sliding_min_prev


def precompute_micro15m_series(bars, funding_pairs, oi_liq_pairs):
    """
    Строго каузальний O(N) розрахунок 15m індикаторів:
      - ATR14_15m, EMA50_15m, EMA200_15m, VolZ_24, Donchian 24 (6h) & 48 (12h)
      - Реальний CVD delta_norm [-1..+1], CVD_Z_24, 4-барний (1h) CVD sum
      - Реальний Perp/Spot Basis (bps) + 24h (96-барний) ковзний mean & Z-score базису
      - Реальний Open Interest delta (1h / 4h %) та реальні ліквідації (long_liq / short_liq) — ТІЛЬКИ де є дані біржі!
      - Каузальна агрегація 2H (8 барів) та 4H (16 барів) свічок для S1_4H_SQUEEZE та S1_2H_SQUEEZE!
    """
    n = len(bars)
    ts = [0] * n
    op = [0.0] * n
    hi = [0.0] * n
    lo = [0.0] * n
    cl = [0.0] * n
    vo = [0.0] * n
    qv = [0.0] * n
    spot_c = [0.0] * n
    tbr = [0.5] * n
    delta_norm = [0.0] * n
    signed_vol = [0.0] * n

    atr14 = [0.0] * n
    ema50 = [0.0] * n
    ema200 = [0.0] * n
    vol_z = [0.0] * n
    cvd_z = [0.0] * n
    cvd_4bar = [0.0] * n

    basis_bps = [0.0] * n
    basis_valid = [False] * n
    basis_mean96 = [0.0] * n
    basis_z96 = [0.0] * n

    fund_bps = [0.0] * n
    oi_valid = [False] * n
    oi_delta_pct = [0.0] * n
    long_liq_usd = [0.0] * n
    short_liq_usd = [0.0] * n
    lsr_taker = [1.0] * n

    k50 = 2.0 / 51.0
    k200 = 2.0 / 201.0

    # Ковзні суми для O(1) VolZ (24 бари = 6h), CVD_Z (24 бари), Basis (96 барів = 24h)
    v_sum = v_sq = 0.0
    d_sum = d_sq = 0.0
    b_sum = b_sq = 0.0
    b_cnt = 0

    f_idx = 0
    last_f = 0.0
    oi_idx = 0
    last_oi_ts = 0
    last_oi_val = 0.0
    oi_hist = []  # (ts_ms, oi_usd)

    for i, b in enumerate(bars):
        ts_i = int(b[0])
        ts[i] = ts_i
        op[i], hi[i], lo[i], cl[i], vo[i] = float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[5])
        qv[i] = float(b[6]) if len(b) > 6 else 0.0
        sc_i = float(b[7]) if len(b) > 7 else 0.0
        spot_c[i] = sc_i
        tbr[i] = float(b[8]) if len(b) > 8 else 0.5
        dn_i = float(b[9]) if len(b) > 9 else 0.0
        delta_norm[i] = dn_i
        sv_i = dn_i * max(vo[i], 1e-6)
        signed_vol[i] = sv_i

        # Реальний 8h фандинг
        while funding_pairs and f_idx < len(funding_pairs) and funding_pairs[f_idx][0] <= ts_i:
            last_f = float(funding_pairs[f_idx][1])
            f_idx += 1
        fund_bps[i] = last_f

        # Реальний OI + Ліквідації (дозволяємо давність точки <= 4.5 години, не вигадуємо старий OI!)
        cur_ll = 0.0
        cur_sl = 0.0
        cur_lsr = 1.0
        while oi_liq_pairs and oi_idx < len(oi_liq_pairs) and oi_liq_pairs[oi_idx][0] <= ts_i:
            row_o = oi_liq_pairs[oi_idx]
            last_oi_ts = int(row_o[0])
            last_oi_val = float(row_o[1])
            cur_ll += float(row_o[2])
            cur_sl += float(row_o[3])
            cur_lsr = float(row_o[4]) if len(row_o) > 4 else 1.0
            oi_hist.append((last_oi_ts, last_oi_val))
            oi_idx += 1

        if last_oi_ts > 0 and (ts_i - last_oi_ts) <= 4 * 3_600_000 + 1_800_000 and last_oi_val > 0:
            oi_valid[i] = True
            long_liq_usd[i] = cur_ll
            short_liq_usd[i] = cur_sl
            lsr_taker[i] = cur_lsr
            # Порівняння з OI 1-4 години тому
            ref_oi = 0.0
            target_ts = ts_i - 3_600_000
            for k in range(len(oi_hist) - 1, max(-1, len(oi_hist) - 20), -1):
                if oi_hist[k][0] <= target_ts:
                    ref_oi = oi_hist[k][1]
                    break
            if ref_oi > 0:
                oi_delta_pct[i] = (last_oi_val - ref_oi) / ref_oi * 100.0

        # EMA / ATR
        if i == 0:
            ema50[0] = ema200[0] = cl[0]
            atr14[0] = max(hi[0] - lo[0], cl[0] * 0.002)
        else:
            ema50[i] = cl[i] * k50 + ema50[i - 1] * (1.0 - k50)
            ema200[i] = cl[i] * k200 + ema200[i - 1] * (1.0 - k200)
            tr = max(hi[i] - lo[i], abs(hi[i] - cl[i - 1]), abs(lo[i] - cl[i - 1]))
            atr14[i] = (atr14[i - 1] * 13.0 + tr) / 14.0

        # VolZ & CVD_Z на попередніх 24 барах (строго каузально: до додавання i)
        if i >= 24:
            mv = v_sum / 24.0
            var_v = max(0.0, (v_sq / 24.0) - mv * mv)
            std_v = max(math.sqrt(var_v), max(mv * 0.10, 1e-6))
            vol_z[i] = max(-3.0, min(6.0, (vo[i] - mv) / std_v))

            md = d_sum / 24.0
            var_d = max(0.0, (d_sq / 24.0) - md * md)
            std_d = max(math.sqrt(var_d), 1e-6)
            cvd_z[i] = max(-5.0, min(5.0, (sv_i - md) / std_d))

        v_sum += vo[i]; v_sq += vo[i] * vo[i]
        d_sum += sv_i; d_sq += sv_i * sv_i
        if i >= 24:
            ov = vo[i - 24]; v_sum -= ov; v_sq -= ov * ov
            od = signed_vol[i - 24]; d_sum -= od; d_sq -= od * od

        if i >= 3:
            cvd_4bar[i] = delta_norm[i] + delta_norm[i - 1] + delta_norm[i - 2] + delta_norm[i - 3]

        # Реальний Perp/Spot Basis (bps)
        if sc_i > 0.0:
            bb = (cl[i] - sc_i) / sc_i * 10000.0
            # Фільтр аномальних сплесків > 800 bps (помилка тикера)
            if abs(bb) <= 800.0:
                basis_bps[i] = bb
                basis_valid[i] = True
                if b_cnt >= 32:
                    mb = b_sum / b_cnt
                    var_b = max(0.0, (b_sq / b_cnt) - mb * mb)
                    std_b = max(math.sqrt(var_b), 3.0)
                    basis_mean96[i] = mb
                    basis_z96[i] = max(-6.0, min(6.0, (bb - mb) / std_b))
                b_sum += bb; b_sq += bb * bb; b_cnt += 1
        if i >= 96 and basis_valid[i - 96]:
            ob = basis_bps[i - 96]
            b_sum -= ob; b_sq -= ob * ob; b_cnt = max(0, b_cnt - 1)

    don_hi24 = sliding_max_prev(hi, 24)
    don_lo24 = sliding_min_prev(lo, 24)
    don_hi48 = sliding_max_prev(hi, 48)
    don_lo48 = sliding_min_prev(lo, 48)

    # Агрегація закритих 4H і 2H свічок із 15m (для S1_4H_SQUEEZE та S1_2H_SQUEEZE!)
    def build_htf_squeeze(bucket_ms):
        close_flag = [False] * n
        h_open = [0.0] * n
        h_high = [0.0] * n
        h_low = [0.0] * n
        h_close = [0.0] * n
        h_ema50 = [0.0] * n
        h_atr14 = [0.0] * n
        h_volz = [0.0] * n
        h_don_lo12 = [0.0] * n
        h_sqz_prev = [0] * n
        h_cvd_sum = [0.0] * n

        c_hist = []
        lo_hist = []
        v_hist = []
        e50 = 0.0
        a14 = 0.0
        k_50 = 2.0 / 51.0
        sqz_run = 0

        cur_bkt = None
        bo = bh = bl = bc = bv = b_cvd = 0.0
        for i in range(n):
            bkt = ts[i] // bucket_ms
            if cur_bkt is not None and bkt != cur_bkt:
                idx_prev = i - 1
                prev_c = c_hist[-1] if c_hist else bo
                if not c_hist:
                    e50 = bc
                    a14 = max(bh - bl, bc * 0.008)
                else:
                    e50 = bc * k_50 + e50 * (1.0 - k_50)
                    tr_h = max(bh - bl, abs(bh - prev_c), abs(bl - prev_c))
                    a14 = (a14 * 13.0 + tr_h) / 14.0

                # VolZ по попередніх 20 барах HTF
                if len(v_hist) >= 10:
                    vw = v_hist[-20:]
                    mv = max(sum(vw) / len(vw), 1e-6)
                    sv = max(math.sqrt(sum((x - mv) ** 2 for x in vw) / len(vw)), mv * 0.10)
                    vz_h = max(-3.0, min(5.0, (bv - mv) / sv))
                else:
                    vz_h = 0.0

                don_lo12 = min(lo_hist[-12:]) if len(lo_hist) >= 12 else bl

                close_flag[idx_prev] = True
                h_open[idx_prev] = bo
                h_high[idx_prev] = bh
                h_low[idx_prev] = bl
                h_close[idx_prev] = bc
                h_ema50[idx_prev] = e50
                h_atr14[idx_prev] = a14
                h_volz[idx_prev] = vz_h
                h_don_lo12[idx_prev] = don_lo12
                h_sqz_prev[idx_prev] = sqz_run
                h_cvd_sum[idx_prev] = b_cvd

                c_hist.append(bc)
                lo_hist.append(bl)
                v_hist.append(bv)

                # Оновлюємо серію BB-in-Keltner стиснення ПІСЛЯ фіксації попереднього sqz_run (для наступного бару!)
                if len(c_hist) >= 16:
                    cw = c_hist[-20:]
                    mc = sum(cw) / len(cw)
                    sd = math.sqrt(sum((x - mc) ** 2 for x in cw) / len(cw))
                    in_sqz = (2.0 * sd) < (1.55 * a14)
                    sqz_run = (sqz_run + 1) if in_sqz else 0

                cur_bkt = bkt
                bo, bh, bl, bc, bv, b_cvd = op[i], hi[i], lo[i], cl[i], vo[i], delta_norm[i]
            else:
                if cur_bkt is None:
                    cur_bkt = bkt
                    bo, bh, bl, bc, bv, b_cvd = op[i], hi[i], lo[i], cl[i], vo[i], delta_norm[i]
                else:
                    if hi[i] > bh: bh = hi[i]
                    if lo[i] < bl: bl = lo[i]
                    bc = cl[i]
                    bv += vo[i]
                    b_cvd += delta_norm[i]

        # Заповнюємо h_ema50 для всіх 15m барів (carry-forward останнього закритого HTF EMA50)
        last_e50 = cl[0] if n else 0.0
        for i in range(n):
            if h_ema50[i] > 0:
                last_e50 = h_ema50[i]
            else:
                h_ema50[i] = last_e50

        return {
            "flag": close_flag, "open": h_open, "high": h_high, "low": h_low, "close": h_close,
            "ema50": h_ema50, "atr14": h_atr14, "volz": h_volz, "don_lo12": h_don_lo12,
            "sqz_prev": h_sqz_prev, "cvd_sum": h_cvd_sum,
        }

    htf4 = build_htf_squeeze(14_400_000)
    htf2 = build_htf_squeeze(7_200_000)

    # 1H ATR (оцінений із 4-барного 15m ATR * 2.0 для точної сумісності з 1H фільтром ATR <= 3.2% і трейлом 2.6 ATR_1H)
    atr1h_est = [atr14[i] * 2.0 for i in range(n)]

    return {
        "n": n, "ts": ts, "open": op, "high": hi, "low": lo, "close": cl, "vol": vo, "qv": qv,
        "spot_c": spot_c, "tbr": tbr, "delta_norm": delta_norm, "atr14": atr14, "atr1h": atr1h_est,
        "ema50": ema50, "ema200": ema200, "volZ": vol_z, "cvdZ": cvd_z, "cvd4": cvd_4bar,
        "don_hi24": don_hi24, "don_lo24": don_lo24, "don_hi48": don_hi48, "don_lo48": don_lo48,
        "basis_bps": basis_bps, "basis_valid": basis_valid, "basis_mean96": basis_mean96, "basis_z96": basis_z96,
        "fund": fund_bps, "oi_valid": oi_valid, "oi_delta": oi_delta_pct,
        "long_liq": long_liq_usd, "short_liq": short_liq_usd, "lsr": lsr_taker,
        "htf4": htf4, "htf2": htf2,
        "ts_to_idx": {t: idx for idx, t in enumerate(ts)},
    }


def build_btc_trend_15m(btc_s):
    """Каузальний фільтр бичого тренду BTC на 15m (через 1H EMA50/EMA200 -> 200 та 800 барів 15m)."""
    n = btc_s["n"]
    cl = btc_s["close"]
    e50_1h = [0.0] * n
    e200_1h = [0.0] * n
    k50 = 2.0 / 201.0
    k200 = 2.0 / 801.0
    bull = [False] * n
    for i in range(n):
        if i == 0:
            e50_1h[0] = e200_1h[0] = cl[0]
        else:
            e50_1h[i] = cl[i] * k50 + e50_1h[i - 1] * (1.0 - k50)
            e200_1h[i] = cl[i] * k200 + e200_1h[i - 1] * (1.0 - k200)
        bull[i] = (cl[i] > e200_1h[i]) and (cl[i] > e50_1h[i])
    btc_s["bull"] = bull


def build_micro_candidate_timeline(btc_s, coin_models, start_bar):
    """
    Один строго каузальний прохід по всіх 15m барах [start_bar .. n-1] для генерації
    сигналів по ВСІХ 10 мікроструктурних / 24/7 стратегіях.
    """
    btc_ts = btc_s["ts"]
    btc_n = btc_s["n"]
    btc_bull_arr = btc_s["bull"]
    btc_cm = {"symbol": "BTCUSDT", "source": "BTC", "s": btc_s}
    scan_models = [btc_cm] + coin_models

    signals_by_bidx = {}

    for b_idx in range(start_bar, btc_n):
        now_ts = btc_ts[b_idx]
        if is_macro_blackout(now_ts):
            continue
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        hr = dt.hour
        minute = dt.minute
        btc_bull = btc_bull_arr[b_idx]
        # За 1–3 години до 8h виплати фандингу (00/08/16 UTC -> 05-07, 13-15, 21-23 UTC)
        hrs_to_fund = (8 - (hr % 8)) % 8
        in_pre_fund = hrs_to_fund in (1, 2, 3)

        bar_sigs = []

        for cm in scan_models:
            sym = cm["symbol"]
            is_btc_sym = (sym == "BTCUSDT")
            s = cm["s"]
            ci = s["ts_to_idx"].get(now_ts)
            if ci is None or ci < 120:
                continue

            c = s["close"][ci]
            o = s["open"][ci]
            h = s["high"][ci]
            l = s["low"][ci]
            atr = max(s["atr14"][ci], c * 0.0018)
            atr_pct = atr / max(c, 1e-9)
            atr1h_pct = s["atr1h"][ci] / max(c, 1e-9)
            vz = s["volZ"][ci]
            cz = s["cvdZ"][ci]
            dn = s["delta_norm"][ci]
            rng = max(h - l, 1e-9)
            fbps = s["fund"][ci]
            h4 = s["htf4"]

            # --- 1) M1_CVD_ABSORPTION (15m поглинання по реальному Taker-Buy CVD, 0% Maker) ---
            if 0.0020 <= atr_pct <= 0.018 and vz >= 2.0:
                lo_wick = (min(o, c) - l) / rng
                up_wick = (h - max(o, c)) / rng
                # Бичаче поглинання: винос 6h low, але реальний CVD на свічці позитивний (або сильна позитивна дельта викупу!)
                if l < s["don_lo24"][ci] and c > s["don_lo24"][ci] * 0.999 and lo_wick >= 0.30 and (dn >= 0.08 or cz >= 1.2):
                    mk_px = c * 0.9995
                    sl_d = max(mk_px * 0.006, min(mk_px * 0.022, (mk_px - l) + atr * 0.55))
                    bar_sigs.append({
                        "symbol": sym, "cm": cm, "engine": "M1_CVD_ABSORPTION", "direction": "LONG",
                        "entry": mk_px, "is_market": False, "fill_ttl": 4,
                        "sl_price": mk_px - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / mk_px,
                        "tp_final": mk_px + sl_d * 1.9, "exit_style": "FIXED_TP",
                        "trail_atr": 0.0, "max_hold_bars": 32, "pyramid": False,
                        "rank": 12.0 + vz + max(0.0, cz),
                    })
                # Ведмеже поглинання: винос 6h high, але реальний CVD негативний (продавці залили ринок!)
                elif h > s["don_hi24"][ci] and c < s["don_hi24"][ci] * 1.001 and up_wick >= 0.30 and (dn <= -0.08 or cz <= -1.2):
                    mk_px = c * 1.0005
                    sl_d = max(mk_px * 0.006, min(mk_px * 0.022, (h - mk_px) + atr * 0.55))
                    bar_sigs.append({
                        "symbol": sym, "cm": cm, "engine": "M1_CVD_ABSORPTION", "direction": "SHORT",
                        "entry": mk_px, "is_market": False, "fill_ttl": 4,
                        "sl_price": mk_px + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / mk_px,
                        "tp_final": mk_px - sl_d * 1.9, "exit_style": "FIXED_TP",
                        "trail_atr": 0.0, "max_hold_bars": 32, "pyramid": False,
                        "rank": 12.0 + vz + max(0.0, -cz),
                    })

            # --- 2) M2_CVD_BREAKOUT (15m пробій 12h Donchian із агресивним потоком CVD_Z >= 1.8 по 4H EMA50) ---
            if 0.0020 <= atr_pct <= 0.016 and vz >= 1.6:
                br = abs(c - o) / rng
                if br >= 0.50:
                    if c > s["don_hi48"][ci] and c > h4["ema50"][ci] and cz >= 1.8 and dn >= 0.16 and btc_bull:
                        sl_d = max(c * 0.008, min(c * 0.024, atr * 2.4))
                        bar_sigs.append({
                            "symbol": sym, "cm": cm, "engine": "M2_CVD_BREAKOUT", "direction": "LONG",
                            "entry": c, "is_market": True, "fill_ttl": 1,
                            "sl_price": c - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                            "exit_style": "TRAIL_15M", "trail_atr": 2.8, "max_hold_bars": 96,
                            "pyramid": True, "rank": 10.0 + cz + vz * 0.5,
                        })
                    elif c < s["don_lo48"][ci] and c < h4["ema50"][ci] and cz <= -1.8 and dn <= -0.16 and (not btc_bull):
                        sl_d = max(c * 0.008, min(c * 0.024, atr * 2.4))
                        bar_sigs.append({
                            "symbol": sym, "cm": cm, "engine": "M2_CVD_BREAKOUT", "direction": "SHORT",
                            "entry": c, "is_market": True, "fill_ttl": 1,
                            "sl_price": c + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                            "exit_style": "TRAIL_15M", "trail_atr": 2.8, "max_hold_bars": 96,
                            "pyramid": True, "rank": 10.0 + abs(cz) + vz * 0.5,
                        })

            # --- 3 & 4) M3_BASIS_SNAPBACK (25bp) & M4_BASIS_EXTREME_40 (40bp): Реальний Перп↔Спот Базис ---
            if s["basis_valid"][ci]:
                bb = s["basis_bps"][ci]
                bz = s["basis_z96"][ci]
                bm = s["basis_mean96"][ci]
                dev_bps = bb - bm
                for eng_b, min_bp, min_z in (("M3_BASIS_SNAPBACK", 25.0, 2.4), ("M4_BASIS_EXTREME_40", 40.0, 2.8)):
                    if dev_bps >= min_bp and bz >= min_z:
                        # Перп торгується з аномальною премією до споту -> SHORT перп на схлопування базису
                        mk_px = c * 1.0004
                        sl_d = max(mk_px * 0.008, min(mk_px * 0.024, atr * 2.5))
                        tp_d = max(mk_px * (abs(dev_bps) * 0.75 / 10000.0), sl_d * 1.25)
                        bar_sigs.append({
                            "symbol": sym, "cm": cm, "engine": eng_b, "direction": "SHORT",
                            "entry": mk_px, "is_market": False, "fill_ttl": 4,
                            "sl_price": mk_px + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / mk_px,
                            "tp_final": mk_px - tp_d, "target_basis": bm + 3.0,
                            "exit_style": "BASIS_REVERT", "trail_atr": 0.0, "max_hold_bars": 24,
                            "pyramid": False, "rank": 14.0 + abs(bz) + abs(dev_bps) / 20.0,
                        })
                    elif dev_bps <= -min_bp and bz <= -min_z:
                        # Перп торгується з глибоким дисконтом до споту -> LONG перп на схлопування базису
                        mk_px = c * 0.9996
                        sl_d = max(mk_px * 0.008, min(mk_px * 0.024, atr * 2.5))
                        tp_d = max(mk_px * (abs(dev_bps) * 0.75 / 10000.0), sl_d * 1.25)
                        bar_sigs.append({
                            "symbol": sym, "cm": cm, "engine": eng_b, "direction": "LONG",
                            "entry": mk_px, "is_market": False, "fill_ttl": 4,
                            "sl_price": mk_px - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / mk_px,
                            "tp_final": mk_px + tp_d, "target_basis": bm - 3.0,
                            "exit_style": "BASIS_REVERT", "trail_atr": 0.0, "max_hold_bars": 24,
                            "pyramid": False, "rank": 14.0 + abs(bz) + abs(dev_bps) / 20.0,
                        })

            # --- 5) M5_OI_LIQ_FLUSH (ТІЛЬКИ на барах із справжніми даними OI/Ліквідацій!) ---
            if s["oi_valid"][ci]:
                oi_d = s["oi_delta"][ci]
                ll_usd = s["long_liq"][ci]
                drop_1h = (c - s["close"][ci - 4]) / max(s["close"][ci - 4], 1e-9)
                oi_wash = (oi_d <= -1.2) or (ll_usd >= 50_000.0)
                if oi_wash and drop_1h <= -0.018 and vz >= 1.6 and (dn >= -0.05 or ((c - l) / rng) >= 0.40):
                    sl_d = max(c * 0.012, min(c * 0.038, atr * 3.0))
                    bar_sigs.append({
                        "symbol": sym, "cm": cm, "engine": "M5_OI_LIQ_FLUSH", "direction": "LONG",
                        "entry": c, "is_market": True, "fill_ttl": 1,
                        "sl_price": c - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                        "tp_final": c + sl_d * 1.8, "exit_style": "FIXED_TP",
                        "trail_atr": 0.0, "max_hold_bars": 24, "pyramid": False,
                        "rank": 16.0 + abs(oi_d) + vz,
                    })

            # --- 6) M6_FUND_PRE_SETTLE (Передвиплатний шорт-сквіз / перегрів за 1-3h до 8h фандингу + CVD) ---
            if (not is_btc_sym) and in_pre_fund and 0.0020 <= atr_pct <= 0.018:
                if fbps <= -3.5 and cz >= 1.5 and dn >= 0.14 and c > o:
                    sl_d = max(c * 0.008, min(c * 0.025, atr * 2.5))
                    bar_sigs.append({
                        "symbol": sym, "cm": cm, "engine": "M6_FUND_PRE_SETTLE", "direction": "LONG",
                        "entry": c, "is_market": True, "fill_ttl": 1,
                        "sl_price": c - sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                        "tp_final": c + sl_d * 2.0, "exit_style": "FIXED_TP",
                        "trail_atr": 0.0, "max_hold_bars": 16, "pyramid": False,
                        "rank": 13.0 + abs(fbps) + cz,
                    })
                elif fbps >= 4.5 and cz <= -1.5 and dn <= -0.14 and c < o:
                    sl_d = max(c * 0.008, min(c * 0.025, atr * 2.5))
                    bar_sigs.append({
                        "symbol": sym, "cm": cm, "engine": "M6_FUND_PRE_SETTLE", "direction": "SHORT",
                        "entry": c, "is_market": True, "fill_ttl": 1,
                        "sl_price": c + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / c,
                        "tp_final": c - sl_d * 2.0, "exit_style": "FIXED_TP",
                        "trail_atr": 0.0, "max_hold_bars": 16, "pyramid": False,
                        "rank": 13.0 + abs(fbps) + abs(cz),
                    })

            # --- 7, 8, 9, 10) S1_4H_SQUEEZE SHORT (та 2H MTF + CVD-фільтр) ---
            if (not is_btc_sym) and (not btc_bull) and 0.0035 <= atr1h_pct <= 0.032:
                if h4["flag"][ci] and h4["sqz_prev"][ci] >= 4 and h4["volz"][ci] >= 1.2:
                    c4, o4, h4_hi, h4_lo = h4["close"][ci], h4["open"][ci], h4["high"][ci], h4["low"][ci]
                    br4 = abs(c4 - o4) / max(h4_hi - h4_lo, 1e-9)
                    if c4 < o4 and br4 >= 0.50 and c4 < h4["don_lo12"][ci] and c4 < h4["ema50"][ci]:
                        sl_d = max(c * 0.0130, min(c * 0.0360, h4["atr14"][ci] * 1.45))
                        mk_px = c * 1.0008
                        base_s1 = {
                            "symbol": sym, "cm": cm, "direction": "SHORT",
                            "entry": mk_px, "is_market": False, "fill_ttl": 4,
                            "sl_price": mk_px + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / mk_px,
                            "exit_style": "TRAIL_1H", "trail_atr": 2.6, "max_hold_bars": 960,  # 240h
                            "pyramid": True, "rank": 20.0 + h4["volz"][ci] + h4["sqz_prev"][ci] * 0.2,
                        }
                        bar_sigs.append(dict(base_s1, engine="S1_4H_SHORT"))
                        if h4["cvd_sum"][ci] < -0.25:
                            bar_sigs.append(dict(base_s1, engine="S1_4H_CVD_SHORT"))

                # 2H стиснення для M9_S1_MTF_2H_4H_24_7
                h2 = s["htf2"]
                if h2["flag"][ci] and h2["sqz_prev"][ci] >= 5 and h2["volz"][ci] >= 1.4:
                    c2, o2, h2_hi, h2_lo = h2["close"][ci], h2["open"][ci], h2["high"][ci], h2["low"][ci]
                    br2 = abs(c2 - o2) / max(h2_hi - h2_lo, 1e-9)
                    if c2 < o2 and br2 >= 0.52 and c2 < h2["don_lo12"][ci] and c2 < h2["ema50"][ci] and c2 < h4["ema50"][ci]:
                        sl_d = max(c * 0.0110, min(c * 0.0320, h2["atr14"][ci] * 1.55))
                        mk_px = c * 1.0007
                        bar_sigs.append({
                            "symbol": sym, "cm": cm, "engine": "S1_2H_SHORT", "direction": "SHORT",
                            "entry": mk_px, "is_market": False, "fill_ttl": 4,
                            "sl_price": mk_px + sl_d, "sl_dist": sl_d, "sl_frac": sl_d / mk_px,
                            "exit_style": "TRAIL_1H", "trail_atr": 2.4, "max_hold_bars": 640,  # 160h
                            "pyramid": True, "rank": 17.0 + h2["volz"][ci] + h2["sqz_prev"][ci] * 0.15,
                        })

        if bar_sigs:
            signals_by_bidx[b_idx] = bar_sigs

    return signals_by_bidx


def simulate_micro15m(
    btc_s,
    signals_by_bidx,
    start_bar,
    cfg,
    deposit=1000.0,
    base_risk_pct=1.50,
    reinvest_mode="MONTHLY_CLEAN",
    maker_fee=0.0,
    taker_fee=0.0002,
    entry_slip=0.00015,
    mkt_slip=0.0004,
    stop_slip=0.0005,
    dd_brake=False,
    return_trades=False,
):
    key = cfg["key"]
    label = cfg["label"]
    engines = set(cfg["engines"])
    sleep_guard = cfg.get("sleep_guard", False)
    be_unlock = cfg.get("be_slot_unlock", True)
    max_risk_slots = cfg.get("max_slots", 4)
    max_per_eng = cfg.get("max_per_engine", 2)
    daily_cap = cfg.get("daily_cap", 12)

    equity = deposit
    base_dep = deposit
    peak_eq = deposit
    max_dd_pct = 0.0
    cum_r = 0.0
    peak_r = 0.0
    max_dd_r = 0.0
    tot_fund_r = 0.0
    tot_cost_r = 0.0

    open_pos = {}
    cooldown = {}
    daily_cnt = {}
    closed_trades = []
    monthly_r = {}
    by_engine = {}

    btc_ts = btc_s["ts"]
    btc_n = btc_s["n"]
    dt0 = datetime.datetime.fromtimestamp(btc_ts[start_bar] / 1000.0, tz=datetime.timezone.utc)
    last_month = dt0.strftime("%Y-%m")

    for b_idx in range(start_bar, btc_n):
        now_ts = btc_ts[b_idx]
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        day_k = dt.strftime("%Y-%m-%d")
        mon_k = dt.strftime("%Y-%m")
        is_hour_close = (dt.minute == 45)
        is_fund_bar = (dt.hour % 8 == 0) and (dt.minute == 0)

        if reinvest_mode == "MONTHLY_CLEAN" and mon_k != last_month:
            base_dep = equity
            last_month = mon_k

        # 1. Супровід відкритих позицій
        for sym in list(open_pos.keys()):
            pos = open_pos[sym]
            s = pos["cm"]["s"]
            ci = s["ts_to_idx"].get(now_ts)
            if ci is None:
                continue
            op_b, hi, lo, cl = s["open"][ci], s["high"][ci], s["low"][ci], s["close"][ci]
            is_l = pos["direction"] == "LONG"

            if not pos["filled"]:
                if pos["is_market"]:
                    pos["entry"] = op_b
                    pos["filled"] = True
                    pos["filled_bidx"] = b_idx
                else:
                    hit_in = (lo <= pos["entry"]) if is_l else (hi >= pos["entry"])
                    if hit_in:
                        pos["filled"] = True
                        pos["filled_bidx"] = b_idx
                    else:
                        pos["wait"] += 1
                        if pos["wait"] >= pos["fill_ttl"]:
                            del open_pos[sym]
                        continue

            if is_fund_bar and b_idx > pos["filled_bidx"]:
                fb = s["fund"][ci] / 10000.0
                signed_f = -fb if is_l else fb
                pos["fund_r"] += (signed_f / pos["sl_frac"]) * (1.0 + pos["add_w"])

            hit_sl = (lo <= pos["active_sl"]) if is_l else (hi >= pos["active_sl"])
            exit_px = 0.0
            reason = ""
            is_taker_exit = True
            style = pos["exit_style"]
            held_bars = b_idx - pos["filled_bidx"]

            if style == "FIXED_TP":
                hit_tp = (hi >= pos["tp_final"]) if is_l else (lo <= pos["tp_final"])
                if hit_sl:
                    exit_px = pos["active_sl"]; reason = "SL"; is_taker_exit = True
                elif hit_tp:
                    exit_px = pos["tp_final"]; reason = "TP"; is_taker_exit = False
                elif held_bars >= pos["max_hold_bars"]:
                    exit_px = cl; reason = "Timeout"; is_taker_exit = True

            elif style == "BASIS_REVERT":
                hit_tp = (hi >= pos["tp_final"]) if is_l else (lo <= pos["tp_final"])
                basis_reverted = False
                if s["basis_valid"][ci] and held_bars >= 2:
                    bb = s["basis_bps"][ci]
                    basis_reverted = (bb >= pos["target_basis"]) if is_l else (bb <= pos["target_basis"])
                if hit_sl:
                    exit_px = pos["active_sl"]; reason = "Basis SL"; is_taker_exit = True
                elif hit_tp:
                    exit_px = pos["tp_final"]; reason = "Basis TP"; is_taker_exit = False
                elif basis_reverted:
                    exit_px = cl; reason = "Basis Mean"; is_taker_exit = False
                elif held_bars >= pos["max_hold_bars"]:
                    exit_px = cl; reason = "Basis TO"; is_taker_exit = True

            else:  # TRAIL_15M або TRAIL_1H
                if hit_sl:
                    exit_px = pos["active_sl"]
                    reason = "Трейл+Пір" if (pos["trailed"] and pos["add_w"] > 0) else ("Трейл" if pos["trailed"] else "SL")
                    is_taker_exit = not pos["trailed"]
                elif held_bars >= pos["max_hold_bars"]:
                    exit_px = cl; reason = "Timeout"; is_taker_exit = True
                else:
                    do_trail = (style == "TRAIL_15M") or is_hour_close
                    if do_trail:
                        atr_tr = s["atr14"][ci] if style == "TRAIL_15M" else s["atr1h"][ci]
                        atr_tr = max(atr_tr, cl * 0.002)
                        tr_lvl = (cl - atr_tr * pos["trail_atr"]) if is_l else (cl + atr_tr * pos["trail_atr"])
                        if is_l and tr_lvl > pos["active_sl"] and tr_lvl < cl:
                            pos["active_sl"] = tr_lvl; pos["trailed"] = True
                        elif (not is_l) and tr_lvl < pos["active_sl"] and tr_lvl > cl:
                            pos["active_sl"] = tr_lvl; pos["trailed"] = True

                        in_be = (pos["active_sl"] >= pos["entry"]) if is_l else (pos["active_sl"] <= pos["entry"])
                        if in_be:
                            pos["in_be"] = True
                        if pos["pyramid"] and pos["add_w"] == 0.0 and in_be:
                            cur_r = ((cl - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - cl) / pos["sl_dist"])
                            if cur_r >= 1.80:
                                pos["add_w"] = 0.50
                                pos["add_entry"] = cl * (1.0002 if is_l else 0.9998)

            if exit_px > 0.0:
                gross_r = ((exit_px - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - exit_px) / pos["sl_dist"])
                if pos["add_w"] > 0.0:
                    ga = ((exit_px - pos["add_entry"]) / pos["sl_dist"]) if is_l else ((pos["add_entry"] - exit_px) / pos["sl_dist"])
                    gross_r += pos["add_w"] * ga

                in_f = taker_fee if pos["is_market"] else maker_fee
                out_f = taker_fee if is_taker_exit else maker_fee
                in_s = mkt_slip if pos["is_market"] else entry_slip
                out_s = stop_slip if is_taker_exit else 0.0
                fee_w = (in_f + out_f) + (taker_fee + out_f) * pos["add_w"]
                slip_w = (in_s + out_s) + (mkt_slip + out_s) * pos["add_w"]
                cost_r = (fee_w + slip_w) / pos["sl_frac"]

                net_r = gross_r + pos["fund_r"] - cost_r
                net_usd = pos["risk_usd"] * net_r

                equity = max(10.0, equity + net_usd)
                cum_r += net_r; tot_fund_r += pos["fund_r"]; tot_cost_r += cost_r
                monthly_r[mon_k] = monthly_r.get(mon_k, 0.0) + net_r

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
                    "time_utc": dt.strftime("%Y-%m-%d %H:%M"), "symbol": sym, "engine": pos["engine"],
                    "direction": pos["direction"], "entry": round(pos["entry"], 6), "exit": round(exit_px, 6),
                    "pyramided": 1 if pos["add_w"] > 0 else 0, "fund_r": round(pos["fund_r"], 4),
                    "cost_r": round(-cost_r, 4), "reason": reason, "net_r": round(net_r, 4),
                    "net_usd": round(net_usd, 2), "equity_after": round(equity, 2),
                })
                del open_pos[sym]
                # Коротший кулдаун (2h) для 15m мікроструктури, 8h для 4H S1
                cd_h = 8 if style == "TRAIL_1H" else 2
                cooldown[sym] = now_ts + cd_h * 3_600_000

        # 2. Вхід у нові позиції
        bar_cands = signals_by_bidx.get(b_idx)
        if not bar_cands:
            continue
        is_sleep = sleep_guard and (dt.hour >= 22 or dt.hour < 6)
        if is_sleep or daily_cnt.get(day_k, 0) >= daily_cap:
            continue

        hard_cap = max_risk_slots + (3 if be_unlock else 0)
        at_risk = sum(1 for p in open_pos.values() if not (be_unlock and p["in_be"]))
        if len(open_pos) >= hard_cap or at_risk >= max_risk_slots:
            continue

        filtered = [x for x in bar_cands if x["engine"] in engines and x["symbol"] not in open_pos and cooldown.get(x["symbol"], 0) <= now_ts]
        if not filtered:
            continue
        filtered.sort(key=lambda x: x["rank"], reverse=True)

        for sig in filtered:
            at_risk = sum(1 for p in open_pos.values() if not (be_unlock and p["in_be"]))
            if len(open_pos) >= hard_cap or at_risk >= max_risk_slots or daily_cnt.get(day_k, 0) >= daily_cap:
                break
            eng = sig["engine"]
            eng_risk = sum(1 for p in open_pos.values() if p["engine"] == eng and not (be_unlock and p["in_be"]))
            if eng_risk >= max_per_eng:
                continue

            eff_rp = base_risk_pct
            if dd_brake and peak_eq > 0:
                cdd = (peak_eq - equity) / peak_eq
                if cdd >= 0.25: eff_rp *= 0.50
                elif cdd >= 0.15: eff_rp *= 0.75

            open_pos[sig["symbol"]] = {
                "cm": sig["cm"], "engine": eng, "direction": sig["direction"],
                "entry": sig["entry"], "is_market": sig["is_market"], "fill_ttl": sig["fill_ttl"],
                "sl_orig": sig["sl_price"], "active_sl": sig["sl_price"],
                "sl_dist": sig["sl_dist"], "sl_frac": sig["sl_frac"],
                "tp_final": sig.get("tp_final", 0.0), "target_basis": sig.get("target_basis", 0.0),
                "exit_style": sig["exit_style"], "trail_atr": sig["trail_atr"],
                "max_hold_bars": sig["max_hold_bars"], "pyramid": sig["pyramid"],
                "risk_usd": base_dep * (eff_rp / 100.0), "filled": False, "filled_bidx": 0, "wait": 0,
                "trailed": False, "in_be": False, "add_w": 0.0, "add_entry": 0.0, "fund_r": 0.0,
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

    span_years = max(0.15, (btc_ts[-1] - btc_ts[start_bar]) / (365.25 * 86_400_000.0))
    r_per_year = cum_r / span_years
    cagr = (((equity / deposit) ** (1.0 / span_years)) - 1.0) * 100.0 if equity > 0 else -99.0

    sorted_r = sorted((t["net_r"] for t in closed_trades), reverse=True)
    no_top3 = cum_r - sum(sorted_r[:3])

    eng_summary = {}
    for ek, v in by_engine.items():
        epf = (v[2] / v[3]) if v[3] > 0 else (9.99 if v[2] > 0 else 0.0)
        eng_summary[ek] = {"угод": v[0], "wr": round(v[1] / v[0] * 100.0, 1) if v[0] else 0.0, "pf": round(epf, 2), "net_r": round(v[4], 1)}

    out = {
        "key": key, "назва": label, "угод": n, "угод_рік": int(round(n / span_years)),
        "winrate_pct": round(wr, 1), "real_rr": round(real_rr, 2), "profit_factor": round(pf, 2),
        "net_r": round(cum_r, 1), "r_рік": round(r_per_year, 1), "фандинг_r": round(tot_fund_r, 1),
        "витрати_r": round(-tot_cost_r, 1), "без_топ3_r": round(no_top3, 1),
        "фінал_usd": round(equity, 2), "roi_pct": round(roi_pct, 1), "cagr_pct": round(cagr, 1),
        "макс_dd_r": round(-max_dd_r, 1), "макс_dd_pct": round(-max_dd_pct, 1), "roi_dd": round(calmar, 2),
        "двигуни": eng_summary,
    }
    if return_trades:
        out["trades"] = closed_trades
    return out


SOLO_15M_SPECS = [
    {"key": "M1_CVD_ABSORPTION",    "engines": ["M1_CVD_ABSORPTION"],    "sleep_guard": False, "be_slot_unlock": False, "max_slots": 3, "max_per_engine": 3, "label": "1. M1_CVD_ABSORPTION (15m поглинання реального CVD • 0% Maker)"},
    {"key": "M2_CVD_BREAKOUT",      "engines": ["M2_CVD_BREAKOUT"],      "sleep_guard": False, "be_slot_unlock": True,  "max_slots": 3, "max_per_engine": 3, "label": "2. M2_CVD_BREAKOUT (15m пробій 12h + агресивний CVD_Z>=1.8)"},
    {"key": "M3_BASIS_SNAPBACK",    "engines": ["M3_BASIS_SNAPBACK"],    "sleep_guard": False, "be_slot_unlock": False, "max_slots": 3, "max_per_engine": 3, "label": "3. M3_BASIS_SNAPBACK (15m базис Перп↔Спот >=25bp • 0% Maker)"},
    {"key": "M4_BASIS_EXTREME_40",  "engines": ["M4_BASIS_EXTREME_40"],  "sleep_guard": False, "be_slot_unlock": False, "max_slots": 3, "max_per_engine": 3, "label": "4. M4_BASIS_EXTREME_40 (15m екстр. базис >=40bp • 0% Maker)"},
    {"key": "M5_OI_LIQ_FLUSH",      "engines": ["M5_OI_LIQ_FLUSH"],      "sleep_guard": False, "be_slot_unlock": False, "max_slots": 3, "max_per_engine": 3, "label": "5. M5_OI_LIQ_FLUSH (Реальний OI + Ліквідації + CVD викуп)"},
    {"key": "M6_FUND_PRE_SETTLE",   "engines": ["M6_FUND_PRE_SETTLE"],   "sleep_guard": False, "be_slot_unlock": False, "max_slots": 3, "max_per_engine": 3, "label": "6. M6_FUND_PRE_SETTLE (За 1-3h до 8h фандингу + CVD)"},
    {"key": "M7_S1_4H_SLEEP",       "engines": ["S1_4H_SHORT"],          "sleep_guard": True,  "be_slot_unlock": True,  "max_slots": 2, "max_per_engine": 2, "label": "7. M7_S1_4H_SLEEP (Еталон S1 SHORT • СОН 00:00-08:00)"},
    {"key": "M8_S1_4H_24_7",        "engines": ["S1_4H_SHORT"],          "sleep_guard": False, "be_slot_unlock": True,  "max_slots": 2, "max_per_engine": 2, "label": "8. M8_S1_4H_24_7 (S1 SHORT • 24/7 API-БОТ БЕЗ СНУ!)"},
    {"key": "M9_S1_MTF_2H_4H_24_7", "engines": ["S1_4H_SHORT", "S1_2H_SHORT"], "sleep_guard": False, "be_slot_unlock": True, "max_slots": 3, "max_per_engine": 2, "label": "9. M9_S1_MTF_2H_4H_24_7 (2H + 4H стиск SHORT • 24/7)"},
    {"key": "M10_S1_4H_CVD_FILTER", "engines": ["S1_4H_CVD_SHORT"],      "sleep_guard": False, "be_slot_unlock": True,  "max_slots": 2, "max_per_engine": 2, "label": "10. M10_S1_4H_CVD_FILTER (S1 SHORT 24/7 + фільтр CVD<0)"},
]


def run_micro15m_lab(btc_s, coin_models, days=180, deposit=1000.0, risk_pct=1.50):
    build_btc_trend_15m(btc_s)
    start_bar = max(140, btc_s["n"] - days * 96)
    signals_by_bidx = build_micro_candidate_timeline(btc_s, coin_models, start_bar)

    solo_rows = []
    solo_by_key = {}
    for c in SOLO_15M_SPECS:
        r = simulate_micro15m(btc_s, signals_by_bidx, start_bar, c, deposit=deposit, base_risk_pct=risk_pct)
        solo_rows.append(r)
        solo_by_key[c["key"]] = r
    solo_rows.sort(key=lambda x: (x["profit_factor"], x["r_рік"]), reverse=True)

    # Авто-відбір усіх прибуткових 15m мікроструктурних модулів (PF >= 1.10 та R/рік >= +8R)
    micro_only_keys = ["M1_CVD_ABSORPTION", "M2_CVD_BREAKOUT", "M3_BASIS_SNAPBACK", "M4_BASIS_EXTREME_40", "M5_OI_LIQ_FLUSH", "M6_FUND_PRE_SETTLE"]
    proven_micro = []
    for mk in micro_only_keys:
        sr = solo_by_key[mk]
        if sr["угод"] >= 15 and sr["profit_factor"] >= 1.10 and sr["r_рік"] >= 8.0:
            # Якщо обидва базиси плюсові, беремо кращий щоб не дублювати входи
            if mk == "M4_BASIS_EXTREME_40" and "M3_BASIS_SNAPBACK" in proven_micro:
                if sr["profit_factor"] > solo_by_key["M3_BASIS_SNAPBACK"]["profit_factor"]:
                    proven_micro.remove("M3_BASIS_SNAPBACK")
                    proven_micro.append(mk)
                continue
            proven_micro.append(mk)

    # Обираємо кращу версію S1 24/7 (4H або 2H+4H або CVD-фільтр)
    s1_best_key = max(["M8_S1_4H_24_7", "M9_S1_MTF_2H_4H_24_7", "M10_S1_4H_CVD_FILTER"],
                      key=lambda k: (solo_by_key[k]["roi_dd"], solo_by_key[k]["r_рік"]))
    s1_engines = next(c["engines"] for c in SOLO_15M_SPECS if c["key"] == s1_best_key)
    combined_engines = list(dict.fromkeys(s1_engines + proven_micro))

    micro_only_cfg = {
        "key": "MICRO_A_ONLY_15M",
        "label": f"MICRO-A: Чиста 15m мікроструктура ({', '.join(proven_micro) if proven_micro else 'немає плюсових'})",
        "engines": proven_micro if proven_micro else ["M1_CVD_ABSORPTION"],
        "sleep_guard": False, "be_slot_unlock": True, "max_slots": 4, "max_per_engine": 2, "daily_cap": 15,
    }
    bot_24_7_cfg = {
        "key": "MICRO_B_24_7_PRO",
        "label": f"MICRO-B: 24/7 API-БОТ ({' + '.join(combined_engines)} • MEXC 0%/0.02%)",
        "engines": combined_engines,
        "sleep_guard": False, "be_slot_unlock": True, "max_slots": min(6, max(3, len(combined_engines) + 1)),
        "max_per_engine": 2, "daily_cap": 18,
    }
    stress_cfg = dict(bot_24_7_cfg, key="MICRO_C_STRESS_FEES",
                      label="MICRO-C: Стрес-тест комісій (0.02% Maker / 0.05% Taker + 2× прослиз.)")
    sleep_cfg = dict(bot_24_7_cfg, key="MICRO_D_MANUAL_SLEEP", sleep_guard=True,
                     label="MICRO-D: Той самий портфель із НІЧНОЮ ПАУЗОЮ 00:00-08:00 (ручний)")

    port_rows = [
        simulate_micro15m(btc_s, signals_by_bidx, start_bar, bot_24_7_cfg, deposit=deposit, base_risk_pct=risk_pct),
        simulate_micro15m(btc_s, signals_by_bidx, start_bar, stress_cfg, deposit=deposit, base_risk_pct=risk_pct,
                          maker_fee=0.0002, taker_fee=0.0005, entry_slip=0.0003, mkt_slip=0.0008, stop_slip=0.0010),
        simulate_micro15m(btc_s, signals_by_bidx, start_bar, sleep_cfg, deposit=deposit, base_risk_pct=risk_pct),
        simulate_micro15m(btc_s, signals_by_bidx, start_bar, micro_only_cfg, deposit=deposit, base_risk_pct=risk_pct),
    ]

    # Матриця прогнозу 2027 на MICRO-B (24/7 API-бот) vs чистий S1 24/7
    risk_rows = []
    best_trades = []
    s1_24_7_cfg = next(c for c in SOLO_15M_SPECS if c["key"] == "M8_S1_4H_24_7")
    presets = [
        ("1. MICRO-B (24/7 API-бот) • Місяць 1.00%",             bot_24_7_cfg, 1.00, False, False),
        ("2. MICRO-B (24/7 API-бот) • Місяць 1.50%",             bot_24_7_cfg, 1.50, False, True),
        ("3. MICRO-B (24/7 API-бот) • Місяць 2.00%",             bot_24_7_cfg, 2.00, False, False),
        ("4. MICRO-B (24/7 API-бот) • Місяць 2.50% + DD-Brake",  bot_24_7_cfg, 2.50, True,  False),
        ("5. Лише S1_4H_24_7 • Місяць 1.50%",                    s1_24_7_cfg,  1.50, False, False),
        ("6. Лише S1_4H_24_7 • Місяць 2.50% + DD-Brake",         s1_24_7_cfg,  2.50, True,  False),
    ]
    for lbl, c_obj, rp, brk, keep_tr in presets:
        c2 = dict(c_obj, label=lbl)
        res = simulate_micro15m(btc_s, signals_by_bidx, start_bar, c2, deposit=deposit, base_risk_pct=rp, dd_brake=brk, return_trades=keep_tr)
        if keep_tr:
            best_trades = res.pop("trades", [])
        risk_rows.append(res)

    meta_extra = {"відібрані_15m": proven_micro, "кращий_s1": s1_best_key, "стек_24_7": combined_engines}
    return solo_rows, port_rows, risk_rows, meta_extra, best_trades


def format_micro_md(solo_rows, port_rows, risk_rows, meta, meta_extra):
    lines = [
        f"# Раунд 10 (v27.11) — Лабораторія 15m Мікроструктури: CVD + Perp/Spot Basis + OI/Ліквідації + 24/7 Бот ({meta['активних_монет']} пар, {meta['біржа']})",
        "",
        f"- **Період 15m BTCUSDT:** `{meta['період_btc']}` (`{meta['свічок_btc']:,}` 15m барів, `{meta['днів_факт']}` дн.)",
        f"- **Активних ліквідних пар:** `{meta['активних_монет']} / {meta['запитано_монет']}` | **Усього реальних 15m свічок:** `{meta['усього_свічок']:,}`",
        f"- **Покриття реальної мікроструктури:** Taker-Buy CVD: **`{meta['cvd_pct']}%`** | Perp/Spot Basis: **`{meta['basis_pct']}%`** | Real OI/Ліквідації: **`{meta['oi_pct']}%`**",
        f"- **Авто-відібрані прибуткові 15m модулі:** `{', '.join(meta_extra['відібрані_15m']) if meta_extra['відібрані_15m'] else 'жоден не пройшов поріг PF>=1.10'}` | **Кращий S1 24/7:** `{meta_extra['кращий_s1']}`",
        "",
        "## 1. Іспит усіх 10 стратегій на реальній 15m мікроструктурі (Місяць `1.50%`, MEXC `0% / 0.02%`)",
        "",
        "| Стратегія | Угод (`рік`) | WR% | R:R | PF | Net R | **R / рік** | Фанд. R | Витрати R | Без ТОП-3 | Фінал $ | **CAGR %/рік** | Макс. DD (`R / %`) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in solo_rows:
        lines.append(
            f"| **{r['назва']}** | {r['угод']} (`{r['угод_рік']}`) | {r['winrate_pct']:.1f}% | `1:{r['real_rr']:.2f}` | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | **`{r['r_рік']:+.1f}R`** | `{r['фандинг_r']:+.1f}R` | `{r['витрати_r']:.1f}R` | `{r['без_топ3_r']:+.1f}R` | "
            f"**${r['фінал_usd']:,.2f}** | `{r['cagr_pct']:+.1f}%` | `{r['макс_dd_r']:.1f}R` / `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        "## 2. Портфелі 24/7 API-бота + Стрес-тест комісій (`0%/0.02%` vs `0.02%/0.05%`) + Ціна нічного сну",
        "",
        "| Портфель / Тест | Угод (`рік`) | WR% | PF | Net R | **R / рік** | Витрати R | Фінал $ | **CAGR %/рік** | Макс. DD (`%`) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in port_rows:
        lines.append(
            f"| **{r['назва']}** | {r['угод']} (`{r['угод_рік']}`) | {r['winrate_pct']:.1f}% | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | **`{r['r_рік']:+.1f}R`** | `{r['витрати_r']:.1f}R` | **${r['фінал_usd']:,.2f}** | "
            f"**{r['cagr_pct']:+.1f}%** | `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        "## 3. Прогноз на 2027 рік із `$1,000` (24/7 API-бот `MICRO-B` vs чистий `S1_4H_24_7`)",
        "",
        "| Профіль ризику | Угод/рік | **R / рік** | **CAGR %/рік** | **Прогноз 1 рік із `$1,000`** | Макс. DD (`%`) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in risk_rows:
        proj1 = max(0.0, 1000.0 * (1.0 + r["cagr_pct"] / 100.0))
        lines.append(
            f"| **{r['назва']}** | {r['угод_рік']} | **`{r['r_рік']:+.1f}R`** | **{r['cagr_pct']:+.1f}%** | **${proj1:,.0f}** | `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    bot_b = port_rows[0]
    if bot_b.get("двигуни"):
        lines += [
            "",
            "## 4. Внесок кожного модуля у 24/7 боті (`MICRO-B`)",
            "",
            "| Модуль | Угод | WR% | PF | Net R |",
            "| :--- | :---: | :---: | :---: | :---: |",
        ]
        for ek, ev in sorted(bot_b["двигуни"].items(), key=lambda x: -x[1]["net_r"]):
            lines.append(f"| `{ek}` | {ev['угод']} | {ev['wr']:.1f}% | **{ev['pf']:.2f}** | `{ev['net_r']:+.1f}R` |")

    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Раунд 10 (v27.11): Лабораторія 15m Мікроструктури (CVD + Basis + OI + 24/7)")
    parser.add_argument("--days", type=int, default=180)
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--exchange", type=str, default="MEXC")
    parser.add_argument("--deposit", type=float, default=1000.0)
    parser.add_argument("--risk", type=float, default=1.50)
    parser.add_argument("--db", type=str, default=MICRO_DB_PATH)
    parser.add_argument("--out", type=str, default=REPORTS_DIR)
    parser.add_argument("--no-fetch", action="store_true")
    args = parser.parse_args()

    init_micro_db(args.db)
    lim = max(5, min(len(TOP40_LIQUID_MICRO), args.limit))
    symbols = list(TOP40_LIQUID_MICRO[:lim])
    if "BTCUSDT" not in symbols:
        symbols = ["BTCUSDT"] + symbols

    def get_ds(sym):
        if args.no_fetch:
            conn = sqlite3.connect(args.db)
            row = conn.execute(
                "SELECT source, payload FROM micro15m_cache WHERE symbol = ? ORDER BY fetched_at DESC LIMIT 1",
                (sym,),
            ).fetchone()
            conn.close()
            if not row:
                return {"symbol": sym, "source": "NONE", "bars": [], "funding": [], "oi_liq": []}
            p = json.loads(row[1])
            return {"symbol": sym, "source": row[0], **p}
        return load_micro15m_dataset(sym, days=args.days, preferred_exchange=args.exchange, db_path=args.db)

    btc_ds = get_ds("BTCUSDT")
    btc_bars = btc_ds.get("bars", [])
    if len(btc_bars) < 400:
        print("ПОМИЛКА: недостатньо реальних 15m свічок для BTCUSDT.")
        sys.exit(1)

    dt_first = datetime.datetime.fromtimestamp(btc_bars[0][0] / 1000.0, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
    dt_last = datetime.datetime.fromtimestamp(btc_bars[-1][0] / 1000.0, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
    actual_days = max(1, int(round((btc_bars[-1][0] - btc_bars[0][0]) / 86_400_000.0)))

    btc_s = precompute_micro15m_series(btc_bars, btc_ds.get("funding", []), btc_ds.get("oi_liq", []))
    coin_models = []
    tot_bars = btc_s["n"]
    tot_cvd = btc_ds.get("cvd_ok", 0)
    tot_basis = sum(1 for x in btc_s["basis_valid"] if x)
    tot_oi = sum(1 for x in btc_s["oi_valid"] if x)

    for sym in symbols:
        if sym == "BTCUSDT":
            continue
        ds = get_ds(sym)
        if len(ds.get("bars", [])) < 400:
            continue
        ser = precompute_micro15m_series(ds["bars"], ds.get("funding", []), ds.get("oi_liq", []))
        coin_models.append({"symbol": sym, "source": ds["source"], "s": ser})
        tot_bars += ser["n"]
        tot_cvd += ds.get("cvd_ok", 0)
        tot_basis += sum(1 for x in ser["basis_valid"] if x)
        tot_oi += sum(1 for x in ser["oi_valid"] if x)

    if not coin_models:
        print("ПОМИЛКА: не знайдено пар із реальними 15m даними у базі.")
        sys.exit(1)

    meta = {
        "біржа": args.exchange, "днів": args.days, "днів_факт": actual_days,
        "період_btc": f"{dt_first} .. {dt_last}", "свічок_btc": len(btc_bars),
        "запитано_монет": len(symbols) - 1, "активних_монет": len(coin_models),
        "усього_свічок": tot_bars,
        "cvd_pct": round(tot_cvd / max(1, tot_bars) * 100.0, 1),
        "basis_pct": round(tot_basis / max(1, tot_bars) * 100.0, 1),
        "oi_pct": round(tot_oi / max(1, tot_bars) * 100.0, 1),
    }

    solo_rows, port_rows, risk_rows, meta_extra, best_trades = run_micro15m_lab(
        btc_s, coin_models, days=args.days, deposit=args.deposit, risk_pct=args.risk
    )
    md = format_micro_md(solo_rows, port_rows, risk_rows, meta, meta_extra)

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "microstructure_15m_v27_11_ua.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(args.out, "microstructure_15m_v27_11_ua.json"), "w", encoding="utf-8") as f:
        json.dump(
            {"мета": meta, "додатково": meta_extra, "соло": solo_rows, "портфелі": port_rows, "ризики": risk_rows},
            f, ensure_ascii=False, indent=2,
        )
    if best_trades:
        cols = ["time_utc", "symbol", "engine", "direction", "entry", "exit", "pyramided", "fund_r", "cost_r", "reason", "net_r", "net_usd", "equity_after"]
        with open(os.path.join(args.out, "microstructure_15m_v27_11_trades.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for tr in best_trades:
                w.writerow(tr)
    print(md)


if __name__ == "__main__":
    main()
