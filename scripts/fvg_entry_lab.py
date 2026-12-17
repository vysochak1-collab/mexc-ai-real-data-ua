#!/usr/bin/env python3
"""
Раунд 7 (v27.8) — Об'єднаний A/B-тест:
  Частина I  — Покращені входи по FVG 1H та спліт 50/50 на базі P4 (S1 + T1_NB + Піраміда +0.5R).
  Частина II — Перевірка гіпотез 6-річного аудиту НА РЕАЛЬНОМУ 8h ФАНДИНГУ MEXC:
      * Лише S1_4H_SQUEEZE SHORT (базовий Maker)
      * Варіант A: S1 SHORT + вхід по ринку (Taker 0.02% + прослизання)
      * Варіант B: S1 SHORT + вхід по ринку + великі монети + ATR(1H) <= 1.9%
      * Варіант B без великих монет (перевірка впливу мажорів)
      * Варіант B + підтягування трейлу лише двічі на добу (09:00 і 21:00 Київ / 07:00 і 19:00 UTC)
      * Гібрид B + FVG: Варіант B зі спліт-входом 50% Ринок + 50% FVG 1H
      * Стрес-тест B при жорсткому прослизанні 0.10% на вході та 0.10% на виході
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
from regime_tournament import (
    precompute_coin_features,
    precompute_market_regimes,
)
from run_backtest import (
    REPORTS_DIR,
    detect_session,
    is_excluded_tradfi,
    is_macro_blackout,
    precompute_series,
)

EXCLUDED_MAJORS = {
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT",
    "ADAUSDT", "TRXUSDT", "AVAXUSDT", "LINKUSDT", "TONUSDT", "SHIBUSDT",
    "1000SHIBUSDT", "DOTUSDT", "BCHUSDT", "LTCUSDT", "XLMUSDT", "SUIUSDT",
    "HBARUSDT", "UNIUSDT", "AAVEUSDT", "NEARUSDT", "APTUSDT", "ETCUSDT",
    "ICPUSDT", "VETUSDT", "PEPEUSDT", "1000PEPEUSDT", "XMRUSDT", "ATOMUSDT",
    "FILUSDT", "ALGOUSDT", "ARBUSDT", "OPUSDT", "MATICUSDT", "POLUSDT",
}


def find_unfilled_fvg_entry(s, i, direction, base_entry, sl_price, atr1h, lookback=48):
    """Строго каузальний пошук найближчого незакритого 1H FVG між base_entry та sl_price (20%..70% SL)."""
    sl_dist = abs(base_entry - sl_price)
    if sl_dist <= 1e-12 or i < 5:
        return None
    hi = s["high"]
    lo = s["low"]
    is_long = direction == "LONG"
    min_gap = atr1h * 0.18
    lo_bound = 0.20 * sl_dist
    hi_bound = 0.70 * sl_dist

    start_j = max(2, i - lookback)
    best_px = None
    best_dist = 1e18

    for j in range(i, start_j - 1, -1):
        if is_long:
            if lo[j] > hi[j - 2] + min_gap:
                edge = lo[j]
                mid = 0.5 * (lo[j] + hi[j - 2])
                dist_from_e = base_entry - edge
                if lo_bound <= dist_from_e <= hi_bound:
                    mitigated = False
                    for k in range(j + 1, i + 1):
                        if lo[k] <= mid:
                            mitigated = True
                            break
                    if not mitigated and dist_from_e < best_dist:
                        best_dist = dist_from_e
                        best_px = edge
        else:
            if hi[j] < lo[j - 2] - min_gap:
                edge = hi[j]
                mid = 0.5 * (hi[j] + lo[j - 2])
                dist_from_e = edge - base_entry
                if lo_bound <= dist_from_e <= hi_bound:
                    mitigated = False
                    for k in range(j + 1, i + 1):
                        if hi[k] >= mid:
                            mitigated = True
                            break
                    if not mitigated and dist_from_e < best_dist:
                        best_dist = dist_from_e
                        best_px = edge

    return best_px


def compute_poc_72h(s, i):
    """Каузальний 72H Volume Profile POC (16 кошиків) на закритих барах [i-71..i]."""
    start = max(0, i - 71)
    hi, lo, cl, vo = s["high"], s["low"], s["close"], s["vol"]
    p_lo = min(lo[start : i + 1])
    p_hi = max(hi[start : i + 1])
    if p_hi <= p_lo:
        return cl[i]
    bins = [0.0] * 16
    step = (p_hi - p_lo) / 16.0
    for k in range(start, i + 1):
        tp = (hi[k] + lo[k] + cl[k]) / 3.0
        bi = max(0, min(15, int((tp - p_lo) / step)))
        bins[bi] += max(vo[k], 1e-3)
    best_b = max(range(16), key=lambda b: bins[b])
    return p_lo + (best_b + 0.5) * step


def simulate_variant(
    btc_s,
    coin_models,
    cfg,
    days=365,
    deposit=1000.0,
    risk_pct=1.50,
    reinvest_mode="MONTHLY_CLEAN",  # FIXED | MONTHLY_CLEAN | CONTINUOUS
    sleep_guard=True,
    maker_fee=0.0,
    taker_fee=0.0002,
    return_trades=False,
):
    """
    Універсальний чесний симулятор для порівняння:
      - P4 (S1 + T1_NB + Піраміда) із різними режимами FVG/спліт-входу;
      - Варіантів 6-річного аудиту (S1 SHORT, вхід по ринку, ATR<=1.9%, 2x/день трейл, мажори, стрес 0.10%).
    Усі варіанти рахуються на реальних 1H свічках + РЕАЛЬНОМУ 8h фандингу MEXC/Gate.io!
    """
    key = cfg["key"]
    label = cfg["label"]
    strat_set = cfg["strats"]                 # ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR"] або ["S1_4H_SQUEEZE"]
    dir_filter = cfg.get("dir_filter", "BOTH")# BOTH | SHORT
    entry_mode = cfg.get("entry_mode", "BASE_MAKER")
    # BASE_MAKER | MARKET | SPLIT_50_EQ | SPLIT_50_RISK | PURE_FVG_FB | POC_SPLIT | MKT_SPLIT_FVG
    atr_max = cfg.get("atr_max", 0.032)
    exclude_majors = cfg.get("exclude_majors", False)
    trail_2x_day = cfg.get("trail_2x_day", False)
    pyramid_enabled = cfg.get("pyramid", True)
    max_slots = cfg.get("max_slots", 4)
    max_same = cfg.get("max_same", 2)
    daily_cap = cfg.get("daily_cap", 4)
    entry_slip = cfg.get("entry_slip", 0.0002)
    stop_slip = cfg.get("stop_slip", 0.0005)
    mkt_slip = cfg.get("mkt_slip", 0.0005)

    equity = deposit
    base_dep = deposit
    peak_eq = deposit
    max_dd_pct = 0.0
    cum_r = 0.0
    peak_r = 0.0
    max_dd_r = 0.0
    tot_cost_r = 0.0
    tot_fund_r = 0.0

    fvg_found_cnt = 0
    fvg_filled_cnt = 0
    fvg_missed_cnt = 0
    pyramid_adds = 0

    open_pos = {}
    cooldown = {}
    daily_cnt = {}
    closed_trades = []
    monthly_r = {}
    monthly_eq = {}

    start_bar = max(210, btc_s["n"] - days * 24)
    mid_ts = btc_s["ts"][start_bar + (btc_s["n"] - start_bar) // 2]
    dt0 = datetime.datetime.fromtimestamp(btc_s["ts"][start_bar] / 1000.0, tz=datetime.timezone.utc)
    last_month = dt0.strftime("%Y-%m")

    for b_idx in range(start_bar, btc_s["n"]):
        now_ts = btc_s["ts"][b_idx]
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        day_k = dt.strftime("%Y-%m-%d")
        mon_k = dt.strftime("%Y-%m")
        cur_reg = btc_s["regime"][b_idx]

        if reinvest_mode == "CONTINUOUS":
            base_dep = equity
        elif reinvest_mode == "MONTHLY_CLEAN":
            if mon_k != last_month:
                base_dep = equity
                last_month = mon_k

        is_fund_h = (dt.hour % 8) == 0
        # 09:00 та 21:00 за Києвом (EET = UTC+2 -> 07:00 та 19:00 UTC)
        can_trail_now = (not trail_2x_day) or (dt.hour in (7, 19))

        # 1. Супровід відкритих позицій
        for sym in list(open_pos.keys()):
            pos = open_pos[sym]
            cm = pos["cm"]
            ci = cm["s"]["ts_to_idx"].get(now_ts)
            if ci is None:
                continue
            s = cm["s"]
            op_b, hi, lo, cl = s["open"][ci], s["high"][ci], s["low"][ci], s["close"][ci]
            atr_c = max(s["atr14"][ci], cl * 0.004)
            is_l = pos["direction"] == "LONG"

            # Заповнення ноги 1 (ринковий ордер відкривається на open наступної 1H свічки з Taker-комісією)
            if pos["leg1_pending"]:
                if pos["leg1_is_market"]:
                    pos["leg1_px"] = op_b
                    pos["leg1_pending"] = False
                    pos["leg1_filled"] = True
                    if pos["filled_ts"] == 0:
                        pos["filled_ts"] = now_ts
                else:
                    hit1 = (lo <= pos["leg1_px"]) if is_l else (hi >= pos["leg1_px"])
                    if hit1:
                        pos["leg1_pending"] = False
                        pos["leg1_filled"] = True
                        if pos["filled_ts"] == 0:
                            pos["filled_ts"] = now_ts
                    else:
                        pos["leg1_wait"] += 1
                        if pos["leg1_wait"] >= pos["leg1_ttl"]:
                            pos["leg1_pending"] = False

            # Заповнення ноги 2 (лімітка FVG 1H)
            if pos["leg2_pending"]:
                if pos["trailed"] and ((is_l and pos["active_sl"] >= pos["leg1_px"]) or ((not is_l) and pos["active_sl"] <= pos["leg1_px"])):
                    pos["leg2_pending"] = False
                    fvg_missed_cnt += 1
                else:
                    hit2 = (lo <= pos["leg2_px"]) if is_l else (hi >= pos["leg2_px"])
                    if hit2:
                        pos["leg2_pending"] = False
                        pos["leg2_filled"] = True
                        fvg_filled_cnt += 1
                        if pos["filled_ts"] == 0:
                            pos["filled_ts"] = now_ts
                    else:
                        pos["leg2_wait"] += 1
                        if pos["leg2_wait"] >= pos["leg2_ttl"]:
                            pos["leg2_pending"] = False
                            fvg_missed_cnt += 1

            any_filled = pos["leg1_filled"] or pos["leg2_filled"]
            any_pending = pos["leg1_pending"] or pos["leg2_pending"]
            if not any_filled:
                if not any_pending:
                    del open_pos[sym]
                continue

            eff_qty_w = (pos["leg1_qty_w"] if pos["leg1_filled"] else 0.0) + (pos["leg2_qty_w"] if pos["leg2_filled"] else 0.0)
            avg_entry = (
                ((pos["leg1_px"] * pos["leg1_qty_w"]) if pos["leg1_filled"] else 0.0)
                + ((pos["leg2_px"] * pos["leg2_qty_w"]) if pos["leg2_filled"] else 0.0)
            ) / max(eff_qty_w, 1e-9)

            # Реальний 8h фандинг MEXC/Gate.io
            if is_fund_h and now_ts > pos["filled_ts"]:
                fb = s["fund"][ci] / 10000.0
                signed_f = -fb if is_l else fb
                pos["fund_r"] += (signed_f / pos["sl_frac_ref"]) * (eff_qty_w + pos["add_qty_w"])

            hit_sl = (lo <= pos["active_sl"]) if is_l else (hi >= pos["active_sl"])
            exit_px = 0.0
            reason = ""
            is_taker_exit = True

            if hit_sl:
                exit_px = pos["active_sl"]
                reason = "Трейл+Пір" if (pos["trailed"] and pos["add_qty_w"] > 0) else ("Трейл" if pos["trailed"] else "SL")
                # Стоп-ордер (і початковий SL, і трейл-стоп на біржі) виконується як стоп-маркет (Taker) при перевірці стресу;
                # для сумісності з P4 базовий трейл рахуємо як Taker лише коли stop_slip >= 0.0009, інакше як у Раунді 6
                is_taker_exit = (not pos["trailed"]) or (stop_slip >= 0.0009)
            elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                exit_px = cl
                reason = f"Timeout {pos['max_hold']}h"
                is_taker_exit = True
            else:
                if can_trail_now:
                    tr_lvl = (cl - atr_c * pos["trail_atr"]) if is_l else (cl + atr_c * pos["trail_atr"])
                    if is_l and tr_lvl > pos["active_sl"] and tr_lvl < cl:
                        pos["active_sl"] = tr_lvl
                        pos["trailed"] = True
                    elif (not is_l) and tr_lvl < pos["active_sl"] and tr_lvl > cl:
                        pos["active_sl"] = tr_lvl
                        pos["trailed"] = True

                # Turtle Pyramiding +0.5R на +1.8R, коли трейл у БУ
                if pyramid_enabled and pos["add_qty_w"] == 0.0:
                    eff_sl_d = max(abs(avg_entry - pos["sl_orig"]), avg_entry * 0.005)
                    cur_r_now = ((cl - avg_entry) / eff_sl_d) if is_l else ((avg_entry - cl) / eff_sl_d)
                    trail_in_be = (pos["active_sl"] >= avg_entry) if is_l else (pos["active_sl"] <= avg_entry)
                    if cur_r_now >= 1.80 and trail_in_be:
                        pos["add_qty_w"] = eff_qty_w * 0.50
                        pos["add_entry"] = cl * (1.0002 if is_l else 0.9998)
                        pos["leg2_pending"] = False
                        pyramid_adds += 1

            if exit_px > 0.0:
                d_ref = pos["sl_dist_ref"]
                gross_r = 0.0
                if pos["leg1_filled"]:
                    g1 = ((exit_px - pos["leg1_px"]) / d_ref) if is_l else ((pos["leg1_px"] - exit_px) / d_ref)
                    gross_r += pos["leg1_qty_w"] * g1
                if pos["leg2_filled"]:
                    g2 = ((exit_px - pos["leg2_px"]) / d_ref) if is_l else ((pos["leg2_px"] - exit_px) / d_ref)
                    gross_r += pos["leg2_qty_w"] * g2
                if pos["add_qty_w"] > 0.0:
                    ga = ((exit_px - pos["add_entry"]) / d_ref) if is_l else ((pos["add_entry"] - exit_px) / d_ref)
                    gross_r += pos["add_qty_w"] * ga

                # Точні комісії та прослизання по кожній нозі окремо (Maker vs Market Taker)
                fee_w = 0.0
                slip_w = 0.0
                if pos["leg1_filled"]:
                    in_f1 = taker_fee if pos["leg1_is_market"] else maker_fee
                    out_f1 = taker_fee if is_taker_exit else maker_fee
                    in_s1 = mkt_slip if pos["leg1_is_market"] else (0.0001 if pos["leg1_ttl"] > 1 else entry_slip)
                    out_s1 = stop_slip if is_taker_exit else 0.0
                    fee_w += pos["leg1_qty_w"] * (in_f1 + out_f1)
                    slip_w += pos["leg1_qty_w"] * (in_s1 + out_s1)
                if pos["leg2_filled"]:
                    out_f2 = taker_fee if is_taker_exit else maker_fee
                    out_s2 = stop_slip if is_taker_exit else 0.0
                    fee_w += pos["leg2_qty_w"] * (maker_fee + out_f2)
                    slip_w += pos["leg2_qty_w"] * (0.0001 + out_s2)
                if pos["add_qty_w"] > 0.0:
                    out_fa = taker_fee if is_taker_exit else maker_fee
                    out_sa = stop_slip if is_taker_exit else 0.0
                    fee_w += pos["add_qty_w"] * (taker_fee + out_fa)
                    slip_w += pos["add_qty_w"] * (mkt_slip + out_sa)

                cost_r = (fee_w + slip_w) / pos["sl_frac_ref"]
                net_r = gross_r + pos["fund_r"] - cost_r
                net_usd = pos["risk_usd"] * net_r

                equity = max(10.0, equity + net_usd)
                cum_r += net_r
                tot_cost_r += cost_r
                tot_fund_r += pos["fund_r"]
                monthly_r[mon_k] = monthly_r.get(mon_k, 0.0) + net_r
                monthly_eq[mon_k] = round(equity, 2)

                if equity > peak_eq:
                    peak_eq = equity
                dd_p = (peak_eq - equity) / peak_eq * 100.0 if peak_eq > 0 else 0.0
                if dd_p > max_dd_pct:
                    max_dd_pct = dd_p

                if cum_r > peak_r:
                    peak_r = cum_r
                if peak_r - cum_r > max_dd_r:
                    max_dd_r = peak_r - cum_r

                closed_trades.append({
                    "time_utc": dt.strftime("%Y-%m-%d %H:%M"),
                    "half": "H1" if now_ts < mid_ts else "H2",
                    "symbol": sym,
                    "strategy": pos["st_id"],
                    "direction": pos["direction"],
                    "avg_entry": round(avg_entry, 6),
                    "exit": round(exit_px, 6),
                    "fvg_used": 1 if pos["leg2_filled"] else 0,
                    "pyramided": 1 if pos["add_qty_w"] > 0 else 0,
                    "fund_r": round(pos["fund_r"], 4),
                    "cost_r": round(-cost_r, 4),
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
                risk_now = base_dep * (risk_pct / 100.0)

                active_now = []
                for st_id in strat_set:
                    if st_id == "T1_96H_NO_BEAR":
                        if sess == "NY_PM" or btc_s["is_chop"][b_idx] or cur_reg in ("SQUEEZE_TRANSITION", "BEAR_TREND"):
                            continue
                    active_now.append(st_id)

                if active_now:
                    cands = []
                    for cm in coin_models:
                        sym = cm["symbol"]
                        if is_excluded_tradfi(sym) or sym in open_pos or cooldown.get(sym, 0) > now_ts:
                            continue
                        if exclude_majors and sym in EXCLUDED_MAJORS:
                            continue
                        ci = cm["s"]["ts_to_idx"].get(now_ts)
                        if ci is None or ci < 170:
                            continue
                        s = cm["s"]
                        c_px = s["close"][ci]
                        atr_pct_1h = max(s["atr14"][ci], c_px * 0.004) / max(c_px, 1e-9)
                        if atr_pct_1h > atr_max:
                            continue
                        for st_id in active_now:
                            sig = eval_v275_strategy(st_id, s, ci, btc_s, b_idx, sess, cur_reg)
                            if sig:
                                if dir_filter == "SHORT" and sig["direction"] != "SHORT":
                                    continue
                                cands.append((cm, ci, st_id, sig))
                                break

                    if cands:
                        cands.sort(key=lambda x: x[3]["rank"], reverse=True)
                        l_cnt = sum(1 for p in open_pos.values() if p["direction"] == "LONG")
                        s_cnt = sum(1 for p in open_pos.values() if p["direction"] == "SHORT")

                        for cm, ci, st_id, sig in cands:
                            if len(open_pos) >= max_slots or daily_cnt.get(day_k, 0) >= daily_cap:
                                break
                            d = sig["direction"]
                            if d == "LONG" and l_cnt >= max_same:
                                continue
                            if d == "SHORT" and s_cnt >= max_same:
                                continue

                            s = cm["s"]
                            atr_i = max(s["atr14"][ci], s["close"][ci] * 0.004)
                            e1 = sig["entry"]
                            sl_px = sig["sl_price"]
                            d1 = sig["sl_dist"]

                            need_fvg = entry_mode in ("SPLIT_50_EQ", "SPLIT_50_RISK", "PURE_FVG_FB", "POC_SPLIT", "MKT_SPLIT_FVG")
                            fvg_px = find_unfilled_fvg_entry(s, ci, d, e1, sl_px, atr_i, lookback=48) if need_fvg else None
                            if fvg_px is not None:
                                fvg_found_cnt += 1

                            leg1_on, leg1_mkt, w1 = True, False, 1.0
                            leg2_on, w2, l2_px = False, 0.0, 0.0

                            if entry_mode == "MARKET":
                                leg1_on, leg1_mkt, w1 = True, True, 1.0

                            elif entry_mode == "SPLIT_50_EQ":
                                if fvg_px is not None:
                                    leg1_on, leg1_mkt, w1 = True, False, 0.50
                                    leg2_on, w2, l2_px = True, 0.50, fvg_px

                            elif entry_mode == "SPLIT_50_RISK":
                                if fvg_px is not None:
                                    d2 = max(abs(fvg_px - sl_px), e1 * 0.005)
                                    leg1_on, leg1_mkt, w1 = True, False, 0.50
                                    leg2_on, w2, l2_px = True, min(1.25, 0.50 * (d1 / d2)), fvg_px

                            elif entry_mode == "PURE_FVG_FB":
                                if fvg_px is not None:
                                    d2 = max(abs(fvg_px - sl_px), e1 * 0.005)
                                    leg1_on, leg1_mkt, w1 = False, False, 0.0
                                    leg2_on, w2, l2_px = True, min(2.00, d1 / d2), fvg_px

                            elif entry_mode == "POC_SPLIT":
                                if fvg_px is not None:
                                    poc72 = compute_poc_72h(s, ci)
                                    d2 = max(abs(fvg_px - sl_px), e1 * 0.005)
                                    if abs(e1 - poc72) <= atr_i * 0.35:
                                        leg1_on, leg1_mkt, w1 = False, False, 0.0
                                        leg2_on, w2, l2_px = True, min(2.00, d1 / d2), fvg_px
                                    else:
                                        leg1_on, leg1_mkt, w1 = True, False, 0.50
                                        leg2_on, w2, l2_px = True, min(1.25, 0.50 * (d1 / d2)), fvg_px

                            elif entry_mode == "MKT_SPLIT_FVG":
                                leg1_mkt = True
                                if fvg_px is not None:
                                    d2 = max(abs(fvg_px - sl_px), e1 * 0.005)
                                    leg1_on, w1 = True, 0.50
                                    leg2_on, w2, l2_px = True, min(1.25, 0.50 * (d1 / d2)), fvg_px

                            open_pos[cm["symbol"]] = {
                                "cm": cm, "st_id": st_id, "direction": d,
                                "leg1_px": e1, "leg1_qty_w": w1, "leg1_pending": leg1_on,
                                "leg1_is_market": leg1_mkt, "leg1_filled": False,
                                "leg1_ttl": sig["fill_ttl"], "leg1_wait": 0,
                                "leg2_px": l2_px, "leg2_qty_w": w2, "leg2_pending": leg2_on,
                                "leg2_filled": False, "leg2_ttl": 6, "leg2_wait": 0,
                                "sl_orig": sl_px, "active_sl": sl_px,
                                "sl_dist_ref": d1, "sl_frac_ref": sig["sl_frac"],
                                "trail_atr": sig["trail_atr"], "max_hold": sig["max_hold"],
                                "risk_usd": risk_now, "filled_ts": 0, "trailed": False,
                                "fund_r": 0.0, "add_qty_w": 0.0, "add_entry": 0.0,
                            }
                            daily_cnt[day_k] = daily_cnt.get(day_k, 0) + 1
                            if d == "LONG": l_cnt += 1
                            else: s_cnt += 1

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
    roi_pct = (equity - deposit) / deposit * 100.0
    calmar = (roi_pct / max_dd_pct) if max_dd_pct > 0.1 else 0.0
    green_m = sum(1 for v in monthly_r.values() if v > 0)

    sorted_r = sorted((t["net_r"] for t in closed_trades), reverse=True)
    no_top1_r = cum_r - (sorted_r[0] if len(sorted_r) >= 1 else 0.0)
    no_top3_r = cum_r - sum(sorted_r[:3])
    no_top10_r = cum_r - sum(sorted_r[:10])

    fvg_tr = [t for t in closed_trades if t["fvg_used"] == 1]
    mk_tr = [t for t in closed_trades if t["fvg_used"] == 0]

    out = {
        "key": key,
        "група": cfg.get("group", "P4"),
        "назва": label,
        "угод": n,
        "fvg_знайдено": fvg_found_cnt,
        "fvg_виконано": fvg_filled_cnt,
        "fvg_пропущено": fvg_missed_cnt,
        "пірамід": pyramid_adds,
        "winrate_pct": round(wr, 1),
        "real_rr": round(real_rr, 2),
        "profit_factor": round(pf, 2),
        "net_r": round(cum_r, 1),
        "фандинг_r": round(tot_fund_r, 1),
        "витрати_r": round(-tot_cost_r, 1),
        "без_топ1_r": round(no_top1_r, 1),
        "без_топ3_r": round(no_top3_r, 1),
        "без_топ10_r": round(no_top10_r, 1),
        "h1_r": round(h1_r, 1),
        "h2_r": round(h2_r, 1),
        "зелених_міс": f"{green_m}/{len(monthly_r)}",
        "фінал_usd": round(equity, 2),
        "roi_pct": round(roi_pct, 1),
        "макс_dd_r": round(-max_dd_r, 1),
        "макс_dd_pct": round(-max_dd_pct, 1),
        "roi_dd": round(calmar, 2),
        "стабільна_h1_h2": (h1_r > 0.0 and h2_r > 0.0 and n >= 30),
        "fvg_статистика": {
            "fvg_угод": len(fvg_tr),
            "fvg_wr": round(sum(1 for t in fvg_tr if t["net_r"] > 0) / len(fvg_tr) * 100.0, 1) if fvg_tr else 0.0,
            "fvg_net_r": round(sum(t["net_r"] for t in fvg_tr), 1),
            "maker_угод": len(mk_tr),
            "maker_wr": round(sum(1 for t in mk_tr if t["net_r"] > 0) / len(mk_tr) * 100.0, 1) if mk_tr else 0.0,
            "maker_net_r": round(sum(t["net_r"] for t in mk_tr), 1),
        },
        "місяці": {k: {"r": round(v, 2), "eq": monthly_eq.get(k, deposit)} for k, v in sorted(monthly_r.items())},
    }
    if return_trades:
        out["trades"] = closed_trades
    return out


# 12 контрольних конфігурацій (5 режимів FVG на P4 + 7 режимів S1 SHORT з 6-річного аудиту)
ALL_VARIANTS = [
    # --- ГРУПА 1: P4 (S1 + T1_NB + Піраміда) + FVG-входи ---
    {"key": "E0_P4_BASE",           "group": "P4+FVG",  "strats": ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR"], "dir_filter": "BOTH",  "entry_mode": "BASE_MAKER",    "atr_max": 0.032, "label": "E0: Еталон P4 v28.0 (S1+T1 • 100% Maker)"},
    {"key": "E1_P4_SPLIT50_EQ",     "group": "P4+FVG",  "strats": ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR"], "dir_filter": "BOTH",  "entry_mode": "SPLIT_50_EQ",   "atr_max": 0.032, "label": "E1: P4 Спліт 50% Maker + 50% FVG 1H (рівні лоти)"},
    {"key": "E2_P4_SPLIT50_RISK",   "group": "P4+FVG",  "strats": ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR"], "dir_filter": "BOTH",  "entry_mode": "SPLIT_50_RISK", "atr_max": 0.032, "label": "E2: P4 Спліт 0.5R Maker + 0.5R FVG 1H (1.0R)"},
    {"key": "E4_P4_PURE_FVG_FB",    "group": "P4+FVG",  "strats": ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR"], "dir_filter": "BOTH",  "entry_mode": "PURE_FVG_FB",   "atr_max": 0.032, "label": "E4: P4 100% FVG 1H (TTL 6h) або Maker"},
    {"key": "E6_P4_POC_SPLIT",      "group": "P4+FVG",  "strats": ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR"], "dir_filter": "BOTH",  "entry_mode": "POC_SPLIT",     "atr_max": 0.032, "label": "E6: P4 POC-захист (біля POC→FVG, інакше 50/50)"},
    # --- ГРУПА 2: Поради 6-річного аудиту (S1 SHORT + Ринок + ATR<=1.9% + 2x/день трейл) з РЕАЛЬНИМ 8h фандингом ---
    {"key": "S1S_BASE_MAKER",       "group": "S1_SHORT","strats": ["S1_4H_SQUEEZE"],                   "dir_filter": "SHORT", "entry_mode": "BASE_MAKER",    "atr_max": 0.032, "max_slots": 2, "max_same": 2, "label": "S1S-0: Лише S1 SHORT (Maker • ATR<=3.2% • 2 слоти)"},
    {"key": "S1S_A_MARKET",         "group": "S1_SHORT","strats": ["S1_4H_SQUEEZE"],                   "dir_filter": "SHORT", "entry_mode": "MARKET",        "atr_max": 0.032, "max_slots": 2, "max_same": 2, "label": "S1S-A: Варіант A (S1 SHORT + Ринок • ATR<=3.2%)"},
    {"key": "S1S_B_MKT_ATR19",      "group": "S1_SHORT","strats": ["S1_4H_SQUEEZE"],                   "dir_filter": "SHORT", "entry_mode": "MARKET",        "atr_max": 0.019, "max_slots": 2, "max_same": 2, "label": "S1S-B: Варіант B (S1 SHORT + Ринок + Мажори + ATR<=1.9%)"},
    {"key": "S1S_B_NO_MAJORS",      "group": "S1_SHORT","strats": ["S1_4H_SQUEEZE"],                   "dir_filter": "SHORT", "entry_mode": "MARKET",        "atr_max": 0.019, "max_slots": 2, "max_same": 2, "exclude_majors": True, "label": "S1S-B0: Варіант B БЕЗ великих монет (ATR<=1.9%)"},
    {"key": "S1S_B_TRAIL_2XDAY",    "group": "S1_SHORT","strats": ["S1_4H_SQUEEZE"],                   "dir_filter": "SHORT", "entry_mode": "MARKET",        "atr_max": 0.019, "max_slots": 2, "max_same": 2, "trail_2x_day": True, "label": "S1S-B2: Варіант B + Трейл 2×/день (09:00 і 21:00 Київ)"},
    {"key": "S1S_B_HYBRID_FVG",     "group": "S1_SHORT","strats": ["S1_4H_SQUEEZE"],                   "dir_filter": "SHORT", "entry_mode": "MKT_SPLIT_FVG", "atr_max": 0.019, "max_slots": 2, "max_same": 2, "label": "S1S-BF: Гібрид B + Спліт 50% Ринок / 50% FVG 1H"},
    {"key": "S1S_B_STRESS_SLIP10",  "group": "S1_SHORT","strats": ["S1_4H_SQUEEZE"],                   "dir_filter": "SHORT", "entry_mode": "MARKET",        "atr_max": 0.019, "max_slots": 2, "max_same": 2, "mkt_slip": 0.0010, "stop_slip": 0.0010, "label": "S1S-BS: Стрес-тест B (прослизання 0.10% вхід+вихід)"},
]


def run_fvg_lab(btc_s, coin_models, days=365, deposit=1000.0, risk_pct=1.50):
    if "regime" not in btc_s:
        precompute_market_regimes(btc_s, coin_models)
    for cm in coin_models:
        if "don_hi96" not in cm["s"]:
            precompute_coin_features(cm["s"])

    rows = []
    cfg_by_key = {}
    for cfg in ALL_VARIANTS:
        r = simulate_variant(
            btc_s, coin_models, cfg,
            days=days, deposit=deposit, risk_pct=risk_pct,
            reinvest_mode="MONTHLY_CLEAN",
        )
        rows.append(r)
        cfg_by_key[cfg["key"]] = cfg

    stable = [r for r in rows if r["стабільна_h1_h2"]]
    pool = stable if stable else rows
    pool.sort(key=lambda x: (x["roi_dd"], x["profit_factor"], x["net_r"]), reverse=True)
    winner = pool[0]
    rows.sort(key=lambda x: (x["стабільна_h1_h2"], x["roi_dd"], x["profit_factor"]), reverse=True)

    # Таблиця 2: Порівняння ризику (0.5%, 1.0%, 1.5%, 2.0%) для #1 переможця, Варіанту B (S1S_B_MKT_ATR19) та Еталону P4 (E0_P4_BASE)
    w_key = winner["key"]
    risk_presets = [
        (f"1. Переможець ({w_key}) • Фікс 1.00%",                 w_key,             1.00, "FIXED"),
        (f"2. Переможець ({w_key}) • Чистий Місяць 1.50%",        w_key,             1.50, "MONTHLY_CLEAN"),
        (f"3. Переможець ({w_key}) • Чистий Місяць 2.00%",        w_key,             2.00, "MONTHLY_CLEAN"),
        ("4. Варіант B (S1S_B_MKT_ATR19) • Фікс 0.50% (конс.)",   "S1S_B_MKT_ATR19", 0.50, "FIXED"),
        ("5. Варіант B (S1S_B_MKT_ATR19) • Фікс 1.00%",           "S1S_B_MKT_ATR19", 1.00, "FIXED"),
        ("6. Варіант B (S1S_B_MKT_ATR19) • Чистий Місяць 1.50%",  "S1S_B_MKT_ATR19", 1.50, "MONTHLY_CLEAN"),
        ("7. Варіант B (S1S_B_MKT_ATR19) • Чистий Місяць 2.00%",  "S1S_B_MKT_ATR19", 2.00, "MONTHLY_CLEAN"),
        ("8. Еталон v28.0 (E0_P4_BASE) • Чистий Місяць 1.50%",    "E0_P4_BASE",      1.50, "MONTHLY_CLEAN"),
        ("9. Еталон v28.0 (E0_P4_BASE) • Чистий Місяць 2.00%",    "E0_P4_BASE",      2.00, "MONTHLY_CLEAN"),
    ]

    risk_rows = []
    best_trades = []
    for idx_p, (p_lbl, m_key, rp, r_mode) in enumerate(risk_presets):
        need_tr = (idx_p == 1)  # Журнал угод переможця на Чистому Місяці 1.50%
        c_copy = dict(cfg_by_key[m_key])
        c_copy["label"] = p_lbl
        res = simulate_variant(
            btc_s, coin_models, c_copy,
            days=days, deposit=deposit, risk_pct=rp,
            reinvest_mode=r_mode, return_trades=need_tr,
        )
        if need_tr:
            best_trades = res.pop("trades", [])
        risk_rows.append(res)

    return rows, risk_rows, winner, best_trades


def format_fvg_md(rows, risk_rows, winner, meta):
    lines = [
        f"# Раунд 7 (v27.8) — Об'єднаний A/B-тест: FVG 1H спліт-входи + Поради 6-річного аудиту S1 SHORT ({meta['активних_монет']} монет, {meta['біржа']})",
        "",
        f"- **Перевірка повноти періоду BTCUSDT:** `{meta['період_btc']}` (`{meta['свічок_btc']:,}` годинних свічок, `{meta['місяців_btc']}` міс.)",
        f"- **Активних монет:** `{meta['активних_монет']} / {meta['запитано_монет']}` | **Усього реальних 1H свічок:** `{meta['усього_свічок']:,}`",
        "- **Умови:** MEXC `0% Maker / 0.02% Taker`, **РЕАЛЬНИЙ `8h` фандинг** (колонка `Фанд. R`), нічний сон `00:00–08:00 EET`, без `NGASUSDT`/сировини/акцій, **Чистий щомісячний перерахунок `1.50%`** у Таблиці 1.",
        "",
        "## 1. Головна таблиця: 12 конфігурацій (`P4 + FVG` проти `S1 SHORT + Ринок + ATR<=1.9% + 2×/день`)",
        "",
        "| Конфігурація | Угод | WR% | R:R | PF | Net R | Фанд. R | Без ТОП-1 / ТОП-3 / ТОП-10 | H1 / H2 | Фінал $ | Макс. DD (R / %) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in rows:
        st = "✅" if r["стабільна_h1_h2"] else "⚠️"
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | {r['winrate_pct']:.1f}% | `1:{r['real_rr']:.2f}` | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | `{r['фандинг_r']:+.1f}R` | `{r['без_топ1_r']:+.1f} / {r['без_топ3_r']:+.1f} / {r['без_топ10_r']:+.1f}` | "
            f"{st} `{r['h1_r']:+.1f} / {r['h2_r']:+.1f}` | **${r['фінал_usd']:,.2f}** | `{r['макс_dd_r']:.1f}R` / `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        f"## 2. Матриця ризику: Переможець (`{winner['key']}`) vs Варіант B (`S1S_B_MKT_ATR19`) vs Еталон `v28.0` (`E0_P4_BASE`)",
        "",
        "| Профіль ризику (старт `$1,000`) | Угод | Net R | Фанд. R | Без ТОП-3 | Фінал $ | ROI % | Макс. DD (R / %) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in risk_rows:
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | `{r['net_r']:+.1f}R` | `{r['фандинг_r']:+.1f}R` | `{r['без_топ3_r']:+.1f}R` | "
            f"**${r['фінал_usd']:,.2f}** | `{r['roi_pct']:+.1f}%` | `{r['макс_dd_r']:.1f}R` / `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        "## 3. Деталізація заповнень FVG та реального фандингу/витрат",
        "",
        "| Конфігурація | Знайдено FVG | Заповн. FVG | Пропущ. FVG | Пірамід | Витрати R | Фандинг R | FVG-угод (WR% / Net R) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in rows:
        fs = r["fvg_статистика"]
        lines.append(
            f"| `{r['key']}` | {r['fvg_знайдено']} | {r['fvg_виконано']} | {r['fvg_пропущено']} | {r['пірамід']} | "
            f"`{r['витрати_r']:.1f}R` | `{r['фандинг_r']:+.1f}R` | {fs['fvg_угод']} (`{fs['fvg_wr']:.1f}%` / `{fs['fvg_net_r']:+.1f}R`) |"
        )

    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Раунд 7 (v27.8): FVG 1H + аудит S1 SHORT на 250 монетах (UA)")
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
        "період_btc": f"{dt_first} .. {dt_last}",
        "свічок_btc": len(btc_bars),
        "місяців_btc": btc_months,
        "запитано_монет": len(coins),
        "активних_монет": len(coin_models),
        "усього_свічок": total_bars,
        "джерела": sources,
    }
    rows, risk_rows, winner, best_trades = run_fvg_lab(
        btc_s, coin_models, days=args.days, deposit=args.deposit, risk_pct=args.risk
    )
    md = format_fvg_md(rows, risk_rows, winner, meta)

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "fvg_and_s1short_v27_8_ua.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(args.out, "fvg_and_s1short_v27_8_ua.json"), "w", encoding="utf-8") as f:
        json.dump(
            {"мета": meta, "переможець": winner, "конфігурації": rows, "ризики": risk_rows},
            f, ensure_ascii=False, indent=2,
        )
    if best_trades:
        cols = ["time_utc", "half", "symbol", "strategy", "direction", "avg_entry", "exit", "fvg_used", "pyramided", "fund_r", "cost_r", "reason", "net_r", "net_usd", "equity_after"]
        with open(os.path.join(args.out, "fvg_and_s1short_v27_8_trades.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for tr in best_trades:
                w.writerow(tr)
    print(md)


if __name__ == "__main__":
    main()
