#!/usr/bin/env python3
"""
Раунд 5 (v27.5) — Фінальний контрольний A/B-тест чистої архітектури на 250 реальних монетах (UA).
Порівнює на одних і тих самих реальних свічках (1H + 4H + 8h фандинг):
  - F1: Чиста трійка S1_4H_SQUEEZE + T1_96H (без SQUEEZE/NY_PM) + T4_FUND_SQUEEZE
  - F2: Мінімальне ядро S1 + T1 (без SQUEEZE/NY_PM)
  - F3: Трійка + R1_SHORT (боковик — лише аутсайдери у шорт, без збиткового R1 LONG)
  - F4: S1 + T1 + R1_SHORT
  - F5: S1 + T1 (без SQUEEZE/BEAR/NY_PM) + T4
  - F6: База Раунду 4 (T1 + S1 + повний R1) для чесного порівняння
  - F7 / F8: Окремі S1 та очищена T1
А також будує повну матрицю ризиків (фіксований / квартальний / щомісячний реінвест) на переможці #1.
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
from regime_tournament import (
    eval_single_strategy,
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


def eval_v275_strategy(st_id, s, i, btc_s, b_idx, sess, cur_reg):
    """Оцінка очищених стратегій v27.5 з блокуванням T1/T4 у фазі SQUEEZE_TRANSITION."""
    if st_id == "T1_96H_V275":
        if cur_reg == "SQUEEZE_TRANSITION":
            return None
        return eval_single_strategy("T1_96H_CLEAN", s, i, btc_s, b_idx, sess, cur_reg)

    if st_id == "T1_96H_NO_BEAR":
        if cur_reg in ("SQUEEZE_TRANSITION", "BEAR_TREND"):
            return None
        return eval_single_strategy("T1_96H_CLEAN", s, i, btc_s, b_idx, sess, cur_reg)

    if st_id == "T4_V275":
        if cur_reg == "SQUEEZE_TRANSITION":
            return None
        return eval_single_strategy("T4_FUND_SQUEEZE", s, i, btc_s, b_idx, sess, cur_reg)

    return eval_single_strategy(st_id, s, i, btc_s, b_idx, sess, cur_reg)


def simulate_final_v275(
    btc_s,
    coin_models,
    strat_ids,
    label,
    days=365,
    deposit=1000.0,
    risk_pct=1.50,
    reinvest_mode="FIXED",   # FIXED | QUARTERLY | MONTHLY | WEEKLY
    reinvest_share=0.0,
    dd_shield_at=0.0,
    dd_shield_mult=0.70,
    max_slots=5,
    max_same=2,
    daily_cap=5,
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

    open_pos = {}
    cooldown = {}
    daily_cnt = {}
    closed_trades = []
    monthly_r = {}
    by_strat = {}
    by_strat_dir = {}

    start_bar = max(210, btc_s["n"] - days * 24)
    mid_ts = btc_s["ts"][start_bar + (btc_s["n"] - start_bar) // 2]
    dt0 = datetime.datetime.fromtimestamp(btc_s["ts"][start_bar] / 1000.0, tz=datetime.timezone.utc)

    def period_key(ts_ms, dt_obj):
        if reinvest_mode == "WEEKLY":
            return iso_week_key(ts_ms)
        if reinvest_mode == "MONTHLY":
            return dt_obj.strftime("%Y-%m")
        return quarter_key(dt_obj)

    last_period = period_key(btc_s["ts"][start_bar], dt0)
    per_start_eq = deposit

    has_r1_full = "R1_PAIR_MOMENTUM" in strat_ids
    has_r1_short = "R1_SHORT_ONLY" in strat_ids
    regular_ids = [x for x in strat_ids if x not in ("R1_PAIR_MOMENTUM", "R1_SHORT_ONLY")]

    for b_idx in range(start_bar, btc_s["n"]):
        now_ts = btc_s["ts"][b_idx]
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        day_k = dt.strftime("%Y-%m-%d")
        mon_k = dt.strftime("%Y-%m")
        cur_reg = btc_s["regime"][b_idx]

        if reinvest_mode != "FIXED" and reinvest_share > 0.0:
            cur_per = period_key(now_ts, dt)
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
                reason = "Трейл" if pos["trailed"] else "SL"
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

            if exit_px > 0.0:
                gross_r = ((exit_px - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - exit_px) / pos["sl_dist"])
                fee_frac = (maker_fee + taker_fee) if is_taker else (2.0 * maker_fee)
                fee_r = fee_frac / pos["sl_frac"]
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

                st_m = by_strat.setdefault(pos["st_id"], [0, 0, 0.0, 0.0, 0.0])  # n, w, gw, gl, sum_r
                st_m[0] += 1
                if net_r > 0:
                    st_m[1] += 1; st_m[2] += net_r
                else:
                    st_m[3] += abs(net_r)
                st_m[4] += net_r

                sd_k = f"{pos['st_id']}|{pos['direction']}"
                sd_m = by_strat_dir.setdefault(sd_k, [0, 0, 0.0])
                sd_m[0] += 1
                if net_r > 0: sd_m[1] += 1
                sd_m[2] += net_r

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

                # Модуль боковику R1 (повний парний або лише R1_SHORT_ONLY)
                if (has_r1_full or has_r1_short) and cur_reg == "SIDEWAYS_CHOP" and dt.hour in (8, 16):
                    need_slots = 2 if has_r1_full else 1
                    if len(open_pos) <= max_slots - need_slots:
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
                            score = s["r120"][ci] / ap
                            ranked_mom.append((score, cm, c, ap))
                        if len(ranked_mom) >= 20:
                            ranked_mom.sort(key=lambda x: x[0])
                            bot_sc, bot_cm, bot_c, bot_ap = ranked_mom[0]
                            top_sc, top_cm, top_c, top_ap = ranked_mom[-1]
                            s_cnt_now = sum(1 for p in open_pos.values() if p["direction"] == "SHORT")
                            l_cnt_now = sum(1 for p in open_pos.values() if p["direction"] == "LONG")

                            picks = []
                            if has_r1_full and top_sc >= 3.0 and bot_sc <= -3.0:
                                picks = [("LONG", "R1_PAIR_MOMENTUM", top_cm, top_c, top_ap), ("SHORT", "R1_PAIR_MOMENTUM", bot_cm, bot_c, bot_ap)]
                            elif has_r1_short and bot_sc <= -3.0 and s_cnt_now < max_same:
                                picks = [("SHORT", "R1_SHORT_ONLY", bot_cm, bot_c, bot_ap)]

                            for d_p, tag_id, p_cm, p_c, p_ap in picks:
                                if len(open_pos) >= max_slots or daily_cnt.get(day_k, 0) >= daily_cap:
                                    break
                                if d_p == "LONG" and l_cnt_now >= max_same:
                                    continue
                                if d_p == "SHORT" and s_cnt_now >= max_same:
                                    continue
                                sl_d = max(p_c * 0.014, min(p_c * 0.032, p_c * p_ap * 2.0))
                                ent = p_c * (0.9992 if d_p == "LONG" else 1.0008)
                                sl_px = ent - sl_d if d_p == "LONG" else ent + sl_d
                                open_pos[p_cm["symbol"]] = {
                                    "cm": p_cm, "st_id": tag_id, "entry_reg": cur_reg, "entry_sess": sess,
                                    "direction": d_p, "entry": ent, "active_sl": sl_px,
                                    "sl_dist": sl_d, "sl_frac": sl_d / ent, "trail_atr": 2.2,
                                    "fill_ttl": 1, "wait_bars": 0, "max_hold": 36, "risk_usd": risk_now,
                                    "filled": False, "filled_ts": 0, "trailed": False, "fund_r": 0.0,
                                }
                                daily_cnt[day_k] = daily_cnt.get(day_k, 0) + 1
                                if d_p == "LONG": l_cnt_now += 1
                                else: s_cnt_now += 1

                # Основні стратегії (S1_4H_SQUEEZE / T1_96H_V275 / T4_V275)
                if regular_ids and len(open_pos) < max_slots and daily_cnt.get(day_k, 0) < daily_cap:
                    active_now = []
                    for st_id in regular_ids:
                        if st_id in ("T1_96H_CLEAN", "T1_96H_V275", "T1_96H_NO_BEAR", "T4_FUND_SQUEEZE", "T4_V275"):
                            if sess == "NY_PM" or btc_s["is_chop"][b_idx]:
                                continue
                        if st_id in ("T1_96H_V275", "T4_V275") and cur_reg == "SQUEEZE_TRANSITION":
                            continue
                        if st_id == "T1_96H_NO_BEAR" and cur_reg in ("SQUEEZE_TRANSITION", "BEAR_TREND"):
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
                                sig = eval_v275_strategy(st_id, cm["s"], ci, btc_s, b_idx, sess, cur_reg)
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
        "місяці": {k: round(v, 2) for k, v in sorted(monthly_r.items())},
    }
    if return_trades:
        out["trades"] = closed_trades
    return out


# 8 фінальних контрольних збірок (пріоритет S1_4H_SQUEEZE -> T1_96H_V275 -> T4_V275)
FINAL_CANDIDATES = [
    ("F1_S1_T1_T4",       ["S1_4H_SQUEEZE", "T1_96H_V275", "T4_V275"],                      "F1: Чиста трійка (S1 + T1 без SQUEEZE/NY_PM + T4)"),
    ("F2_S1_T1",          ["S1_4H_SQUEEZE", "T1_96H_V275"],                                 "F2: Мінімальне ядро (S1 + T1 без SQUEEZE/NY_PM)"),
    ("F3_S1_T1_T4_R1S",   ["S1_4H_SQUEEZE", "T1_96H_V275", "T4_V275", "R1_SHORT_ONLY"],     "F3: Трійка + R1_SHORT (лише шорт аутсайдерів у боковику)"),
    ("F4_S1_T1_R1S",      ["S1_4H_SQUEEZE", "T1_96H_V275", "R1_SHORT_ONLY"],                "F4: Ядро S1 + T1 + R1_SHORT"),
    ("F5_S1_T1NB_T4",     ["S1_4H_SQUEEZE", "T1_96H_NO_BEAR", "T4_V275"],                   "F5: Трійка + блок T1 у BEAR_TREND (S1 + T1_NB + T4)"),
    ("F6_R4_BASE",        ["T1_96H_CLEAN", "S1_4H_SQUEEZE", "R1_PAIR_MOMENTUM"],            "F6: База Раунду 4 (T1 + S1 + повний R1)"),
    ("F7_ONLY_S1",        ["S1_4H_SQUEEZE"],                                                "F7: Лише S1_4H_SQUEEZE (4H стиснення)"),
    ("F8_ONLY_T1_V275",   ["T1_96H_V275"],                                                  "F8: Лише T1_96H (без SQUEEZE і без NY_PM)"),
]


def run_final_v275(btc_s, coin_models, days=365, deposit=1000.0, risk_pct=1.50):
    if "regime" not in btc_s:
        precompute_market_regimes(btc_s, coin_models)
    for cm in coin_models:
        if "don_hi96" not in cm["s"]:
            precompute_coin_features(cm["s"])

    cand_rows = []
    ids_by_key = {}
    for key, s_ids, lbl in FINAL_CANDIDATES:
        r = simulate_final_v275(
            btc_s, coin_models, s_ids, lbl,
            days=days, deposit=deposit, risk_pct=risk_pct,
            reinvest_mode="FIXED", reinvest_share=0.0,
            max_slots=5, max_same=2, daily_cap=5,
        )
        r["key"] = key
        cand_rows.append(r)
        ids_by_key[key] = s_ids

    # Сортуємо: стабільність H1+H2, потім ефективність ROI/DD, потім Net R
    cand_rows.sort(key=lambda x: (x["стабільна_h1_h2"], x["roi_dd"], x["net_r"]), reverse=True)
    winner = cand_rows[0]
    win_ids = ids_by_key[winner["key"]]

    # Матриця 9 налаштувань ризику, реінвесту та слотів на #1 переможці
    risk_presets = [
        ("1. Спокійний Фікс (1.0% • 5 слотів • max_same=2)",               1.00, "FIXED",     0.00, 0.00, 1.00, 5, 2, 5),
        ("2. Комфортний Фікс (1.25% • 5 слотів • max_same=2)",             1.25, "FIXED",     0.00, 0.00, 1.00, 5, 2, 5),
        ("3. Оптимальний Фікс (1.50% • 5 слотів • max_same=2)",            1.50, "FIXED",     0.00, 0.00, 1.00, 5, 2, 5),
        ("4. Динамічний Фікс (1.75% • 5 слотів • max_same=2)",             1.75, "FIXED",     0.00, 0.00, 1.00, 5, 2, 5),
        ("5. Турбо Фікс (2.00% • 5 слотів • max_same=2)",                  2.00, "FIXED",     0.00, 0.00, 1.00, 5, 2, 5),
        ("6. Квартальний реінвест 25% (1.50% • 5 слотів)",                 1.50, "QUARTERLY", 0.25, 0.00, 1.00, 5, 2, 5),
        ("7. Квартальний реінвест 50% (1.50% • DD-щит 0.7x@20%)",          1.50, "QUARTERLY", 0.50, 0.20, 0.70, 5, 2, 5),
        ("8. Щомісячний реінвест 25% (1.50% • DD-щит 0.7x@20%)",           1.50, "MONTHLY",   0.25, 0.20, 0.70, 5, 2, 5),
        ("9. Компактний 4 слоти Фікс (1.50% • max_same=2 • 4/день)",       1.50, "FIXED",     0.00, 0.00, 1.00, 4, 2, 4),
    ]

    risk_rows = []
    best_trades = []
    for idx_p, (p_lbl, rp, rm, rs, da, dm, msl, msm, dcp) in enumerate(risk_presets):
        need_tr = (idx_p == 2)  # Оптимальний Фікс 1.50%
        res = simulate_final_v275(
            btc_s, coin_models, win_ids, p_lbl,
            days=days, deposit=deposit, risk_pct=rp,
            reinvest_mode=rm, reinvest_share=rs,
            dd_shield_at=da, dd_shield_mult=dm,
            max_slots=msl, max_same=msm, daily_cap=dcp,
            return_trades=need_tr,
        )
        if need_tr:
            best_trades = res.pop("trades", [])
        risk_rows.append(res)

    return cand_rows, risk_rows, winner, best_trades


def format_final_md(cand_rows, risk_rows, winner, meta):
    lines = [
        f"# Раунд 5 (v27.5) — Фінальний контрольний тест на {meta['активних_монет']} реальних монетах ({meta['біржа']}, {meta['днів']} днів)",
        "",
        f"- **Активних монет:** `{meta['активних_монет']} / {meta['запитано_монет']}` | **Усього 1H свічок:** `{meta['усього_свічок']:,}`",
        "- **Умови:** MEXC `0% Maker / 0.02% Taker`, прослизання `0.02% / 0.05%`, реальний `8h` фандинг, нічний сон `00:00–08:00 EET`, `max_same=2`, `ATR<=3.2%`, без акцій/ETF/нафти.",
        "",
        "## 1. Фінальне A/B-порівняння 8 чистих збірок (фіксований ризик `1.50%`, `5` слотів)",
        "",
        "| Збірка стратегій | Угод | WR% | Реал. R:R | PF | Net R | Без ТОП-1 / ТОП-3 | H1 / H2 | LONG / SHORT | Міс.+ | Фінал $ | Макс. DD | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in cand_rows:
        st = "✅" if r["стабільна_h1_h2"] else "⚠️"
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | {r['winrate_pct']:.1f}% | `1:{r['real_rr']:.2f}` | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | `{r['без_топ1_r']:+.1f} / {r['без_топ3_r']:+.1f}` | {st} `{r['h1_r']:+.1f} / {r['h2_r']:+.1f}` | "
            f"`{r['long_r']:+.1f} / {r['short_r']:+.1f}` | {r['зелених_міс']} | **${r['фінал_usd']:,.2f}** | `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        f"## 2. Матриця ризику та реінвесту на фінальному переможці: `{winner['назва']}`",
        "",
        "| Профіль ризику (старт `$1,000`) | Угод | Net R | Без ТОП-1 | Фінал $ | ROI % | Макс. DD | Коеф. ROI/DD |",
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
            f"## 4. Помісячний Net R переможця (`{winner['key']}`)",
            "",
            "| Місяць | Net R |",
            "| :--- | :---: |",
        ]
        for mk, mv in winner["місяці"].items():
            em = "🟢" if mv > 0 else "🔴"
            lines.append(f"| `{mk}` | {em} `{mv:+.2f}R` |")

    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Раунд 5 (v27.5): Фінальний контрольний тест на 250 реальних монетах (UA)")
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
    cand_rows, risk_rows, winner, best_trades = run_final_v275(
        btc_s, coin_models, days=args.days, deposit=args.deposit, risk_pct=args.risk
    )
    md = format_final_md(cand_rows, risk_rows, winner, meta)

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "final_v27_5_ua.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(args.out, "final_v27_5_ua.json"), "w", encoding="utf-8") as f:
        json.dump(
            {"мета": meta, "переможець": winner, "збірки": cand_rows, "ризики": risk_rows},
            f, ensure_ascii=False, indent=2,
        )
    if best_trades:
        cols = ["time_utc", "half", "symbol", "strategy", "regime", "session", "direction", "entry", "exit", "reason", "net_r", "net_usd", "equity_after"]
        with open(os.path.join(args.out, "final_v27_5_trades.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for tr in best_trades:
                w.writerow(tr)
    print(md)


if __name__ == "__main__":
    main()
