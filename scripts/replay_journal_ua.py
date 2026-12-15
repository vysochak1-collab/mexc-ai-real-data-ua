#!/usr/bin/env python3
"""
Чесний повторний прогін реального журналу угод із телефона (mexc_ai_*_experience_*.json)
через 5 нових фільтрів v26.8 для порівняння «Стара v26.6 vs Оновлена v26.8».
"""

import argparse
import json
import sys


def evaluate_record_v268(rec: dict):
    f = rec.get("features") or []
    if len(f) < 32:
        return None, ["Недостатньо фіч у записі"]

    d = rec.get("direction", "")
    sess = rec.get("session", "")
    dist_pdl = float(f[0])
    dist_pdh = float(f[1])
    hrs_fund = float(f[2]) * 8.0
    fbps = float(rec.get("fundingBps", 0.0))
    fz30 = float(f[4])
    park = float(f[6]) + 1.0
    mid_range = float(f[7]) / 2.0 + 0.5
    ema20_d = float(f[10])
    rsi = float(f[12]) * 25.0 + 50.0
    ofi = float(f[13])
    btc_reg = float(f[15])
    btc_tr = float(f[16]) * 3.0
    dist_do = float(f[24]) * 2.0
    day_dir = float(f[25])
    btc_corr = float(f[28])
    res_alpha = float(f[30]) * 2.0
    btc_imp = float(f[31]) * 2.0
    rs24 = float(rec.get("rs24Pct", 0.0)) / 100.0
    mid_up = float(f[11]) > 0.0

    blocks = []

    # Правка 1: заборона входів у протилежному краю діапазону
    if d == "SHORT" and not (dist_pdh <= 1.50 or ema20_d >= 0.50):
        blocks.append(f"П1: SHORT біля дна (PDH={dist_pdh:.2f} ATR, EMA20={ema20_d:+.2f})")
    elif d == "LONG" and not (dist_pdl <= 1.50 or ema20_d <= -0.50):
        blocks.append(f"П1: LONG біля вершини (PDL={dist_pdl:.2f} ATR, EMA20={ema20_d:+.2f})")

    # Правка 2: жорсткіший S1 + пріоритет S2 над S1
    s4_ok = (sess == "ASIA" or (sess == "NY_PM" and park <= 1.15)) and park <= 1.55 and (
        (d == "LONG" and (mid_range <= 0.32 or rsi <= 38.0 or dist_do <= -0.85 or res_alpha <= -1.25)) or
        (d == "SHORT" and (mid_range >= 0.68 or rsi >= 62.0 or dist_do >= 0.85 or res_alpha >= 1.25))
    )
    s2_btc = (btc_imp >= -0.75 if d == "LONG" else btc_imp <= 0.75) if btc_corr >= 0.55 else True
    s2_rs = (rs24 >= -0.012 if d == "LONG" else rs24 <= 0.012)
    s2_ok = s2_btc and s2_rs and park <= 2.10 and (
        (d == "LONG" and mid_up and -2.0 <= ema20_d <= 0.65 and day_dir >= -0.35 and btc_tr >= -1.4) or
        (d == "SHORT" and (not mid_up) and -0.65 <= ema20_d <= 2.0 and day_dir <= 0.35 and btc_tr <= 1.4)
    )
    s1_win = (sess == "NY_PM") or (hrs_fund <= 2.5) or (abs(fz30) >= 1.40)
    if d == "LONG":
        s1_edge = (fbps <= -1.50 or fz30 <= -1.40 or (ofi <= -0.55 and fbps <= -0.50)) and res_alpha <= 1.60
    else:
        s1_edge = (fbps >= 1.50 or fz30 >= 1.40 or (ofi >= 0.55 and fbps >= 0.50)) and res_alpha >= -1.60
    s1_ok = s1_win and s1_edge and park <= 2.25

    chosen = None
    if s4_ok and sess == "ASIA":
        chosen = "S4_ASIA_RANGE_REVERT"
    elif s2_ok:
        chosen = "S2_MTF_4H_SWING_CONT"
    elif s1_ok:
        chosen = "S1_NY_PM_FUNDING_DRIFT"
    elif s4_ok:
        chosen = "S4_ASIA_RANGE_REVERT"
    else:
        blocks.append(f"П2: слабкий S1/S2/S4 (fBps={fbps:+.2f}, fZ={fz30:+.2f})")

    # Правка 3: заборона SHORT проти бичачого BTC та жорсткий NY_OPEN
    if d == "SHORT" and btc_reg > 0.5 and btc_tr > 0.25:
        blocks.append(f"П3: SHORT проти бичачого BTC (btcTr={btc_tr:+.2f})")
    if sess == "NY_OPEN" and (float(rec.get("aiProb", 0.0)) < 0.625 or float(rec.get("expectedEvR", 0.0)) < 0.15):
        blocks.append(f"П3: слабкий NY_OPEN (p={rec.get('aiProb', 0.0):.3f}, ev={rec.get('expectedEvR', 0.0):+.2f})")

    # Правка 5: захист від входу за ціною за SL або невалідного сетапу
    ue = float(rec.get("userEntryPrice", 0.0) or 0.0)
    sl = float(rec.get("slPrice", 0.0) or 0.0)
    if ue > 0.0 and sl > 0.0:
        if (d == "LONG" and ue <= sl) or (d == "SHORT" and ue >= sl):
            blocks.append(f"П5: ціна входу ({ue}) вже за SL ({sl})")
    if not rec.get("setupValid", True):
        blocks.append("П5: setupValid=false")

    return chosen, blocks


def main():
    parser = argparse.ArgumentParser(description="Перевірка реального журналу телефона на фільтрах v26.8 (UA)")
    parser.add_argument("journal_json", help="Шлях до експорту mexc_ai_*_experience_*.json")
    args = parser.parse_args()

    with open(args.journal_json, "r", encoding="utf-8") as f:
        data = json.load(f)

    records = data.get("experienceLog", [])
    print(f"=== Чесний повторний прогін {len(records)} реальних записів журналу (v26.8) ===")
    kept_w = kept_l = blk_w = blk_l = 0
    kept_r = kept_usd = 0.0

    for rec in records:
        chosen, blocks = evaluate_record_v268(rec)
        ok = len(blocks) == 0
        st = rec.get("status", "")
        pr = float(rec.get("pnlR", 0.0))
        pu = float(rec.get("pnlUsdt", 0.0))
        if st == "WIN":
            if ok:
                kept_w += 1; kept_r += pr; kept_usd += pu
            else:
                blk_w += 1
        elif st == "LOSS":
            if ok:
                kept_l += 1; kept_r += pr; kept_usd += pu
            else:
                blk_l += 1
        verdict = f"ПРОЙШЛА ({chosen})" if ok else "ЗАБЛОКОВАНО -> " + "; ".join(blocks)
        print(f"  {rec['symbol']:10s} {rec['direction']:5s} {st:11s} {pr:+6.3f}R (${pu:+6.2f}) | {verdict}")

    print("-" * 92)
    print(f"Закриті угоди: залишено {kept_w}W / {kept_l}L (NetR={kept_r:+.3f}R, Net$=${kept_usd:+.2f}) | відсіяно {blk_w}W / {blk_l}L")


if __name__ == "__main__":
    main()
