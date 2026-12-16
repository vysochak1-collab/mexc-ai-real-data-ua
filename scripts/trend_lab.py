#!/usr/bin/env python3
"""
Раунд 3 — Контрольний тест на 250 реальних монетах (MEXC 1H + 8h фандинг, UA).
1) Порівнює T1 (72H / 96H / 120H) із жорстким контролем max_same=2 та ATR<=3.2% проти старої версії Раунду 2 (max_same=3, ATR<=3.6%).
2) Перевіряє фільтр боковику BTC (BTC Chop Guard), вимкнення LONDON / NY_OPEN та зв'язку T1 + M2 VWAP на 250 монетах.
3) Порівнює 10 режимів ризику та реінвесту (фіксований, квартальний, тижневий, 4 vs 6 слотів) + перевірку залежності від викидів (без ТОП-1 / ТОП-3 угод).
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


def sliding_max_prev(arr, period: int):
    """O(n) максимум на попередніх period барах [i-period .. i-1] без заглядання у майбутнє."""
    n = len(arr)
    out = [0.0] * n
    dq = deque()
    for i in range(n):
        if i == 0:
            out[0] = arr[0]
            continue
        idx_add = i - 1
        v = arr[idx_add]
        while dq and arr[dq[-1]] <= v:
            dq.pop()
        dq.append(idx_add)
        left = i - period
        while dq and dq[0] < left:
            dq.popleft()
        out[i] = arr[dq[0]]
    return out


def sliding_min_prev(arr, period: int):
    """O(n) мінімум на попередніх period барах [i-period .. i-1] без заглядання у майбутнє."""
    n = len(arr)
    out = [0.0] * n
    dq = deque()
    for i in range(n):
        if i == 0:
            out[0] = arr[0]
            continue
        idx_add = i - 1
        v = arr[idx_add]
        while dq and arr[dq[-1]] >= v:
            dq.pop()
        dq.append(idx_add)
        left = i - period
        while dq and dq[0] < left:
            dq.popleft()
        out[i] = arr[dq[0]]
    return out


def precompute_trend_extra(s):
    """O(n) розрахунок каналів Donchian (72/96/120h), VWAP 48h та волатильності без заглядання у майбутнє."""
    n = s["n"]
    hi, lo, cl, vo = s["high"], s["low"], s["close"], s["vol"]
    atr = s["atr14"]

    don_hi = {p: sliding_max_prev(hi, p) for p in (72, 96, 120)}
    don_lo = {p: sliding_min_prev(lo, p) for p in (72, 96, 120)}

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
            sd = math.sqrt(var + (mc - vw) * (mc - vw))
            vwap_sd48[i] = max(sd, atr[i] * 0.5)
        else:
            vwap_sd48[i] = max(atr[i], cl[i] * 0.005)

    r24 = [0.0] * n
    for i in range(24, n):
        r24[i] = math.log(cl[i] / max(cl[i - 24], 1e-9))

    s["don_hi"] = don_hi
    s["don_lo"] = don_lo
    s["vwap48"] = vwap48
    s["vwap_sd48"] = vwap_sd48
    s["r24"] = r24
    return s


def precompute_btc_chop(btc_s):
    """Каузальний індикатор стану BTC: бик/ведмідь, 3h імпульс та фільтр глухого боковику (Chop)."""
    n = btc_s["n"]
    cl, hi, lo, atr = btc_s["close"], btc_s["high"], btc_s["low"], btc_s["atr14"]
    e50, e200 = btc_s["ema50"], btc_s["ema200"]

    hi24 = sliding_max_prev(hi, 24)
    lo24 = sliding_min_prev(lo, 24)
    bull = [False] * n
    bear = [False] * n
    r3 = [0.0] * n
    r24 = [0.0] * n
    is_chop = [False] * n

    for i in range(n):
        c = cl[i]
        bull[i] = c > e200[i] and c > e50[i]
        bear[i] = c < e200[i] and c < e50[i]
        if i >= 3:
            r3[i] = math.log(c / max(cl[i - 3], 1e-9))
        if i >= 24:
            r24[i] = math.log(c / max(cl[i - 24], 1e-9))
        dist_e50_atr = abs(c - e50[i]) / max(atr[i], c * 0.003)
        rng24_pct = (hi24[i] - lo24[i]) / max(c, 1e-9)
        er72 = 1.0
        if i >= 72:
            net_move = abs(c - cl[i - 72])
            path = 0.0
            for k in range(i - 71, i + 1):
                path += abs(cl[k] - cl[k - 1])
            er72 = net_move / max(path, 1e-9)
        is_chop[i] = (dist_e50_atr < 0.85 and rng24_pct < 0.022) or (er72 < 0.12)

    btc_s["bull"] = bull
    btc_s["bear"] = bear
    btc_s["r3"] = r3
    btc_s["r24"] = r24
    btc_s["is_chop"] = is_chop
    return btc_s


def eval_variant(var_id, s, i, btc_s, b_idx, sess, atr_cap=0.032, btc_chop_guard=False, allowed_sessions=None):
    """Швидка строго каузальна оцінка сигналу на закритій 1H свічці i."""
    if allowed_sessions is not None and sess not in allowed_sessions:
        return None
    if btc_chop_guard and btc_s["is_chop"][b_idx]:
        return None

    c = s["close"][i]
    atr = max(s["atr14"][i], c * 0.004)
    atr_pct = atr / max(c, 1e-9)
    if atr_pct > atr_cap or atr_pct < 0.0035:
        return None

    e50, e200 = s["ema50"][i], s["ema200"][i]
    btc_bull = btc_s["bull"][b_idx]
    btc_bear = btc_s["bear"][b_idx]
    btc_r3 = btc_s["r3"][b_idx]

    if var_id == "M2_VWAP":
        park = s["park"][i]
        if park > 1.65:
            return None
        z_vw = (c - s["vwap48"][i]) / max(s["vwap_sd48"][i], 1e-9)
        if abs(z_vw) < 1.85:
            return None
        o, h, l = s["open"][i], s["high"][i], s["low"][i]
        rng = max(h - l, 1e-9)
        b_lo, b_hi = (o, c) if o < c else (c, o)
        rsi = s["rsi14"][i]
        sl_d = max(c * 0.0115, min(c * 0.026, atr * 1.50))
        if c > e200 and z_vw <= -1.85 and rsi <= 36.0 and (b_lo - l) / rng >= 0.30 and not btc_bear:
            entry = c * 0.9988
            return {
                "direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d,
                "sl_frac": sl_d / entry, "tp_price": entry + sl_d * 2.0, "trail_atr": 0.0,
                "exit_mode": "FIXED", "max_hold": 60, "rank": -z_vw + (b_lo - l) / rng,
            }
        if c < e200 and z_vw >= 1.85 and rsi >= 64.0 and (h - b_hi) / rng >= 0.30 and not btc_bull:
            entry = c * 1.0012
            return {
                "direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d,
                "sl_frac": sl_d / entry, "tp_price": entry - sl_d * 2.0, "trail_atr": 0.0,
                "exit_mode": "FIXED", "max_hold": 60, "rank": z_vw + (h - b_hi) / rng,
            }
        return None

    t1_cfg = {
        "T1_72H":    (72,  2.0, 2.2, 168, 0.032),
        "T1_96H":    (96,  2.0, 2.2, 192, 0.032),
        "T1_120H":   (120, 2.1, 2.4, 240, 0.034),
        "T1_96H_R2": (96,  2.0, 2.2, 192, 0.038),
    }
    if var_id not in t1_cfg:
        return None

    per, sl_m, tr_m, m_hold, sl_cap = t1_cfg[var_id]
    dh = s["don_hi"][per][i]
    dl = s["don_lo"][per][i]

    is_up_brk = c > dh and c > e50 > e200
    is_dn_brk = (not is_up_brk) and (c < dl and c < e50 < e200)
    if not (is_up_brk or is_dn_brk):
        return None

    vz = s["volZ"][i]
    if vz < 1.2:
        return None
    o, h, l = s["open"][i], s["high"][i], s["low"][i]
    body_r = abs(c - o) / max(h - l, 1e-9)
    if body_r < 0.45:
        return None

    rs24 = s["r24"][i] - btc_s["r24"][b_idx]
    sl_d = max(c * 0.0115, min(c * sl_cap, atr * sl_m))

    if is_up_brk and not btc_bear and btc_r3 > -0.012:
        entry = c * 0.9992
        return {
            "direction": "LONG", "entry": entry, "sl_price": entry - sl_d, "sl_dist": sl_d,
            "sl_frac": sl_d / entry, "tp_price": 0.0, "trail_atr": tr_m,
            "exit_mode": "TRAIL", "max_hold": m_hold, "rank": vz + rs24 * 10.0,
        }
    if is_dn_brk and not btc_bull and btc_r3 < 0.012:
        entry = c * 1.0008
        return {
            "direction": "SHORT", "entry": entry, "sl_price": entry + sl_d, "sl_dist": sl_d,
            "sl_frac": sl_d / entry, "tp_price": 0.0, "trail_atr": tr_m,
            "exit_mode": "TRAIL", "max_hold": m_hold, "rank": vz - rs24 * 10.0,
        }
    return None


def quarter_key(dt):
    return f"{dt.year}-Q{(dt.month - 1) // 3 + 1}"


def simulate_control(
    btc_s,
    coin_models,
    var_ids,
    label,
    days=365,
    deposit=1000.0,
    risk_pct=1.75,
    reinvest_mode="FIXED",
    reinvest_share=0.0,
    dd_shield_at=0.0,
    dd_shield_mult=0.70,
    max_slots=4,
    max_same=2,
    daily_cap=4,
    atr_cap=0.032,
    btc_chop_guard=False,
    allowed_sessions=None,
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
    sess_r = {"ASIA": [0, 0.0], "LONDON": [0, 0.0], "NY_OPEN": [0, 0.0], "NY_PM": [0, 0.0]}

    start_bar = max(170, btc_s["n"] - days * 24)
    mid_ts = btc_s["ts"][start_bar + (btc_s["n"] - start_bar) // 2]
    dt0 = datetime.datetime.fromtimestamp(btc_s["ts"][start_bar] / 1000.0, tz=datetime.timezone.utc)
    last_period = iso_week_key(btc_s["ts"][start_bar]) if reinvest_mode == "WEEKLY" else quarter_key(dt0)
    per_start_eq = deposit

    for b_idx in range(start_bar, btc_s["n"]):
        now_ts = btc_s["ts"][b_idx]
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        day_k = dt.strftime("%Y-%m-%d")
        mon_k = dt.strftime("%Y-%m")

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
            elif pos["exit_mode"] == "FIXED":
                hit_tp = (hi >= pos["tp"]) if is_l else (lo <= pos["tp"])
                if hit_tp:
                    exit_px = pos["tp"]; reason = "TP"; is_taker = False
                elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                    exit_px = cl; reason = "Timeout"; is_taker = True
            else:
                if now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                    exit_px = cl; reason = f"Timeout {pos['max_hold']}h"; is_taker = True
                else:
                    fav_r = ((hi - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - lo) / pos["sl_dist"])
                    if fav_r > pos["max_fav_r"]:
                        pos["max_fav_r"] = fav_r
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
                slip_frac = entry_slip + (stop_slip if is_taker else 0.0)
                slip_r = slip_frac / pos["sl_frac"]
                net_r = gross_r + pos["fund_r"] - fee_r - slip_r
                net_usd = pos["risk_usd"] * net_r

                equity = max(10.0, equity + net_usd)
                cum_r += net_r
                tot_cost_r += (fee_r + slip_r)
                tot_fund_r += pos["fund_r"]
                monthly_r[mon_k] = monthly_r.get(mon_k, 0.0) + net_r
                sr = sess_r.get(pos["entry_sess"])
                if sr is not None:
                    sr[0] += 1
                    sr[1] += net_r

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
                    "session": pos["entry_sess"],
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
                sess = detect_session(now_ts)
                if allowed_sessions is None or sess in allowed_sessions:
                    cands = []
                    for cm in coin_models:
                        sym = cm["symbol"]
                        if is_excluded_tradfi(sym) or sym in open_pos or cooldown.get(sym, 0) > now_ts:
                            continue
                        ci = cm["s"]["ts_to_idx"].get(now_ts)
                        if ci is None or ci < 170:
                            continue
                        for vid in var_ids:
                            sig = eval_variant(
                                vid, cm["s"], ci, btc_s, b_idx, sess,
                                atr_cap=atr_cap, btc_chop_guard=btc_chop_guard,
                                allowed_sessions=allowed_sessions,
                            )
                            if sig:
                                cands.append((cm, vid, sig))
                                break

                    if cands:
                        cands.sort(key=lambda x: x[2]["rank"], reverse=True)
                        l_cnt = sum(1 for p in open_pos.values() if p["direction"] == "LONG")
                        s_cnt = sum(1 for p in open_pos.values() if p["direction"] == "SHORT")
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
                                "cm": cm, "var_id": vid, "direction": d, "entry_sess": sess,
                                "entry": sig["entry"], "active_sl": sig["sl_price"],
                                "sl_dist": sig["sl_dist"], "sl_frac": sig["sl_frac"],
                                "tp": sig["tp_price"], "trail_atr": sig["trail_atr"],
                                "exit_mode": sig["exit_mode"], "max_hold": sig["max_hold"],
                                "risk_usd": base_dep * (risk_pct / 100.0) * sh_mult,
                                "filled": False, "filled_ts": 0, "trailed": False,
                                "max_fav_r": 0.0, "fund_r": 0.0,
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
        "без_топ1_r": round(no_top1_r, 1),
        "без_топ3_r": round(no_top3_r, 1),
        "макс_угода_r": round(top1_r, 1),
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
        "сесії": {k: {"угод": v[0], "net_r": round(v[1], 1)} for k, v in sess_r.items()},
    }
    if return_trades:
        out["trades"] = closed_trades
    return out


CONTROL_VARIANTS = [
    ("C01_72H_STRICT",   ["T1_72H"],             "T1 72H • Суворий (max_same=2, ATR<=3.2%)",               2, 0.032, False, None),
    ("C02_96H_STRICT",   ["T1_96H"],             "T1 96H • Суворий (max_same=2, ATR<=3.2%)",               2, 0.032, False, None),
    ("C03_120H_STRICT",  ["T1_120H"],            "T1 120H • Суворий (max_same=2, трейл 2.4 ATR)",          2, 0.032, False, None),
    ("C04_72H_CHOP",     ["T1_72H"],             "T1 72H + Фільтр боковику BTC (max_same=2)",              2, 0.032, True,  None),
    ("C05_96H_CHOP",     ["T1_96H"],             "T1 96H + Фільтр боковику BTC (max_same=2)",              2, 0.032, True,  None),
    ("C06_72H_NOLON",    ["T1_72H"],             "T1 72H • Без LONDON (max_same=2)",                       2, 0.032, False, {"ASIA", "NY_OPEN", "NY_PM"}),
    ("C07_96H_NOLON",    ["T1_96H"],             "T1 96H • Без LONDON (max_same=2)",                       2, 0.032, False, {"ASIA", "NY_OPEN", "NY_PM"}),
    ("C08_72H_ASIANY",   ["T1_72H"],             "T1 72H • Лише ASIA + NY_PM (max_same=2)",                2, 0.032, False, {"ASIA", "NY_PM"}),
    ("C09_96H_ASIANY",   ["T1_96H"],             "T1 96H • Лише ASIA + NY_PM (max_same=2)",                2, 0.032, False, {"ASIA", "NY_PM"}),
    ("C10_72H_M2",       ["T1_72H", "M2_VWAP"],  "Портфель T1 72H + M2 VWAP (max_same=2)",                 2, 0.032, False, None),
    ("C11_96H_M2",       ["T1_96H", "M2_VWAP"],  "Портфель T1 96H + M2 VWAP (max_same=2)",                 2, 0.032, False, None),
    ("C12_96H_R2_OLD",   ["T1_96H_R2"],          "Контроль Раунд 2: T1 96H (max_same=3, ATR<=3.6%)",       3, 0.036, False, None),
]


def run_trend_lab(btc_s, coin_models, days=365, deposit=1000.0, risk_pct=1.75):
    if "is_chop" not in btc_s:
        precompute_btc_chop(btc_s)
    for cm in coin_models:
        if "don_hi" not in cm["s"]:
            precompute_trend_extra(cm["s"])

    strat_rows = []
    cfg_by_key = {}
    for key, vids, lbl, m_same, a_cap, b_chop, allow_s in CONTROL_VARIANTS:
        res = simulate_control(
            btc_s, coin_models, vids, lbl,
            days=days, deposit=deposit, risk_pct=risk_pct,
            reinvest_mode="FIXED", reinvest_share=0.0,
            max_slots=4, max_same=m_same, daily_cap=4,
            atr_cap=a_cap, btc_chop_guard=b_chop, allowed_sessions=allow_s,
            sleep_guard=True,
        )
        res["key"] = key
        strat_rows.append(res)
        cfg_by_key[key] = (vids, m_same, a_cap, b_chop, allow_s)

    strat_rows.sort(key=lambda x: (x["стабільна_h1_h2"], x["roi_dd"], x["net_r"]), reverse=True)
    winner = strat_rows[0]
    w_vids, w_msame, w_acap, w_bchop, w_asess = cfg_by_key[winner["key"]]

    risk_presets = [
        ("1. Спокійний Фікс (1.0% • 4 слоти • max_same=2)",                 1.00, "FIXED",     0.00, 0.00, 1.00, 4, 2, 4),
        ("2. Комфортний Фікс (1.25% • 4 слоти • max_same=2)",               1.25, "FIXED",     0.00, 0.00, 1.00, 4, 2, 4),
        ("3. Оптимальний Фікс (1.50% • 4 слоти • max_same=2)",              1.50, "FIXED",     0.00, 0.00, 1.00, 4, 2, 4),
        ("4. Динамічний Фікс (1.75% • 4 слоти • max_same=2)",               1.75, "FIXED",     0.00, 0.00, 1.00, 4, 2, 4),
        ("5. Фікс 2.0% + DD-щит (2.0% • 4 слоти • 0.7x@22%)",               2.00, "FIXED",     0.00, 0.22, 0.70, 4, 2, 4),
        ("6. Квартальний реінвест 25% (1.50% • 4 слоти • max_same=2)",      1.50, "QUARTERLY", 0.25, 0.00, 1.00, 4, 2, 4),
        ("7. Квартальний реінвест 50% (1.75% • 4 слоти • 0.7x@22%)",        1.75, "QUARTERLY", 0.50, 0.22, 0.70, 4, 2, 4),
        ("8. Тижневий реінвест 25% (1.75% • 4 слоти • 0.7x@22%)",           1.75, "WEEKLY",    0.25, 0.22, 0.70, 4, 2, 4),
        ("9. Широкий пул 6 слотів Фікс (1.50% • max_same=2 • 6/день)",      1.50, "FIXED",     0.00, 0.00, 1.00, 6, 2, 6),
        ("10. Широкий пул 6 слотів Квартал 50% (1.50% • max_same=3)",       1.50, "QUARTERLY", 0.50, 0.22, 0.70, 6, 3, 6),
    ]

    risk_rows = []
    best_trades = []
    for idx_p, (p_lbl, rp, r_m, r_s, da, dm, msl, msm, dcp) in enumerate(risk_presets):
        need_tr = (idx_p == 2)
        res = simulate_control(
            btc_s, coin_models, w_vids, p_lbl,
            days=days, deposit=deposit, risk_pct=rp,
            reinvest_mode=r_m, reinvest_share=r_s,
            dd_shield_at=da, dd_shield_mult=dm,
            max_slots=msl, max_same=msm, daily_cap=dcp,
            atr_cap=w_acap, btc_chop_guard=w_bchop, allowed_sessions=w_asess,
            sleep_guard=True, return_trades=need_tr,
        )
        if need_tr:
            best_trades = res.pop("trades", [])
        risk_rows.append(res)

    return strat_rows, risk_rows, winner, best_trades


def format_trend_lab_md(strat_rows, risk_rows, winner, meta):
    lines = [
        f"# Раунд 3 — Контрольний тест на {meta['активних_монет']} реальних монетах ({meta['біржа']}, {meta['днів']} днів)",
        "",
        f"- **Активних монет із реальними свічками:** `{meta['активних_монет']} / {meta['запитано_монет']}` | **Усього 1H свічок:** `{meta['усього_свічок']:,}`",
        f"- **Джерела котирувань:** `{meta.get('джерела', {})}`",
        "- **Умови:** MEXC `0% Maker / 0.02% Taker`, прослизання `0.02% / 0.05%`, реальний `8h` фандинг, нічний сон `00:00–08:00 EET`, фіксований ризик `1.75%` у Таблиці 1 для чистого порівняння.",
        "",
        "## 1. Порівняння 12 контрольних варіантів на 250 монетах (фіксований ризик `1.75%`, `4` слоти)",
        "",
        "| Варіант стратегії | Угод | WR% | Реал. R:R | PF | Net R | Без ТОП-1 / ТОП-3 | H1 / H2 | LONG / SHORT | Міс.+ | Фінал $ | Макс. DD | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in strat_rows:
        st = "✅" if r["стабільна_h1_h2"] else "⚠️"
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | {r['winrate_pct']:.1f}% | `1:{r['real_rr']:.2f}` | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | `{r['без_топ1_r']:+.1f} / {r['без_топ3_r']:+.1f}` | {st} `{r['h1_r']:+.1f} / {r['h2_r']:+.1f}` | "
            f"`{r['long_r']:+.1f} / {r['short_r']:+.1f}` | {r['зелених_міс']} | **${r['фінал_usd']:,.2f}** | `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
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

    if winner.get("сесії"):
        lines += [
            "",
            f"## 3. Сесії та помісячний результат переможця (`{winner['key']}`, макс. угода `{winner['макс_угода_r']:+.1f}R`)",
            "",
            "| Сесія | Угод | Net R |",
            "| :--- | :---: | :---: |",
        ]
        for sk, sv in winner["сесії"].items():
            lines.append(f"| `{sk}` | {sv['угод']} | `{sv['net_r']:+.1f}R` |")

    if winner.get("місяці"):
        lines += [
            "",
            "| Місяць | Net R |",
            "| :--- | :---: |",
        ]
        for mk, mv in winner["місяці"].items():
            em = "🟢" if mv > 0 else "🔴"
            lines.append(f"| `{mk}` | {em} `{mv:+.2f}R` |")

    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Раунд 3: Контрольний тест на 250 реальних монетах (UA)")
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--limit", type=int, default=250)
    parser.add_argument("--exchange", type=str, default="MEXC")
    parser.add_argument("--deposit", type=float, default=1000.0)
    parser.add_argument("--risk", type=float, default=1.75)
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
    if len(btc_ds.get("bars", [])) < 200:
        print("ПОМИЛКА: недостатньо реальних свічок для BTCUSDT.")
        sys.exit(1)

    btc_s = precompute_series(btc_ds["bars"], btc_ds.get("funding", []))
    coin_models = []
    sources = {btc_ds["source"]: 1}
    total_bars = btc_s["n"]
    for sym in coins:
        ds = get_ds(sym)
        if len(ds.get("bars", [])) < 200:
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
        cols = ["time_utc", "half", "symbol", "strategy", "session", "direction", "entry", "exit", "reason", "max_fav_r", "net_r", "net_usd", "equity_after"]
        with open(os.path.join(args.out, "best_trades_real.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for tr in best_trades:
                w.writerow(tr)
    print(md)


if __name__ == "__main__":
    main()
