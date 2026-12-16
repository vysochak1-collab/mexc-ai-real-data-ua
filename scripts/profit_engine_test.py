#!/usr/bin/env python3
"""
Раунд 6 (v27.6) — Двигун максимального прибутку (Profit Engine) на ПОВНОМУ році реальних свічок (250 монет, UA).
Ключові покращення після аудиту Раунду 5:
  1) Повні 365 днів без обрізання BTCUSDT (перевірка дати початку/кінця в шапці звіту).
  2) Пірамідинг переможців (Turtle Add-On +0.5R): коли відкрита угода виходить у >= +1.8R,
     а трейл уже перевів початкову позицію в беззбиток, додаємо +50% об'єму за трендом.
  3) Динамічний складний відсоток (Continuous Compounding % від поточного балансу):
     автоматично прискорює ріст на трендах і сам зменшує лот у просадці без «пастки відновлення».
  4) Розширений пул 6–8 слотів на 250 монетах для сильних фаз ринку.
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
    iso_week_key,
    precompute_series,
)
from trend_lab import quarter_key


def eval_v276_strategy(st_id, s, i, btc_s, b_idx, sess, cur_reg):
    """Оцінка стратегій v27.6 (S1_4H_SQUEEZE, швидший S1_4H_SQZ3, T1_96H_NO_BEAR, T4_V275)."""
    if st_id == "S1_4H_SQZ3":
        # М'якший 4H Squeeze: >= 3 барів 4H стиснення, VolZ >= 1.1, трейл 2.4 ATR (більше якісних входів)
        if not s["h4_is_close"][i] or i < 5:
            return None
        c = s["close"][i]
        atr = max(s["atr14"][i], c * 0.004)
        atr_pct = atr / max(c, 1e-9)
        if atr_pct > 0.032 or atr_pct < 0.0035:
            return None
        prev_sqz = s["h4_sqz_bars"][i - 4] if i >= 4 else 0
        if prev_sqz < 3 or s["h4_vol_z"][i] < 1.1:
            return None
        c4, o4, h4, l4 = s["h4_close"][i], s["h4_open"][i], s["h4_high"][i], s["h4_low"][i]
        a4 = max(s["h4_atr14"][i], c4 * 0.008)
        br4 = abs(c4 - o4) / max(h4 - l4, 1e-9)
        if br4 < 0.45:
            return None
        sl_d = max(c * 0.0130, min(c * 0.036, a4 * 1.45))
        if c4 > o4 and c4 > s["h4_don_hi12"][i] and c4 > s["h4_ema50"][i] and not btc_s["bear"][b_idx]:
            entry = c * 0.9992
            return {
                "direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d,
                "sl_frac": sl_d / entry, "tp_price": 0.0, "trail_atr": 2.4, "exit_mode": "TRAIL",
                "fill_ttl": 2, "max_hold": 240, "rank": s["h4_vol_z"][i] + prev_sqz * 0.2,
            }
        if c4 < o4 and c4 < s["h4_don_lo12"][i] and c4 < s["h4_ema50"][i] and not btc_s["bull"][b_idx]:
            entry = c * 1.0008
            return {
                "direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d,
                "sl_frac": sl_d / entry, "tp_price": 0.0, "trail_atr": 2.4, "exit_mode": "TRAIL",
                "fill_ttl": 2, "max_hold": 240, "rank": s["h4_vol_z"][i] + prev_sqz * 0.2,
            }
        return None

    return eval_v275_strategy(st_id, s, i, btc_s, b_idx, sess, cur_reg)


def simulate_profit_engine(
    btc_s,
    coin_models,
    strat_ids,
    label,
    days=365,
    deposit=1000.0,
    risk_pct=2.00,
    reinvest_mode="CONTINUOUS",  # CONTINUOUS | MONTHLY | QUARTERLY | FIXED
    reinvest_share=1.0,
    dd_shield_at=0.0,
    dd_shield_mult=0.75,
    pyramid_enabled=False,
    pyramid_at_r=1.80,
    pyramid_size_mult=0.50,
    max_slots=6,
    max_same=2,
    daily_cap=6,
    sleep_guard=True,
    maker_fee=0.0,
    taker_fee=0.0002,
    entry_slip=0.0002,
    stop_slip=0.0005,
    return_trades=False,
):
    equity = deposit
    base_dep = deposit
    peak_eq = deposit
    max_dd_pct = 0.0
    cum_r = 0.0
    tot_cost_r = 0.0
    tot_fund_r = 0.0
    pyramid_adds = 0

    open_pos = {}
    cooldown = {}
    daily_cnt = {}
    closed_trades = []
    monthly_r = {}
    monthly_eq = {}
    by_strat = {}

    start_bar = max(210, btc_s["n"] - days * 24)
    mid_ts = btc_s["ts"][start_bar + (btc_s["n"] - start_bar) // 2]
    dt0 = datetime.datetime.fromtimestamp(btc_s["ts"][start_bar] / 1000.0, tz=datetime.timezone.utc)

    def period_key(ts_ms, dt_obj):
        if reinvest_mode == "MONTHLY":
            return dt_obj.strftime("%Y-%m")
        if reinvest_mode == "QUARTERLY":
            return quarter_key(dt_obj)
        return iso_week_key(ts_ms)

    last_period = period_key(btc_s["ts"][start_bar], dt0)
    per_start_eq = deposit
    has_r1_short = "R1_SHORT_ONLY" in strat_ids
    regular_ids = [x for x in strat_ids if x != "R1_SHORT_ONLY"]

    for b_idx in range(start_bar, btc_s["n"]):
        now_ts = btc_s["ts"][b_idx]
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        day_k = dt.strftime("%Y-%m-%d")
        mon_k = dt.strftime("%Y-%m")
        cur_reg = btc_s["regime"][b_idx]

        if reinvest_mode == "CONTINUOUS":
            base_dep = equity
        elif reinvest_mode != "FIXED" and reinvest_share > 0.0:
            cur_per = period_key(now_ts, dt)
            if cur_per != last_period:
                if equity > per_start_eq:
                    base_dep += (equity - per_start_eq) * reinvest_share
                else:
                    base_dep = min(base_dep, max(equity, base_dep * 0.92))
                per_start_eq = equity
                last_period = cur_per

        is_fund_h = (dt.hour % 8) == 0

        # 1. Супровід відкритих позицій (включно з Turtle Pyramiding +0.5R)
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
                pos["fund_r"] += (signed_f / pos["sl_frac"]) * (1.0 + pos["add_mult"])

            hit_sl = (lo <= pos["active_sl"]) if is_l else (hi >= pos["active_sl"])
            exit_px = 0.0
            reason = ""
            is_taker = True

            if hit_sl:
                exit_px = pos["active_sl"]
                reason = "Трейл+Пір" if (pos["trailed"] and pos["add_mult"] > 0) else ("Трейл" if pos["trailed"] else "SL")
                is_taker = not pos["trailed"]
            elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                exit_px = cl
                reason = f"Timeout {pos['max_hold']}h"
                is_taker = True
            else:
                tr_lvl = (cl - atr_c * pos["trail_atr"]) if is_l else (cl + atr_c * pos["trail_atr"])
                if is_l and tr_lvl > pos["active_sl"] and tr_lvl < cl:
                    pos["active_sl"] = tr_lvl
                    pos["trailed"] = True
                elif (not is_l) and tr_lvl < pos["active_sl"] and tr_lvl > cl:
                    pos["active_sl"] = tr_lvl
                    pos["trailed"] = True

                # Turtle Pyramiding: коли угода >= +1.8R І трейл уже вище/нижче точки входу (оригінал у БУ!),
                # додаємо +50% об'єму за ціною закриття 1H свічки
                if pyramid_enabled and pos["add_mult"] == 0.0:
                    cur_r_now = ((cl - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - cl) / pos["sl_dist"])
                    trail_in_profit = (pos["active_sl"] >= pos["entry"]) if is_l else (pos["active_sl"] <= pos["entry"])
                    if cur_r_now >= pyramid_at_r and trail_in_profit:
                        pos["add_mult"] = pyramid_size_mult
                        pos["add_entry"] = cl * (1.0002 if is_l else 0.9998)
                        pyramid_adds += 1

            if exit_px > 0.0:
                # Базова нога (1.0x)
                gross_r = ((exit_px - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - exit_px) / pos["sl_dist"])
                # Пірамідальна добавка (+0.5x від точки add_entry по тому самому трейлу)
                if pos["add_mult"] > 0.0:
                    add_r = ((exit_px - pos["add_entry"]) / pos["sl_dist"]) if is_l else ((pos["add_entry"] - exit_px) / pos["sl_dist"])
                    gross_r += pos["add_mult"] * add_r

                fee_frac = (maker_fee + taker_fee) if is_taker else (2.0 * maker_fee)
                tot_w = 1.0 + pos["add_mult"]
                fee_r = (fee_frac / pos["sl_frac"]) * tot_w
                e_slip = 0.0001 if pos["fill_ttl"] > 1 else entry_slip
                slip_frac = e_slip + (stop_slip if is_taker else 0.0)
                slip_r = (slip_frac / pos["sl_frac"]) * tot_w

                net_r = gross_r + pos["fund_r"] - fee_r - slip_r
                net_usd = pos["risk_usd"] * net_r

                equity = max(10.0, equity + net_usd)
                cum_r += net_r
                tot_cost_r += (fee_r + slip_r)
                tot_fund_r += pos["fund_r"]
                monthly_r[mon_k] = monthly_r.get(mon_k, 0.0) + net_r
                monthly_eq[mon_k] = round(equity, 2)

                st_m = by_strat.setdefault(pos["st_id"], [0, 0, 0.0, 0.0, 0.0])
                st_m[0] += 1
                if net_r > 0:
                    st_m[1] += 1; st_m[2] += net_r
                else:
                    st_m[3] += abs(net_r)
                st_m[4] += net_r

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
                    "session": pos["entry_sess"],
                    "direction": pos["direction"],
                    "entry": round(pos["entry"], 6),
                    "exit": round(exit_px, 6),
                    "reason": reason,
                    "pyramided": 1 if pos["add_mult"] > 0 else 0,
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
                cur_dd = (peak_eq - equity) / peak_eq if peak_eq > 0 else 0.0
                sh_mult = dd_shield_mult if (dd_shield_at > 0.0 and cur_dd >= dd_shield_at) else 1.0
                risk_now = base_dep * (risk_pct / 100.0) * sh_mult

                if has_r1_short and cur_reg == "SIDEWAYS_CHOP" and dt.hour in (8, 16) and len(open_pos) < max_slots:
                    s_cnt_now = sum(1 for p in open_pos.values() if p["direction"] == "SHORT")
                    if s_cnt_now < max_same:
                        best_bot = None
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
                            sc = s["r120"][ci] / ap
                            if best_bot is None or sc < best_bot[0]:
                                best_bot = (sc, cm, c, ap)
                        if best_bot and best_bot[0] <= -3.0:
                            _, p_cm, p_c, p_ap = best_bot
                            sl_d = max(p_c * 0.014, min(p_c * 0.032, p_c * p_ap * 2.0))
                            ent = p_c * 1.0008
                            open_pos[p_cm["symbol"]] = {
                                "cm": p_cm, "st_id": "R1_SHORT_ONLY", "entry_reg": cur_reg, "entry_sess": sess,
                                "direction": "SHORT", "entry": ent, "active_sl": ent + sl_d,
                                "sl_dist": sl_d, "sl_frac": sl_d / ent, "trail_atr": 2.2,
                                "fill_ttl": 1, "wait_bars": 0, "max_hold": 36, "risk_usd": risk_now,
                                "filled": False, "filled_ts": 0, "trailed": False, "fund_r": 0.0,
                                "add_mult": 0.0, "add_entry": 0.0,
                            }
                            daily_cnt[day_k] = daily_cnt.get(day_k, 0) + 1

                if regular_ids and len(open_pos) < max_slots and daily_cnt.get(day_k, 0) < daily_cap:
                    active_now = []
                    for st_id in regular_ids:
                        if st_id in ("T1_96H_V275", "T1_96H_NO_BEAR", "T4_V275"):
                            if sess == "NY_PM" or btc_s["is_chop"][b_idx] or cur_reg == "SQUEEZE_TRANSITION":
                                continue
                        if st_id == "T1_96H_NO_BEAR" and cur_reg == "BEAR_TREND":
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
                                sig = eval_v276_strategy(st_id, cm["s"], ci, btc_s, b_idx, sess, cur_reg)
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
                                    "cm": cm, "st_id": st_id, "entry_reg": cur_reg, "entry_sess": sess,
                                    "direction": d, "entry": sig["entry"], "active_sl": sig["sl_price"],
                                    "sl_dist": sig["sl_dist"], "sl_frac": sig["sl_frac"],
                                    "trail_atr": sig["trail_atr"], "fill_ttl": sig["fill_ttl"],
                                    "wait_bars": 0, "max_hold": sig["max_hold"], "risk_usd": risk_now,
                                    "filled": False, "filled_ts": 0, "trailed": False, "fund_r": 0.0,
                                    "add_mult": 0.0, "add_entry": 0.0,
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
    l_r = sum(t["net_r"] for t in closed_trades if t["direction"] == "LONG")
    s_r = sum(t["net_r"] for t in closed_trades if t["direction"] == "SHORT")
    roi_pct = (equity - deposit) / deposit * 100.0
    calmar = (roi_pct / max_dd_pct) if max_dd_pct > 0.1 else 0.0
    green_m = sum(1 for v in monthly_r.values() if v > 0)

    sorted_r = sorted((t["net_r"] for t in closed_trades), reverse=True)
    top1_r = sorted_r[0] if len(sorted_r) >= 1 else 0.0
    no_top1_r = cum_r - top1_r
    no_top3_r = cum_r - sum(sorted_r[:3])

    strat_summary = {}
    for sk, (sn, sw, sgw, sgl, snr) in sorted(by_strat.items()):
        strat_summary[sk] = {
            "угод": sn,
            "wr_pct": round(sw / sn * 100.0, 1) if sn else 0.0,
            "pf": round(sgw / sgl, 2) if sgl > 0 else 9.99,
            "net_r": round(snr, 1),
        }

    out = {
        "id": "+".join(strat_ids),
        "назва": label,
        "угод": n,
        "пірамід": pyramid_adds,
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
        "витрати_r": round(-tot_cost_r, 1),
        "фандинг_r": round(tot_fund_r, 1),
        "фінал_usd": round(equity, 2),
        "roi_pct": round(roi_pct, 1),
        "макс_dd_pct": round(-max_dd_pct, 1),
        "roi_dd": round(calmar, 2),
        "стабільна_h1_h2": (h1_r > 0.0 and h2_r > 0.0 and n >= 40),
        "стратегії": strat_summary,
        "місяці": {k: {"r": round(v, 2), "eq": monthly_eq.get(k, deposit)} for k, v in sorted(monthly_r.items())},
    }
    if return_trades:
        out["trades"] = closed_trades
    return out


# 8 прибуткових архітектур на повному році (у Таблиці 1: Continuous Compound 2.0%, 6 слотів за замовчуванням)
PROFIT_CANDIDATES = [
    # (key, strat_ids, label, pyramid, max_slots, max_same, daily_cap)
    ("P1_CORE_CLEAN",      ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR", "T4_V275"],                 "P1: Чисте ядро (S1 + T1_NB + T4 • 6 слотів)",                 False, 6, 2, 6),
    ("P2_CORE_PYRAMID",    ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR", "T4_V275"],                 "P2: Ядро + Пірамідинг +0.5R (S1 + T1_NB + T4 • 6 слотів)",    True,  6, 2, 6),
    ("P3_S1_T1_CLEAN",     ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR"],                            "P3: Дует (S1 + T1_NB • 6 слотів)",                             False, 6, 2, 6),
    ("P4_S1_T1_PYRAMID",   ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR"],                            "P4: Дует + Пірамідинг +0.5R (S1 + T1_NB • 6 слотів)",         True,  6, 2, 6),
    ("P5_WIDE_SLOTS",      ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR", "T4_V275"],                 "P5: Широкий пул 8 слотів (S1 + T1_NB + T4 • max_same=3)",      False, 8, 3, 8),
    ("P6_WIDE_PYRAMID",    ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR", "T4_V275"],                 "P6: Широкий 8 слотів + Пірамідинг +0.5R (max_same=3)",         True,  8, 3, 8),
    ("P7_FAST_S1_PYRAMID", ["S1_4H_SQZ3", "T1_96H_NO_BEAR", "T4_V275"],                    "P7: Швидкий S1 (3 бари, 2.4 ATR) + T1_NB + T4 + Пірамідинг",   True,  6, 2, 6),
    ("P8_CORE_PLUS_R1S",   ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR", "T4_V275", "R1_SHORT_ONLY"],"P8: Ядро + R1_SHORT у боковику + Пірамідинг (6 слотів)",        True,  6, 2, 6),
]


def run_profit_engine(btc_s, coin_models, days=365, deposit=1000.0, risk_pct=2.00):
    if "regime" not in btc_s:
        precompute_market_regimes(btc_s, coin_models)
    for cm in coin_models:
        if "don_hi96" not in cm["s"]:
            precompute_coin_features(cm["s"])

    cand_rows = []
    cfg_by_key = {}
    for key, s_ids, lbl, pyr, msl, msm, dcp in PROFIT_CANDIDATES:
        r = simulate_profit_engine(
            btc_s, coin_models, s_ids, lbl,
            days=days, deposit=deposit, risk_pct=risk_pct,
            reinvest_mode="CONTINUOUS", reinvest_share=1.0,
            pyramid_enabled=pyr, max_slots=msl, max_same=msm, daily_cap=dcp,
        )
        r["key"] = key
        cand_rows.append(r)
        cfg_by_key[key] = (s_ids, pyr, msl, msm, dcp)

    # Переможець: серед стабільних H1+H2 (або всіх, якщо треба) — найкращий баланс прибутку та ROI/DD
    stable = [r for r in cand_rows if r["стабільна_h1_h2"]]
    pool_sort = stable if stable else cand_rows
    pool_sort.sort(key=lambda x: (x["фінал_usd"] * max(0.2, x["roi_dd"])), reverse=True)
    winner = pool_sort[0]
    cand_rows.sort(key=lambda x: (x["стабільна_h1_h2"], x["фінал_usd"]), reverse=True)
    w_ids, w_pyr, w_msl, w_msm, w_dcp = cfg_by_key[winner["key"]]

    # Таблиця 2: 10 режимів ризику та складного відсотка на переможці #1
    # (label, risk_pct, mode, share, dd_at, dd_mult, slots, same, cap)
    risk_presets = [
        ("1. Спокійний Фікс (1.50% • фіксований лот $15/R)",                  1.50, "FIXED",      0.00, 0.00, 1.00, w_msl, w_msm, w_dcp),
        ("2. Динамічний Фікс (2.00% • фіксований лот $20/R)",                 2.00, "FIXED",      0.00, 0.00, 1.00, w_msl, w_msm, w_dcp),
        ("3. Складний % Комфорт (1.50% від балансу • без щита)",              1.50, "CONTINUOUS", 1.00, 0.00, 1.00, w_msl, w_msm, w_dcp),
        ("4. Складний % Баланс (1.75% від балансу • без щита)",               1.75, "CONTINUOUS", 1.00, 0.00, 1.00, w_msl, w_msm, w_dcp),
        ("5. Складний % Оптимум (2.00% від балансу • Half-Kelly)",            2.00, "CONTINUOUS", 1.00, 0.00, 1.00, w_msl, w_msm, w_dcp),
        ("6. Складний % Розгін (2.50% від балансу • без щита)",               2.50, "CONTINUOUS", 1.00, 0.00, 1.00, w_msl, w_msm, w_dcp),
        ("7. Складний % Турбо (3.00% від балансу • високий ризик)",           3.00, "CONTINUOUS", 1.00, 0.00, 1.00, w_msl, w_msm, w_dcp),
        ("8. Складний % 2.50% + м'який DD-щит (0.75x від -25% DD)",           2.50, "CONTINUOUS", 1.00, 0.25, 0.75, w_msl, w_msm, w_dcp),
        ("9. Щомісячний 100% реінвест (2.00%)",                               2.00, "MONTHLY",    1.00, 0.00, 1.00, w_msl, w_msm, w_dcp),
        ("10. Компактні 4 слоти • Складний % 2.00% (max_same=2)",             2.00, "CONTINUOUS", 1.00, 0.00, 1.00, 4,     2,     4),
    ]

    risk_rows = []
    best_trades = []
    for idx_p, (p_lbl, rp, rm, rs, da, dm, msl, msm, dcp) in enumerate(risk_presets):
        need_tr = (idx_p == 4)  # Складний % Оптимум 2.00%
        res = simulate_profit_engine(
            btc_s, coin_models, w_ids, p_lbl,
            days=days, deposit=deposit, risk_pct=rp,
            reinvest_mode=rm, reinvest_share=rs,
            dd_shield_at=da, dd_shield_mult=dm,
            pyramid_enabled=w_pyr, max_slots=msl, max_same=msm, daily_cap=dcp,
            return_trades=need_tr,
        )
        if need_tr:
            best_trades = res.pop("trades", [])
        risk_rows.append(res)

    return cand_rows, risk_rows, winner, best_trades


def format_profit_md(cand_rows, risk_rows, winner, meta):
    lines = [
        f"# Раунд 6 (v27.6) — Двигун максимального прибутку на ПОВНОМУ році ({meta['активних_монет']} монет, {meta['біржа']})",
        "",
        f"- **Перевірка повноти періоду BTCUSDT:** `{meta['період_btc']}` (`{meta['свічок_btc']:,}` годинних свічок, `{meta['місяців_btc']}` міс.)",
        f"- **Активних монет:** `{meta['активних_монет']} / {meta['запитано_монет']}` | **Усього реальних 1H свічок:** `{meta['усього_свічок']:,}`",
        "- **Умови:** MEXC `0% Maker / 0.02% Taker`, прослизання `0.02% / 0.05%`, реальний `8h` фандинг, нічний сон `00:00–08:00 EET`, `ATR<=3.2%`, без акцій/ETF/нафти.",
        "",
        "## 1. Порівняння 8 прибуткових архітектур (динамічний складний % `2.00%` від балансу)",
        "",
        "| Архітектура | Угод (пір.) | WR% | Реал. R:R | PF | Net R | Без ТОП-1 / ТОП-3 | H1 / H2 | LONG / SHORT | Міс.+ | Фінал $ | ROI % | Макс. DD | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in cand_rows:
        st = "✅" if r["стабільна_h1_h2"] else "⚠️"
        lines.append(
            f"| **{r['назва']}** | {r['угод']} ({r['пірамід']}) | {r['winrate_pct']:.1f}% | `1:{r['real_rr']:.2f}` | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | `{r['без_топ1_r']:+.1f} / {r['без_топ3_r']:+.1f}` | {st} `{r['h1_r']:+.1f} / {r['h2_r']:+.1f}` | "
            f"`{r['long_r']:+.1f} / {r['short_r']:+.1f}` | {r['зелених_міс']} | **${r['фінал_usd']:,.2f}** | `{r['roi_pct']:+.1f}%` | `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        f"## 2. Матриця прибутку та ризику на переможці: `{winner['назва']}`",
        "",
        "| Профіль ризику та складного % (старт `$1,000`) | Угод | Net R | Без ТОП-1 | Фінал $ | ROI % | Макс. DD | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in risk_rows:
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | `{r['net_r']:+.1f}R` | `{r['без_топ1_r']:+.1f}R` | **${r['фінал_usd']:,.2f}** | "
            f"`{r['roi_pct']:+.1f}%` | `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    if winner.get("стратегії"):
        lines += [
            "",
            f"## 3. Внесок кожної стратегії у переможці (`{winner['key']}`)",
            "",
            "| Стратегія | Угод | WR% | PF | Net R |",
            "| :--- | :---: | :---: | :---: | :---: |",
        ]
        for sk, sv in winner["стратегії"].items():
            lines.append(f"| `{sk}` | {sv['угод']} | {sv['wr_pct']:.1f}% | **{sv['pf']:.2f}** | `{sv['net_r']:+.1f}R` |")

    if winner.get("місяці"):
        lines += [
            "",
            f"## 4. Помісячна динаміка переможця (`{winner['key']}`, `Continuous 2.00%`)",
            "",
            "| Місяць | Net R | Баланс $ на кінець місяця |",
            "| :--- | :---: | :---: |",
        ]
        for mk, mv in winner["місяці"].items():
            em = "🟢" if mv["r"] > 0 else "🔴"
            lines.append(f"| `{mk}` | {em} `{mv['r']:+.2f}R` | **${mv['eq']:,.2f}** |")

    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Раунд 6 (v27.6): Двигун максимального прибутку на 250 монетах (UA)")
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--limit", type=int, default=250)
    parser.add_argument("--exchange", type=str, default="MEXC")
    parser.add_argument("--deposit", type=float, default=1000.0)
    parser.add_argument("--risk", type=float, default=2.00)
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
    cand_rows, risk_rows, winner, best_trades = run_profit_engine(
        btc_s, coin_models, days=args.days, deposit=args.deposit, risk_pct=args.risk
    )
    md = format_profit_md(cand_rows, risk_rows, winner, meta)

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "profit_v27_6_ua.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(args.out, "profit_v27_6_ua.json"), "w", encoding="utf-8") as f:
        json.dump(
            {"мета": meta, "переможець": winner, "архітектури": cand_rows, "ризики": risk_rows},
            f, ensure_ascii=False, indent=2,
        )
    if best_trades:
        cols = ["time_utc", "half", "symbol", "strategy", "regime", "session", "direction", "entry", "exit", "reason", "pyramided", "net_r", "net_usd", "equity_after"]
        with open(os.path.join(args.out, "profit_v27_6_trades.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for tr in best_trades:
                w.writerow(tr)
    print(md)


if __name__ == "__main__":
    main()
