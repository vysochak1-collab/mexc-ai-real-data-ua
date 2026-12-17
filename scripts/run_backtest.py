#!/usr/bin/env python3
"""
Чесний бектестер MEXC AI Trader (A/B-порівняння v27.0 vs v26.9 vs v26.8 vs v26.6) на 100% РЕАЛЬНИХ історичних свічках (1H + 8h фандинг).
Жодних синтетичних свічок чи вигаданих показників: якщо монета не має реальних свічок у базі SQLite — вона пропускається.
Мова інтерфейсу, звітів і коментарів: виключно українська (UA).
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

CONFIG_BRAIN = os.path.join(ROOT_DIR, "config", "brain_v26_6.json")
REPORTS_DIR = os.path.join(ROOT_DIR, "reports")

# Токенізовані акції, ETF та Pre-IPO контракти (виключено з крипто-всесвіту у v26.9)
EXCLUDED_TRADFI = {
    "PAXGUSDT", "XAUTUSDT", "USDCUSDT", "FDUSDUSDT", "TUSDUSDT", "USDPUSDT",
    "DAIUSDT", "EURUSDT", "GBPUSDT", "AUDUSDT", "JPYUSDT", "XAGUSDT",
    "SPXUSDT", "NDXUSDT", "USOILUSDT", "UKOILUSDT", "WTIUSDT", "BRENTUSDT", "XPTUSDT", "XPDUSDT", "NATGASUSDT", "NGASUSDT", "GASUSDT", "GOLDUSDT", "SILVERUSDT", "COPPERUSDT", "BTCSTUSDT", "BTCDOMUSDT", "DEFIUSDT",
    "NVIDIAUSDT", "NVDAUSDT", "TSLAUSDT", "AAPLUSDT", "MSFTUSDT", "AMZNUSDT",
    "METAUSDT", "GOOGLUSDT", "GOOGUSDT", "COINUSDT", "MSTRUSDT", "NFLXUSDT",
    "AMDUSDT", "PLTRUSDT", "QQQUSDT", "SPYUSDT", "INTCUSDT", "HOODUSDT",
    "KORUUSDT", "SOXLUSDT", "SOXSUSDT", "TQQQUSDT", "SQQQUSDT", "UVXYUSDT",
    "ANTHROPICUSDT", "OPENAIUSDT", "SPACEXUSDT", "STRIPEUSDT", "CRCLUSDT", "FIGMAUSDT",
    "CLUSDT", "BZUSDT", "NGUSDT", "NGASUSDT", "GASUSDT", "GOLDUSDT", "SILVERUSDT", "SPX500USDT", "US500USDT", "US30USDT", "NAS100USDT", "UK100USDT", "GER40USDT", "JPN225USDT", "DXYUSDT", "TESLAUSDT", "SPCXUSDT", "AAOIUSDT", "ARMUSDT", "AVGOUSDT", "MUUSDT", "ORCLUSDT", "SAMSUNGUSDT", "TSMUSDT", "ASMLUSDT", "BABAUSDT", "UBERUSDT", "JPMUSDT", "DISUSDT", "LMTUSDT", "UNHUSDT", "SNOWUSDT", "MRNAUSDT", "PFEUSDT", "BAUSDT", "GSUSDT", "VUSDT", "MAUSDT", "COSTUSDT", "WMTUSDT", "KOUSDT", "PEPUSDT", "CRWDUSDT", "PANWUSDT", "QCOMUSDT", "TXNUSDT", "IBMUSDT", "CSCOUSDT", "ADBEUSDT", "CRMUSDT", "PYPLUSDT", "SMCIUSDT", "DELLUSDT", "HPEUSDT", "RIVNUSDT", "LCIDUSDT", "NIOUSDT", "XPEVUSDT", "LIUSDT", "BIDUUSDT", "JDUSDT", 
}


def is_excluded_tradfi(symbol: str) -> bool:
    s = symbol.upper().replace("_", "")
    return (
        s in EXCLUDED_TRADFI
        or s.endswith("STOCKUSDT")
        or s.endswith("ETFUSDT")
        or s.endswith("OILUSDT") or s.endswith("GASUSDT")
        or s.startswith(("XAU", "XAG", "USD", "EUR", "GBP", "JPY"))
    )


# Основні макро-події США (FOMC / CPI / NFP) у форматі UTC ISO
MACRO_BLACKOUT_MS = [
    int(datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)
    for ts in [
        "2025-12-10T19:00:00Z", "2025-12-18T13:30:00Z",
        "2026-01-09T13:30:00Z", "2026-01-14T13:30:00Z", "2026-01-28T19:00:00Z",
        "2026-02-06T13:30:00Z", "2026-02-11T13:30:00Z",
        "2026-03-06T13:30:00Z", "2026-03-11T12:30:00Z", "2026-03-18T18:00:00Z",
        "2026-04-03T12:30:00Z", "2026-04-10T12:30:00Z", "2026-04-29T18:00:00Z",
        "2026-05-01T12:30:00Z", "2026-05-12T12:30:00Z",
        "2026-06-05T12:30:00Z", "2026-06-10T12:30:00Z", "2026-06-17T18:00:00Z",
        "2026-07-02T12:30:00Z", "2026-07-14T12:30:00Z", "2026-07-29T18:00:00Z",
        "2026-08-07T12:30:00Z", "2026-08-12T12:30:00Z",
        "2026-09-04T12:30:00Z", "2026-09-11T12:30:00Z", "2026-09-16T18:00:00Z",
        "2026-10-02T12:30:00Z", "2026-10-13T12:30:00Z", "2026-10-28T18:00:00Z",
        "2026-11-06T13:30:00Z", "2026-11-12T13:30:00Z",
        "2026-12-04T13:30:00Z", "2026-12-09T19:00:00Z",
    ]
]


def is_macro_blackout(ts_ms: int) -> bool:
    for m_ts in MACRO_BLACKOUT_MS:
        diff = ts_ms - m_ts
        if -1_800_000 <= diff <= 3_600_000:
            return True
    return False


def sigmoid(x: float) -> float:
    c = max(-20.0, min(20.0, x))
    return 1.0 / (1.0 + math.exp(-c))


def dot(w, f) -> float:
    s = 0.0
    for a, b in zip(w, f):
        s += a * b
    return s


def detect_session(ts_ms: int) -> str:
    h = datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=datetime.timezone.utc).hour
    if 0 <= h < 7:
        return "ASIA"
    if 7 <= h < 13:
        return "LONDON"
    if 13 <= h < 17:
        return "NY_OPEN"
    return "NY_PM"


def iso_week_key(ts_ms: int) -> str:
    dt = datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=datetime.timezone.utc)
    iso = dt.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def precompute_series(bars, funding_pairs):
    """Попередній розрахунок індикаторів без заглядання у майбутнє (строго каузально)."""
    n = len(bars)
    ts = [0] * n
    op = [0.0] * n
    hi = [0.0] * n
    lo = [0.0] * n
    cl = [0.0] * n
    vo = [0.0] * n
    qv = [0.0] * n
    vol24_usd = [0.0] * n
    run_qv = 0.0
    has_qv = False
    ema20 = [0.0] * n
    ema50 = [0.0] * n
    ema200 = [0.0] * n
    atr14 = [0.0] * n
    rsi14 = [50.0] * n
    park_ratio = [1.0] * n
    vol_z20 = [0.0] * n
    fund_bps = [0.25] * n

    k20, k50, k200 = 2.0 / 21.0, 2.0 / 51.0, 2.0 / 201.0
    avg_gain = 0.0
    avg_loss = 0.0
    park_single = [0.0] * n
    f_idx = 0
    last_fund = 0.25
    ln2_4 = 4.0 * math.log(2.0)

    for i, b in enumerate(bars):
        ts[i], op[i], hi[i], lo[i], cl[i], vo[i] = int(b[0]), float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[5])
        qvi = float(b[6]) if len(b) > 6 else 0.0
        qv[i] = qvi
        if qvi > 0.0:
            has_qv = True
        run_qv += qvi
        if i >= 24:
            run_qv -= qv[i - 24]
        vol24_usd[i] = run_qv
        while funding_pairs and f_idx < len(funding_pairs) and funding_pairs[f_idx][0] <= ts[i]:
            last_fund = float(funding_pairs[f_idx][1])
            f_idx += 1
        fund_bps[i] = last_fund

        if i == 0:
            ema20[0] = ema50[0] = ema200[0] = cl[0]
            atr14[0] = max(hi[0] - lo[0], cl[0] * 0.004)
            rsi14[0] = 50.0
        else:
            ema20[i] = cl[i] * k20 + ema20[i - 1] * (1.0 - k20)
            ema50[i] = cl[i] * k50 + ema50[i - 1] * (1.0 - k50)
            ema200[i] = cl[i] * k200 + ema200[i - 1] * (1.0 - k200)
            tr = max(hi[i] - lo[i], abs(hi[i] - cl[i - 1]), abs(lo[i] - cl[i - 1]))
            atr14[i] = (atr14[i - 1] * 13.0 + tr) / 14.0

            diff = cl[i] - cl[i - 1]
            g = diff if diff > 0.0 else 0.0
            l = -diff if diff < 0.0 else 0.0
            if i <= 14:
                avg_gain += g / 14.0
                avg_loss += l / 14.0
            else:
                avg_gain = (avg_gain * 13.0 + g) / 14.0
                avg_loss = (avg_loss * 13.0 + l) / 14.0
            rsi14[i] = 100.0 if avg_loss <= 1e-9 else (100.0 - 100.0 / (1.0 + avg_gain / avg_loss))

        hl = max(hi[i] / max(lo[i], 1e-9), 1.0001)
        lhl = math.log(hl)
        park_single[i] = math.sqrt((lhl * lhl) / ln2_4)
        if i >= 24:
            avg_p = sum(park_single[i - 23 : i + 1]) / 24.0
            park_ratio[i] = max(0.2, min(4.0, park_single[i] / max(avg_p, 1e-5)))

        if i >= 20:
            win_v = vo[i - 20 : i]
            mean_v = max(sum(win_v) / 20.0, 1e-6)
            var_v = sum((v - mean_v) ** 2 for v in win_v) / 20.0
            std_v = max(math.sqrt(var_v), mean_v * 0.1)
            vol_z20[i] = max(-3.0, min(4.0, (vo[i] - mean_v) / std_v))

    ts_to_idx = {t: idx for idx, t in enumerate(ts)}
    return {
        "n": n, "ts": ts, "open": op, "high": hi, "low": lo, "close": cl, "vol": vo, "has_qv": has_qv, "vol24_usd": vol24_usd,
        "ema20": ema20, "ema50": ema50, "ema200": ema200, "atr14": atr14, "rsi14": rsi14,
        "park": park_ratio, "volZ": vol_z20, "fund": fund_bps, "ts_to_idx": ts_to_idx,
    }


def evaluate_bar(s, i, btc_s, alt_breadth, brain, cfg):
    """Оцінка закритої 1H свічки за 4-ядерним ШІ та правилами v26.6, v26.8 або v26.9."""
    c = s["close"][i]
    atr = max(s["atr14"][i], c * 0.004)
    ts = s["ts"][i]
    session = detect_session(ts)
    ver = cfg.get("strategy_version", "v27.0")
    is_v268 = ver in ("v26.8", "v26.9", "v27.0")
    is_v269 = ver in ("v26.9", "v27.0")
    is_v270 = ver == "v27.0"

    start24 = max(0, i - 24)
    pdh = max(s["high"][start24:i])
    pdl = min(s["low"][start24:i])
    dist_pdl = max(-4.0, min(4.0, (c - pdl) / atr))
    dist_pdh = max(-4.0, min(4.0, (pdh - c) / atr))
    start168 = max(0, i - 168)
    low168 = min(s["low"][start168:i]) if i > start168 else pdl

    start48 = max(0, i - 47)
    hi48 = max(s["high"][start48 : i + 1])
    lo48 = min(s["low"][start48 : i + 1])
    sum_pxv = 0.0
    sum_v = 0.0
    for j in range(start48, i + 1):
        tp = (s["high"][j] + s["low"][j] + s["close"][j]) / 3.0
        v = max(s["vol"][j], 1e-3)
        sum_pxv += tp * v
        sum_v += v
    vwap48 = sum_pxv / sum_v if sum_v > 0.0 else c
    mid_range = max(0.0, min(1.0, (c - lo48) / (hi48 - lo48))) if hi48 > lo48 else 0.5
    vah = lo48 + (hi48 - lo48) * 0.80 if hi48 > lo48 else c * 1.02
    val = lo48 + (hi48 - lo48) * 0.20 if hi48 > lo48 else c * 0.98

    start72 = max(0, i - 71)
    hi72 = max(s["high"][start72 : i + 1])
    lo72 = min(s["low"][start72 : i + 1])
    poc = vwap48
    if hi72 > lo72:
        bins = [0.0] * 12
        step = (hi72 - lo72) / 12.0
        for j in range(start72, i + 1):
            mid = (s["high"][j] + s["low"][j] + s["close"][j]) / 3.0
            bi = max(0, min(11, int((mid - lo72) / step)))
            bins[bi] += max(s["vol"][j], 1e-3)
        best_b = max(range(12), key=lambda b: bins[b])
        poc = lo72 + (best_b + 0.5) * step

    day_start = (ts // 86_400_000) * 86_400_000
    day_open = s["open"][max(0, i - 23)]
    for j in range(max(0, i - 24), i + 1):
        if s["ts"][j] >= day_start:
            day_open = s["open"][j]
            break
    dist_do = max(-4.0, min(4.0, (c - day_open) / atr))

    b_idx = btc_s["ts_to_idx"].get(ts)
    btc_reg, btc_tr, btc_corr, btc_beta = 1.0, 0.0, 0.65, 1.1
    btc_imp, btc_r1, btc_r3, rs24, res_alpha = 0.0, 0.0, 0.0, 0.0, 0.0
    if b_idx is not None and b_idx >= 30:
        bc = btc_s["close"][b_idx]
        btc_reg = 1.0 if bc > btc_s["ema200"][b_idx] else -1.0
        btc_tr = max(-3.0, min(3.0, (bc - btc_s["ema50"][b_idx]) / max(btc_s["ema50"][b_idx] * 0.01, 1e-6)))
        btc_r1 = math.log(bc / max(btc_s["close"][b_idx - 1], 1e-6))
        btc_r3 = math.log(bc / max(btc_s["close"][b_idx - 3], 1e-6))
        btc_atr_pct = max(btc_s["atr14"][b_idx] / max(bc, 1e-6), 0.003)
        btc_imp = max(-3.0, min(3.0, (0.65 * btc_r1 + 0.35 * (btc_r3 / 2.2)) / btc_atr_pct))

        sx = sy = sxx = syy = sxy = 0.0
        cnt = 0
        for k in range(24):
            if i - k <= 0 or b_idx - k <= 0:
                break
            rx = math.log(btc_s["close"][b_idx - k] / btc_s["close"][b_idx - k - 1])
            ry = math.log(s["close"][i - k] / s["close"][i - k - 1])
            sx += rx; sy += ry; sxx += rx * rx; syy += ry * ry; sxy += rx * ry; cnt += 1
        if cnt >= 12:
            cov = sxy - (sx * sy) / cnt
            vx = sxx - (sx * sx) / cnt
            vy = syy - (sy * sy) / cnt
            if vx > 1e-12 and vy > 1e-12:
                btc_corr = max(-0.5, min(0.99, cov / math.sqrt(vx * vy)))
                btc_beta = max(0.25, min(3.2, cov / vx))
        alt3 = math.log(c / max(s["close"][i - 3], 1e-6))
        alt_atr_pct = max(atr / c, 0.005)
        res_alpha = max(-3.0, min(3.0, (alt3 - btc_beta * btc_r3) / (alt_atr_pct * 1.6)))
        alt24 = math.log(c / max(s["close"][max(0, i - 24)], 1e-6))
        btc24 = math.log(bc / max(btc_s["close"][max(0, b_idx - 24)], 1e-6))
        rs24 = alt24 - btc_beta * btc24

    rng = max(s["high"][i] - s["low"][i], 1e-9)
    body_r = abs(c - s["open"][i]) / rng
    wick_r = 1.0 - body_r
    vz = s["volZ"][i]
    ofi = max(-2.0, min(2.0, ((c - s["open"][i]) / rng) * (1.0 + 0.25 * max(-1.0, min(2.0, vz)))))
    prev_rng = max(s["high"][i - 1] - s["low"][i - 1], 1e-9)
    cvd = max(-2.0, min(2.0, ofi - ((s["close"][i - 1] - s["open"][i - 1]) / prev_rng)))

    fbps = s["fund"][i]
    fz30 = max(-3.0, min(3.0, fbps / 3.5))
    h_utc = datetime.datetime.fromtimestamp(ts / 1000.0, tz=datetime.timezone.utc).hour
    hrs_to_fund = (8 - (h_utc % 8)) % 8 or 8
    ema20_d = max(-4.0, min(4.0, (c - s["ema20"][i]) / atr))
    ema50_d = max(-4.0, min(4.0, (c - s["ema50"][i]) / atr))
    mid_up = c > s["ema50"][i]
    day_dir = max(-1.0, min(1.0, (c - s["ema200"][i]) / (atr * 4.0)))
    mtf = max(-1.0, min(1.0, (0.25 if c > s["ema20"][i] else -0.25) + (0.30 if mid_up else -0.30) + (0.25 if day_dir >= 0 else -0.25) + (0.20 if btc_reg > 0 else -0.20)))

    dist_poc = max(-4.0, min(4.0, (c - poc) / atr))
    dist_vwap = max(-4.0, min(4.0, (c - vwap48) / atr))

    fvg_up = fvg_dn = 0.0
    fvg_up_near = fvg_dn_near = 0.0
    for j in range(i - 2, max(1, i - 48), -1):
        if s["low"][j] > s["high"][j - 2] + atr * 0.20 and s["low"][j] > c and fvg_up == 0.0:
            fvg_up = (s["low"][j] + s["high"][j - 2]) * 0.5
            fvg_up_near = s["high"][j - 2]
        if s["high"][j] < s["low"][j - 2] - atr * 0.20 and s["high"][j] < c and fvg_dn == 0.0:
            fvg_dn = (s["high"][j] + s["low"][j - 2]) * 0.5
            fvg_dn_near = s["low"][j - 2]
    fvg_pull = 0.0
    if fvg_up > 0.0:
        fvg_pull += min(1.2, 1.0 / (0.6 + 0.45 * ((fvg_up - c) / atr)))
    if fvg_dn > 0.0:
        fvg_pull -= min(1.2, 1.0 / (0.6 + 0.45 * ((c - fvg_dn) / atr)))
    fvg_pull = max(-1.5, min(1.5, fvg_pull))

    liq25_u, liq25_d = poc * 1.0375, poc * 0.9625
    liq50_u, liq50_d = poc * 1.0185, poc * 0.9815
    fsig = max(-6.0, min(6.0, 0.6 * fbps + 0.4 * fz30 * 1.5))
    sh_cr = max(0.7, min(1.6, 1.0 - fsig * 0.16))
    ln_cr = max(0.7, min(1.6, 1.0 + fsig * 0.16))
    p_u = min(1.5, sh_cr / (0.65 + 0.35 * max(0.4, (liq25_u - c) / atr))) if liq25_u > c else 0.0
    p_d = min(1.5, ln_cr / (0.65 + 0.35 * max(0.4, (c - liq25_d) / atr))) if liq25_d < c else 0.0
    liq_asym = max(-1.5, min(1.5, p_u - p_d))
    liq_dens = max(0.0, min(1.5, max(p_u, p_d)))

    b_lo, b_hi = min(s["open"][i], c), max(s["open"][i], c)
    low_w = (b_lo - s["low"][i]) / rng
    up_w = (s["high"][i] - b_hi) / rng
    bar_move_atr = (c - s["open"][i]) / atr
    sweep_score, sweep_dir = 0.0, ""
    if vz >= 1.65 and low_w >= 0.44 and c >= s["low"][i] + rng * 0.45 and fbps >= 0.45 and (s["low"][i] <= pdl or s["low"][i] <= liq50_d or (b_lo - s["low"][i]) >= atr * 1.1):
        sweep_dir = "LONG"
        sweep_score = min(1.5, (vz / 3.0) * 0.55 + low_w * 0.65 + min(0.35, fbps / 5.0))
    elif vz >= 1.65 and up_w >= 0.44 and c <= s["high"][i] - rng * 0.45 and fbps <= -0.45 and (s["high"][i] >= pdh or s["high"][i] >= liq50_u or (s["high"][i] - b_hi) >= atr * 1.1):
        sweep_dir = "SHORT"
        sweep_score = -min(1.5, (vz / 3.0) * 0.55 + up_w * 0.65 + min(0.35, abs(fbps) / 5.0))
    elif is_v269 and bar_move_atr <= -2.40 and vz >= 2.20 and low_w >= 0.22:
        sweep_dir = "LONG"
        sweep_score = min(1.5, (vz / 3.0) * 0.55 + low_w * 0.65)
    elif is_v269 and bar_move_atr >= 2.40 and vz >= 2.20 and up_w >= 0.22:
        sweep_dir = "SHORT"
        sweep_score = -min(1.5, (vz / 3.0) * 0.55 + up_w * 0.65)

    f = [
        dist_pdl, dist_pdh, hrs_to_fund / 8.0,
        max(-3.0, min(3.0, fbps / 10.0)), fz30,
        (alt_breadth - 0.5) * 2.0, max(-1.0, min(3.0, s["park"][i] - 1.0)),
        (mid_range - 0.5) * 2.0, (body_r - 0.5) * 2.0, 0.2,
        ema20_d, ema50_d, max(-2.0, min(2.0, (s["rsi14"][i] - 50.0) / 25.0)),
        ofi, cvd, btc_reg, btc_tr / 3.0, vz / 3.0, wick_r,
        max(-1.0, min(1.0, ofi * 0.35)),
        1.0 if session == "ASIA" else 0.0,
        1.0 if session == "LONDON" else 0.0,
        1.0 if session == "NY_OPEN" else 0.0,
        1.0 if session == "NY_PM" else 0.0,
        dist_do / 2.0, day_dir, 0.0, mtf, btc_corr,
        max(-2.0, min(2.0, (btc_beta - 1.2) / 1.5)),
        res_alpha / 2.0, btc_imp / 2.0,
        max(-2.0, min(2.0, dist_poc / 2.0)),
        max(-2.0, min(2.0, dist_vwap / 2.0)),
        fvg_pull, 0.5, liq_asym, sweep_score, liq_dens,
        max(-2.0, min(2.0, (fsig / 3.0) * 0.5)),
    ]

    def nl_vec(is_long: bool):
        d = 1.0 if is_long else -1.0
        fp = 1.0 - max(0.0, min(1.0, f[2]))
        return [
            math.tanh((-d * (0.5 * f[3] + 0.5 * f[4])) * (0.4 + 0.8 * fp)),
            math.tanh(f[20] * (-d * f[7]) * (1.0 - 0.35 * max(0.0, f[6]))),
            math.tanh((d * f[16]) * (-d * max(-2.0, min(2.0, f[10]))) * 0.7),
            math.tanh(d * f[15] * f[5]),
            math.tanh((0.6 - f[6]) * f[18]),
            math.tanh((d * f[19]) * (-d * f[13]) + 0.45 * d * f[19]),
            math.tanh((-d * f[12]) * 0.45),
            math.tanh(f[23] * ((f[0] - f[1]) if is_long else (f[1] - f[0])) * 0.45),
            math.tanh((-d * f[24]) * (0.65 - 0.25 * max(0.0, f[6]))),
            math.tanh(d * f[27] * (0.6 + 0.4 * d * f[25])),
            math.tanh(d * f[31] * max(0.0, f[28]) * 1.15),
            math.tanh((-d * f[30]) * (1.0 - 0.25 * abs(f[31]))),
            math.tanh((-d * (0.52 * f[32] + 0.48 * f[33])) * (1.0 - 0.20 * max(0.0, f[6]))),
            math.tanh(d * f[34] * 0.90 + 0.45 * f[35]),
            math.tanh(d * f[37] * 1.10 + (-d * f[39]) * 0.35),
            math.tanh(d * f[36] * (0.75 + 0.40 * f[38]) + d * f[34] * 0.35),
        ]

    temp = brain.get("plattTemp", 1.05)
    p_l1 = sigmoid((brain["longBias"] + dot(brain["longWeights"], f)) / temp)
    p_s1 = sigmoid((brain["shortBias"] + dot(brain["shortWeights"], f)) / temp)
    p_l2 = sigmoid(dot(brain["nlLongWeights"], nl_vec(True)) / temp)
    p_s2 = sigmoid(dot(brain["nlShortWeights"], nl_vec(False)) / temp)
    w = brain.get("metaCoreWeights", [0.44, 0.34, 0.22])
    p_l3 = 0.55 * p_l1 + 0.45 * p_l2
    p_s3 = 0.55 * p_s1 + 0.45 * p_s2

    bl_l = max(0.05, min(0.95, w[0] * p_l1 + w[1] * p_l2 + w[2] * p_l3))
    bl_s = max(0.05, min(0.95, w[0] * p_s1 + w[1] * p_s2 + w[2] * p_s3))
    ev_l = brain["evLongBias"] + dot(brain["evLongWeights"], f)
    ev_s = brain["evShortBias"] + dot(brain["evShortWeights"], f)
    park = s["park"][i]

    def match_direction(direction: str):
        ai_prob = bl_l if direction == "LONG" else bl_s
        ev_r = ev_l if direction == "LONG" else ev_s
        is_long = direction == "LONG"

        if cfg.get("mute_london", False) and session == "LONDON":
            return None
        s4_edge = 0.28 if is_v269 else 0.32
        s4_sess_ok = (session == "ASIA") if is_v270 else (session == "ASIA" or (session == "NY_PM" and park <= 1.15))
        s4_long_survive = (not is_v270) or (not is_long) or (mid_up or (c > low168 * 1.015))
        s4_ok = s4_sess_ok and s4_long_survive and park <= 1.55 and (
            (is_long and (mid_range <= s4_edge or s["rsi14"][i] <= 38.0 or dist_do <= -0.85 or res_alpha <= -1.25)) or
            ((not is_long) and (mid_range >= (1.0 - s4_edge) or s["rsi14"][i] >= 62.0 or dist_do >= 0.85 or res_alpha >= 1.25))
        )
        s2_btc = (btc_imp >= -0.75 if is_long else btc_imp <= 0.75) if btc_corr >= 0.55 else True
        s2_rs = rs24 >= -0.012 if is_long else rs24 <= 0.012
        s2_ok = s2_btc and s2_rs and park <= 2.10 and (
            (is_long and mid_up and -2.0 <= ema20_d <= 0.65 and day_dir >= -0.35 and btc_tr >= -1.4) or
            ((not is_long) and (not mid_up) and -0.65 <= ema20_d <= 2.0 and day_dir <= 0.35 and btc_tr <= 1.4)
        )
        s5_ok = sweep_dir == direction and park <= 2.45

        if is_v268:
            not_panic_fund = (abs(fbps) <= 6.0) if is_v269 else True
            s1_sess_ok = (session != "LONDON") if is_v270 else True
            s1_win = s1_sess_ok and (session == "NY_PM" or hrs_to_fund <= 2.5 or abs(fz30) >= 1.40)
            s1_edge = not_panic_fund and (
                ((fbps <= -1.50 or fz30 <= -1.40 or (ofi <= -0.55 and fbps <= -0.50)) and res_alpha <= 1.60)
                if is_long
                else ((fbps >= 1.50 or fz30 >= 1.40 or (ofi >= 0.55 and fbps >= 0.50)) and res_alpha >= -1.60)
            )
            s1_ok = s1_win and s1_edge and park <= 2.25

            if s5_ok:
                strat = "S5_LIQ_SWEEP_REVERT"
            elif s4_ok and session == "ASIA":
                strat = "S4_ASIA_RANGE_REVERT"
            elif s2_ok:
                strat = "S2_MTF_4H_SWING_CONT"
            elif s1_ok:
                strat = "S1_NY_PM_FUNDING_DRIFT"
            elif s4_ok:
                strat = "S4_ASIA_RANGE_REVERT"
            else:
                return None

            if strat != "S5_LIQ_SWEEP_REVERT":
                if (not is_long) and not (dist_pdh <= 1.50 or ema20_d >= 0.50):
                    return None
                if is_long and not (dist_pdl <= 1.50 or ema20_d <= -0.50):
                    return None

            if (not is_long) and btc_reg > 0.5 and btc_tr > 0.25:
                return None
            # v27.0 Симетричний макро-захист для контртрендових LONG (S4/S1):
            # забороняє ловити падаючі ножі проти ведмежого BTC або у структурному даунтренді монети (нижче EMA50 та EMA200)
            if is_v270 and is_long and strat in ("S4_ASIA_RANGE_REVERT", "S1_NY_PM_FUNDING_DRIFT"):
                if (btc_reg < -0.5 and btc_tr < -0.25) or ((not mid_up) and day_dir < -0.15):
                    return None
            if session == "NY_OPEN" and ev_r < 0.15:
                return None
        else:
            s1_win = session == "NY_PM" or hrs_to_fund <= 2.5 or abs(fz30) >= 1.25
            s1_edge = (
                ((fbps <= -0.40 or fz30 <= -0.80 or (ofi <= -0.30 and fbps <= 1.0)) and res_alpha <= 1.60)
                if is_long
                else ((fbps >= 0.40 or fz30 >= 0.80 or (ofi >= 0.30 and fbps >= -1.0)) and res_alpha >= -1.60)
            )
            s1_ok = s1_win and s1_edge and park <= 2.25

            if s5_ok:
                strat = "S5_LIQ_SWEEP_REVERT"
            elif s4_ok and session == "ASIA":
                strat = "S4_ASIA_RANGE_REVERT"
            elif s1_ok:
                strat = "S1_NY_PM_FUNDING_DRIFT"
            elif s2_ok:
                strat = "S2_MTF_4H_SWING_CONT"
            elif s4_ok:
                strat = "S4_ASIA_RANGE_REVERT"
            else:
                return None

        if cfg["allowed_strategies"] and strat not in cfg["allowed_strategies"]:
            return None

        if cfg["btc_guard"] and btc_corr >= 0.50:
            if abs(btc_imp) >= 1.65 or abs(btc_r3) >= 0.020:
                return None
            if is_long and (btc_imp <= -1.10 or btc_r3 <= -0.013):
                return None
            if (not is_long) and (btc_imp >= 1.10 or btc_r3 >= 0.013):
                return None

        min_ev_req = 0.05 if is_v268 else cfg["min_ev"]
        if ev_r < min_ev_req or park > 2.60:
            return None

        ny_boost = 0.075 if is_v268 else 0.035
        req_prob = cfg["prob_thr"] + (ny_boost if session == "NY_OPEN" else 0.0)
        if ai_prob < req_prob:
            return None

        is_swing = strat == "S2_MTF_4H_SWING_CONT"
        is_range = strat == "S4_ASIA_RANGE_REVERT"

        if is_v268:
            pull_adj = 0.0
            if is_long and c > s["ema20"][i]:
                pull_adj = min(0.0035, max(0.0, ((c - s["ema20"][i]) / max(c, 1e-9)) * 0.35))
            elif (not is_long) and c < s["ema20"][i]:
                pull_adj = min(0.0035, max(0.0, ((s["ema20"][i] - c) / max(c, 1e-9)) * 0.35))
            disc = min(0.0045, max(0.0006, 0.0012 + pull_adj))
        else:
            disc = 0.0012
        entry = c * (1.0 - disc) if is_long else c * (1.0 + disc)

        max_sl = (
            min(max(atr * 1.70, entry * 0.0210), entry * 0.0260) if (is_swing and is_v269)
            else min(max(atr * 1.65, entry * 0.0210), entry * 0.0260) if (is_swing and is_v268)
            else min(max(atr * 1.85, entry * 0.0240), entry * 0.0320) if is_swing
            else min(max(atr * 1.45, entry * 0.0175), entry * 0.0220)
        )
        min_sl_floor = (0.0120 if is_swing else 0.0115) if is_v270 else (0.0080 if is_swing else 0.0070)
        min_sl = min(max(atr * (0.95 if is_swing else 0.85), entry * min_sl_floor), max_sl * 0.85)
        sl_dist = max(min_sl, min(max_sl, atr * (1.25 if is_swing else 1.10)))
        sl_price = entry - sl_dist if is_long else entry + sl_dist

        # v26.9 Захист від вузького/задушеного SL (< 0.80x ATR або ATR > 3%)
        if is_v269 and ((atr / entry) > 0.030 or sl_dist < atr * 0.80):
            return None

        # v26.9 Фільтр перешкод E (< 0.85R перед ціллю, окрім S4)
        if is_v269 and not is_range:
            shelves = [pdh, poc, vwap48, s["ema50"][i]] if is_long else [pdl, poc, vwap48, s["ema50"][i]]
            for sh in shelves:
                d_sh = (sh - entry) if is_long else (entry - sh)
                if atr * 0.15 < d_sh < sl_dist * 0.85:
                    return None

        # Цілі TP1 / TP2 / Runner залежно від версії
        use_v5_runner = is_v269 and not is_range
        if is_v269 and is_range:
            # C1: S4 -> 55% POC / 45% VAH-VAL
            d_poc = (poc - entry) if is_long else (entry - poc)
            d_va = ((vah - atr * 0.15) - entry) if is_long else (entry - (val + atr * 0.15))
            tp1_d = max(sl_dist * 0.85, min(sl_dist * 1.80, d_poc if d_poc > 0 else sl_dist * 1.05))
            tp_dist = max(tp1_d + sl_dist * 0.65, min(sl_dist * 3.40, d_va if d_va > 0 else sl_dist * 2.10))
            tp_price = entry + tp_dist if is_long else entry - tp_dist
            tp1_price = entry + tp1_d if is_long else entry - tp1_d
            tp2_price = 0.0
            tp1_w, tp2_w = 0.55, 0.0
        else:
            ideal_tp = sl_dist * (2.80 if is_v269 else 2.50) if is_swing else max(sl_dist * 1.60, atr * 1.55)
            min_tp = sl_dist * (1.95 if is_v269 else 1.85) if is_swing else (sl_dist * 1.25 if is_v268 else sl_dist * 1.05)
            max_tp = sl_dist * (6.50 if is_v269 else 4.20) if is_swing else sl_dist * (3.60 if is_v269 else 2.40)

            cands = [fvg_up, liq25_u - atr * 0.16, poc, vwap48, pdh] if is_long else [fvg_dn, liq25_d + atr * 0.16, poc, vwap48, pdl]
            tp_dist = ideal_tp
            for px in cands:
                if px <= 0.0:
                    continue
                d = (px - entry) if is_long else (entry - px)
                if min_tp <= d <= max_tp:
                    tp_dist = d
                    break

            tp_price = entry + tp_dist if is_long else entry - tp_dist
            target_rr = tp_dist / sl_dist
            min_rr_req = 1.20 if is_v269 else (1.15 if is_v268 else cfg["min_rr"])
            if target_rr < min_rr_req:
                return None

            if use_v5_runner and target_rr >= 2.00:
                tp1_d = max(sl_dist * 1.05, min(tp_dist * 0.50, sl_dist * 1.30))
                tp2_d = max(tp1_d + sl_dist * 0.50, tp_dist * 0.72)
                tp1_price = entry + tp1_d if is_long else entry - tp1_d
                tp2_price = entry + tp2_d if is_long else entry - tp2_d
                tp1_w, tp2_w = 0.40, 0.30
            elif cfg["ladder"] and target_rr >= 1.20:
                tp1_d = max(sl_dist * (0.90 if is_v269 else 0.55), tp_dist * 0.52)
                tp1_price = entry + tp1_d if is_long else entry - tp1_d
                tp2_price = 0.0
                tp1_w, tp2_w = (0.55 if is_v269 else 0.45), 0.0
            else:
                tp1_price = 0.0; tp2_price = 0.0; tp1_w = 0.0; tp2_w = 0.0

        target_rr = abs(tp_price - entry) / sl_dist
        be_buf = (2.2 * cfg["maker_fee"]) + 0.0005
        be_price = (entry * (1.0 + be_buf) if is_long else entry * (1.0 - be_buf)) if tp1_price > 0.0 else 0.0
        fvg_near = fvg_up_near if is_long else fvg_dn_near

        return {
            "direction": direction, "strategy": strat, "session": session,
            "ai_prob": ai_prob, "ev_r": ev_r, "entry": entry, "btc_corr": btc_corr,
            "sl_price": sl_price, "sl_dist": sl_dist, "tp_price": tp_price,
            "tp1_price": tp1_price, "tp2_price": tp2_price, "tp1_w": tp1_w, "tp2_w": tp2_w,
            "be_price": be_price, "target_rr": target_rr, "fvg_near": fvg_near,
            "use_v5_runner": use_v5_runner,
            "max_hold": (144 if is_v269 else 120) if is_swing else (36 if (is_v269 and is_range) else 48),
            "rank": ai_prob * (1.0 + max(-0.3, min(1.0, ev_r)) * 0.60),
        }

    if is_v268:
        cand_l = match_direction("LONG")
        cand_s = match_direction("SHORT")
        if cand_l and cand_s:
            return cand_l if cand_l["rank"] >= cand_s["rank"] else cand_s
        return cand_l or cand_s
    else:
        primary_dir = "LONG" if bl_l >= bl_s else "SHORT"
        return match_direction(primary_dir)


def run_scenario(btc_s, coin_models, brain, cfg):
    """Прогін одного конкретного сценарію на вже завантажених реальних 1H свічках."""
    start_dep = cfg["deposit"]
    equity = start_dep
    base_dep = start_dep
    peak_eq = start_dep
    max_dd_pct = 0.0
    cum_r = 0.0
    peak_r = 0.0
    max_dd_r = 0.0
    tot_fund_r = 0.0
    tot_fee_r = 0.0
    tot_slip_r = 0.0
    is_v269 = cfg.get("strategy_version", "v27.0") in ("v26.9", "v27.0")

    open_pos = {}
    cooldown = {}
    loss_cd = {}     # (sym, dir) -> ts_until (12h після LOSS у v26.9)
    exp_guard = {}   # (sym, dir) -> (ts_until, maker_px) (90 хв анти-погоня у v26.9)
    daily_cnt = {}
    closed_trades = []
    weekly_map = {}

    start_bar = max(60, btc_s["n"] - cfg["days"] * 24)
    last_wk = iso_week_key(btc_s["ts"][start_bar])
    wk_start_eq = start_dep

    for b_idx in range(start_bar, btc_s["n"]):
        now_ts = btc_s["ts"][b_idx]
        dt = datetime.datetime.fromtimestamp(now_ts / 1000.0, tz=datetime.timezone.utc)
        day_key = dt.strftime("%Y-%m-%d")
        wk = iso_week_key(now_ts)

        if wk not in weekly_map:
            weekly_map[wk] = {
                "тиждень": wk, "початок": day_key, "кінець": day_key,
                "угод": 0, "виграшів": 0, "net_r": 0.0, "комісії_r": 0.0,
                "прослизання_r": 0.0, "фандинг_r": 0.0, "прибуток_usd": 0.0, "баланс_usd": equity,
            }
        weekly_map[wk]["кінець"] = day_key

        if wk != last_wk:
            if cfg["reinvest_share"] > 0.0:
                if equity > wk_start_eq:
                    base_dep += (equity - wk_start_eq) * cfg["reinvest_share"]
                else:
                    base_dep = min(base_dep, equity)
            wk_start_eq = equity
            last_wk = wk

        is_fund_h = (dt.hour % 8) == 0

        # 1. Супровід відкритих позицій на реальній 1H свічці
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
                    if is_v269:
                        exp_guard[(sym, pos["direction"])] = (now_ts + 90 * 60_000, pos["entry"])
                    del open_pos[sym]
                    continue
                pos["filled"] = True
                pos["filled_ts"] = now_ts

            if cfg["funding"] and is_fund_h and now_ts > pos["filled_ts"]:
                fb = s["fund"][ci] / 10000.0
                signed_f = -fb if is_l else fb
                f_r = (signed_f / pos["sl_frac"]) * pos["rem_w"]
                pos["fund_r"] += f_r

            hit_sl = (lo <= pos["active_sl"]) if is_l else (hi >= pos["active_sl"])
            exit_px = 0.0
            reason = ""
            is_taker = True

            if hit_sl:
                exit_px = pos["active_sl"]
                reason = "Трейлінг V5" if (pos["trail"] and is_v269) else ("Трейлінг (0.35 ATR)" if pos["trail"] else ("SL у БУ (після TP1)" if pos["sl_be"] else "Stop Loss"))
                is_taker = (not pos["sl_be"]) and (not pos["trail"])
            else:
                # D (v26.9): проміжний захист S2 -0.40R на +0.80R до TP1
                if is_v269 and pos["strategy"] == "S2_MTF_4H_SWING_CONT" and not pos["tp1_hit"] and not pos["half_be"]:
                    fav = ((hi - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - lo) / pos["sl_dist"])
                    if fav >= 0.80:
                        half_sl = pos["entry"] - pos["sl_dist"] * 0.40 if is_l else pos["entry"] + pos["sl_dist"] * 0.40
                        if (is_l and half_sl > pos["active_sl"]) or ((not is_l) and half_sl < pos["active_sl"]):
                            pos["active_sl"] = half_sl
                            pos["half_be"] = True

                if pos["tp1"] > 0.0 and not pos["tp1_hit"]:
                    if (hi >= pos["tp1"]) if is_l else (lo <= pos["tp1"]):
                        pos["tp1_hit"] = True
                        r1 = abs(pos["tp1"] - pos["entry"]) / pos["sl_dist"]
                        w1 = pos["tp1_w"] if pos["tp1_w"] > 0 else 0.45
                        fee1 = w1 * ((2.0 * cfg["maker_fee"]) / pos["sl_frac"])
                        pos["realized_gross_r"] += w1 * r1
                        pos["fee_r"] += fee1
                        pos["rem_w"] -= w1
                        if (is_l and pos["be_price"] > pos["active_sl"]) or ((not is_l) and pos["be_price"] < pos["active_sl"]):
                            pos["active_sl"] = pos["be_price"]
                        pos["sl_be"] = True

                if pos["tp2"] > 0.0 and pos["tp1_hit"] and not pos["tp2_hit"]:
                    if (hi >= pos["tp2"]) if is_l else (lo <= pos["tp2"]):
                        pos["tp2_hit"] = True
                        r2 = abs(pos["tp2"] - pos["entry"]) / pos["sl_dist"]
                        w2 = pos["tp2_w"] if pos["tp2_w"] > 0 else 0.30
                        fee2 = w2 * ((2.0 * cfg["maker_fee"]) / pos["sl_frac"])
                        pos["realized_gross_r"] += w2 * r2
                        pos["fee_r"] += fee2
                        pos["rem_w"] -= w2
                        if is_l:
                            pos["active_sl"] = max(pos["active_sl"], pos["tp1"])
                        else:
                            pos["active_sl"] = min(pos["active_sl"], pos["tp1"])

                if pos["fvg_near"] > 0.0 and pos["tp2_hit"] and not pos["fvg_touched"]:
                    if (hi >= pos["fvg_near"]) if is_l else (lo <= pos["fvg_near"]):
                        pos["fvg_touched"] = True

                hit_tp = (hi >= pos["tp"]) if is_l else (lo <= pos["tp"])
                cur_r_cl = ((cl - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - cl) / pos["sl_dist"])
                age_h = (now_ts - pos["filled_ts"]) / 3_600_000.0
                sluggish_ts = (
                    is_v269
                    and pos["strategy"] in ("S1_NY_PM_FUNDING_DRIFT", "S4_ASIA_RANGE_REVERT")
                    and (not pos["tp1_hit"])
                    and age_h >= 10.0
                    and cur_r_cl <= 0.10
                )

                if hit_tp:
                    exit_px = pos["tp"]
                    reason = "TP3 FVG Фінал" if pos["tp2_hit"] else ("TP2 Фінал" if pos["tp1_hit"] else "Take Profit")
                    is_taker = False
                elif sluggish_ts:
                    exit_px = cl
                    reason = "Тайм-стоп 10h"
                    is_taker = True
                elif now_ts - pos["filled_ts"] >= pos["max_hold"] * 3_600_000:
                    exit_px = cl
                    reason = f"Таймаут {pos['max_hold']}h"
                    is_taker = True
                elif cfg["trail"] and pos["tp1_hit"] and ci >= 20:
                    if is_v269:
                        mult = 0.50 if pos["fvg_touched"] else (1.15 if pos["tp2_hit"] else 1.00)
                        tr_lvl = (cl - atr_c * mult) if is_l else (cl + atr_c * mult)
                        tp_prog = (((cl - pos["entry"]) if is_l else (pos["entry"] - cl)) / max(abs(pos["tp"] - pos["entry"]), pos["sl_dist"]))
                        if (tp_prog >= 0.75 or cur_r_cl >= 2.50) and pos["tp1"] > 0.0:
                            if is_l and pos["tp1"] > tr_lvl and pos["tp1"] < cl:
                                tr_lvl = pos["tp1"]
                            elif (not is_l) and pos["tp1"] < tr_lvl and pos["tp1"] > cl:
                                tr_lvl = pos["tp1"]
                    else:
                        tr_lvl = (s["ema20"][ci] - atr_c * 0.35) if is_l else (s["ema20"][ci] + atr_c * 0.35)
                    if is_l and tr_lvl > pos["active_sl"] and tr_lvl < cl:
                        pos["active_sl"] = tr_lvl
                        pos["trail"] = True
                    elif (not is_l) and tr_lvl < pos["active_sl"] and tr_lvl > cl:
                        pos["active_sl"] = tr_lvl
                        pos["trail"] = True

            if exit_px > 0.0:
                gross_rem = ((exit_px - pos["entry"]) / pos["sl_dist"]) if is_l else ((pos["entry"] - exit_px) / pos["sl_dist"])
                fee_frac = (cfg["maker_fee"] + cfg["taker_fee"]) if is_taker else (2.0 * cfg["maker_fee"])
                fee_rem_r = pos["rem_w"] * (fee_frac / pos["sl_frac"])
                total_fee = pos["fee_r"] + fee_rem_r

                slip_frac = cfg["entry_slip"] + (cfg["stop_slip"] if is_taker else 0.0)
                slip_r = (slip_frac / pos["sl_frac"]) * pos["rem_w"]

                net_r = pos["realized_gross_r"] + pos["rem_w"] * gross_rem + pos["fund_r"] - total_fee - slip_r
                net_usd = pos["risk_usd"] * net_r
                net_pct = net_r * pos["sl_frac"] * 100.0

                equity = max(10.0, equity + net_usd)
                cum_r += net_r
                tot_fund_r += pos["fund_r"]
                tot_fee_r += total_fee
                tot_slip_r += slip_r

                if equity > peak_eq:
                    peak_eq = equity
                if cum_r > peak_r:
                    peak_r = cum_r
                dd_p = ((peak_eq - equity) / peak_eq * 100.0) if peak_eq > 0 else 0.0
                if dd_p > max_dd_pct:
                    max_dd_pct = dd_p
                if peak_r - cum_r > max_dd_r:
                    max_dd_r = peak_r - cum_r

                w_row = weekly_map[wk]
                w_row["угод"] += 1
                if net_r > 0:
                    w_row["виграшів"] += 1
                w_row["net_r"] += net_r
                w_row["комісії_r"] += total_fee
                w_row["прослизання_r"] += slip_r
                w_row["фандинг_r"] += pos["fund_r"]
                w_row["прибуток_usd"] += net_usd
                w_row["баланс_usd"] = equity

                closed_trades.append({
                    "time_utc": dt.strftime("%Y-%m-%d %H:%M"),
                    "symbol": sym, "source": cm["source"], "direction": pos["direction"],
                    "strategy": pos["strategy"], "session": pos["session"],
                    "entry": round(pos["entry"], 6), "exit": round(exit_px, 6),
                    "reason": reason, "net_pct": round(net_pct, 3),
                    "net_r": round(net_r, 4), "fee_r": round(total_fee, 4),
                    "slip_r": round(slip_r, 4), "fund_r": round(pos["fund_r"], 4),
                    "net_usd": round(net_usd, 2), "equity_after": round(equity, 2),
                })
                if is_v269 and net_r <= 0.0:
                    loss_cd[(sym, pos["direction"])] = now_ts + 12 * 3_600_000
                del open_pos[sym]
                cooldown[sym] = now_ts + 4 * 3_600_000

        # 2. Пошук нових входів з урахуванням сну (00:00-08:00 EET = 22:00-06:00 UTC) та ліміту ТОП-7/день
        is_sleep = cfg["sleep_guard"] and (dt.hour >= 22 or dt.hour < 6)
        if (not is_sleep) and len(open_pos) < cfg["max_slots"] and daily_cnt.get(day_key, 0) < cfg["daily_cap"]:
            if (not cfg["macro_guard"]) or (not is_macro_blackout(now_ts)):
                above50 = 0
                active_cnt = 0
                elig = []
                for cm in coin_models:
                    if is_v269 and is_excluded_tradfi(cm["symbol"]):
                        continue
                    ci = cm["s"]["ts_to_idx"].get(now_ts)
                    if ci is not None and ci >= 60:
                        active_cnt += 1
                        if cm["s"]["close"][ci] > cm["s"]["ema50"][ci]:
                            above50 += 1
                        if cm["symbol"] not in open_pos and cooldown.get(cm["symbol"], 0) <= now_ts:
                            elig.append((cm, ci))
                breadth = (above50 / active_cnt) if active_cnt > 0 else 0.5
                cands = []
                for cm, ci in elig:
                    sig = evaluate_bar(cm["s"], ci, btc_s, breadth, brain, cfg)
                    if sig:
                        cands.append((cm, sig))
                cands.sort(key=lambda x: x[1]["rank"], reverse=True)

                l_cnt = sum(1 for p in open_pos.values() if p["direction"] == "LONG")
                s_cnt = sum(1 for p in open_pos.values() if p["direction"] == "SHORT")
                max_same = max(2, math.ceil(cfg["max_slots"] / 2))

                for cm, sig in cands:
                    if len(open_pos) >= cfg["max_slots"] or daily_cnt.get(day_key, 0) >= cfg["daily_cap"]:
                        break
                    d = sig["direction"]
                    if d == "LONG" and l_cnt >= max_same:
                        continue
                    if d == "SHORT" and s_cnt >= max_same:
                        continue
                    if is_v269:
                        if loss_cd.get((cm["symbol"], d), 0) > now_ts:
                            continue
                        eg = exp_guard.get((cm["symbol"], d))
                        if eg and eg[0] > now_ts:
                            chasing = (sig["entry"] > eg[1] * 1.001) if d == "LONG" else (sig["entry"] < eg[1] * 0.999)
                            if chasing:
                                continue
                        # Портфельний BTC-лок: не відкривати протилежний бік, якщо вже є угода з BTC r >= 0.65
                        if sig["btc_corr"] >= 0.65:
                            if any(p["direction"] != d and p["btc_corr"] >= 0.65 for p in open_pos.values()):
                                continue

                    open_pos[cm["symbol"]] = {
                        "cm": cm, "direction": d, "strategy": sig["strategy"],
                        "session": sig["session"], "entry": sig["entry"], "btc_corr": sig["btc_corr"],
                        "sl": sig["sl_price"], "active_sl": sig["sl_price"], "sl_dist": sig["sl_dist"],
                        "sl_frac": sig["sl_dist"] / sig["entry"], "tp": sig["tp_price"],
                        "tp1": sig["tp1_price"], "tp2": sig["tp2_price"],
                        "tp1_w": sig["tp1_w"], "tp2_w": sig["tp2_w"],
                        "be_price": sig["be_price"], "fvg_near": sig["fvg_near"],
                        "max_hold": sig["max_hold"],
                        "risk_usd": base_dep * (cfg["risk_pct"] / 100.0) * (
                            0.50 if (cfg.get("dd_shield_at", 0.0) > 0.0 and peak_eq > 0.0 and ((peak_eq - equity) / peak_eq) >= cfg["dd_shield_at"]) else 1.0
                        ),
                        "filled": False, "filled_ts": 0, "tp1_hit": False, "tp2_hit": False,
                        "fvg_touched": False, "half_be": False, "sl_be": False,
                        "trail": False, "rem_w": 1.0, "realized_gross_r": 0.0, "fee_r": 0.0, "fund_r": 0.0,
                    }
                    daily_cnt[day_key] = daily_cnt.get(day_key, 0) + 1
                    if d == "LONG":
                        l_cnt += 1
                    else:
                        s_cnt += 1

    n_tr = len(closed_trades)
    wins = sum(1 for t in closed_trades if t["net_r"] > 0)
    gw = sum(t["net_r"] for t in closed_trades if t["net_r"] > 0)
    gl = sum(abs(t["net_r"]) for t in closed_trades if t["net_r"] <= 0)
    wr = (wins / n_tr * 100.0) if n_tr else 0.0
    pf = (gw / gl) if gl > 0 else (9.99 if gw > 0 else 0.0)
    roi_pct = ((equity - start_dep) / start_dep) * 100.0

    strat_map = {}
    for t in closed_trades:
        st = t["strategy"]
        if st not in strat_map:
            strat_map[st] = {"угод": 0, "виграшів": 0, "gw": 0.0, "gl": 0.0, "net_r": 0.0, "net_usd": 0.0}
        m = strat_map[st]
        m["угод"] += 1
        if t["net_r"] > 0:
            m["виграшів"] += 1; m["gw"] += t["net_r"]
        else:
            m["gl"] += abs(t["net_r"])
        m["net_r"] += t["net_r"]
        m["net_usd"] += t["net_usd"]

    strat_summary = {}
    for st, m in sorted(strat_map.items()):
        strat_summary[st] = {
            "угод": m["угод"],
            "winrate_pct": round((m["виграшів"] / m["угод"] * 100.0) if m["угод"] else 0.0, 2),
            "profit_factor": round((m["gw"] / m["gl"]) if m["gl"] > 0 else 0.0, 2),
            "net_r": round(m["net_r"], 2),
            "net_usd": round(m["net_usd"], 2),
        }

    weekly_list = [weekly_map[k] for k in sorted(weekly_map.keys())]
    for w in weekly_list:
        w["winrate_pct"] = round((w["виграшів"] / w["угод"] * 100.0) if w["угод"] else 0.0, 1)
        w["net_r"] = round(w["net_r"], 2)
        w["комісії_r"] = round(w["комісії_r"], 2)
        w["прослизання_r"] = round(w["прослизання_r"], 2)
        w["фандинг_r"] = round(w["фандинг_r"], 2)
        w["прибуток_usd"] = round(w["прибуток_usd"], 2)
        w["баланс_usd"] = round(w["баланс_usd"], 2)

    dir_summary = {}
    for d_key in ("LONG", "SHORT"):
        sub = [t for t in closed_trades if t["direction"] == d_key]
        dw = sum(1 for t in sub if t["net_r"] > 0)
        dgw = sum(t["net_r"] for t in sub if t["net_r"] > 0)
        dgl = sum(abs(t["net_r"]) for t in sub if t["net_r"] <= 0)
        dir_summary[d_key] = {
            "угод": len(sub),
            "winrate_pct": round((dw / len(sub) * 100.0) if sub else 0.0, 2),
            "profit_factor": round((dgw / dgl) if dgl > 0 else 0.0, 2),
            "net_r": round(sum(t["net_r"] for t in sub), 2),
            "net_usd": round(sum(t["net_usd"] for t in sub), 2),
        }

    sess_summary = {}
    for sk in ("ASIA", "LONDON", "NY_OPEN", "NY_PM"):
        sub = [t for t in closed_trades if t["session"] == sk]
        sw = sum(1 for t in sub if t["net_r"] > 0)
        sgw = sum(t["net_r"] for t in sub if t["net_r"] > 0)
        sgl = sum(abs(t["net_r"]) for t in sub if t["net_r"] <= 0)
        sess_summary[sk] = {
            "угод": len(sub),
            "winrate_pct": round((sw / len(sub) * 100.0) if sub else 0.0, 2),
            "profit_factor": round((sgw / sgl) if sgl > 0 else 0.0, 2),
            "net_r": round(sum(t["net_r"] for t in sub), 2),
            "net_usd": round(sum(t["net_usd"] for t in sub), 2),
        }

    return {
        "назва": cfg["label"],
        "версія_правил": cfg.get("strategy_version", "v27.0"),
        "напрямки": dir_summary,
        "сесії": sess_summary,
        "угод": n_tr,
        "виграшів": wins,
        "збитків": n_tr - wins,
        "winrate_pct": round(wr, 2),
        "profit_factor": round(pf, 2),
        "net_r": round(cum_r, 2),
        "комісії_r": round(-tot_fee_r, 2),
        "прослизання_r": round(-tot_slip_r, 2),
        "фандинг_r": round(tot_fund_r, 2),
        "старт_usd": round(start_dep, 2),
        "фінал_usd": round(equity, 2),
        "roi_pct": round(roi_pct, 2),
        "макс_просадка_pct": round(-max_dd_pct, 2),
        "макс_просадка_r": round(-max_dd_r, 2),
        "стратегії": strat_summary,
        "тижні": weekly_list,
        "угоди": closed_trades,
    }


def write_outputs(report: dict, out_dir: str = REPORTS_DIR):
    os.makedirs(out_dir, exist_ok=True)
    primary = report["основний_сценарій"]

    json_copy = dict(report)
    json_copy["основний_сценарій"] = dict(primary)
    json_copy["основний_сценарій"]["угоди"] = primary["угоди"][-500:]
    with open(os.path.join(out_dir, "latest_report.json"), "w", encoding="utf-8") as f:
        json.dump(json_copy, f, ensure_ascii=False, indent=2)

    with open(os.path.join(out_dir, "trades_real.csv"), "w", newline="", encoding="utf-8-sig") as f:
        cols = ["time_utc", "symbol", "source", "direction", "strategy", "session", "entry", "exit", "reason", "net_pct", "net_r", "fee_r", "slip_r", "fund_r", "net_usd", "equity_after"]
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for t in primary["угоди"]:
            w.writerow(t)

    with open(os.path.join(out_dir, "weekly_real.csv"), "w", newline="", encoding="utf-8-sig") as f:
        cols = ["тиждень", "початок", "кінець", "угод", "виграшів", "winrate_pct", "net_r", "комісії_r", "прослизання_r", "фандинг_r", "прибуток_usd", "баланс_usd"]
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for row in primary["тижні"]:
            w.writerow(row)

    lines = [
        f"# Чесний звіт бектесту v27.0 vs v26.9 vs v26.8 vs v26.6 на реальних даних ({report['мета']['біржа']}, {report['мета']['днів']} днів)",
        "",
        f"- **Дата запуску (UTC):** `{report['мета']['дата_utc']}`",
        f"- **Активних монет із реальними свічками:** `{report['мета']['активних_монет']} / {report['мета']['запитано_монет']}`",
        f"- **Усього оброблено реальних 1H свічок:** `{report['мета']['усього_свічок']:,}`",
        f"- **Джерела котирувань:** `{report['мета']['джерела']}`",
        "",
        "## A/B-порівняння сценаріїв на одних і тих самих реальних свічках",
        "",
        "| Сценарій | Угод | Winrate | PF | Net R | Комісії R | Прослизання R | Фінал $ | ROI % | Макс. DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for sc in report["порівняння_сценаріїв"]:
        lines.append(
            f"| **{sc['назва']}** | {sc['угод']} | {sc['winrate_pct']:.1f}% | {sc['profit_factor']:.2f} | "
            f"`{sc['net_r']:+.1f}R` | `{sc['комісії_r']:.1f}R` | `{sc['прослизання_r']:.1f}R` | "
            f"**${sc['фінал_usd']:,.2f}** | `{sc['roi_pct']:+.1f}%` | `{sc['макс_просадка_pct']:.1f}%` |"
        )

    lines += [
        "",
        f"## Розбивка по стратегіях ({primary['назва']})",
        "",
        "| Стратегія | Угод | Winrate | Profit Factor | Net R | Net $ |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for st_name, st in primary["стратегії"].items():
        lines.append(
            f"| `{st_name}` | {st['угод']} | {st['winrate_pct']:.1f}% | {st['profit_factor']:.2f} | "
            f"`{st['net_r']:+.2f}R` | `${st['net_usd']:+,.2f}` |"
        )

    if primary.get("напрямки"):
        lines += [
            "",
            f"## Розбивка по напрямках ({primary['назва']})",
            "",
            "| Напрям | Угод | Winrate | Profit Factor | Net R | Net $ |",
            "| :--- | :---: | :---: | :---: | :---: | :---: |",
        ]
        for dk, dv in primary["напрямки"].items():
            lines.append(
                f"| **{dk}** | {dv['угод']} | {dv['winrate_pct']:.1f}% | {dv['profit_factor']:.2f} | "
                f"`{dv['net_r']:+.2f}R` | `${dv['net_usd']:+,.2f}` |"
            )

    if primary.get("сесії"):
        lines += [
            "",
            f"## Розбивка по сесіях ({primary['назва']})",
            "",
            "| Сесія | Угод | Winrate | Profit Factor | Net R | Net $ |",
            "| :--- | :---: | :---: | :---: | :---: | :---: |",
        ]
        for sk, sv in primary["сесії"].items():
            lines.append(
                f"| `{sk}` | {sv['угод']} | {sv['winrate_pct']:.1f}% | {sv['profit_factor']:.2f} | "
                f"`{sv['net_r']:+.2f}R` | `${sv['net_usd']:+,.2f}` |"
            )

    md_text = "\n".join(lines) + "\n"
    with open(os.path.join(out_dir, "summary_ua.md"), "w", encoding="utf-8") as f:
        f.write(md_text)
    return md_text


def main():
    parser = argparse.ArgumentParser(description="Чесний A/B-бектест v26.9 vs v26.8 vs v26.6 на реальних 1H свічках (UA)")
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--exchange", type=str, default="MEXC")
    parser.add_argument("--deposit", type=float, default=1000.0)
    parser.add_argument("--risk", type=float, default=1.75)
    parser.add_argument("--db", type=str, default=DEFAULT_DB_PATH)
    parser.add_argument("--out", type=str, default=REPORTS_DIR)
    parser.add_argument("--no-fetch", action="store_true", help="Використовувати лише вже закешовані свічки з SQLite")
    args = parser.parse_args()

    init_db(args.db)
    coins_cfg = load_coins_config()
    with open(CONFIG_BRAIN, "r", encoding="utf-8") as f:
        brain = json.load(f)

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
    if len(btc_ds.get("bars", [])) < 100:
        print("ПОМИЛКА: не знайдено достатньо реальних свічок для BTCUSDT. Спочатку запустіть scripts/fetch_real_data.py")
        sys.exit(1)

    btc_s = precompute_series(btc_ds["bars"], btc_ds.get("funding", []))
    coin_models = []
    sources = {btc_ds["source"]: 1}
    total_bars = btc_s["n"]

    for sym in coins:
        ds = get_ds(sym)
        if len(ds.get("bars", [])) < 80:
            continue
        ser = precompute_series(ds["bars"], ds.get("funding", []))
        coin_models.append({"symbol": sym, "source": ds["source"], "s": ser})
        sources[ds["source"]] = sources.get(ds["source"], 0) + 1
        total_bars += ser["n"]

    if not coin_models:
        print("ПОМИЛКА: жодна альткоїн-пара не має реальних свічок у кеші.")
        sys.exit(1)

    base_cfg = {
        "days": args.days, "deposit": args.deposit, "risk_pct": args.risk,
        "max_slots": 6, "daily_cap": 7, "prob_thr": 0.55, "min_ev": -0.12,
        "min_rr": 1.00, "ladder": True, "trail": True, "funding": True,
        "macro_guard": True, "btc_guard": True, "sleep_guard": True,
        "entry_slip": 0.0002, "stop_slip": 0.0005, "allowed_strategies": None,
    }

    # Пряме A/B-порівняння v27.0 (4 симетричні правки) проти v26.9, v26.8 та v26.6 на тих самих реальних свічках
    # (label, ver, mk, tk, reinv, allowed, risk, dd_sh, prob_thr, daily_cap, max_slots, mute_london)
    scenarios_spec = [
        ("v27.0 PRO (1.75% • 25% реінв. • DD-щит)",           "v27.0", 0.0000, 0.00020, 0.25, None, args.risk, 0.20, 0.59, 4, 4, False),
        ("v27.0 PRO (1.75% • Фіксований • DD-щит)",           "v27.0", 0.0000, 0.00020, 0.00, None, args.risk, 0.20, 0.59, 4, 4, False),
        ("v27.0 PRO (1.75% • 50% реінв. • DD-щит)",           "v27.0", 0.0000, 0.00020, 0.50, None, args.risk, 0.20, 0.59, 4, 4, False),
        ("v27.0 (Спокійний 1.25% • 25% реінв. • DD-щит)",     "v27.0", 0.0000, 0.00020, 0.25, None, 1.25,      0.18, 0.59, 4, 4, False),
        ("v27.0 (Без сесії LONDON • 1.75% • 25% реінв.)",     "v27.0", 0.0000, 0.00020, 0.25, None, args.risk, 0.20, 0.59, 4, 4, True),
        ("v26.9 OPTIMAL (1.75% • 25% реінв. • DD-щит)",       "v26.9", 0.0000, 0.00020, 0.25, None, args.risk, 0.20, 0.55, 7, 6, False),
        ("v26.8 (Аудит 1.5% • Фіксований)",                   "v26.8", 0.0000, 0.00020, 0.00, None, 1.50,      0.00, 0.55, 7, 6, False),
        ("v26.6 (Стара 1.5% • Фіксований)",                   "v26.6", 0.0000, 0.00020, 0.00, None, 1.50,      0.00, 0.55, 7, 6, False),
    ]

    results = []
    for label, s_ver, mk, tk, reinv, allowed, r_pct, dd_sh, p_thr, d_cap, m_sl, m_lon in scenarios_spec:
        c = dict(base_cfg)
        c["label"] = label
        c["strategy_version"] = s_ver
        c["maker_fee"] = mk
        c["taker_fee"] = tk
        c["reinvest_share"] = reinv
        c["allowed_strategies"] = allowed
        c["risk_pct"] = r_pct
        c["dd_shield_at"] = dd_sh
        c["prob_thr"] = p_thr
        c["daily_cap"] = d_cap
        c["max_slots"] = m_sl
        c["mute_london"] = m_lon
        res = run_scenario(btc_s, coin_models, brain, c)
        results.append(res)

    comparison = [
        {k: v for k, v in r.items() if k not in ("угоди", "тижні")}
        for r in results
    ]

    report = {
        "мета": {
            "версія": "v27.0-pro-ua",
            "дата_utc": datetime.datetime.now(tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "біржа": args.exchange,
            "днів": args.days,
            "запитано_монет": len(coins),
            "активних_монет": len(coin_models),
            "усього_свічок": total_bars,
            "джерела": sources,
        },
        "основний_сценарій": results[0],
        "порівняння_сценаріїв": comparison,
    }

    md = write_outputs(report, args.out)
    print(md)


if __name__ == "__main__":
    main()
