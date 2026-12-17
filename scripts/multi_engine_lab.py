#!/usr/bin/env python3
"""
Раунд 8 (v27.9) — Всепогодний 4-Двигунний Портфель + Боковик «Від краю до краю» (3 роки, 250 монет, UA).

Усі 4 некорельовані двигуни перевіряються ОКРЕМО і РАЗОМ на ПОВНИХ 1-3 роках реальних 1H свічок,
із повною пагінацією реального 8h фандингу, блоком усіх акцій/сировини та ковзним фільтром ліквідності >= $2M/24h:

  1) S1_SHORT          — Перевірений ведмежий / корекційний двигун (S1_4H_SQUEEZE SHORT + Піраміда +0.5R, 2 слоти).
  2) B1_BULL_TOP20     — Бичий трендовий LONG лише по ТОП-20 лідерах (активний ТІЛЬКИ коли BTC > EMA50_1D & EMA20_1D > EMA50_1D,
                         4H пробій 24-барного Donchian, широкий трейл 3.2 ATR + Піраміда +0.5R). У ведмежому ринку спить.
  3) B2_FLUSH_24H      — Капітуляційний відскок LONG по ТОП-25 ліквідних монетах (сильний злив + викупна тінь + VolZ >= 2.0,
                         жорсткий стоп 2.6 ATR, вихід рівно через 24h або трейл від +2R).
  4) БОКОВИК «ВІД КРАЮ ДО КРАЮ І НАВПАКИ» (4 варіанти на A/B-тесті):
       * R1_BOX_SWEEP      — Закол межі 72H горизонтального коридору з поверненням усередину (45% TP1 на середині + БУ, 55% TP2 на протилежному краї)
       * R2_BOX_TOUCH      — Прямий відскок від нижніх/верхніх 12% коридору (RSI + свічка розвороту -> середина + протилежний край)
       * R3_BOX_FULL_TP    — Закол межі з 100% фіксацією на протилежному краї (перевід SL у БУ на середині боковика)
       * R4_BOX_TOP50      — Закол межі R1_BOX_SWEEP виключно на ліквідних ТОП-50 крипто-парах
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
from trend_lab import sliding_max_prev, sliding_min_prev

TOP20_BULL_LEADERS = {
    "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT",
    "AVAXUSDT", "LINKUSDT", "SUIUSDT", "TONUSDT", "LTCUSDT", "BCHUSDT",
    "DOTUSDT", "AAVEUSDT", "UNIUSDT", "NEARUSDT", "APTUSDT", "HYPEUSDT",
    "TAOUSDT", "PEPEUSDT",
}

TOP25_FLUSH_LEADERS = TOP20_BULL_LEADERS | {
    "SHIBUSDT", "ARBUSDT", "OPUSDT", "INJUSDT", "RENDERUSDT", "FETUSDT",
    "WIFUSDT", "TRXUSDT", "XLMUSDT", "HBARUSDT",
}

TOP50_LIQUID_RANGE = TOP25_FLUSH_LEADERS | {
    "SEIUSDT", "TIAUSDT", "ENAUSDT", "ONDOUSDT", "PENDLEUSDT", "JUPUSDT",
    "WLDUSDT", "FILUSDT", "ATOMUSDT", "ETCUSDT", "ICPUSDT", "ALGOUSDT",
    "VETUSDT", "CRVUSDT", "LDOUSDT", "STXUSDT", "IMXUSDT", "GRTUSDT",
    "SANDUSDT", "GALAUSDT", "APEUSDT", "ZECUSDT", "DASHUSDT", "XMRUSDT",
    "BONKUSDT", "FLOKIUSDT",
}


def precompute_btc_daily_bull(btc_s):
    """
    Строго каузальна агрегація 1H свічок BTC у денні (1D) бари для бичого фільтра B1_BULL_TOP20:
    повертає булевий масив btc_daily_bull[i] = True лише коли остання ЗАКРИТА 1D свічка BTC
    знаходиться вище EMA50_1D і EMA20_1D > EMA50_1D (без жодного заглядання вперед).
    """
    n = btc_s["n"]
    ts = btc_s["ts"]
    cl = btc_s["close"]
    daily_bull = [False] * n
    daily_close_arr = [0.0] * n
    ema20_d = 0.0
    ema50_d = 0.0
    k20 = 2.0 / 21.0
    k50 = 2.0 / 51.0
    day_cnt = 0
    cur_day = None
    last_day_c = 0.0
    cur_bull = False

    for i in range(n):
        d_key = ts[i] // 86_400_000
        if cur_day is not None and d_key != cur_day:
            # Закрилася попередня 1D свічка -> оновлюємо денні EMA20/EMA50
            day_cnt += 1
            if day_cnt == 1:
                ema20_d = last_day_c
                ema50_d = last_day_c
            else:
                ema20_d = last_day_c * k20 + ema20_d * (1.0 - k20)
                ema50_d = last_day_c * k50 + ema50_d * (1.0 - k50)
            cur_bull = (day_cnt >= 35) and (last_day_c > ema50_d) and (ema20_d > ema50_d)
        cur_day = d_key
        last_day_c = cl[i]
        # Дозволяємо вхід лише якщо поточна 1H ціна BTC також тримається вище денної EMA50
        daily_bull[i] = cur_bull and (ema50_d > 0.0) and (cl[i] > ema50_d)
        daily_close_arr[i] = ema50_d

    btc_s["daily_bull"] = daily_bull
    btc_s["btc_ema50_1d"] = daily_close_arr


def precompute_multi_features(s):
    """
    Швидкий O(N) попередній розрахунок фіч для B1 (4H Donchian 24), B2 (Flush 24h/72h)
    та R1–R4 (72H горизонтальний боковик: box_hi, box_lo, er72, дотики до верхньої/нижньої межі).
    """
    if "don_hi96" not in s:
        precompute_coin_features(s)
    if "box_hi72" in s:
        return

    n = s["n"]
    ts = s["ts"]
    op = s["open"]
    hi = s["high"]
    lo = s["low"]
    cl = s["close"]
    vo = s["vol"]

    # 1) 72H горизонтальний коридор (строго на ПОПЕРЕДНІХ [i-72 .. i-1] барах, без бару i!)
    box_hi72 = sliding_max_prev(hi, 72)
    box_lo72 = sliding_min_prev(lo, 72)

    # 2) Ефективність шляху ER_72h (O(N) через префіксну суму |close[i]-close[i-1]|)
    abs_step = [0.0] * n
    for i in range(1, n):
        abs_step[i] = abs_step[i - 1] + abs(cl[i] - cl[i - 1])
    er72 = [0.5] * n
    for i in range(72, n):
        net = abs(cl[i] - cl[i - 72])
        path = max(abs_step[i] - abs_step[i - 72], 1e-9)
        er72[i] = net / path

    # 3) 4H 24-барний (4-денний) Donchian High та 4H VolZ для B1_BULL_TOP20
    h4_close = [0.0] * n
    h4_open = [0.0] * n
    h4_high = [0.0] * n
    h4_low = [0.0] * n
    h4_don_hi24 = [0.0] * n
    h4_b1_volz = [0.0] * n
    h4_is_new_close = [False] * n

    h4_hi_hist = []
    h4_vol_hist = []
    cur_bucket = None
    bo = bh = bl = bc = bv = 0.0
    for i in range(n):
        bkt = ts[i] // 14_400_000
        if cur_bucket is not None and bkt != cur_bucket:
            prev_hi24 = max(h4_hi_hist[-24:]) if len(h4_hi_hist) >= 12 else bh
            if len(h4_vol_hist) >= 10:
                vw = h4_vol_hist[-20:]
                mv = max(sum(vw) / len(vw), 1e-6)
                sv = max(math.sqrt(sum((x - mv) ** 2 for x in vw) / len(vw)), mv * 0.10)
                vz4_bar = max(-3.0, min(5.0, (bv - mv) / sv))
            else:
                vz4_bar = 0.0
            h4_is_new_close[i - 1] = True
            h4_open[i - 1] = bo
            h4_high[i - 1] = bh
            h4_low[i - 1] = bl
            h4_close[i - 1] = bc
            h4_don_hi24[i - 1] = prev_hi24
            h4_b1_volz[i - 1] = vz4_bar
            h4_hi_hist.append(bh)
            h4_vol_hist.append(bv)
            cur_bucket = bkt
            bo, bh, bl, bc, bv = op[i], hi[i], lo[i], cl[i], vo[i]
        else:
            if cur_bucket is None:
                cur_bucket = bkt
                bo, bh, bl, bc, bv = op[i], hi[i], lo[i], cl[i], vo[i]
            else:
                if hi[i] > bh: bh = hi[i]
                if lo[i] < bl: bl = lo[i]
                bc = cl[i]
                bv += vo[i]

    s["box_hi72"] = box_hi72
    s["box_lo72"] = box_lo72
    s["er72"] = er72
    s["h4_b1_close_flag"] = h4_is_new_close
    s["h4_b1_open"] = h4_open
    s["h4_b1_high"] = h4_high
    s["h4_b1_low"] = h4_low
    s["h4_b1_close"] = h4_close
    s["h4_b1_don_hi24"] = h4_don_hi24
    s["h4_b1_volz"] = h4_b1_volz


def eval_b1_bull_top20(sym, s, i, btc_s, b_idx):
    """Двигун B1: Бичий тренд LONG лише по ТОП-20 лідерах коли BTC у денному бичому тренді."""
    if sym not in TOP20_BULL_LEADERS:
        return None
    if not btc_s["daily_bull"][b_idx]:
        return None
    if not s["h4_b1_close_flag"][i]:
        return None
    c = s["close"][i]
    atr = max(s["atr14"][i], c * 0.004)
    atr_pct = atr / max(c, 1e-9)
    if atr_pct > 0.036 or atr_pct < 0.003:
        return None
    c4 = s["h4_b1_close"][i]
    o4 = s["h4_b1_open"][i]
    h4 = s["h4_b1_high"][i]
    l4 = s["h4_b1_low"][i]
    don24 = s["h4_b1_don_hi24"][i]
    e50_4h = s["h4_ema50"][i]
    a14_4h = max(s["h4_atr14"][i], c * 0.008)
    vz4 = s["h4_b1_volz"][i]

    rng4 = max(h4 - l4, 1e-9)
    br4 = abs(c4 - o4) / rng4
    if not (c4 > o4 and c4 > don24 and c4 > e50_4h and br4 >= 0.45 and vz4 >= 0.9):
        return None

    sl_dist = max(c * 0.016, min(c * 0.045, a14_4h * 1.85))
    entry = c * 0.9994
    return {
        "engine": "B1_BULL_TOP20",
        "direction": "LONG",
        "entry": entry,
        "is_market": True,
        "sl_price": entry - sl_dist,
        "sl_dist": sl_dist,
        "sl_frac": sl_dist / entry,
        "exit_style": "TRAIL",
        "trail_atr": 3.2,
        "max_hold": 360,
        "pyramid": True,
        "rank": 10.0 + vz4 + br4,
    }


def eval_b2_flush_24h(sym, s, i, btc_s, b_idx):
    """Двигун B2: Капітуляційний відскок LONG по ТОП-25 ліквідних монетах, вихід через 24h."""
    if sym not in TOP25_FLUSH_LEADERS or i < 75:
        return None
    c = s["close"][i]
    o = s["open"][i]
    h = s["high"][i]
    l = s["low"][i]
    atr = max(s["atr14"][i], c * 0.004)
    c72 = s["close"][i - 72]
    c24 = s["close"][i - 24]
    drop72 = (c - c72) / max(c72, 1e-9)
    drop24 = (c - c24) / max(c24, 1e-9)
    if not (drop72 <= -0.18 or drop24 <= -0.11):
        return None

    rng = max(h - l, 1e-9)
    wick_low = (min(o, c) - l) / rng
    close_pos = (c - l) / rng
    vz = s["volZ"][i]
    bar_drop_atr = (s["high"][i] - l) / atr
    if not (vz >= 1.8 and bar_drop_atr >= 2.0 and (wick_low >= 0.25 or close_pos >= 0.35)):
        return None

    sl_dist = max(c * 0.045, min(c * 0.085, atr * 2.6))
    entry = c
    return {
        "engine": "B2_FLUSH_24H",
        "direction": "LONG",
        "entry": entry,
        "is_market": True,
        "sl_price": entry - sl_dist,
        "sl_dist": sl_dist,
        "sl_frac": sl_dist / entry,
        "exit_style": "FLUSH_24H",
        "trail_atr": 1.6,
        "max_hold": 24,
        "pyramid": False,
        "rank": 20.0 + abs(drop24) * 50.0 + vz,
    }


def check_box_touches(s, i, box_hi, box_lo):
    """Перевіряє, що коридор справді відпрацьовувався: >=2 дотики до верхньої і >=2 до нижньої зони (15%)."""
    w = box_hi - box_lo
    hi_zone = box_hi - 0.16 * w
    lo_zone = box_lo + 0.16 * w
    hi_arr = s["high"]
    lo_arr = s["low"]
    top_t = 0
    bot_t = 0
    last_top = -10
    last_bot = -10
    for k in range(i - 72, i):
        if hi_arr[k] >= hi_zone and (k - last_top) >= 4:
            top_t += 1
            last_top = k
        if lo_arr[k] <= lo_zone and (k - last_bot) >= 4:
            bot_t += 1
            last_bot = k
    return top_t >= 2 and bot_t >= 2


def eval_sideways_box(variant, sym, s, i, btc_s, b_idx, cur_reg):
    """
    Двигун R: Боковик «від одного краю до іншого і навпаки» (строго каузально, без заглядання вперед).
    Варіанти:
      - R1_BOX_SWEEP:   Закол краю 72H боковика -> повернення всередину (TP1 45% середина + БУ, TP2 55% протилежний край)
      - R2_BOX_TOUCH:   Прямий відскок від крайніх 12% коридору (TP1 45% середина + БУ, TP2 55% протилежний край)
      - R3_BOX_FULL_TP: Закол краю -> 100% TP на протилежному краї (перевід SL у БУ на середині коридору)
      - R4_BOX_TOP50:   R1_BOX_SWEEP виключно на ліквідних ТОП-50 монетах
    """
    if i < 80:
        return None
    if variant == "R4_BOX_TOP50" and sym not in TOP50_LIQUID_RANGE:
        return None
    if cur_reg == "STORM_PANIC":
        return None
    if abs(btc_s["r3"][b_idx]) >= 0.018:
        return None

    c = s["close"][i]
    o = s["open"][i]
    h = s["high"][i]
    l = s["low"][i]
    atr = max(s["atr14"][i], c * 0.004)
    atr_pct = atr / max(c, 1e-9)
    if atr_pct > 0.028 or atr_pct < 0.0035:
        return None

    box_hi = s["box_hi72"][i]
    box_lo = s["box_lo72"][i]
    if box_hi <= box_lo:
        return None
    width = box_hi - box_lo
    mid = 0.5 * (box_hi + box_lo)
    box_w_pct = width / max(mid, 1e-9)
    if not (0.035 <= box_w_pct <= 0.145):
        return None

    # Підтвердження реального горизонтального боковика (низький ER + плоска EMA50 + дотики обох країв)
    if s["er72"][i] > 0.21:
        return None
    if abs(s["ema50"][i] - s["ema50"][i - 24]) > atr * 0.50:
        return None

    rng = max(h - l, 1e-9)
    rsi = s["rsi14"][i]
    vz = s["volZ"][i]
    direction = None
    sl_px = 0.0

    if variant in ("R1_BOX_SWEEP", "R3_BOX_FULL_TP", "R4_BOX_TOP50"):
        # Закол нижньої межі (Sweep Low) і закриття назад усередину боковика -> LONG до верхнього краю
        if l < box_lo and c > box_lo + 0.04 * width and c < mid - 0.10 * width and rsi <= 46.0:
            low_wick = (min(o, c) - l) / rng
            if low_wick >= 0.30 or c > o:
                if check_box_touches(s, i, box_hi, box_lo):
                    direction = "LONG"
                    sl_px = l - atr * 0.45
        # Закол верхньої межі (Sweep High) і закриття назад усередину боковика -> SHORT до нижнього краю
        elif h > box_hi and c < box_hi - 0.04 * width and c > mid + 0.10 * width and rsi >= 54.0:
            up_wick = (h - max(o, c)) / rng
            if up_wick >= 0.30 or c < o:
                if check_box_touches(s, i, box_hi, box_lo):
                    direction = "SHORT"
                    sl_px = h + atr * 0.45

    elif variant == "R2_BOX_TOUCH":
        # Прямий дотик до нижніх 12% коридору з розворотною свічкою -> LONG до верхнього краю
        if l <= box_lo + 0.12 * width and c > box_lo and c < mid - 0.12 * width and rsi <= 38.0 and vz >= 0.6:
            low_wick = (min(o, c) - l) / rng
            if c > o or low_wick >= 0.40:
                if check_box_touches(s, i, box_hi, box_lo):
                    direction = "LONG"
                    sl_px = min(l, box_lo) - atr * 0.65
        # Прямий дотик до верхніх 12% коридору з розворотною свічкою -> SHORT до нижнього краю
        elif h >= box_hi - 0.12 * width and c < box_hi and c > mid + 0.12 * width and rsi >= 62.0 and vz >= 0.6:
            up_wick = (h - max(o, c)) / rng
            if c < o or up_wick >= 0.40:
                if check_box_touches(s, i, box_hi, box_lo):
                    direction = "SHORT"
                    sl_px = max(h, box_hi) + atr * 0.65

    if direction is None:
        return None

    is_l = direction == "LONG"
    entry = c * (0.9994 if is_l else 1.0006)
    sl_dist = abs(entry - sl_px)
    sl_dist = max(entry * 0.0115, min(entry * 0.0320, sl_dist))
    sl_px = (entry - sl_dist) if is_l else (entry + sl_dist)

    # Протилежний край боковика з невеликим фронтраном 10% ширини
    tp_edge = (box_hi - 0.10 * width) if is_l else (box_lo + 0.10 * width)
    rr_edge = (abs(tp_edge - entry) / sl_dist) if sl_dist > 0 else 0.0
    if rr_edge < 1.60:
        return None

    return {
        "engine": variant,
        "direction": direction,
        "entry": entry,
        "is_market": False,
        "sl_price": sl_px,
        "sl_dist": sl_dist,
        "sl_frac": sl_dist / entry,
        "tp1_price": mid,
        "tp1_close_frac": 0.0 if variant == "R3_BOX_FULL_TP" else 0.45,
        "tp_final": tp_edge,
        "exit_style": "BOX_PINGPONG",
        "trail_atr": 0.0,
        "max_hold": 72,
        "pyramid": False,
        "rank": 15.0 + rr_edge + (0.21 - s["er72"][i]) * 10.0,
    }


def simulate_portfolio(
    btc_s,
    coin_models,
    cfg,
    days=1095,
    deposit=1000.0,
    risk_pct=1.50,
    reinvest_mode="MONTHLY_CLEAN",
    min_vol24_usd=2_000_000.0,
    sleep_guard=True,
    maker_fee=0.0,
    taker_fee=0.0002,
    entry_slip=0.0002,
    mkt_slip=0.0005,
    stop_slip=0.0005,
    return_trades=False,
):
    key = cfg["key"]
    label = cfg["label"]
    engines = cfg["engines"]            # list of engine names
    max_total_slots = cfg.get("max_slots", 4)
    max_per_engine = cfg.get("max_per_engine", 2)
    daily_cap = cfg.get("daily_cap", 5)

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
    monthly_eq = {}
    by_engine = {}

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
        elif reinvest_mode == "MONTHLY_CLEAN" and mon_k != last_month:
            base_dep = equity
            last_month = mon_k

        is_fund_h = (dt.hour % 8) == 0

        # 1. Супровід відкритих позицій усіх 4 двигунів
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
                            del open_pos[sym]
                        continue

            if is_fund_h and now_ts > pos["filled_ts"]:
                fb = s["fund"][ci] / 10000.0
                signed_f = -fb if is_l else fb
                pos["fund_r"] += (signed_f / pos["sl_frac"]) * (pos["rem_w"] + pos["add_w"])

            exit_px = 0.0
            reason = ""
            is_taker_exit = True
            style = pos["exit_style"]

            hit_sl = (lo <= pos["active_sl"]) if is_l else (hi >= pos["active_sl"])

            if style == "BOX_PINGPONG":
                # Боковик «від краю до краю»:
                # 1) Спершу перевіряємо SL (консервативно при збігу в одному барі)
                if hit_sl:
                    exit_px = pos["active_sl"]
                    reason = "Box БУ" if pos["moved_be"] else "Box SL"
                    is_taker_exit = True
                else:
                    # 2) Перевірка середини боковика (TP1 + перевід SL в БУ)
                    if not pos["moved_be"]:
                        hit_mid = (hi >= pos["tp1_px"]) if is_l else (lo <= pos["tp1_px"])
                        if hit_mid:
                            pos["moved_be"] = True
                            pos["active_sl"] = pos["entry"] * (1.0005 if is_l else 0.9995)
                            if pos["tp1_frac"] > 0.0:
                                g1 = ((pos["tp1_px"] - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - pos["tp1_px"]) / pos["sl_dist"])
                                pos["realized_r"] += pos["tp1_frac"] * g1
                                pos["rem_w"] -= pos["tp1_frac"]
                    # 3) Перевірка протилежного краю боковика (фінальний TP2)
                    hit_tp = (hi >= pos["tp_final"]) if is_l else (lo <= pos["tp_final"])
                    if hit_tp:
                        exit_px = pos["tp_final"]
                        reason = "Box Край TP"
                        is_taker_exit = False
                    elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                        exit_px = cl
                        reason = f"Box Timeout {pos['max_hold']}h"
                        is_taker_exit = True

            elif style == "FLUSH_24H":
                if hit_sl:
                    exit_px = pos["active_sl"]
                    reason = "Flush SL"
                    is_taker_exit = True
                elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                    exit_px = cl
                    reason = "Flush 24h Exit"
                    is_taker_exit = True
                else:
                    cur_r = ((cl - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - cl) / pos["sl_dist"])
                    if cur_r >= 2.0:
                        tr_l = cl - atr_c * pos["trail_atr"]
                        if tr_l > pos["active_sl"] and tr_l < cl:
                            pos["active_sl"] = tr_l
                            pos["trailed"] = True

            else:  # TRAIL (S1_SHORT або B1_BULL_TOP20)
                if hit_sl:
                    exit_px = pos["active_sl"]
                    reason = "Трейл+Пір" if (pos["trailed"] and pos["add_w"] > 0) else ("Трейл" if pos["trailed"] else "SL")
                    is_taker_exit = not pos["trailed"]
                elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                    exit_px = cl
                    reason = f"Timeout {pos['max_hold']}h"
                    is_taker_exit = True
                else:
                    tr_lvl = (cl - atr_c * pos["trail_atr"]) if is_l else (cl + atr_c * pos["trail_atr"])
                    if is_l and tr_lvl > pos["active_sl"] and tr_lvl < cl:
                        pos["active_sl"] = tr_lvl
                        pos["trailed"] = True
                    elif (not is_l) and tr_lvl < pos["active_sl"] and tr_lvl > cl:
                        pos["active_sl"] = tr_lvl
                        pos["trailed"] = True

                    if pos["pyramid"] and pos["add_w"] == 0.0:
                        cur_r = ((cl - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - cl) / pos["sl_dist"])
                        in_be = (pos["active_sl"] >= pos["entry"]) if is_l else (pos["active_sl"] <= pos["entry"])
                        if cur_r >= 1.80 and in_be:
                            pos["add_w"] = 0.50
                            pos["add_entry"] = cl * (1.0002 if is_l else 0.9998)

            if exit_px > 0.0:
                g_rem = ((exit_px - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - exit_px) / pos["sl_dist"])
                gross_r = pos["realized_r"] + pos["rem_w"] * g_rem
                if pos["add_w"] > 0.0:
                    ga = ((exit_px - pos["add_entry"]) / pos["sl_dist"]) if is_l else ((pos["add_entry"] - exit_px) / pos["sl_dist"])
                    gross_r += pos["add_w"] * ga

                in_fee = taker_fee if pos["is_market"] else maker_fee
                out_fee = taker_fee if is_taker_exit else maker_fee
                in_sl = mkt_slip if pos["is_market"] else entry_slip
                out_sl = stop_slip if is_taker_exit else 0.0
                fee_w = (in_fee + out_fee) * 1.0 + (taker_fee + out_fee) * pos["add_w"]
                slip_w = (in_sl + out_sl) * 1.0 + (mkt_slip + out_sl) * pos["add_w"]
                cost_r = (fee_w + slip_w) / pos["sl_frac"]

                net_r = gross_r + pos["fund_r"] - cost_r
                net_usd = pos["risk_usd"] * net_r

                equity = max(10.0, equity + net_usd)
                cum_r += net_r
                tot_fund_r += pos["fund_r"]
                tot_cost_r += cost_r
                monthly_r[mon_k] = monthly_r.get(mon_k, 0.0) + net_r
                monthly_eq[mon_k] = round(equity, 2)

                em = by_engine.setdefault(pos["engine"], [0, 0, 0.0, 0.0, 0.0])
                em[0] += 1
                if net_r > 0:
                    em[1] += 1; em[2] += net_r
                else:
                    em[3] += abs(net_r)
                em[4] += net_r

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
                    "engine": pos["engine"],
                    "direction": pos["direction"],
                    "entry": round(pos["entry"], 6),
                    "exit": round(exit_px, 6),
                    "pyramided": 1 if pos["add_w"] > 0 else 0,
                    "fund_r": round(pos["fund_r"], 4),
                    "cost_r": round(-cost_r, 4),
                    "reason": reason,
                    "net_r": round(net_r, 4),
                    "net_usd": round(net_usd, 2),
                    "equity_after": round(equity, 2),
                })
                del open_pos[sym]
                cooldown[sym] = now_ts + (12 if style == "FLUSH_24H" else 8) * 3_600_000

        # 2. Пошук нових входів по активних двигунах
        is_sleep = sleep_guard and (dt.hour >= 22 or dt.hour < 6)
        if (not is_sleep) and len(open_pos) < max_total_slots and daily_cnt.get(day_k, 0) < daily_cap:
            if not is_macro_blackout(now_ts):
                sess = detect_session(now_ts)
                risk_now = base_dep * (risk_pct / 100.0)
                eng_counts = {}
                for p in open_pos.values():
                    eng_counts[p["engine"]] = eng_counts.get(p["engine"], 0) + 1

                cands = []
                for cm in coin_models:
                    sym = cm["symbol"]
                    if is_excluded_tradfi(sym) or sym in open_pos or cooldown.get(sym, 0) > now_ts:
                        continue
                    s = cm["s"]
                    ci = s["ts_to_idx"].get(now_ts)
                    if ci is None or ci < 170:
                        continue
                    # Ковзний історичний фільтр ліквідності >= $2M/24h (якщо дані USDT обороту доступні!)
                    if min_vol24_usd > 0.0 and s.get("has_qv") and s["vol24_usd"][ci] < min_vol24_usd:
                        continue

                    for eng in engines:
                        if eng_counts.get(eng, 0) >= max_per_engine:
                            continue
                        sig = None
                        if eng == "S1_SHORT":
                            raw = eval_v275_strategy("S1_4H_SQUEEZE", s, ci, btc_s, b_idx, sess, cur_reg)
                            if raw and raw["direction"] == "SHORT":
                                sig = {
                                    "engine": "S1_SHORT",
                                    "direction": "SHORT",
                                    "entry": raw["entry"],
                                    "is_market": False,
                                    "sl_price": raw["sl_price"],
                                    "sl_dist": raw["sl_dist"],
                                    "sl_frac": raw["sl_frac"],
                                    "exit_style": "TRAIL",
                                    "trail_atr": raw["trail_atr"],
                                    "max_hold": raw["max_hold"],
                                    "pyramid": True,
                                    "rank": raw["rank"],
                                }
                        elif eng == "B1_BULL_TOP20":
                            sig = eval_b1_bull_top20(sym, s, ci, btc_s, b_idx)
                        elif eng == "B2_FLUSH_24H":
                            sig = eval_b2_flush_24h(sym, s, ci, btc_s, b_idx)
                        elif eng in ("R1_BOX_SWEEP", "R2_BOX_TOUCH", "R3_BOX_FULL_TP", "R4_BOX_TOP50"):
                            sig = eval_sideways_box(eng, sym, s, ci, btc_s, b_idx, cur_reg)

                        if sig is not None:
                            cands.append((cm, sig))
                            break

                if cands:
                    cands.sort(key=lambda x: x[1]["rank"], reverse=True)
                    for cm, sig in cands:
                        if len(open_pos) >= max_total_slots or daily_cnt.get(day_k, 0) >= daily_cap:
                            break
                        eng = sig["engine"]
                        if eng_counts.get(eng, 0) >= max_per_engine:
                            continue
                        open_pos[cm["symbol"]] = {
                            "cm": cm,
                            "engine": eng,
                            "direction": sig["direction"],
                            "entry": sig["entry"],
                            "is_market": sig["is_market"],
                            "sl_orig": sig["sl_price"],
                            "active_sl": sig["sl_price"],
                            "sl_dist": sig["sl_dist"],
                            "sl_frac": sig["sl_frac"],
                            "tp1_px": sig.get("tp1_price", 0.0),
                            "tp1_frac": sig.get("tp1_close_frac", 0.0),
                            "tp_final": sig.get("tp_final", 0.0),
                            "exit_style": sig["exit_style"],
                            "trail_atr": sig["trail_atr"],
                            "max_hold": sig["max_hold"],
                            "pyramid": sig["pyramid"],
                            "risk_usd": risk_now,
                            "filled": False,
                            "filled_ts": 0,
                            "wait": 0,
                            "trailed": False,
                            "moved_be": False,
                            "realized_r": 0.0,
                            "rem_w": 1.0,
                            "add_w": 0.0,
                            "add_entry": 0.0,
                            "fund_r": 0.0,
                        }
                        eng_counts[eng] = eng_counts.get(eng, 0) + 1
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
    m_cnt = max(1, len(monthly_r))
    cagr = (((equity / deposit) ** (12.0 / m_cnt)) - 1.0) * 100.0 if equity > 0 else -99.0

    eng_summary = {}
    for ek, v in by_engine.items():
        epf = (v[2] / v[3]) if v[3] > 0 else (9.99 if v[2] > 0 else 0.0)
        eng_summary[ek] = {
            "угод": v[0],
            "wr": round(v[1] / v[0] * 100.0, 1) if v[0] else 0.0,
            "pf": round(epf, 2),
            "net_r": round(v[4], 1),
        }

    out = {
        "key": key,
        "група": cfg.get("group", "SOLO"),
        "назва": label,
        "угод": n,
        "winrate_pct": round(wr, 1),
        "real_rr": round(real_rr, 2),
        "profit_factor": round(pf, 2),
        "net_r": round(cum_r, 1),
        "фандинг_r": round(tot_fund_r, 1),
        "витрати_r": round(-tot_cost_r, 1),
        "без_топ3_r": round(no_top3, 1),
        "роки": yrs_r,
        "cagr_pct": round(cagr, 1),
        "фінал_usd": round(equity, 2),
        "roi_pct": round(roi_pct, 1),
        "макс_dd_r": round(-max_dd_r, 1),
        "макс_dd_pct": round(-max_dd_pct, 1),
        "roi_dd": round(calmar, 2),
        "двигуни": eng_summary,
        "місяці": {k: {"r": round(v, 2), "eq": monthly_eq.get(k, deposit)} for k, v in sorted(monthly_r.items())},
    }
    if return_trades:
        out["trades"] = closed_trades
    return out


def run_multi_engine_lab(btc_s, coin_models, days=1095, deposit=1000.0, risk_pct=1.50):
    if "regime" not in btc_s:
        precompute_market_regimes(btc_s, coin_models)
    precompute_btc_daily_bull(btc_s)
    for cm in coin_models:
        precompute_multi_features(cm["s"])

    # 1. Спочатку тестуємо кожен двигун ОКРЕМО (7 соло-модулів)
    solo_cfgs = [
        {"key": "SOLO_S1_SHORT",       "group": "SOLO", "engines": ["S1_SHORT"],       "max_slots": 2, "max_per_engine": 2, "label": "1. S1_SHORT (База • ведмежий / відкати альтів)"},
        {"key": "SOLO_B1_BULL_TOP20",  "group": "SOLO", "engines": ["B1_BULL_TOP20"],  "max_slots": 2, "max_per_engine": 2, "label": "2. B1_BULL_TOP20 (Бичий тренд LONG • ТОП-20 лідерів)"},
        {"key": "SOLO_B2_FLUSH_24H",   "group": "SOLO", "engines": ["B2_FLUSH_24H"],   "max_slots": 2, "max_per_engine": 2, "label": "3. B2_FLUSH_24H (Капітуляція LONG • вихід 24h • ТОП-25)"},
        {"key": "SOLO_R1_BOX_SWEEP",   "group": "SOLO", "engines": ["R1_BOX_SWEEP"],   "max_slots": 2, "max_per_engine": 2, "label": "4. R1_BOX_SWEEP (Боковик: закол краю → середина 45% + край 55%)"},
        {"key": "SOLO_R2_BOX_TOUCH",   "group": "SOLO", "engines": ["R2_BOX_TOUCH"],   "max_slots": 2, "max_per_engine": 2, "label": "5. R2_BOX_TOUCH (Боковик: прямий відскок від краю до краю)"},
        {"key": "SOLO_R3_BOX_FULL_TP", "group": "SOLO", "engines": ["R3_BOX_FULL_TP"], "max_slots": 2, "max_per_engine": 2, "label": "6. R3_BOX_FULL_TP (Боковик: закол краю → 100% на інший край)"},
        {"key": "SOLO_R4_BOX_TOP50",   "group": "SOLO", "engines": ["R4_BOX_TOP50"],   "max_slots": 2, "max_per_engine": 2, "label": "7. R4_BOX_TOP50 (Боковик R1 лише по ліквідних ТОП-50)"},
    ]

    solo_rows = []
    solo_by_eng = {}
    for c in solo_cfgs:
        r = simulate_portfolio(btc_s, coin_models, c, days=days, deposit=deposit, risk_pct=risk_pct)
        solo_rows.append(r)
        solo_by_eng[c["engines"][0]] = r

    # Обираємо найкращий варіант боковика для портфелів
    box_keys = ["R1_BOX_SWEEP", "R2_BOX_TOUCH", "R3_BOX_FULL_TP", "R4_BOX_TOP50"]
    best_box = max(box_keys, key=lambda k: (solo_by_eng[k]["profit_factor"], solo_by_eng[k]["net_r"]))

    # Авто-портфель: S1_SHORT + ТІЛЬКИ ті додаткові модулі, що дали чистий плюс (Net R > 0 і PF > 1.05)
    auto_engines = ["S1_SHORT"]
    for cand_e in ["B1_BULL_TOP20", "B2_FLUSH_24H", best_box]:
        if solo_by_eng[cand_e]["net_r"] > 0.0 and solo_by_eng[cand_e]["profit_factor"] >= 1.05:
            auto_engines.append(cand_e)

    port_cfgs = [
        {"key": "PORT_A_S1_B1",       "group": "PORT", "engines": ["S1_SHORT", "B1_BULL_TOP20"], "max_slots": 4, "max_per_engine": 2,
         "label": "PORT-A: Ведмідь + Бик (S1_SHORT + B1_BULL_TOP20)"},
        {"key": "PORT_B_S1_B1_B2",    "group": "PORT", "engines": ["S1_SHORT", "B1_BULL_TOP20", "B2_FLUSH_24H"], "max_slots": 4, "max_per_engine": 2,
         "label": "PORT-B: Тренд + Відскок (S1_SHORT + B1_BULL + B2_FLUSH)"},
        {"key": "PORT_C_S1_BOX",      "group": "PORT", "engines": ["S1_SHORT", best_box], "max_slots": 4, "max_per_engine": 2,
         "label": f"PORT-C: Шорт + Боковик (S1_SHORT + {best_box})"},
        {"key": "PORT_D_ALL_4",       "group": "PORT", "engines": ["S1_SHORT", "B1_BULL_TOP20", "B2_FLUSH_24H", best_box], "max_slots": 5, "max_per_engine": 2,
         "label": f"PORT-D: Усі 4 двигуни разом (S1 + B1 + B2 + {best_box})"},
        {"key": "PORT_E_AUTO_PROVEN", "group": "PORT", "engines": auto_engines, "max_slots": max(2, min(5, len(auto_engines) + 1)), "max_per_engine": 2,
         "label": f"PORT-E: Лише прибуткові двигуни ({' + '.join(auto_engines)})"},
    ]

    port_rows = []
    cfg_map = {c["key"]: c for c in solo_cfgs + port_cfgs}
    for c in port_cfgs:
        port_rows.append(simulate_portfolio(btc_s, coin_models, c, days=days, deposit=deposit, risk_pct=risk_pct))

    port_rows.sort(key=lambda x: (x["roi_dd"], x["cagr_pct"], x["profit_factor"]), reverse=True)
    winner = port_rows[0]
    w_cfg = cfg_map[winner["key"]]

    # Таблиця 3: Матриця ризику (1.0% / 1.5% / 2.0% / 2.5%) на найкращому портфелі vs SOLO_S1_SHORT
    risk_rows = []
    best_trades = []
    presets = [
        (f"1. Переможець ({winner['key']}) • Чистий Місяць 1.00%", w_cfg,                     1.00, False),
        (f"2. Переможець ({winner['key']}) • Чистий Місяць 1.50%", w_cfg,                     1.50, True),
        (f"3. Переможець ({winner['key']}) • Чистий Місяць 2.00%", w_cfg,                     2.00, False),
        (f"4. Переможець ({winner['key']}) • Чистий Місяць 2.50%", w_cfg,                     2.50, False),
        ("5. База SOLO_S1_SHORT • Чистий Місяць 1.50%",            cfg_map["SOLO_S1_SHORT"],  1.50, False),
        ("6. База SOLO_S1_SHORT • Чистий Місяць 2.00%",            cfg_map["SOLO_S1_SHORT"],  2.00, False),
    ]
    for lbl, c_obj, rp, keep_tr in presets:
        c2 = dict(c_obj)
        c2["label"] = lbl
        res = simulate_portfolio(
            btc_s, coin_models, c2,
            days=days, deposit=deposit, risk_pct=rp,
            reinvest_mode="MONTHLY_CLEAN", return_trades=keep_tr,
        )
        if keep_tr:
            best_trades = res.pop("trades", [])
        risk_rows.append(res)

    return solo_rows, port_rows, risk_rows, winner, best_box, best_trades


def format_multi_md(solo_rows, port_rows, risk_rows, winner, best_box, meta):
    def fmt_years(y_dict):
        return " / ".join(f"{y}:{v:+.1f}" for y, v in sorted(y_dict.items())) if y_dict else "—"

    lines = [
        f"# Раунд 8 (v27.9) — Всепогодний 4-Двигунний Портфель + Боковик «Від краю до краю» ({meta['активних_монет']} монет, {meta['біржа']})",
        "",
        f"- **Період BTCUSDT:** `{meta['період_btc']}` (`{meta['свічок_btc']:,}` 1H свічок, `{meta['місяців_btc']}` міс.)",
        f"- **Активних монет:** `{meta['активних_монет']} / {meta['запитано_монет']}` | **Усього реальних 1H свічок:** `{meta['усього_свічок']:,}`",
        f"- **Покращення чесності v27.9:** повна багатосторінкова історія `8h` фандингу (середньо `{meta['сер_фандинг_точок']}` виплат/монету), ковзний фільтр обороту `>= $2M/24h`, жорсткий блок усіх акцій/сировини (`CL`, `BZ`, `NG`, `SPCX`, `TESLA`, `SPX500` тощо), **Чистий щомісячний перерахунок `1.50%`**.",
        "",
        "## 1. Окремий іспит кожного двигуна (7 соло-модулів, `2` слоти, Місяць `1.50%`)",
        "",
        "| Двигун | Угод | WR% | R:R | PF | Net R | Фанд. R | Без ТОП-3 | По роках (R) | Фінал $ | CAGR %/рік | Макс. DD (`R / %`) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in solo_rows:
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | {r['winrate_pct']:.1f}% | `1:{r['real_rr']:.2f}` | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | `{r['фандинг_r']:+.1f}R` | `{r['без_топ3_r']:+.1f}R` | `{fmt_years(r['роки'])}` | "
            f"**${r['фінал_usd']:,.2f}** | `{r['cagr_pct']:+.1f}%` | `{r['макс_dd_r']:.1f}R` / `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        f"## 2. Об'єднані всепогодні портфелі (найкращий боковик: `{best_box}`, Місяць `1.50%`)",
        "",
        "| Портфель | Угод | WR% | R:R | PF | Net R | Фанд. R | Без ТОП-3 | По роках (R) | Фінал $ | CAGR %/рік | Макс. DD (`R / %`) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in port_rows:
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | {r['winrate_pct']:.1f}% | `1:{r['real_rr']:.2f}` | **{r['profit_factor']:.2f}** | "
            f"`{r['net_r']:+.1f}R` | `{r['фандинг_r']:+.1f}R` | `{r['без_топ3_r']:+.1f}R` | `{fmt_years(r['роки'])}` | "
            f"**${r['фінал_usd']:,.2f}** | `{r['cagr_pct']:+.1f}%` | `{r['макс_dd_r']:.1f}R` / `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        f"## 3. Матриця ризику та прогноз на рік із `$1,000`: Переможець (`{winner['key']}`) vs `SOLO_S1_SHORT`",
        "",
        "| Профіль ризику | Угод | Net R | Фанд. R | Фінал за 3 р. | CAGR %/рік | Прогноз за 1 рік із `$1,000` | Макс. DD (`R / %`) | ROI/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in risk_rows:
        proj_1y = 1000.0 * (1.0 + r["cagr_pct"] / 100.0)
        lines.append(
            f"| **{r['назва']}** | {r['угод']} | `{r['net_r']:+.1f}R` | `{r['фандинг_r']:+.1f}R` | **${r['фінал_usd']:,.2f}** | "
            f"**{r['cagr_pct']:+.1f}%** | **${proj_1y:,.0f}** | `{r['макс_dd_r']:.1f}R` / `{r['макс_dd_pct']:.1f}%` | **{r['roi_dd']:.2f}** |"
        )

    lines += [
        "",
        f"## 4. Внесок кожного двигуна в переможці (`{winner['key']}`)",
        "",
        "| Двигун | Угод | WR% | PF | Net R |",
        "| :--- | :---: | :---: | :---: | :---: |",
    ]
    for ek, ev in sorted(winner["двигуни"].items()):
        lines.append(f"| `{ek}` | {ev['угод']} | {ev['wr']:.1f}% | **{ev['pf']:.2f}** | `{ev['net_r']:+.1f}R` |")

    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Раунд 8 (v27.9): 4-Двигунний Всепогодний Портфель + Боковик (UA)")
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

    avg_fund = int(sum(fund_pts) / max(1, len(fund_pts)))
    meta = {
        "біржа": args.exchange,
        "днів": args.days,
        "період_btc": f"{dt_first} .. {dt_last}",
        "свічок_btc": len(btc_bars),
        "місяців_btc": btc_months,
        "запитано_монет": len(coins),
        "активних_монет": len(coin_models),
        "усього_свічок": total_bars,
        "сер_фандинг_точок": avg_fund,
        "джерела": sources,
    }

    solo_rows, port_rows, risk_rows, winner, best_box, best_trades = run_multi_engine_lab(
        btc_s, coin_models, days=args.days, deposit=args.deposit, risk_pct=args.risk
    )
    md = format_multi_md(solo_rows, port_rows, risk_rows, winner, best_box, meta)

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "multi_engine_v27_9_ua.md"), "w", encoding="utf-8") as f:
        f.write(md)
    with open(os.path.join(args.out, "multi_engine_v27_9_ua.json"), "w", encoding="utf-8") as f:
        json.dump(
            {"мета": meta, "переможець": winner, "кращий_боковик": best_box, "соло": solo_rows, "портфелі": port_rows, "ризики": risk_rows},
            f, ensure_ascii=False, indent=2,
        )
    if best_trades:
        cols = ["time_utc", "half", "symbol", "engine", "direction", "entry", "exit", "pyramided", "fund_r", "cost_r", "reason", "net_r", "net_usd", "equity_after"]
        with open(os.path.join(args.out, "multi_engine_v27_9_trades.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for tr in best_trades:
                w.writerow(tr)
    print(md)


if __name__ == "__main__":
    main()
