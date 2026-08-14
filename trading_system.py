#!/usr/bin/env python3
"""
TRADING SYSTEM v3 — Hyperliquid-only. Satu script, jalan SETIAP HARI.

Perubahan besar dari v2: universe = apa yang BISA DI-TRADE di Hyperliquid.
Semua data (universe, candle, funding, OI, spread) dari HL, karena eksekusinya
di HL. ATR dan spread dari book OKX tidak mewakili apa yang akan dihadapi.

  LAPIS W (mingguan, otomatis) : screen seluruh perp HL -> watchlist 3 LONG + 3 SHORT
  LAPIS D (harian, selalu)     : gate kelayakan per gaya + spread dari book HL
  LAPIS M (harian, selalu)     : konteks makro

Output harian: daily-YYYY-MM-DD.md   <- upload ke Claude.ai

Paksa screen ulang:  python trading_system.py --weekly
"""

import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from statistics import median
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# ----------------------------------------------------------------------
# KONFIG
# ----------------------------------------------------------------------
OUT_DIR = os.environ.get("SYSTEM_DIR", ".")
NOW = datetime.now(timezone.utc)
TODAY = NOW.strftime("%Y-%m-%d")
NOW_MS = int(NOW.timestamp() * 1000)
DAY_MS = 86_400_000

WEEKLY_INTERVAL_DAYS = 7
MIN_VOL_USD_24H = 5_000_000    # HL lebih kecil dari OKX; ambang diturunkan
MIN_OI_USD = 1_000_000         # book terlalu kecil = tidak bisa dieksekusi
MIN_CANDLES = 65
RS_LONG, RS_SHORT = 30, 7
SUPPLY_RATIO_MIN = 0.50
FUNDING_8H_EXTREME = 0.0005
OI_DELTA_BAND = 0.05

REQUIRE_RS_AGREEMENT = True
INVALID_TOLERANCE = 0.005

# --- gate kelayakan (fee Hyperliquid, bukan Bybit) ---
FEE_TAKER_RT = 0.0009          # HL taker ~0,045% x2
FEE_MAKER_RT = 0.0003          # HL maker ~0,015% x2
SCALP_ATR15_TAKER = 0.0045     # 5x fee taker
SCALP_ATR15_MAKER = 0.0015     # 5x fee maker
DAY_ADR_MIN = 0.020
SPREAD_MAX = 0.0005
SWING_HOLD_DAYS = 10
SWING_FUNDING_MAX = 0.010
ATR_PERIOD = 14

BENCHMARK = "BTC"
HL = "https://api.hyperliquid.xyz/info"
CG = "https://api.coingecko.com/api/v3"

# Kelas aset non-crypto yang dilisting HL (saham/ETF/komoditas tokenized).
# Tidak dibuang — tapi benchmark dilaporkan terpisah, karena median universe
# yang tercampur bukan patokan yang sah untuk menguji screener crypto.
NON_CRYPTO_HINT = {
    "XAU", "XAG", "CL", "NG", "SPX", "QQQ", "SOXL", "EWY",
    "NVDA", "TSLA", "GOOGL", "AMD", "MU", "INTC", "MRVL", "AAOI", "NBIS",
    "MSTR", "CRCL", "PLTR", "CRWV", "WDC", "SNDK", "SKHYNIX", "SAMSUNG",
    "DRAM", "SPCX", "ROBO", "META", "AAPL", "MSFT", "AMZN", "COIN", "HOOD",
}


# ----------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------
def http_get(url, retries=3, timeout=20):
    for a in range(retries):
        try:
            req = Request(url, headers={"User-Agent": "trading-system/3.0"})
            with urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except (URLError, HTTPError, json.JSONDecodeError, TimeoutError) as e:
            if a == retries - 1:
                print(f"[FAIL] GET {url} -> {e}", file=sys.stderr)
                return None
            time.sleep(2 * (a + 1))
    return None


def hl_post(payload, retries=3, timeout=25):
    body = json.dumps(payload).encode()
    hdr = {"Content-Type": "application/json", "User-Agent": "trading-system/3.0"}
    for a in range(retries):
        try:
            with urlopen(Request(HL, data=body, headers=hdr), timeout=timeout) as r:
                return json.loads(r.read().decode())
        except (URLError, HTTPError, json.JSONDecodeError, TimeoutError) as e:
            if a == retries - 1:
                print(f"[FAIL] POST {payload.get('type')} -> {e}", file=sys.stderr)
                return None
            time.sleep(2 * (a + 1))
    return None


# ----------------------------------------------------------------------
# UTIL
# ----------------------------------------------------------------------
def fmt(v, pct=True, dec=2):
    if v is None:
        return "[N/A]"
    return f"{v*100:.{dec}f}%" if pct else f"{v:,.2f}"


def pct_change(series, n):
    if len(series) <= n or series[n] == 0:
        return None
    return series[0] / series[n] - 1


def is_crypto(coin):
    return coin.upper() not in NON_CRYPTO_HINT


# ----------------------------------------------------------------------
# HYPERLIQUID — universe
# ----------------------------------------------------------------------
def hl_universe():
    """
    metaAndAssetCtxs: satu panggilan -> semua perp + funding, OI, volume, harga.
    funding HL adalah rate PER JAM -> dikali 8 agar sebanding basis 8 jam.
    """
    d = hl_post({"type": "metaAndAssetCtxs"})
    if not isinstance(d, list) or len(d) < 2:
        sys.exit("[ABORT] metaAndAssetCtxs gagal — tidak ada universe.")
    meta, ctxs = d[0], d[1]
    uni = meta.get("universe", []) if isinstance(meta, dict) else []
    out = []
    for m, c in zip(uni, ctxs):
        name = m.get("name")
        if not name or m.get("isDelisted"):
            continue
        try:
            mark = float(c.get("markPx") or 0)
            oracle = float(c.get("oraclePx") or 0)
            prev = float(c.get("prevDayPx") or 0)
            fh = float(c.get("funding") or 0)
            oi = float(c.get("openInterest") or 0)
            vlm = float(c.get("dayNtlVlm") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if mark <= 0:
            continue
        out.append({
            "coin": name.upper(),
            "last": mark,
            "oracle": oracle,
            "chg24": (mark / prev - 1) if prev > 0 else None,
            "funding_8h": fh * 8,
            "funding_apr": fh * 24 * 365,
            "oi_usd": oi * (oracle if oracle > 0 else mark),
            "vol_usd": vlm,
            "premium": (mark / oracle - 1) if oracle > 0 else None,
            "max_lev": m.get("maxLeverage"),
        })
    return out


def hl_candles(coin, interval, n_bars):
    """Ambil n_bars terakhir. Kembali list dict, index 0 = TERBARU."""
    ms = {"15m": 900_000, "1h": 3_600_000, "1d": DAY_MS}[interval]
    start = NOW_MS - ms * (n_bars + 5)
    d = hl_post({"type": "candleSnapshot",
                 "req": {"coin": coin, "interval": interval,
                         "startTime": start, "endTime": NOW_MS}})
    if not isinstance(d, list) or not d:
        return None
    out = []
    for c in d:
        try:
            out.append({"t": int(c["t"]), "o": float(c["o"]), "h": float(c["h"]),
                        "l": float(c["l"]), "c": float(c["c"]), "v": float(c["v"])})
        except (TypeError, ValueError, KeyError):
            continue
    if not out:
        return None
    out.sort(key=lambda x: x["t"], reverse=True)   # HL kirim terlama dulu
    return out


def hl_spread(coin):
    """Spread dari book HL — inilah yang benar-benar akan kamu hadapi."""
    d = hl_post({"type": "l2Book", "coin": coin})
    try:
        bids, asks = d["levels"][0], d["levels"][1]
        bid, ask = float(bids[0]["px"]), float(asks[0]["px"])
        mid = (bid + ask) / 2
        return ((ask - bid) / mid) if mid > 0 else None
    except (TypeError, ValueError, KeyError, IndexError):
        return None


# ----------------------------------------------------------------------
# INDIKATOR
# ----------------------------------------------------------------------
def atr_pct(candles, period=ATR_PERIOD):
    if not candles or len(candles) < period + 1:
        return None
    trs = []
    for i in range(period):
        cur, prev = candles[i], candles[i + 1]
        trs.append(max(cur["h"] - cur["l"],
                       abs(cur["h"] - prev["c"]),
                       abs(cur["l"] - prev["c"])))
    last = candles[0]["c"]
    return (sum(trs) / period) / last if last > 0 else None


def adr_pct(daily, days=14):
    if not daily or len(daily) < days:
        return None
    v = [(d["h"] - d["l"]) / d["c"] for d in daily[:days] if d["c"] > 0]
    return sum(v) / len(v) if v else None


def vol_ratio(daily, days=20):
    if not daily or len(daily) < days + 1:
        return None
    avg = sum(d["v"] for d in daily[1:days + 1]) / days
    return daily[0]["v"] / avg if avg > 0 else None


# ----------------------------------------------------------------------
# SUPPLY
# ----------------------------------------------------------------------
def get_supply():
    d = http_get(f"{CG}/coins/markets?vs_currency=usd&order=market_cap_desc"
                 f"&per_page=250&page=1&sparkline=false")
    if not isinstance(d, list):
        print("[WARN] CoinGecko gagal — supply kosong.", file=sys.stderr)
        return {}
    out = {}
    for c in d:
        s = (c.get("symbol") or "").upper()
        if not s or s in out:
            continue
        circ, tot = c.get("circulating_supply"), c.get("total_supply")
        out[s] = {"supply_ratio": (circ / tot) if (circ and tot and tot > 0) else None,
                  "mcap": c.get("market_cap")}
    return out


# ----------------------------------------------------------------------
# STATE
# ----------------------------------------------------------------------
def _snaps(prefix):
    try:
        return sorted(f for f in os.listdir(OUT_DIR)
                      if f.startswith(prefix) and f.endswith(".json"))
    except OSError:
        return []


def load_snapshot(prefix, exclude_today=True):
    fs = [f for f in _snaps(prefix) if not (exclude_today and TODAY in f)]
    if not fs:
        return {}, None
    try:
        with open(os.path.join(OUT_DIR, fs[-1]), encoding="utf-8") as fh:
            return json.load(fh), fs[-1]
    except (OSError, json.JSONDecodeError):
        return {}, None


def save_snapshot(prefix, data):
    p = os.path.join(OUT_DIR, f"{prefix}{TODAY}.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    return p


def weekly_due(force=False):
    if force:
        return True, "dipaksa via --weekly"
    fs = _snaps("oi-weekly-")
    if not fs:
        return True, "belum pernah ada screen mingguan"
    try:
        last = datetime.strptime(fs[-1][len("oi-weekly-"):-len(".json")], "%Y-%m-%d")
    except ValueError:
        return True, "nama snapshot tidak terbaca"
    age = (NOW.date() - last.date()).days
    if age >= WEEKLY_INTERVAL_DAYS:
        return True, f"screen terakhir {age} hari lalu"
    return False, f"screen terakhir {age} hari lalu (jadwal tiap {WEEKLY_INTERVAL_DAYS} hari)"


def load_watchlist():
    p = os.path.join(OUT_DIR, "watchlist.json")
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def save_watchlist(wl):
    p = os.path.join(OUT_DIR, "watchlist.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(wl, fh, indent=1)
    return p


# ----------------------------------------------------------------------
# KLASIFIKASI
# ----------------------------------------------------------------------
def classify(rs_7d, oi_delta, funding_8h):
    if rs_7d is None:
        return "NO_DATA"
    if rs_7d > 0:
        if funding_8h is not None and funding_8h > FUNDING_8H_EXTREME:
            return "SQUEEZE"
        if oi_delta is None:
            return "TENTATIF"
        if oi_delta > OI_DELTA_BAND:
            return "RS_ASLI"
        if oi_delta < -OI_DELTA_BAND:
            return "SQUEEZE"
        return "NETRAL"
    if rs_7d < 0:
        if funding_8h is not None and funding_8h < -FUNDING_8H_EXTREME:
            return "SHORT_CROWDED"
        if oi_delta is None:
            return "TENTATIF"
        if oi_delta > OI_DELTA_BAND:
            return "DISTRIBUSI"
        if oi_delta < -OI_DELTA_BAND:
            return "KAPITULASI"
        return "NETRAL"
    return "NETRAL"


# ======================================================================
# LAPIS W
# ======================================================================
def run_weekly(uni, supply):
    print(f"[W] screen {len(uni)} perp Hyperliquid ...", file=sys.stderr)

    btc = hl_candles(BENCHMARK, "1d", 100)
    if not btc:
        sys.exit("[ABORT] candle BTC gagal.")
    btc_close = {datetime.fromtimestamp(c["t"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d"):
                 c["c"] for c in btc}

    prev_oi, prev_file = load_snapshot("oi-weekly-")
    print(f"[W] baseline OI: {prev_file or '[belum ada -> TENTATIF]'}", file=sys.stderr)

    rows = []
    for i, u in enumerate(uni, 1):
        if i % 25 == 0:
            print(f"[W] {i}/{len(uni)}", file=sys.stderr)
        if u["coin"] == BENCHMARK:
            continue
        d = hl_candles(u["coin"], "1d", 100)
        time.sleep(0.12)
        if not d:
            continue
        closes = {datetime.fromtimestamp(x["t"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d"):
                  x["c"] for x in d}
        common = sorted(set(closes) & set(btc_close), reverse=True)
        if len(common) < MIN_CANDLES:
            continue
        ratio = [closes[k] / btc_close[k] for k in common if btc_close[k] != 0]
        usd = [closes[k] for k in common]
        if len(ratio) < MIN_CANDLES:
            continue

        s = supply.get(u["coin"], {})
        sr = s.get("supply_ratio")
        oi_prev = prev_oi.get(u["coin"])
        oi_delta = (u["oi_usd"] / oi_prev - 1) if (u["oi_usd"] and oi_prev) else None
        rs7 = pct_change(ratio, RS_SHORT)

        rows.append({
            "coin": u["coin"], "harga_usd": u["last"], "btc_usd": btc_close[common[0]],
            "vol_usd_24h": u["vol_usd"], "oi_usd": u["oi_usd"],
            "rs_30d": pct_change(ratio, RS_LONG), "rs_7d": rs7,
            "usd_30d": pct_change(usd, RS_LONG), "usd_7d": pct_change(usd, RS_SHORT),
            "higher_low": min(ratio[0:30]) > min(ratio[30:60]),
            "funding_8h": u["funding_8h"], "funding_apr": u["funding_apr"],
            "oi_delta_wow": oi_delta, "supply_ratio": sr,
            "is_crypto": is_crypto(u["coin"]), "max_lev": u["max_lev"],
            "klasifikasi": classify(rs7, oi_delta, u["funding_8h"]),
            "lolos_likuiditas": (u["vol_usd"] >= MIN_VOL_USD_24H
                                 and u["oi_usd"] >= MIN_OI_USD),
            "supply_checked": sr is not None,
            "flag_dilusi": (sr is not None and sr < SUPPLY_RATIO_MIN),
        })

    if not rows:
        sys.exit("[ABORT] tidak ada baris valid.")

    # --- benchmark: dipisah crypto vs non-crypto ---
    def med(key, only=None):
        v = [r[key] for r in rows if r[key] is not None
             and (only is None or r["is_crypto"] == only)]
        return median(v) if v else None

    bs = [btc_close[k] for k in sorted(btc_close, reverse=True)]

    pool = [r for r in rows if r["lolos_likuiditas"]
            and r["rs_30d"] is not None and not r["flag_dilusi"]]
    pool.sort(key=lambda r: r["rs_30d"], reverse=True)
    q = max(1, len(pool) // 5)
    top, bot = pool[:q], pool[-q:]

    n_t, n_b = len(top), len(bot)
    if REQUIRE_RS_AGREEMENT:
        top = [r for r in top if r["rs_7d"] is not None and r["rs_7d"] > 0]
        bot = [r for r in bot if r["rs_7d"] is not None and r["rs_7d"] < 0]

    PL = {"RS_ASLI": 0, "TENTATIF": 1, "NETRAL": 2, "SQUEEZE": 3}
    PS = {"DISTRIBUSI": 0, "TENTATIF": 1, "NETRAL": 2, "KAPITULASI": 3, "SHORT_CROWDED": 4}
    longs = sorted(top, key=lambda r: (PL.get(r["klasifikasi"], 9),
                                       0 if r["higher_low"] else 1, -(r["rs_30d"] or 0)))[:3]
    shorts = sorted(bot, key=lambda r: (PS.get(r["klasifikasi"], 9),
                                        1 if r["higher_low"] else 0, (r["rs_30d"] or 0)))[:3]

    fields = ["coin", "harga_usd", "vol_usd_24h", "oi_usd", "rs_30d", "rs_7d",
              "usd_30d", "usd_7d", "higher_low", "funding_8h", "funding_apr",
              "oi_delta_wow", "supply_ratio", "supply_checked", "is_crypto",
              "max_lev", "klasifikasi", "lolos_likuiditas", "flag_dilusi"]
    csv_path = os.path.join(OUT_DIR, f"screener-{TODAY}.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows, key=lambda x: (x["rs_30d"] is None, -(x["rs_30d"] or 0))):
            w.writerow(r)

    save_snapshot("oi-weekly-", {r["coin"]: r["oi_usd"] for r in rows if r.get("oi_usd")})

    wl = {"generated": TODAY, "coins": []}
    for r in longs + shorts:
        wl["coins"].append({
            "coin": r["coin"], "sisi": "LONG" if r in longs else "SHORT",
            "price_at_selection": r["harga_usd"], "btc_at_selection": r["btc_usd"],
            "rs_30d_at_selection": r["rs_30d"],
            "klasifikasi_at_selection": r["klasifikasi"],
            "is_crypto": r["is_crypto"],
        })
    save_watchlist(wl)

    return {
        "rows": rows, "longs": longs, "shorts": shorts,
        "med_7d_all": med("usd_7d"), "med_30d_all": med("usd_30d"),
        "med_7d_crypto": med("usd_7d", True), "med_30d_crypto": med("usd_30d", True),
        "med_7d_non": med("usd_7d", False), "med_30d_non": med("usd_30d", False),
        "btc_7d": pct_change(bs, RS_SHORT), "btc_30d": pct_change(bs, RS_LONG),
        "csv": os.path.basename(csv_path), "n_valid": len(rows),
        "n_crypto": sum(1 for r in rows if r["is_crypto"]),
        "pool": len(pool), "q": q,
        "dropped_long": n_t - len(top), "dropped_short": n_b - len(bot),
        "n_no_supply": sum(1 for r in rows if not r["supply_checked"]),
        "baseline": prev_file,
    }


# ======================================================================
# LAPIS D
# ======================================================================
def verdict_scalp(a15, spread):
    if a15 is None:
        return "?", "data ATR 15m tidak ada"
    if spread is not None and spread > SPREAD_MAX:
        return "TIDAK", f"spread {fmt(spread,dec=3)} terlalu lebar"
    if a15 >= SCALP_ATR15_TAKER:
        return "OK", "cukup untuk taker maupun maker"
    if a15 >= SCALP_ATR15_MAKER:
        return "MAKER ONLY", "taker akan memakan sebagian besar edge"
    return "TIDAK", f"ATR 15m {fmt(a15)} di bawah ambang maker {fmt(SCALP_ATR15_MAKER)}"


def verdict_day(adr):
    if adr is None:
        return "?", "data ADR tidak ada"
    if adr >= DAY_ADR_MIN:
        return "OK", f"rentang harian {fmt(adr)}"
    return "TIDAK", f"rentang harian {fmt(adr)} di bawah {fmt(DAY_ADR_MIN)}"


def verdict_swing(funding_8h, sisi):
    if funding_8h is None:
        return "?", "funding tidak diketahui"
    cost = funding_8h * 3 * SWING_HOLD_DAYS
    borne = cost if sisi == "LONG" else -cost
    if borne > SWING_FUNDING_MAX:
        return "MAHAL", f"funding {SWING_HOLD_DAYS} hari ≈ {fmt(borne)} ditanggung kamu"
    if borne < 0:
        return "OK", f"funding justru membayar kamu ≈ {fmt(-borne)}"
    return "OK", f"funding {SWING_HOLD_DAYS} hari ≈ {fmt(borne)}"


def run_daily(watchlist, uni_map):
    prev_oi, prev_file = load_snapshot("oi-daily-")
    coins = watchlist.get("coins", [])
    same_day = watchlist.get("generated") == TODAY
    btc_now = uni_map.get(BENCHMARK, {}).get("last")
    out = []

    for w in coins:
        coin = w["coin"]
        u = uni_map.get(coin, {})
        c15 = hl_candles(coin, "15m", 60); time.sleep(0.1)
        c1h = hl_candles(coin, "1h", 60); time.sleep(0.1)
        c1d = hl_candles(coin, "1d", 30); time.sleep(0.1)
        spread = hl_spread(coin); time.sleep(0.1)

        last = u.get("last")
        rs_since = None
        p0, b0 = w.get("price_at_selection"), w.get("btc_at_selection")
        if last and btc_now and p0 and b0 and p0 > 0 and b0 > 0:
            rs_since = (last / p0) / (btc_now / b0) - 1

        if same_day:
            status = "baru"
        elif rs_since is None:
            status = "?"
        elif w["sisi"] == "LONG":
            status = "INVALID" if rs_since < -INVALID_TOLERANCE else "aktif"
        else:
            status = "INVALID" if rs_since > INVALID_TOLERANCE else "aktif"

        oi_usd = u.get("oi_usd")
        oi_prev = prev_oi.get(coin)
        oi_d = (oi_usd / oi_prev - 1) if (oi_usd and oi_prev) else None

        a15, adr = atr_pct(c15), adr_pct(c1d)
        vs, vsn = verdict_scalp(a15, spread)
        vd, vdn = verdict_day(adr)
        vw, vwn = verdict_swing(u.get("funding_8h"), w["sisi"])

        out.append({
            **w, "last": last, "atr15": a15, "atr1h": atr_pct(c1h), "adr": adr,
            "spread": spread, "vol_ratio": vol_ratio(c1d), "chg24": u.get("chg24"),
            "funding_8h": u.get("funding_8h"), "funding_apr": u.get("funding_apr"),
            "premium": u.get("premium"), "max_lev": u.get("max_lev"),
            "oi_usd": oi_usd, "oi_delta_dod": oi_d, "rs_since": rs_since,
            "status": status,
            "scalp": vs, "scalp_note": vsn, "day": vd, "day_note": vdn,
            "swing": vw, "swing_note": vwn,
        })

    save_snapshot("oi-daily-", {r["coin"]: r["oi_usd"] for r in out if r.get("oi_usd")})
    return out, prev_file


# ======================================================================
# LAPIS M
# ======================================================================
def run_macro(uni):
    g = http_get(f"{CG}/global")
    glob = {}
    if g and isinstance(g, dict) and "data" in g:
        d = g["data"]
        glob = {"mcap": d.get("total_market_cap", {}).get("usd"),
                "mcap_chg": d.get("market_cap_change_percentage_24h_usd"),
                "btc_d": d.get("market_cap_percentage", {}).get("btc"),
                "eth_d": d.get("market_cap_percentage", {}).get("eth")}
    liq = [u for u in uni if u["chg24"] is not None and u["vol_usd"] >= MIN_VOL_USD_24H]
    liq.sort(key=lambda x: x["chg24"], reverse=True)
    tot_oi = sum(u["oi_usd"] for u in uni if u["oi_usd"])
    tot_vol = sum(u["vol_usd"] for u in uni)
    return glob, liq[:5], liq[-5:], tot_oi, tot_vol


# ======================================================================
# OUTPUT
# ======================================================================
def write_md(weekly, daily, prev_daily, glob, gainers, losers, tot_oi, tot_vol, why, n_uni):
    m = [f"# DAILY SYSTEM — {TODAY}", "",
         "Venue: **Hyperliquid** · universe = seluruh perp yang bisa di-trade di sana.", "",
         f"Lapis mingguan: **{'DIJALANKAN' if weekly else 'dilewati'}** — {why}", ""]

    m += ["## 1. KONTEKS PASAR", ""]
    if glob:
        m += ["| Metrik | Nilai |", "|---|---|"]
        m.append(f"| Total Market Cap | ${glob['mcap']:,.0f} |" if glob.get("mcap") else "| Total Market Cap | [N/A] |")
        m.append(f"| Perubahan 24h | {glob['mcap_chg']:.2f}% |" if glob.get("mcap_chg") is not None else "| Perubahan 24h | [N/A] |")
        m.append(f"| BTC Dominance | {glob['btc_d']:.2f}% |" if glob.get("btc_d") else "| BTC Dominance | [N/A] |")
        m.append(f"| ETH Dominance | {glob['eth_d']:.2f}% |" if glob.get("eth_d") else "| ETH Dominance | [N/A] |")
    m += ["", f"Hyperliquid: {n_uni} perp aktif · OI total ${tot_oi:,.0f} · volume 24h ${tot_vol:,.0f}", ""]
    m += ["**Top 5 naik / turun 24h:**", "", "| Naik | % | Turun | % |", "|---|---|---|---|"]
    for a, b in zip(gainers, reversed(losers)):
        m.append(f"| {a['coin']} | {a['chg24']*100:+.2f}% | {b['coin']} | {b['chg24']*100:+.2f}% |")
    m.append("")

    m += ["## 2. WATCHLIST — GATE KELAYAKAN HARI INI", ""]
    if not daily:
        m.append("[TIDAK ADA WATCHLIST] jalankan `--weekly`.")
    else:
        m += ["| Coin | Sisi | Aset | Status | SCALP | DAY | SWING |",
              "|---|---|---|---|---|---|---|"]
        for d in daily:
            m.append(f"| {d['coin']} | {d['sisi']} | "
                     f"{'crypto' if d.get('is_crypto', True) else 'non-crypto'} | "
                     f"{d['status']} | {d['scalp']} | {d['day']} | {d['swing']} |")
        m += ["", "### Detail per coin", ""]
        for d in daily:
            m += [f"#### {d['coin']} — {d['sisi']} · {d['status']}", "",
                  "| Metrik | Nilai | |", "|---|---|---|"]
            m.append(f"| Harga | {d['last']:,.6f} | 24h {fmt(d['chg24'])} |" if d.get("last") else "| Harga | [N/A] | |")
            m.append(f"| ATR 15m | {fmt(d['atr15'])} | ambang maker {fmt(SCALP_ATR15_MAKER)} |")
            m.append(f"| ATR 1H | {fmt(d['atr1h'])} | |")
            m.append(f"| ADR 14d | {fmt(d['adr'])} | ambang day {fmt(DAY_ADR_MIN)} |")
            m.append(f"| Spread (book HL) | {fmt(d['spread'],dec=3)} | maks {fmt(SPREAD_MAX,dec=3)} |")
            m.append(f"| Volume vs 20d | {fmt(d['vol_ratio'],pct=False)}x | |")
            m.append(f"| Funding 8h | {fmt(d['funding_8h'],dec=4)} | APR {fmt(d['funding_apr'])} |")
            m.append(f"| Premium mark/oracle | {fmt(d['premium'],dec=3)} | |")
            m.append(f"| OI | ${d['oi_usd']:,.0f} | Δ harian {fmt(d['oi_delta_dod'])} |" if d.get("oi_usd") else "| OI | [N/A] | |")
            m.append(f"| Leverage maks | {d.get('max_lev') or '[N/A]'}x | |")
            m.append(f"| RS sejak seleksi | {fmt(d['rs_since'])} | vs BTC |")
            m += ["",
                  f"- **SCALP {d['scalp']}** — {d['scalp_note']}",
                  f"- **DAY {d['day']}** — {d['day_note']}",
                  f"- **SWING {d['swing']}** — {d['swing_note']}", ""]

    if weekly:
        w = weekly
        m += ["## 3. SCREEN MINGGUAN (baru)", "", "### Benchmark", "",
              "| Pembanding | 7d | 30d |", "|---|---|---|",
              f"| Median crypto | {fmt(w['med_7d_crypto'])} | {fmt(w['med_30d_crypto'])} |",
              f"| Median non-crypto | {fmt(w['med_7d_non'])} | {fmt(w['med_30d_non'])} |",
              f"| Median semua | {fmt(w['med_7d_all'])} | {fmt(w['med_30d_all'])} |",
              f"| BTC | {fmt(w['btc_7d'])} | {fmt(w['btc_30d'])} |", "",
              "> Pakai **median crypto** untuk menilai finalis crypto, dan median non-crypto",
              "> untuk finalis saham/komoditas. Median gabungan bisa menyesatkan kalau satu",
              "> kelas aset bergerak jauh berbeda dari yang lain.", "",
              f"Universe: {w['n_valid']} valid ({w['n_crypto']} crypto) · "
              f"pool lolos gate: {w['pool']} · kuintil: {w['q']}", "",
              f"Baseline OI: {w['baseline'] or '[belum ada -> TENTATIF]'}", ""]
        if w["n_no_supply"]:
            m += [f"⚠ **{w['n_no_supply']} coin tanpa data supply** — lapis 4 tidak diperiksa. "
                  "Kolom `supply_checked` di CSV menandai mana saja.", ""]
        if w["dropped_long"] or w["dropped_short"]:
            m += [f"Syarat kesesuaian arah membuang {w['dropped_long']} kandidat LONG dan "
                  f"{w['dropped_short']} kandidat SHORT dari kuintil.", ""]
        for title, items in [("LONG — kuintil RS teratas", w["longs"]),
                             ("SHORT — kuintil RS terbawah", w["shorts"])]:
            m += [f"### {title}", ""]
            if not items:
                m += ["**TIDAK ADA KANDIDAT** — hasil yang sah, bukan error.", ""]
                continue
            m += ["| # | Coin | Aset | RS 30d | RS 7d | HL | Funding 8h | OI Δ WoW | Klasifikasi |",
                  "|---|---|---|---|---|---|---|---|---|"]
            for i, r in enumerate(items, 1):
                m.append(f"| {i} | {r['coin']} | {'crypto' if r['is_crypto'] else 'non-crypto'} | "
                         f"{fmt(r['rs_30d'])} | {fmt(r['rs_7d'])} | "
                         f"{'ya' if r['higher_low'] else 'tidak'} | "
                         f"{fmt(r['funding_8h'],dec=4)} | {fmt(r['oi_delta_wow'])} | "
                         f"{r['klasifikasi']} |")
            m.append("")
        m += [f"Universe penuh: `{w['csv']}`", ""]

    m += ["## 4. CATATAN RUN", "",
          f"- Baseline OI harian: {prev_daily or '[belum ada]'}",
          "- Semua data dari Hyperliquid: universe, candle, funding, OI, spread.",
          "- Funding HL per jam sudah dikali 8 (basis 8 jam).",
          f"- Fee HL: taker {fmt(FEE_TAKER_RT,dec=3)} · maker {fmt(FEE_MAKER_RT,dec=3)} round-trip.",
          f"- Ambang scalp: taker {fmt(SCALP_ATR15_TAKER)} · maker {fmt(SCALP_ATR15_MAKER)} (5× fee).",
          f"- Gate likuiditas: volume ≥ ${MIN_VOL_USD_24H:,.0f} DAN OI ≥ ${MIN_OI_USD:,.0f}.",
          f"- Status: `baru` = watchlist dibuat hari ini · `INVALID` = RS berbalik "
          f"melewati toleransi {fmt(INVALID_TOLERANCE)}.", ""]

    path = os.path.join(OUT_DIR, f"daily-{TODAY}.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(m) + "\n")
    return path


# ======================================================================
# MAIN
# ======================================================================
def main():
    force = "--weekly" in sys.argv
    due, why = weekly_due(force)
    print(f"# TRADING SYSTEM v3 (Hyperliquid) — {TODAY}", file=sys.stderr)
    print(f"[cek] lapis mingguan: {'JALAN' if due else 'lewat'} ({why})", file=sys.stderr)

    print("[data] universe Hyperliquid ...", file=sys.stderr)
    uni = hl_universe()
    print(f"       {len(uni)} perp aktif", file=sys.stderr)
    uni_map = {u["coin"]: u for u in uni}

    weekly = None
    if due:
        weekly = run_weekly(uni, get_supply())

    wl = load_watchlist()
    if not wl:
        sys.exit("[ABORT] watchlist tidak ada. Jalankan: python trading_system.py --weekly")

    print("[D] gate kelayakan harian ...", file=sys.stderr)
    daily, prev_daily = run_daily(wl, uni_map)

    print("[M] konteks makro ...", file=sys.stderr)
    glob, gain, lose, tot_oi, tot_vol = run_macro(uni)

    path = write_md(weekly, daily, prev_daily, glob, gain, lose,
                    tot_oi, tot_vol, why, len(uni))
    print(f"\nSELESAI -> {path}", file=sys.stderr)


if __name__ == "__main__":
    main()
