#!/usr/bin/env python3
"""
Раунд 2 — Трендова лабораторія та оптимізатор ризику/реінвесту на 100% РЕАЛЬНИХ 1H свічках (UA).
1) Перевіряє стійкість переможця T1 (48h / 72h / 96h / 120h, трейл 2.0 / 2.2 / 2.6 / 3.0 ATR, 2-швидкісний трейл, 24/7 vs сон).
2) Переводить V1 (стиснення), RS1 (лідери BTC) і T2 (відкат EMA50/200) з фіксованого 2.2R на вільний трендовий трейл.
3) Порівнює 10 конфігурацій ризику, реінвесту, слотів і м'якого DD-щита на найкращій стратегії на тих самих реальних свічках.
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


def precompute_trend_extra(s):
    """Каузальні канали Donchian (48/72/96/120h) та стиснення волатильності (без заглядання у майбутнє)."""
    n = s["n"]
    hi, lo, cl = s["high"], s["low"], s["close"]

    don_hi = {p: [0.0] * n for p in (48, 72, 96, 120)}
    don_lo = {p: [0.0] * n for p in (48, 72, 96, 120)}
    squeeze_pct = [0.5] * n
    rng24 = [0.0] * n

    for i in range(n):
        if i >= 24:
            h24 = max(hi[i - 24 : i])
            l24 = min(lo[i - 24 : i])
            rng24[i] = (h24 - l24) / max(cl[i], 1e-9)
        else:
            rng24[i] = (hi[i] - lo[i]) / max(cl[i], 1e-9)

        for p in (48, 72, 96, 120):
            if i >= p:
                don_hi[p][i] = max(hi[i - p : i])
                don_lo[p][i] = min(lo[i - p : i])
            else:
                don_hi[p][i] = hi[i]
                don_lo[p][i] = lo[i]

        if i >= 168:
            win = rng24[i - 168 : i]
            cur_r = rng24[i]
            squeeze_pct[i] = sum(1 for x in win if x < cur_r) / len(win)

    s["don_hi"] = don_hi
    s["don_lo"] = don_lo
    s["squeeze_pct"] = squeeze_pct
    return s


def make_trend_sig(direction, entry, sl_dist, trail_atr, max_hold=168, rank=1.0, adapt_after_r=0.0, adapt_atr=1.6, be_at_r=0.0):
    is_l = direction == "LONG"
    sl_px = entry - sl_dist if is_l else entry + sl_dist
    return {
        "direction": direction,
        "entry": entry,
        "sl_price": sl_px,
        "sl_dist": sl_dist,
        "sl_frac": sl_dist / entry,
        "trail_atr": trail_atr,
        "adapt_after_r": adapt_after_r,
        "adapt_atr": adapt_atr,
        "be_at_r": be_at_r,
        "max_hold": max_hold,
        "rank": rank,
    }


def eval_trend_variant(var_id, s, i, btc_s, b_idx):
    """Оцінка трендової стратегії на закритій 1H свічці i (строго каузально)."""
    c = s["close"][i]
    o = s["open"][i]
    h = s["high"][i]
    l = s["low"][i]
    atr = max(s["atr14"][i], c * 0.004)
    atr_pct = atr / max(c, 1e-9)
    if atr_pct > 0.036 or atr_pct < 0.0035:
        return None

    e20, e50, e200 = s["ema20"][i], s["ema50"][i], s["ema200"][i]
    rsi = s["rsi14"][i]
    vz = s["volZ"][i]
    rng = max(h - l, 1e-9)
    body = abs(c - o)
    body_r = body / rng

    bc = btc_s["close"][b_idx]
    btc_bull = bc > btc_s["ema200"][b_idx] and bc > btc_s["ema50"][b_idx]
    btc_bear = bc < btc_s["ema200"][b_idx] and bc < btc_s["ema50"][b_idx]
    btc_r3 = math.log(bc / max(btc_s["close"][max(0, b_idx - 3)], 1e-9))
    btc_r24 = math.log(bc / max(btc_s["close"][max(0, b_idx - 24)], 1e-9))
    alt_r24 = math.log(c / max(s["close"][max(0, i - 24)], 1e-9))
    rs24 = alt_r24 - btc_r24

    def safe_sl(mult, cap_pct=0.038):
        return max(c * 0.0115, min(c * cap_pct, atr * mult))

    # Сімейство T1 (Donchian Breakout + вільний трейл)
    t1_map = {
        # id: (period, sl_atr, trail_atr, max_hold, vz_min, body_min, rs_align, adapt_r, adapt_atr, be_r)
        "T1_BASE_72H_TR22":   (72,  2.0, 2.2, 168, 1.2, 0.45, False, 0.0, 2.2, 0.0),
        "T1_48H_TR22":        (48,  2.0, 2.2, 168, 1.2, 0.45, False, 0.0, 2.2, 0.0),
        "T1_96H_TR22":        (96,  2.0, 2.2, 192, 1.2, 0.45, False, 0.0, 2.2, 0.0),
        "T1_120H_TR25":       (120, 2.1, 2.5, 240, 1.1, 0.45, False, 0.0, 2.5, 0.0),
        "T1_72H_TR26_240H":   (72,  2.0, 2.6, 240, 1.2, 0.45, False, 0.0, 2.6, 0.0),
        "T1_72H_TR30_TURTLE": (72,  2.2, 3.0, 240, 1.2, 0.45, False, 0.0, 3.0, 0.0),
        "T1_72H_ADAPT_26_16": (72,  2.0, 2.6, 240, 1.2, 0.45, False, 3.0, 1.6, 0.0),
        "T1_72H_BE15_TR24":   (72,  2.0, 2.4, 240, 1.2, 0.45, False, 0.0, 2.4, 1.5),
        "T1_72H_NO_SLEEP":    (72,  2.0, 2.2, 168, 1.2, 0.45, False, 0.0, 2.2, 0.0),
        "T1_72H_SNIPER":      (72,  2.0, 2.5, 240, 1.5, 0.50, True,  0.0, 2.5, 0.0),
    }

    if var_id in t1_map:
        per, sl_m, tr_m, m_hold, vz_min, br_min, rs_req, ad_r, ad_atr, be_r = t1_map[var_id]
        dh = s["don_hi"][per][i]
        dl = s["don_lo"][per][i]
        if c > dh and c > e50 > e200 and vz >= vz_min and body_r >= br_min and not btc_bear and btc_r3 > -0.012:
            if (not rs_req) or rs24 >= 0.015:
                return make_trend_sig("LONG", c * 0.9992, safe_sl(sl_m), tr_m, m_hold, vz + rs24 * 12, ad_r, ad_atr, be_r)
        if c < dl and c < e50 < e200 and vz >= vz_min and body_r >= br_min and not btc_bull and btc_r3 < 0.012:
            if (not rs_req) or rs24 <= -0.015:
                return make_trend_sig("SHORT", c * 1.0008, safe_sl(sl_m), tr_m, m_hold, vz - rs24 * 12, ad_r, ad_atr, be_r)
        return None

    # V1_SQUEEZE_TRAIL24: Пробій стиснення волатильності + вільний трейл 2.4 ATR (без фікс. стелі!)
    if var_id == "V1_SQUEEZE_TRAIL24":
        if s["squeeze_pct"][i - 1] <= 0.22 and vz >= 1.5 and body >= atr * 1.10 and body_r >= 0.52:
            if c > o and c > e50 > e200 and not btc_bear and btc_r3 > -0.012:
                return make_trend_sig("LONG", c * 0.9992, safe_sl(2.0), 2.4, 192, vz + body_r + max(0.0, rs24 * 8))
            if c < o and c < e50 < e200 and not btc_bull and btc_r3 < 0.012:
                return make_trend_sig("SHORT", c * 1.0008, safe_sl(2.0), 2.4, 192, vz + body_r + max(0.0, -rs24 * 8))
        return None

    # RS1_LEADERS_TRAIL24: Лідери / аутсайдери до BTC + вільний трейл 2.4 ATR
    if var_id == "RS1_LEADERS_TRAIL24":
        e20_d = (c - e20) / atr
        if btc_bull and rs24 >= 0.035 and c > e20 > e50 > e200 and 0.0 <= e20_d <= 1.5 and c > o and body_r >= 0.45:
            return make_trend_sig("LONG", c * 0.9992, safe_sl(2.0), 2.4, 192, rs24 * 20)
        if btc_bear and rs24 <= -0.035 and c < e20 < e50 < e200 and -1.5 <= e20_d <= 0.0 and c < o and body_r >= 0.45:
            return make_trend_sig("SHORT", c * 1.0008, safe_sl(2.0), 2.4, 192, -rs24 * 20)
        return None

    # T2_PULLBACK_TRAIL24: Відкат по тренду EMA50/200 + вільний трейл 2.4 ATR
    if var_id == "T2_PULLBACK_TRAIL24":
        if e50 > e200 and c > e50 and not btc_bear and btc_r3 > -0.010:
            pb = (s["low"][i - 1] <= s["ema20"][i - 1] * 1.002) or (l <= e20 * 1.002)
            if pb and c > o and body_r >= 0.45 and c > s["high"][i - 1] and rsi <= 58.0:
                return make_trend_sig("LONG", c * 0.9992, safe_sl(1.85), 2.4, 168, body_r + max(0.0, rs24 * 10))
        if e50 < e200 and c < e50 and not btc_bull and btc_r3 < 0.010:
            pb = (s["high"][i - 1] >= s["ema20"][i - 1] * 0.998) or (h >= e20 * 0.998)
            if pb and c < o and body_r >= 0.45 and c < s["low"][i - 1] and rsi >= 42.0:
                return make_trend_sig("SHORT", c * 1.0008, safe_sl(1.85), 2.4, 168, body_r + max(0.0, -rs24 * 10))
        return None

    return None


VARIANTS = [
    ("T1_BASE_72H_TR22",   "T1 База: 72H Donchian • трейл 2.2 ATR (168h)",         True),
    ("T1_48H_TR22",        "T1 Швидший: 48H Donchian • трейл 2.2 ATR (168h)",      True),
    ("T1_96H_TR22",        "T1 Повільніший: 96H Donchian • трейл 2.2 ATR (192h)",  True),
    ("T1_120H_TR25",       "T1 Старший: 120H Donchian • трейл 2.5 ATR (240h)",     True),
    ("T1_72H_TR26_240H",   "T1 Ширший трейл: 72H • трейл 2.6 ATR (240h)",          True),
    ("T1_72H_TR30_TURTLE", "T1 Черепаха: 72H • SL 2.2 / трейл 3.0 ATR (240h)",     True),
    ("T1_72H_ADAPT_26_16", "T1 2-швидкісний: 2.6 ATR → 1.6 ATR після +3R",         True),
    ("T1_72H_BE15_TR24",   "T1 із БУ на +1.5R • трейл 2.4 ATR (240h)",             True),
    ("T1_72H_NO_SLEEP",    "T1 24/7 (без нічної паузи) • 72H • трейл 2.2 ATR",     False),
    ("T1_72H_SNIPER",      "T1 Снайпер: 72H + VolZ>=1.5 + RS24 • трейл 2.5 ATR",   True),
    ("V1_SQUEEZE_TRAIL24", "V1 Стиснення волатильності + трейл 2.4 ATR",           True),
    ("RS1_LEADERS_TRAIL24","RS1 Лідери/аутсайдери BTC + трейл 2.4 ATR",            True),
    ("T2_PULLBACK_TRAIL24","T2 Відкат EMA50/200 + трейл 2.4 ATR",                  True),
]


def simulate_trend(
    btc_s,
    coin_models,
    var_ids,
    label,
    days=365,
    deposit=1000.0,
    risk_pct=1.75,
    reinvest_share=0.25,
    dd_shield_at=0.0,
    dd_shield_mult=0.70,
    max_slots=4,
    daily_cap=4,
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

    start_bar = max(170, btc_s["n"] - days * 24)
    mid_ts = btc_s["ts"][start_bar + (btc_s["n"] - start_bar) // 2]
    last_wk = iso_week_key(btc_s["ts"][start_bar])
    wk_start_eq = deposit

    for b_idx in range(start_bar, btc_s["n"]):
        now_ts = btc_s["ts"][b_idx]
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        day_k = dt.strftime("%Y-%m-%d")
        mon_k = dt.strftime("%Y-%m")
        wk = iso_week_key(now_ts)

        if wk != last_wk:
            if reinvest_share > 0.0:
                if equity > wk_start_eq:
                    base_dep += (equity - wk_start_eq) * reinvest_share
                else:
                    # М'яка корекція бази в просадці (без пастки подвійного стискання)
                    base_dep = min(base_dep, max(equity, base_dep * 0.92))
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
                pos["fund_r"] += signed_f / pos["sl_frac"]

            hit_sl = (lo <= pos["active_sl"]) if is_l else (hi >= pos["active_sl"])
            exit_px = 0.0
            reason = ""
            is_taker = True

            if hit_sl:
                exit_px = pos["active_sl"]
                reason = "Трейл" if pos["trailed"] else ("БУ" if pos["be_hit"] else "SL")
                is_taker = not (pos["be_hit"] or pos["trailed"])
            elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                exit_px = cl
                reason = f"Timeout {pos['max_hold']}h"
                is_taker = True
            else:
                fav_r = ((hi - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - lo) / pos["sl_dist"])
                if fav_r > pos["max_fav_r"]:
                    pos["max_fav_r"] = fav_r

                if pos["be_at_r"] > 0.0 and not pos["be_hit"] and pos["max_fav_r"] >= pos["be_at_r"]:
                    be_px = pos["entry"] * (1.0006 if is_l else 0.9994)
                    if (is_l and be_px > pos["active_sl"]) or ((not is_l) and be_px < pos["active_sl"]):
                        pos["active_sl"] = be_px
                        pos["be_hit"] = True

                tr_mult = pos["trail_atr"]
                if pos["adapt_after_r"] > 0.0 and pos["max_fav_r"] >= pos["adapt_after_r"]:
                    tr_mult = pos["adapt_atr"]

                tr_lvl = (cl - atr_c * tr_mult) if is_l else (cl + atr_c * tr_mult)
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
                slip_frac = entry_slip + (stop_slip if is_taker else 0.0)
                slip_r = slip_frac / pos["sl_frac"]
                net_r = gross_r + pos["fund_r"] - fee_r - slip_r
                net_usd = pos["risk_usd"] * net_r

                equity = max(10.0, equity + net_usd)
                cum_r += net_r
                tot_cost_r += (fee_r + slip_r)
                tot_fund_r += pos["fund_r"]
                monthly_r[mon_k] = monthly_r.get(mon_k, 0.0) + net_r

                if equity > peak_eq:
                    peak_eq = equity
                dd_p = (peak_eq - equity) / peak_eq * 100.0 if peak_eq > 0 else 0.0
                if dd_p > max_dd_pct:
                    max_dd_pct = dd_p

                closed_trades.append({
                    "time_utc": dt.strftime("%Y-%m-%d %H:%M"),
                    "half": "H1" if now_ts < mid_ts else "H2",
                    "symbol": sym,
                    "strategy": pos["var_id"],
                    "direction": pos["direction"],
                    "entry": round(pos["entry"], 6),
                    "exit": round(exit_px, 6),
                    "reason": reason,
                    "max_fav_r": round(pos["max_fav_r"], 2),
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
                cands = []
                for cm in coin_models:
                    sym = cm["symbol"]
                    if is_excluded_tradfi(sym) or sym in open_pos or cooldown.get(sym, 0) > now_ts:
                        continue
                    ci = cm["s"]["ts_to_idx"].get(now_ts)
                    if ci is None or ci < 170:
                        continue
                    for vid in var_ids:
                        sig = eval_trend_variant(vid, cm["s"], ci, btc_s, b_idx)
                        if sig:
                            cands.append((cm, vid, sig))
                            break
                cands.sort(key=lambda x: x[2]["rank"], reverse=True)
                l_cnt = sum(1 for p in open_pos.values() if p["direction"] == "LONG")
                s_cnt = sum(1 for p in open_pos.values() if p["direction"] == "SHORT")
                max_same = max(2, math.ceil(max_slots * 0.6))

                cur_dd = (peak_eq - equity) / peak_eq if peak_eq > 0 else 0.0
                sh_mult = dd_shield_mult if (dd_shield_at > 0.0 and cur_dd >= dd_shield_at) else 1.0

                for cm, vid, sig in cands:
                    if len(open_pos) >= max_slots or daily_cnt.get(day_k, 0) >= daily_cap:
                        break
                    d = sig["direction"]
                    if d == "LONG" and l_cnt >= max_same:
                        continue
                    if d == "SHORT" and s_cnt >= max_same:
                        continue
                    open_pos[cm["symbol"]] = {
                        "cm": cm, "var_id": vid, "direction": d,
                        "entry": sig["entry"], "active_sl": sig["sl_price"],
                        "sl_dist": sig["sl_dist"], "sl_frac": sig["sl_frac"],
                        "trail_atr": sig["trail_atr"], "adapt_after_r": sig["adapt_after_r"],
                        "adapt_atr": sig["adapt_atr"], "be_at_r": sig["be_at_r"],
                        "max_hold": sig["max_hold"],
                        "risk_usd": base_dep * (risk_pct / 100.0) * sh_mult,
                        "filled": False, "filled_ts": 0, "be_hit": False,
                        "trailed": False, "max_fav_r": 0.0, "fund_r": 0.0,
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

    out = {
        "id": "+".join(var_ids),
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
        "зелених_міс": f"{green_m}/{len(monthly_r)}",
        "витрати_r": round(-tot_cost_r, 1),
        "фандинг_r": round(tot_fund_r, 1),
        "фінал_usd": round(equity, 2),
        "roi_pct": round(roi_pct, 1),
        "макс_dd_pct": round(-max_dd_pct, 1),
        "roi_dd": round(calmar, 2),
        "стабільна_h1_h2": (h1_r > 0.0 and h2_r > 0.0 and n >= 40),
        "місяці": {k: round(v, 2) for k, v in sorted(monthly_r.items())},
    }
    if return_trades:
        out["trades"] = closed_trades
    return out


def run_trend_lab(btc_s, coin_models, days=365, deposit=1000.0, risk_pct=1.75):
    for cm in coin_models:
        if "don_hi" not in cm["s"]:
            precompute_trend_extra(cm["s"])

    # Частина 1: 13 трендових варіантів за однакових умов (1.75% ризик, 25% реінв., 4 слоти)
    strat_rows = []
    for vid, lbl, use_sleep in VARIANTS:
        r = simulate_trend(
            btc_s, coin_models, [vid], lbl,
            days=days, deposit=deposit, risk_pct=risk_pct, reinvest_share=0.25,
            max_slots=4, daily_cap=4, sleep_guard=use_sleep,
        )
        strat_rows.append(r)

    # Перевірка мульти-портфеля з найкращих НЕ-T1 трендових + найкращого T1
    t1_cands = [r for r in strat_rows if r["id"].startswith("T1_") and r["стабільна_h1_h2"]]
    best_t1 = max(t1_cands, key=lambda x: x["net_r"]) if t1_cands else max(strat_rows, key=lambda x: x["net_r"])
    other_good = [
        r for r in strat_rows
        if (not r["id"].startswith("T1_")) and r["стабільна_h1_h2"] and r["profit_factor"] >= 1.08
    ]
    other_good.sort(key=lambda x: x["net_r"], reverse=True)
    if other_good:
        combo_ids = [best_t1["id"]] + [x["id"] for x in other_good[:2]]
        combo_lbl = "🏆 МУЛЬТИ-ПОРТФЕЛЬ (" + " + ".join(x.split("_")[0] for x in combo_ids) + ")"
        combo_res = simulate_trend(
            btc_s, coin_models, combo_ids, combo_lbl,
            days=days, deposit=deposit, risk_pct=risk_pct, reinvest_share=0.25,
            max_slots=5, daily_cap=5, sleep_guard=(best_t1["id"] != "T1_72H_NO_SLEEP"),
        )
        strat_rows.append(combo_res)

    strat_rows.sort(key=lambda x: x["net_r"], reverse=True)

    # Визначаємо #1 переможця (пріоритет стабільним H1+H2 з найвищим Net R)
    stable = [r for r in strat_rows if r["стабільна_h1_h2"]]
    winner = stable[0] if stable else strat_rows[0]
    win_ids = winner["id"].split("+")
    win_sleep = "T1_72H_NO_SLEEP" not in win_ids

    # Частина 2: Матриця 10 налаштувань ризику, реінвесту, слотів та DD-щита на #1 переможці
    # (label, risk_pct, reinvest_share, dd_at, dd_mult, max_slots, daily_cap)
    risk_presets = [
        ("1. Спокійний (1.0% • 50% реінв. • 4 слоти)",                1.00, 0.50, 0.00, 1.00, 4, 4),
        ("2. Комфортний (1.25% • 50% реінв. • DD-щит 0.7x@20%)",      1.25, 0.50, 0.20, 0.70, 4, 4),
        ("3. Базовий (1.75% • Фіксований 0% • 4 слоти)",              1.75, 0.00, 0.00, 1.00, 4, 4),
        ("4. Турнір-стандарт (1.75% • 25% реінв. • 4 слоти)",         1.75, 0.25, 0.00, 1.00, 4, 4),
        ("5. Оптимум Баланс (1.75% • 50% реінв. • DD-щит 0.7x@22%)",  1.75, 0.50, 0.22, 0.70, 4, 4),
        ("6. Оптимум Ріст (1.75% • 75% реінв. • DD-щит 0.7x@22%)",    1.75, 0.75, 0.22, 0.70, 4, 4),
        ("7. Турбо Half-Kelly (2.0% • 100% реінв. • DD-щит 0.7x@25%)",2.00, 1.00, 0.25, 0.70, 4, 4),
        ("8. Форсаж (2.5% • 100% реінв. • DD-щит 0.7x@25%)",          2.50, 1.00, 0.25, 0.70, 4, 4),
        ("9. Портфель 6 слотів (1.5% • 75% реінв. • DD-щит 0.7x@22%)",1.50, 0.75, 0.22, 0.70, 6, 6),
        ("10. Портфель 6 слотів (1.75% • 100% реінв. • DD-щит@25%)",  1.75, 1.00, 0.25, 0.70, 6, 6),
    ]

    risk_rows = []
    best_trades = []
    for idx_p, (p_lbl, r_p, r_sh, d_at, d_ml, m_sl, d_cp) in enumerate(risk_presets):
        need_tr = (idx_p == 4)  # зберегти угоди для Оптимум Баланс (1.75% / 50% / DD-щит)
        res = simulate_trend(
            btc_s, coin_models, win_ids, p_lbl,
            days=days, deposit=deposit, risk_pct=r_p, reinvest_share=r_sh,
            dd_shield_at=d_at, dd_shield_mult=d_ml, max_slots=m_sl, daily_cap=d_cp,
            sleep_guard=win_sleep, return_trades=need_tr,
        )
        if need_tr:
            best_trades = res.pop("trades", [])
        risk_rows.append(res)

    return strat_rows, risk_rows, winner, best_trades


def format_trend_lab_md(strat_rows, risk_rows, winner, meta):
    lines = [
        f"# Раунд 2 — Трендова лабораторія та оптимізація прибутку ({meta['біржа']}, {meta['днів']} днів)",
        "",
        f"- **Активних монет:** `{meta['активних_монет']}` | **Усього реальних 1H свічок:** `{meta['усього_свічок']:,}`",
        "- **Умови:** 100% реальні біржові свічки + `8h` фандинг, MEXC `0% Maker / 0.02% Taker`, прослизання `0.02% / 0.05%`, перевірка стійкості **`H1` vs `H2`**.",
        "",
        "## 1. Порівняння 13 трендових стратегій і параметрів (ризик `1.75%`, `25%` реінвест, `4` слоти)",
        "",
        "| Стратегія / Параметри | Угод | WR% | Реал. R:R | PF | Net R | H1 / H2 | LONG / SHORT | Міс.+ | Фінал $ | ROI % | Макс. DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in strat_rows:
        st = "✅" if r["стабільна_h1_h2"] else "⚠️"
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | {r['winrate_pct']:.1f}% | `1:{r['real_rr']:.2f}` | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | {st} `{r['h1_r']:+.1f} / {r['h2_r']:+.1f}` | `{r['long_r']:+.1f} / {r['short_r']:+.1f}` | "
            f"{r['зелених_міс']} | **${r['фінал_usd']:,.2f}** | `{r['roi_pct']:+.1f}%` | `{r['макс_dd_pct']:.1f}%` |"
        )

    lines += [
        "",
        f"## 2. Матриця ризику, реінвесту та слотів на переможці: `{winner['назва']}`",
        "",
        "| Профіль ризику та реінвесту (старт `$1,000`) | Угод | Net R | Фінал $ | ROI % | Макс. DD | Коеф. ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in risk_rows:
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | `{r['net_r']:+.1f}R` | **${r['фінал_usd']:,.2f}** | "
            f"`{r['roi_pct']:+.1f}%` | `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    if winner.get("місяці"):
        lines += [
            "",
            f"## 3. Помісячний Net R переможця (`{winner['id']}`)",
            "",
            "| Місяць | Net R |",
            "| :--- | :---: |",
        ]
        for mk, mv in winner["місяці"].items():
            em = "🟢" if mv > 0 else "🔴"
            lines.append(f"| `{mk}` | {em} `{mv:+.2f}R` |")

    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Раунд 2: Трендова лабораторія та оптимізація ризику (UA)")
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
        print("ПОМИЛКА: недостатньо реальних свічок для BTCUSDT.")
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
    strat_rows, risk_rows, winner, best_trades = run_trend_lab(
        btc_s, coin_models, days=args.days, deposit=args.deposit, risk_pct=args.risk
    )
    md = format_trend_lab_md(strat_rows, risk_rows, winner, meta)

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "trend_lab_ua.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(args.out, "trend_lab_ua.json"), "w", encoding="utf-8") as f:
        json.dump(
            {"мета": meta, "переможець": winner, "стратегії": strat_rows, "ризики": risk_rows},
            f, ensure_ascii=False, indent=2,
        )
    if best_trades:
        cols = ["time_utc", "half", "symbol", "strategy", "direction", "entry", "exit", "reason", "max_fav_r", "net_r", "net_usd", "equity_after"]
        with open(os.path.join(args.out, "best_trades_real.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for tr in best_trades:
                w.writerow(tr)
    print(md)


if __name__ == "__main__":
    main()
