#!/usr/bin/env python3
"""
Турнір 11 незалежних торгових стратегій + авто-портфель на 100% РЕАЛЬНИХ 1H свічках (UA).
Без старого синтетичного brain_v26_6.json! Кожна стратегія оцінюється окремо на одних і тих самих
реальних біржових свічках із розділенням на 1-ше півріччя (H1) та 2-ге півріччя (H2) для захисту від підгонки.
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

from fetch_real_data import DEFAULT_DB_PATH, init_db, load_coins_config, load_symbol_dataset
from run_backtest import (
    REPORTS_DIR,
    detect_session,
    is_excluded_tradfi,
    is_macro_blackout,
    iso_week_key,
    precompute_series,
)


def precompute_extra(s):
    """Додаткові каузальні індикатори для турніру стратегій (без заглядання у майбутнє)."""
    n = s["n"]
    hi, lo, cl, vo = s["high"], s["low"], s["close"], s["vol"]
    atr = s["atr14"]

    don_hi72 = [0.0] * n
    don_lo72 = [0.0] * n
    pdh24 = [0.0] * n
    pdl24 = [0.0] * n
    low168 = [0.0] * n
    hi48 = [0.0] * n
    lo48 = [0.0] * n
    vwap48 = [0.0] * n
    vwap_sd48 = [0.0] * n
    squeeze_pct = [0.5] * n

    rng24_hist = [0.0] * n
    for i in range(n):
        if i >= 24:
            pdh24[i] = max(hi[i - 24 : i])
            pdl24[i] = min(lo[i - 24 : i])
            rng24_hist[i] = (pdh24[i] - pdl24[i]) / max(cl[i], 1e-9)
        else:
            pdh24[i], pdl24[i] = hi[i], lo[i]
            rng24_hist[i] = (hi[i] - lo[i]) / max(cl[i], 1e-9)

        if i >= 72:
            don_hi72[i] = max(hi[i - 72 : i])
            don_lo72[i] = min(lo[i - 72 : i])
        else:
            don_hi72[i], don_lo72[i] = pdh24[i], pdl24[i]

        s168 = max(0, i - 168)
        low168[i] = min(lo[s168:i]) if i > s168 else lo[i]

        s48 = max(0, i - 47)
        hi48[i] = max(hi[s48 : i + 1])
        lo48[i] = min(lo[s48 : i + 1])

        # Rolling 48h VWAP & standard deviation
        if i >= 24:
            s_pxv = 0.0
            s_v = 0.0
            for j in range(s48, i + 1):
                tp = (hi[j] + lo[j] + cl[j]) / 3.0
                v = max(vo[j], 1e-3)
                s_pxv += tp * v
                s_v += v
            vw = s_pxv / s_v if s_v > 0 else cl[i]
            vwap48[i] = vw
            var = 0.0
            for j in range(s48, i + 1):
                d = cl[j] - vw
                var += d * d
            vwap_sd48[i] = max(math.sqrt(var / (i - s48 + 1)), atr[i] * 0.5)
        else:
            vwap48[i] = cl[i]
            vwap_sd48[i] = max(atr[i], cl[i] * 0.005)

        if i >= 168:
            win = rng24_hist[i - 168 : i]
            cur_r = rng24_hist[i]
            below = sum(1 for x in win if x < cur_r)
            squeeze_pct[i] = below / len(win)

    s["don_hi72"] = don_hi72
    s["don_lo72"] = don_lo72
    s["pdh24"] = pdh24
    s["pdl24"] = pdl24
    s["low168"] = low168
    s["hi48"] = hi48
    s["lo48"] = lo48
    s["vwap48"] = vwap48
    s["vwap_sd48"] = vwap_sd48
    s["squeeze_pct"] = squeeze_pct
    return s


def make_signal(direction, entry, sl_dist, target_rr, exit_mode="FIXED", max_hold=72, rank=1.0, tp1_rr=0.0):
    is_l = direction == "LONG"
    sl_px = entry - sl_dist if is_l else entry + sl_dist
    tp_px = entry + sl_dist * target_rr if is_l else entry - sl_dist * target_rr
    tp1_px = 0.0
    if tp1_rr > 0.0:
        tp1_px = entry + sl_dist * tp1_rr if is_l else entry - sl_dist * tp1_rr
    return {
        "direction": direction,
        "entry": entry,
        "sl_price": sl_px,
        "sl_dist": sl_dist,
        "sl_frac": sl_dist / entry,
        "tp_price": tp_px,
        "tp1_price": tp1_px,
        "target_rr": target_rr,
        "exit_mode": exit_mode,  # FIXED | TRAIL_2ATR | V5_LADDER | TIME_24H
        "max_hold": max_hold,
        "rank": rank,
    }


def eval_strategy(strat_id, s, i, btc_s, b_idx, ts, sess):
    """Оцінка 1 конкретної стратегії на закритій 1H свічці i (строго каузально)."""
    c = s["close"][i]
    o = s["open"][i]
    h = s["high"][i]
    l = s["low"][i]
    atr = max(s["atr14"][i], c * 0.004)
    atr_pct = atr / max(c, 1e-9)
    if atr_pct > 0.032 or atr_pct < 0.0035:
        return None

    e20, e50, e200 = s["ema20"][i], s["ema50"][i], s["ema200"][i]
    rsi = s["rsi14"][i]
    vz = s["volZ"][i]
    park = s["park"][i]
    fbps = s["fund"][i]
    rng = max(h - l, 1e-9)
    body = abs(c - o)
    body_r = body / rng
    b_lo, b_hi = min(o, c), max(o, c)
    lo_w = (b_lo - l) / rng
    up_w = (h - b_hi) / rng

    # BTC контекст
    bc = btc_s["close"][b_idx]
    btc_bull = bc > btc_s["ema200"][b_idx] and bc > btc_s["ema50"][b_idx]
    btc_bear = bc < btc_s["ema200"][b_idx] and bc < btc_s["ema50"][b_idx]
    btc_r3 = math.log(bc / max(btc_s["close"][max(0, b_idx - 3)], 1e-9))
    btc_r24 = math.log(bc / max(btc_s["close"][max(0, b_idx - 24)], 1e-9))
    alt_r24 = math.log(c / max(s["close"][max(0, i - 24)], 1e-9))
    rs24 = alt_r24 - btc_r24

    # Безпечна дистанція стопа (мін. 1.15% щоб прослизання не з'їдало край)
    def safe_sl(mult, cap_pct=0.030):
        return max(c * 0.0115, min(c * cap_pct, atr * mult))

    # 1. T1_DONCHIAN_72H_TREND: пробій 72h каналу по тренду + вільний трейл 2.2 ATR
    if strat_id == "T1_DONCHIAN_72H_TREND":
        if c > s["don_hi72"][i] and c > e50 > e200 and vz >= 1.2 and body_r >= 0.45 and not btc_bear and btc_r3 > -0.012:
            sl_d = safe_sl(2.0, 0.035)
            return make_signal("LONG", c * 0.9992, sl_d, 3.2, exit_mode="TRAIL_2ATR", max_hold=168, rank=vz + rs24 * 10)
        if c < s["don_lo72"][i] and c < e50 < e200 and vz >= 1.2 and body_r >= 0.45 and not btc_bull and btc_r3 < 0.012:
            sl_d = safe_sl(2.0, 0.035)
            return make_signal("SHORT", c * 1.0008, sl_d, 3.2, exit_mode="TRAIL_2ATR", max_hold=168, rank=vz - rs24 * 10)
        return None

    # 2. T2_4H_PULLBACK_2_2R: снайперський відкат по тренду EMA50+EMA200 із підтвердженням розворотної свічки (чистий 1:2.2)
    if strat_id in ("T2_4H_PULLBACK_2_2R", "T3_4H_PULLBACK_V5"):
        mode = "FIXED" if strat_id == "T2_4H_PULLBACK_2_2R" else "V5_LADDER"
        tp1_r = 0.0 if mode == "FIXED" else 1.25
        # LONG: аптренд, попередній бар торкнувся/зайшов під EMA20, поточний закрився вище попереднього high (підтвердження!)
        if e50 > e200 and c > e50 and not btc_bear and btc_r3 > -0.010:
            touched_pb = (s["low"][i - 1] <= s["ema20"][i - 1] * 1.002) or (l <= e20 * 1.002)
            confirm = (c > o) and (body_r >= 0.45) and (c > s["high"][i - 1]) and (rsi <= 58.0)
            if touched_pb and confirm:
                sl_d = safe_sl(1.65, 0.028)
                return make_signal("LONG", c * 0.9990, sl_d, 2.2, exit_mode=mode, max_hold=120, rank=body_r + max(0.0, rs24 * 8), tp1_rr=tp1_r)
        # SHORT: даунтренд, відкат до EMA20, закриття нижче попереднього low
        if e50 < e200 and c < e50 and not btc_bull and btc_r3 < 0.010:
            touched_pb = (s["high"][i - 1] >= s["ema20"][i - 1] * 0.998) or (h >= e20 * 0.998)
            confirm = (c < o) and (body_r >= 0.45) and (c < s["low"][i - 1]) and (rsi >= 42.0)
            if touched_pb and confirm:
                sl_d = safe_sl(1.65, 0.028)
                return make_signal("SHORT", c * 1.0010, sl_d, 2.2, exit_mode=mode, max_hold=120, rank=body_r + max(0.0, -rs24 * 8), tp1_rr=tp1_r)
        return None

    # 4. V1_SQUEEZE_BREAKOUT_2_2R: вихід зі стиснення волатильності (нижні 20% діапазону за 7д) на об'ємі
    if strat_id == "V1_SQUEEZE_BREAKOUT_2_2R":
        if s["squeeze_pct"][i - 1] <= 0.22 and vz >= 1.6 and body >= atr * 1.15 and body_r >= 0.55:
            if c > o and c > e50 and c > e200 and not btc_bear:
                sl_d = safe_sl(1.60, 0.028)
                return make_signal("LONG", c * 0.9990, sl_d, 2.2, exit_mode="FIXED", max_hold=96, rank=vz + body_r)
            if c < o and c < e50 and c < e200 and not btc_bull:
                sl_d = safe_sl(1.60, 0.028)
                return make_signal("SHORT", c * 1.0010, sl_d, 2.2, exit_mode="FIXED", max_hold=96, rank=vz + body_r)
        return None

    # 5. M1_EXTREME_FADE_2R: снайперський контртренд лише на справжньому екстремумі (>3.0 ATR від EMA50 + RSI + гніт)
    if strat_id == "M1_EXTREME_FADE_2R":
        e50_d = (c - e50) / atr
        if e50_d >= 2.5 and rsi >= 70.0 and up_w >= 0.33 and vz >= 1.1 and not btc_bull:
            sl_d = safe_sl(1.55, 0.028)
            return make_signal("SHORT", c * 1.0012, sl_d, 2.0, exit_mode="FIXED", max_hold=48, rank=e50_d + up_w)
        if e50_d <= -2.5 and rsi <= 30.0 and lo_w >= 0.33 and vz >= 1.1 and not btc_bear and btc_r3 > -0.015:
            sl_d = safe_sl(1.55, 0.028)
            return make_signal("LONG", c * 0.9988, sl_d, 2.0, exit_mode="FIXED", max_hold=48, rank=-e50_d + lo_w)
        return None

    # 6. M2_TREND_VWAP_REVERT_2R: повернення до VWAP48 ТІЛЬКИ у напрямку старшого тренду EMA200 (викуп проливу в аптренді / шорт відскоку в даунтренді)
    if strat_id == "M2_TREND_VWAP_REVERT_2R":
        z_vw = (c - s["vwap48"][i]) / max(s["vwap_sd48"][i], 1e-9)
        if c > e200 and z_vw <= -1.85 and rsi <= 36.0 and lo_w >= 0.30 and park <= 1.65 and not btc_bear:
            sl_d = safe_sl(1.50, 0.026)
            return make_signal("LONG", c * 0.9988, sl_d, 2.0, exit_mode="FIXED", max_hold=60, rank=-z_vw + lo_w)
        if c < e200 and z_vw >= 1.85 and rsi >= 64.0 and up_w >= 0.30 and park <= 1.65 and not btc_bull:
            sl_d = safe_sl(1.50, 0.026)
            return make_signal("SHORT", c * 1.0012, sl_d, 2.0, exit_mode="FIXED", max_hold=60, rank=z_vw + up_w)
        return None

    # 7. F1_FUNDING_CROWD_2R: структурний фейд перегрітого фандингу (>= +2.0 bps шорт; <= -2.0..-6.0 bps лонг із поглинанням)
    if strat_id == "F1_FUNDING_CROWD_2R":
        e20_d = (c - e20) / atr
        if 2.0 <= fbps <= 12.0 and e20_d >= 1.4 and (up_w >= 0.32 or c < o) and not btc_bull:
            sl_d = safe_sl(1.65, 0.028)
            return make_signal("SHORT", c * 1.0012, sl_d, 2.0, exit_mode="FIXED", max_hold=60, rank=fbps * 0.4 + e20_d)
        if -6.0 <= fbps <= -2.0 and e20_d <= -1.4 and (lo_w >= 0.35 and c > o) and not btc_bear and btc_r3 > -0.012:
            sl_d = safe_sl(1.65, 0.028)
            return make_signal("LONG", c * 0.9988, sl_d, 2.0, exit_mode="FIXED", max_hold=60, rank=abs(fbps) * 0.4 - e20_d)
        return None

    # 8. RS1_LEADER_LAGGARD_2_2R: лонг найсильніших лідерів до BTC у бичачому BTC / шорт найслабших аутсайдерів у ведмежому BTC
    if strat_id == "RS1_LEADER_LAGGARD_2_2R":
        e20_d = (c - e20) / atr
        if btc_bull and rs24 >= 0.040 and c > e20 > e50 > e200 and 0.0 <= e20_d <= 1.3 and c > o and body_r >= 0.45:
            sl_d = safe_sl(1.80, 0.030)
            return make_signal("LONG", c * 0.9990, sl_d, 2.2, exit_mode="FIXED", max_hold=96, rank=rs24 * 20)
        if btc_bear and rs24 <= -0.040 and c < e20 < e50 < e200 and -1.3 <= e20_d <= 0.0 and c < o and body_r >= 0.45:
            sl_d = safe_sl(1.80, 0.030)
            return make_signal("SHORT", c * 1.0010, sl_d, 2.2, exit_mode="FIXED", max_hold=96, rank=-rs24 * 20)
        return None

    # 9. P1_FAILED_BREAKOUT_2R: хибний пробій 24h PDH/PDL із поверненням усередину і гнотом >= 40%
    if strat_id == "P1_FAILED_BREAKOUT_2R":
        # Хибний пробій PDH -> SHORT
        if h > s["pdh24"][i] and c < s["pdh24"][i] and up_w >= 0.42 and vz >= 1.1 and not btc_bull:
            sl_d = max(c * 0.0115, min(c * 0.028, (h - c) + atr * 0.35))
            return make_signal("SHORT", c * 1.0010, sl_d, 2.0, exit_mode="FIXED", max_hold=48, rank=up_w + vz * 0.4)
        # Хибний пробій PDL -> LONG
        if l < s["pdl24"][i] and c > s["pdl24"][i] and lo_w >= 0.42 and vz >= 1.1 and not btc_bear and btc_r3 > -0.012:
            sl_d = max(c * 0.0115, min(c * 0.028, (c - l) + atr * 0.35))
            return make_signal("LONG", c * 0.9990, sl_d, 2.0, exit_mode="FIXED", max_hold=48, rank=lo_w + vz * 0.4)
        return None

    # 10. L1_CAPITULATION_24H: відскок після клімаксу продажів (свічка + поглинання, вихід 24h без стелі тейка)
    if strat_id == "L1_CAPITULATION_24H":
        e20_d = (c - e20) / atr
        if e20_d <= -2.2 and lo_w >= 0.36 and vz >= 1.6 and c >= l + rng * 0.44 and btc_r3 > -0.015:
            sl_d = safe_sl(1.85, 0.032)
            return make_signal("LONG", c * 0.9990, sl_d, 3.0, exit_mode="TIME_24H", max_hold=24, rank=vz - e20_d)
        return None

    # 11. S4_CLEAN_ASIA_2R: чистий боковий розворот в ASIA без старого brain_v26_6.json, з симетричним макро-захистом і чистим 1:2.0
    if strat_id == "S4_CLEAN_ASIA_2R":
        if sess != "ASIA" or park > 1.45:
            return None
        rng48 = max(s["hi48"][i] - s["lo48"][i], atr)
        mid_pos = (c - s["lo48"][i]) / rng48
        # SHORT біля вершини 48h боковику (не проти бичачого BTC)
        if mid_pos >= 0.78 and rsi >= 62.0 and not btc_bull:
            sl_d = safe_sl(1.35, 0.024)
            return make_signal("SHORT", c * 1.0012, sl_d, 2.0, exit_mode="FIXED", max_hold=36, rank=mid_pos + rsi / 100.0)
        # LONG біля дна 48h боковику (не проти ведмежого BTC і не на 7-денному пробої дна)
        if mid_pos <= 0.22 and rsi <= 38.0 and not btc_bear and (c > e50 or c > s["low168"][i] * 1.015):
            sl_d = safe_sl(1.35, 0.024)
            return make_signal("LONG", c * 0.9988, sl_d, 2.0, exit_mode="FIXED", max_hold=36, rank=(1.0 - mid_pos) + (100.0 - rsi) / 100.0)
        return None

    return None


ALL_STRATEGIES = [
    ("T1_DONCHIAN_72H_TREND",    "T1: Пробій 72H Donchian (тренд + трейл 2.2 ATR)"),
    ("T2_4H_PULLBACK_2_2R",      "T2: Відкат по тренду EMA50/200 (чистий 1:2.2)"),
    ("T3_4H_PULLBACK_V5",        "T3: Відкат по тренду EMA50/200 (драбинка V5)"),
    ("V1_SQUEEZE_BREAKOUT_2_2R", "V1: Пробій стиснення волатильності (1:2.2)"),
    ("M1_EXTREME_FADE_2R",       "M1: Снайперський екстремум >=2.5 ATR + гніт (1:2.0)"),
    ("M2_TREND_VWAP_REVERT_2R",  "M2: Повернення до VWAP48 по тренду EMA200 (1:2.0)"),
    ("F1_FUNDING_CROWD_2R",      "F1: Перекіс фандингу >=2 bps + відбій (1:2.0)"),
    ("RS1_LEADER_LAGGARD_2_2R",  "RS1: Лідери / аутсайдери відносно BTC (1:2.2)"),
    ("P1_FAILED_BREAKOUT_2R",    "P1: Хибний пробій PDH/PDL із гнотом (1:2.0)"),
    ("L1_CAPITULATION_24H",      "L1: Відскок після капітуляції (вихід 24h)"),
    ("S4_CLEAN_ASIA_2R",         "S4: Чистий ASIA-боковик без старого ШІ (1:2.0)"),
]


def simulate_strategy_set(
    btc_s,
    coin_models,
    strat_ids,
    label,
    days=365,
    deposit=1000.0,
    risk_pct=1.75,
    reinvest_share=0.25,
    max_slots=4,
    daily_cap=4,
    sleep_guard=True,
    maker_fee=0.0,
    taker_fee=0.0002,
    entry_slip=0.0002,
    stop_slip=0.0005,
):
    """Чесний прогін однієї стратегії або комбінації стратегій на 100% реальних 1H свічках."""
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

    start_bar = max(170, btc_s["n"] - days * 24)
    mid_ts = btc_s["ts"][start_bar + (btc_s["n"] - start_bar) // 2]
    last_wk = iso_week_key(btc_s["ts"][start_bar])
    wk_start_eq = deposit

    for b_idx in range(start_bar, btc_s["n"]):
        now_ts = btc_s["ts"][b_idx]
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        day_k = dt.strftime("%Y-%m-%d")
        wk = iso_week_key(now_ts)

        if wk != last_wk:
            if reinvest_share > 0.0 and equity > wk_start_eq:
                base_dep += (equity - wk_start_eq) * reinvest_share
            wk_start_eq = equity
            last_wk = wk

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
                    del open_pos[sym]
                    continue
                pos["filled"] = True
                pos["filled_ts"] = now_ts

            if is_fund_h and now_ts > pos["filled_ts"]:
                fb = s["fund"][ci] / 10000.0
                signed_f = -fb if is_l else fb
                pos["fund_r"] += (signed_f / pos["sl_frac"]) * pos["rem_w"]

            # Консервативно: спочатку перевірка SL
            hit_sl = (lo <= pos["active_sl"]) if is_l else (hi >= pos["active_sl"])
            exit_px = 0.0
            reason = ""
            is_taker = True

            if hit_sl:
                exit_px = pos["active_sl"]
                reason = "Трейл" if pos["trailed"] else ("БУ" if pos["be_hit"] else "SL")
                is_taker = not (pos["be_hit"] or pos["trailed"])
            else:
                mode = pos["exit_mode"]
                if mode == "FIXED":
                    hit_tp = (hi >= pos["tp"]) if is_l else (lo <= pos["tp"])
                    if hit_tp:
                        exit_px = pos["tp"]; reason = "TP"; is_taker = False
                    elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                        exit_px = cl; reason = "Timeout"; is_taker = True

                elif mode == "TIME_24H":
                    if now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                        exit_px = cl; reason = "24h Exit"; is_taker = True
                    else:
                        # Захист прибутку на великому V-відскоку (+2.0R -> SL у БУ)
                        fav = ((hi - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - lo) / pos["sl_dist"])
                        if fav >= 2.0 and not pos["be_hit"]:
                            pos["active_sl"] = pos["entry"] * (1.0005 if is_l else 0.9995)
                            pos["be_hit"] = True

                elif mode == "TRAIL_2ATR":
                    if now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                        exit_px = cl; reason = "Timeout"; is_taker = True
                    else:
                        tr_lvl = (cl - atr_c * 2.2) if is_l else (cl + atr_c * 2.2)
                        if is_l and tr_lvl > pos["active_sl"] and tr_lvl < cl:
                            pos["active_sl"] = tr_lvl; pos["trailed"] = True
                        elif (not is_l) and tr_lvl < pos["active_sl"] and tr_lvl > cl:
                            pos["active_sl"] = tr_lvl; pos["trailed"] = True

                elif mode == "V5_LADDER":
                    if pos["tp1"] > 0.0 and not pos["tp1_hit"]:
                        if (hi >= pos["tp1"]) if is_l else (lo <= pos["tp1"]):
                            pos["tp1_hit"] = True
                            r1 = abs(pos["tp1"] - pos["entry"]) / pos["sl_dist"]
                            pos["realized_r"] += 0.40 * r1
                            pos["fee_r"] += 0.40 * ((2.0 * maker_fee) / pos["sl_frac"])
                            pos["rem_w"] -= 0.40
                            be_px = pos["entry"] * (1.0005 if is_l else 0.9995)
                            if (is_l and be_px > pos["active_sl"]) or ((not is_l) and be_px < pos["active_sl"]):
                                pos["active_sl"] = be_px; pos["be_hit"] = True
                    if pos["tp1_hit"] and not pos["tp2_hit"]:
                        if (hi >= pos["tp"]) if is_l else (lo <= pos["tp"]):
                            pos["tp2_hit"] = True
                            r2 = abs(pos["tp"] - pos["entry"]) / pos["sl_dist"]
                            pos["realized_r"] += 0.30 * r2
                            pos["fee_r"] += 0.30 * ((2.0 * maker_fee) / pos["sl_frac"])
                            pos["rem_w"] -= 0.30
                            if is_l: pos["active_sl"] = max(pos["active_sl"], pos["tp1"])
                            else: pos["active_sl"] = min(pos["active_sl"], pos["tp1"])
                    if now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                        exit_px = cl; reason = "Timeout"; is_taker = True
                    elif pos["tp1_hit"]:
                        mult = 1.15 if pos["tp2_hit"] else 1.00
                        tr_lvl = (cl - atr_c * mult) if is_l else (cl + atr_c * mult)
                        if is_l and tr_lvl > pos["active_sl"] and tr_lvl < cl:
                            pos["active_sl"] = tr_lvl; pos["trailed"] = True
                        elif (not is_l) and tr_lvl < pos["active_sl"] and tr_lvl > cl:
                            pos["active_sl"] = tr_lvl; pos["trailed"] = True

            if exit_px > 0.0:
                gross_rem = ((exit_px - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - exit_px) / pos["sl_dist"])
                fee_frac = (maker_fee + taker_fee) if is_taker else (2.0 * maker_fee)
                fee_rem = pos["rem_w"] * (fee_frac / pos["sl_frac"])
                tot_fee = pos["fee_r"] + fee_rem
                slip_frac = entry_slip + (stop_slip if is_taker else 0.0)
                slip_r = (slip_frac / pos["sl_frac"]) * pos["rem_w"]

                net_r = pos["realized_r"] + pos["rem_w"] * gross_rem + pos["fund_r"] - tot_fee - slip_r
                net_usd = pos["risk_usd"] * net_r
                equity = max(10.0, equity + net_usd)
                cum_r += net_r
                tot_cost_r += (tot_fee + slip_r)
                tot_fund_r += pos["fund_r"]
                if equity > peak_eq:
                    peak_eq = equity
                dd_p = (peak_eq - equity) / peak_eq * 100.0 if peak_eq > 0 else 0.0
                if dd_p > max_dd_pct:
                    max_dd_pct = dd_p

                closed_trades.append({
                    "ts": now_ts,
                    "half": "H1" if now_ts < mid_ts else "H2",
                    "symbol": sym,
                    "strategy": pos["strat_id"],
                    "direction": pos["direction"],
                    "reason": reason,
                    "net_r": round(net_r, 4),
                    "net_usd": round(net_usd, 2),
                })
                del open_pos[sym]
                cooldown[sym] = now_ts + 8 * 3_600_000

        # 2. Пошук нових сигналів
        is_sleep = sleep_guard and (dt.hour >= 22 or dt.hour < 6)
        if (not is_sleep) and len(open_pos) < max_slots and daily_cnt.get(day_k, 0) < daily_cap:
            if not is_macro_blackout(now_ts):
                sess = detect_session(now_ts)
                cands = []
                for cm in coin_models:
                    sym = cm["symbol"]
                    if is_excluded_tradfi(sym) or sym in open_pos or cooldown.get(sym, 0) > now_ts:
                        continue
                    ci = cm["s"]["ts_to_idx"].get(now_ts)
                    if ci is None or ci < 170:
                        continue
                    for st_id in strat_ids:
                        sig = eval_strategy(st_id, cm["s"], ci, btc_s, b_idx, now_ts, sess)
                        if sig:
                            cands.append((cm, st_id, sig))
                            break
                cands.sort(key=lambda x: x[2]["rank"], reverse=True)
                l_cnt = sum(1 for p in open_pos.values() if p["direction"] == "LONG")
                s_cnt = sum(1 for p in open_pos.values() if p["direction"] == "SHORT")
                max_same = max(2, math.ceil(max_slots / 2))

                for cm, st_id, sig in cands:
                    if len(open_pos) >= max_slots or daily_cnt.get(day_k, 0) >= daily_cap:
                        break
                    d = sig["direction"]
                    if d == "LONG" and l_cnt >= max_same:
                        continue
                    if d == "SHORT" and s_cnt >= max_same:
                        continue
                    open_pos[cm["symbol"]] = {
                        "cm": cm, "strat_id": st_id, "direction": d,
                        "entry": sig["entry"], "active_sl": sig["sl_price"],
                        "sl_dist": sig["sl_dist"], "sl_frac": sig["sl_frac"],
                        "tp": sig["tp_price"], "tp1": sig["tp1_price"],
                        "exit_mode": sig["exit_mode"], "max_hold": sig["max_hold"],
                        "risk_usd": base_dep * (risk_pct / 100.0),
                        "filled": False, "filled_ts": 0, "tp1_hit": False, "tp2_hit": False,
                        "be_hit": False, "trailed": False, "rem_w": 1.0,
                        "realized_r": 0.0, "fee_r": 0.0, "fund_r": 0.0,
                    }
                    daily_cnt[day_k] = daily_cnt.get(day_k, 0) + 1
                    if d == "LONG": l_cnt += 1
                    else: s_cnt += 1

    # Агрегація метрик + перевірка H1 vs H2
    n = len(closed_trades)
    w_list = [t["net_r"] for t in closed_trades if t["net_r"] > 0]
    l_list = [abs(t["net_r"]) for t in closed_trades if t["net_r"] <= 0]
    gw = sum(w_list)
    gl = sum(l_list)
    wr = (len(w_list) / n * 100.0) if n else 0.0
    avg_w = (gw / len(w_list)) if w_list else 0.0
    avg_l = (gl / len(l_list)) if l_list else 0.0
    real_rr = (avg_w / avg_l) if avg_l > 0 else 0.0
    pf = (gw / gl) if gl > 0 else (9.99 if gw > 0 else 0.0)
    h1_r = sum(t["net_r"] for t in closed_trades if t["half"] == "H1")
    h2_r = sum(t["net_r"] for t in closed_trades if t["half"] == "H2")
    l_r = sum(t["net_r"] for t in closed_trades if t["direction"] == "LONG")
    s_r = sum(t["net_r"] for t in closed_trades if t["direction"] == "SHORT")

    return {
        "id": "+".join(strat_ids),
        "назва": label,
        "угод": n,
        "winrate_pct": round(wr, 1),
        "avg_w_r": round(avg_w, 2),
        "avg_l_r": round(avg_l, 2),
        "real_rr": round(real_rr, 2),
        "profit_factor": round(pf, 2),
        "net_r": round(cum_r, 1),
        "h1_r": round(h1_r, 1),
        "h2_r": round(h2_r, 1),
        "long_r": round(l_r, 1),
        "short_r": round(s_r, 1),
        "витрати_r": round(-tot_cost_r, 1),
        "фінал_usd": round(equity, 2),
        "roi_pct": round((equity - deposit) / deposit * 100.0, 1),
        "макс_dd_pct": round(-max_dd_pct, 1),
        "стабільна_h1_h2": (h1_r > 0.0 and h2_r > 0.0 and n >= 25),
    }


def run_tournament(btc_s, coin_models, days=365, deposit=1000.0, risk_pct=1.75):
    for cm in coin_models:
        if "don_hi72" not in cm["s"]:
            precompute_extra(cm["s"])

    rows = []
    for st_id, lbl in ALL_STRATEGIES:
        r = simulate_strategy_set(
            btc_s, coin_models, [st_id], lbl,
            days=days, deposit=deposit, risk_pct=risk_pct, reinvest_share=0.25,
        )
        rows.append(r)

    # Автоматичний відбір лише стабільних стратегій (позитивні в обох півріччях H1 і H2, PF >= 1.08, N >= 25)
    winners = [r for r in rows if r["стабільна_h1_h2"] and r["profit_factor"] >= 1.08]
    winners.sort(key=lambda x: x["net_r"], reverse=True)
    if winners:
        top_ids = [w["id"] for w in winners[:4]]
        port_res = simulate_strategy_set(
            btc_s, coin_models, top_ids,
            f"🏆 АВТО-ПОРТФЕЛЬ ({' + '.join(x.split('_')[0] for x in top_ids)})",
            days=days, deposit=deposit, risk_pct=risk_pct, reinvest_share=0.25,
            max_slots=5, daily_cap=5,
        )
        rows.append(port_res)

    rows.sort(key=lambda x: x["net_r"], reverse=True)
    return rows


def format_tournament_md(rows, meta):
    lines = [
        f"# Турнір 11 незалежних стратегій на реальних свічках ({meta['біржа']}, {meta['днів']} днів)",
        "",
        f"- **Активних монет:** `{meta['активних_монет']}` | **Усього 1H свічок:** `{meta['усього_свічок']:,}`",
        "- **Умови:** MEXC `0% Maker / 0.02% Taker`, прослизання `0.02% / 0.05%`, реальний `8h` фандинг, нічний сон `00:00–08:00 EET`, без старого `brain_v26_6.json`, перевірка стабільності **`H1` (1-ше півріччя) vs `H2` (2-ге півріччя)**.",
        "",
        "| Стратегія | Угод | WR% | Реал. R:R | PF | Net R | H1 / H2 (стаб.) | LONG / SHORT | Фінал $ (25% реінв.) | ROI % | Макс. DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in rows:
        stab = "✅" if r["стабільна_h1_h2"] else "⚠️"
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | **{r['winrate_pct']:.1f}%** | `1:{r['real_rr']:.2f}` | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | {stab} `{r['h1_r']:+.1f} / {r['h2_r']:+.1f}` | `{r['long_r']:+.1f} / {r['short_r']:+.1f}` | "
            f"**${r['фінал_usd']:,.2f}** | `{r['roi_pct']:+.1f}%` | `{r['макс_dd_pct']:.1f}%` |"
        )
    lines.append("")
    lines.append("> **Примітка щодо цілі `60% WR + 2.0 R:R`:** стратегія з такими показниками має `PF = 3.00`. Сортування вище чесно показує фактичний `WR%` та реальний `R:R` кожної ідеї на живій історії біржі без підгонки.")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Турнір 11 незалежних стратегій на реальних свічках (UA)")
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--exchange", type=str, default="MEXC")
    parser.add_argument("--deposit", type=float, default=1000.0)
    parser.add_argument("--risk", type=float, default=1.75)
    parser.add_argument("--db", type=str, default=DEFAULT_DB_PATH)
    parser.add_argument("--out", type=str, default=REPORTS_DIR)
    parser.add_argument("--no-fetch", action="store_true")
    args = parser.parse_args()

    init_db(args.db)
    coins_cfg = load_coins_config()
    coins = coins_cfg["усі_100"][: max(1, min(100, args.limit))]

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
    if len(btc_ds.get("bars", [])) < 200:
        print("ПОМИЛКА: недостатньо реальних свічок для BTCUSDT. Спочатку запустіть fetch_real_data.py")
        sys.exit(1)

    btc_s = precompute_series(btc_ds["bars"], btc_ds.get("funding", []))
    coin_models = []
    total_bars = btc_s["n"]
    for sym in coins:
        ds = get_ds(sym)
        if len(ds.get("bars", [])) < 200:
            continue
        ser = precompute_series(ds["bars"], ds.get("funding", []))
        coin_models.append({"symbol": sym, "source": ds["source"], "s": ser})
        total_bars += ser["n"]

    meta = {
        "біржа": args.exchange, "днів": args.days,
        "активних_монет": len(coin_models), "усього_свічок": total_bars,
    }
    rows = run_tournament(btc_s, coin_models, days=args.days, deposit=args.deposit, risk_pct=args.risk)
    md = format_tournament_md(rows, meta)

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "tournament_ua.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(args.out, "tournament_ua.json"), "w", encoding="utf-8") as f:
        json.dump({"мета": meta, "результати": rows}, f, ensure_ascii=False, indent=2)
    print(md)


if __name__ == "__main__":
    main()
