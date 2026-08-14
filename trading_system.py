#!/usr/bin/env python3
"""
TRADING SYSTEM — satu script, jalan SETIAP HARI.

Script yang menentukan kadensi, bukan kamu.

  LAPIS W (mingguan, otomatis)  : screen 100 coin -> watchlist 3 LONG + 3 SHORT
                                  hanya jalan kalau screen terakhir >= 7 hari lalu
  LAPIS D (harian, selalu)      : gate kelayakan per gaya untuk watchlist
  LAPIS M (harian, selalu)      : konteks makro singkat

Output harian: daily-YYYY-MM-DD.md   <- ini yang kamu upload ke Claude.ai

Snapshot OI dipisah dua jalur supaya delta mingguan tidak rusak oleh run harian:
  oi-weekly-YYYY-MM-DD.json  -> pembanding lapis W
  oi-daily-YYYY-MM-DD.json   -> pembanding lapis D

Paksa screen ulang di luar jadwal:  python3 trading_system.py --weekly
"""

import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from statistics import median
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# ----------------------------------------------------------------------
# KONFIG
# ----------------------------------------------------------------------
OUT_DIR = os.environ.get("SYSTEM_DIR", ".")
NOW = datetime.now(timezone.utc)
TODAY = NOW.strftime("%Y-%m-%d")

WEEKLY_INTERVAL_DAYS = 7
TOP_N = 100
MIN_VOL_USD_24H = 20_000_000
MIN_CANDLES = 65
RS_LONG, RS_SHORT = 30, 7
SUPPLY_RATIO_MIN = 0.50
FUNDING_8H_EXTREME = 0.0005
OI_DELTA_BAND = 0.05

# --- gate kelayakan harian ---
FEE_TAKER_RT = 0.0011          # Bybit taker round-trip
FEE_MAKER_RT = 0.0004          # Bybit maker round-trip
SCALP_ATR15_TAKER = 0.0055     # 5x fee taker
SCALP_ATR15_MAKER = 0.0020     # 5x fee maker
DAY_ADR_MIN = 0.020            # rentang harian minimum untuk day trade
SPREAD_MAX = 0.0005            # spread maksimum yang wajar
SWING_HOLD_DAYS = 10           # asumsi lama tahan untuk proyeksi funding
SWING_FUNDING_MAX = 0.010      # biaya funding 10 hari > 1% = mahal
ATR_PERIOD = 14

# --- aturan seleksi ---
REQUIRE_RS_AGREEMENT = True    # kandidat LONG wajib rs_7d > 0, SHORT wajib rs_7d < 0
INVALID_TOLERANCE = 0.005      # toleransi 0,5% sebelum status INVALID dinyalakan

STABLES = {"USDC", "USDT", "DAI", "FDUSD", "TUSD", "USDE", "PYUSD"}
BENCHMARK = "BTC-USDT-SWAP"
OKX = "https://www.okx.com"
HL = "https://api.hyperliquid.xyz/info"
CG = "https://api.coingecko.com/api/v3"


# ----------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------
def http_get(url, retries=3, timeout=20):
    for a in range(retries):
        try:
            req = Request(url, headers={"User-Agent": "trading-system/1.0"})
            with urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except (URLError, HTTPError, json.JSONDecodeError, TimeoutError) as e:
            if a == retries - 1:
                print(f"[FAIL] GET {url} -> {e}", file=sys.stderr)
                return None
            time.sleep(2 * (a + 1))
    return None


def http_post(url, payload, retries=3, timeout=20):
    body = json.dumps(payload).encode()
    hdr = {"Content-Type": "application/json", "User-Agent": "trading-system/1.0"}
    for a in range(retries):
        try:
            with urlopen(Request(url, data=body, headers=hdr), timeout=timeout) as r:
                return json.loads(r.read().decode())
        except (URLError, HTTPError, json.JSONDecodeError, TimeoutError) as e:
            if a == retries - 1:
                print(f"[FAIL] POST {url} -> {e}", file=sys.stderr)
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


def parse_candles(payload):
    """OKX candles -> list dict, index 0 = terbaru."""
    if not payload or payload.get("code") != "0" or not payload.get("data"):
        return None
    out = []
    for c in payload["data"]:
        try:
            out.append({
                "ts": int(c[0]),
                "o": float(c[1]), "h": float(c[2]),
                "l": float(c[3]), "c": float(c[4]),
                "v": float(c[5]),
            })
        except (TypeError, ValueError, IndexError):
            continue
    return out or None


def get_candles(inst_id, bar="1D", limit=100):
    return parse_candles(
        http_get(f"{OKX}/api/v5/market/candles?instId={inst_id}&bar={bar}&limit={limit}"))


def atr_pct(candles, period=ATR_PERIOD):
    """ATR(period) dibagi harga terakhir. candles index 0 = terbaru."""
    if not candles or len(candles) < period + 1:
        return None
    trs = []
    for i in range(period):
        cur, prev = candles[i], candles[i + 1]
        tr = max(cur["h"] - cur["l"],
                 abs(cur["h"] - prev["c"]),
                 abs(cur["l"] - prev["c"]))
        trs.append(tr)
    last = candles[0]["c"]
    if last == 0:
        return None
    return (sum(trs) / period) / last


def adr_pct(daily, days=14):
    """Rata-rata (high-low)/close harian."""
    if not daily or len(daily) < days:
        return None
    vals = [(d["h"] - d["l"]) / d["c"] for d in daily[:days] if d["c"] > 0]
    return sum(vals) / len(vals) if vals else None


def vol_ratio(daily, days=20):
    if not daily or len(daily) < days + 1:
        return None
    avg = sum(d["v"] for d in daily[1:days + 1]) / days
    return daily[0]["v"] / avg if avg > 0 else None


# ----------------------------------------------------------------------
# SUMBER DATA BERSAMA
# ----------------------------------------------------------------------
def get_tickers():
    """instId -> dict(last, bid, ask, vol_usd, chg24)."""
    d = http_get(f"{OKX}/api/v5/market/tickers?instType=SWAP")
    if not d or d.get("code") != "0":
        return {}
    out = {}
    for t in d.get("data", []):
        inst = t.get("instId", "")
        if not inst.endswith("-USDT-SWAP"):
            continue
        try:
            last = float(t.get("last") or 0)
            bid = float(t.get("bidPx") or 0)
            ask = float(t.get("askPx") or 0)
            volccy = float(t.get("volCcy24h") or 0)
            open24 = float(t.get("open24h") or 0)
        except (TypeError, ValueError):
            continue
        if last <= 0:
            continue
        out[inst] = {
            "last": last, "bid": bid, "ask": ask,
            # volCcy24h untuk SWAP = jumlah COIN, bukan USD. Harus dikali harga.
            "vol_usd": volccy * last,
            "chg24": (last / open24 - 1) if open24 > 0 else None,
            "spread": ((ask - bid) / last) if (ask > 0 and bid > 0) else None,
        }
    return out


def get_hyperliquid():
    """funding per JAM dari HL -> dinormalisasi ke basis 8 jam (x8) agar sebanding OKX."""
    d = http_post(HL, {"type": "metaAndAssetCtxs"})
    if not isinstance(d, list) or len(d) < 2:
        print("[WARN] Hyperliquid gagal — funding/OI kosong.", file=sys.stderr)
        return {}
    meta, ctxs = d[0], d[1]
    uni = meta.get("universe", []) if isinstance(meta, dict) else []
    out = {}
    for m, c in zip(uni, ctxs):
        name = m.get("name")
        if not name:
            continue
        try:
            fh = float(c.get("funding") or 0)
            oi = float(c.get("openInterest") or 0)
            ox = float(c.get("oraclePx") or 0)
            mk = float(c.get("markPx") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        out[name.upper()] = {
            "funding_8h": fh * 8,
            "funding_apr": fh * 24 * 365,
            "oi_usd": oi * ox,
            "premium": (mk / ox - 1) if ox > 0 else None,
        }
    return out


def get_okx_funding_oi(inst_ids, tickers):
    """
    Fallback saat coin tidak dilisting Hyperliquid.

    PENTING: fundingRate OKX SUDAH dalam basis 8 jam — JANGAN dikali 8.
    Hyperliquid per jam (perlu x8), OKX per 8 jam (apa adanya).
    Salah di sini bikin funding OKX terlihat 8x lebih besar.
    """
    # OI semua instrumen sekali panggil
    oi_map = {}
    d = http_get(f"{OKX}/api/v5/public/open-interest?instType=SWAP")
    if d and d.get("code") == "0":
        for x in d.get("data", []):
            inst = x.get("instId", "")
            try:
                oi_usd = float(x.get("oiUsd") or 0)
                if oi_usd <= 0:
                    oi_ccy = float(x.get("oiCcy") or 0)
                    last = tickers.get(inst, {}).get("last") or 0
                    oi_usd = oi_ccy * last
            except (TypeError, ValueError):
                continue
            if oi_usd > 0:
                oi_map[inst] = oi_usd
    else:
        print("[WARN] OI OKX gagal.", file=sys.stderr)

    # funding per instrumen
    out = {}
    total = len(inst_ids)
    for i, inst in enumerate(inst_ids, 1):
        if i % 25 == 0:
            print(f"[fallback OKX] funding {i}/{total}", file=sys.stderr)
        r = http_get(f"{OKX}/api/v5/public/funding-rate?instId={inst}")
        time.sleep(0.11)
        f8 = None
        if r and r.get("code") == "0" and r.get("data"):
            try:
                f8 = float(r["data"][0].get("fundingRate"))
            except (TypeError, ValueError, IndexError, KeyError):
                f8 = None
        base = inst.split("-")[0]
        out[base] = {
            "funding_8h": f8,                       # sudah basis 8 jam
            "funding_apr": (f8 * 3 * 365) if f8 is not None else None,
            "oi_usd": oi_map.get(inst),
            "premium": None,
            "src": "OKX",
        }
    return out


def merge_funding(bases, inst_by_base, hl, tickers):
    """Hyperliquid dulu; sisanya ditambal dari OKX."""
    merged, missing = {}, []
    for b in bases:
        h = hl.get(b)
        if h and h.get("funding_8h") is not None:
            merged[b] = {**h, "src": "HL"}
        else:
            missing.append(inst_by_base[b])
    if missing:
        print(f"[fallback OKX] {len(missing)} coin tidak ada di Hyperliquid", file=sys.stderr)
        merged.update(get_okx_funding_oi(missing, tickers))
    return merged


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
def _snapshots(prefix):
    try:
        fs = [f for f in os.listdir(OUT_DIR)
              if f.startswith(prefix) and f.endswith(".json")]
    except OSError:
        return []
    return sorted(fs)


def load_snapshot(prefix, exclude_today=True):
    fs = [f for f in _snapshots(prefix) if not (exclude_today and TODAY in f)]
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
    fs = _snapshots("oi-weekly-")
    if not fs:
        return True, "belum pernah ada screen mingguan"
    try:
        last = datetime.strptime(fs[-1][len("oi-weekly-"):-len(".json")], "%Y-%m-%d")
    except ValueError:
        return True, "nama snapshot mingguan tidak terbaca"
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
# KLASIFIKASI (dua arah, mengikuti tanda rs_7d)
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
# LAPIS W — SCREENER MINGGUAN
# ======================================================================
def run_weekly(tickers, hl, supply):
    print("[W] menjalankan screen mingguan (100 coin) ...", file=sys.stderr)

    cands = []
    for inst, t in tickers.items():
        base = inst.split("-")[0]
        if base in STABLES or base == "BTC":
            continue
        cands.append({"instId": inst, "base": base, **t})
    cands.sort(key=lambda r: r["vol_usd"], reverse=True)
    cands = cands[:TOP_N]

    btc = get_candles(BENCHMARK, "1D", 100)
    if not btc:
        sys.exit("[ABORT] candle BTC gagal — RS tidak bisa dihitung.")
    btc_close = {datetime.fromtimestamp(c["ts"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d"):
                 c["c"] for c in btc}

    bases = [c["base"] for c in cands]
    inst_by_base = {c["base"]: c["instId"] for c in cands}
    fund = merge_funding(bases, inst_by_base, hl, tickers)

    prev_oi, prev_file = load_snapshot("oi-weekly-")
    if prev_file:
        print(f"[W] baseline OI: {prev_file}", file=sys.stderr)
    else:
        print("[W] belum ada baseline OI -> klasifikasi TENTATIF", file=sys.stderr)

    rows = []
    for i, c in enumerate(cands, 1):
        if i % 25 == 0:
            print(f"[W] {i}/{len(cands)}", file=sys.stderr)
        d = get_candles(c["instId"], "1D", 100)
        time.sleep(0.12)
        if not d:
            continue
        closes = {datetime.fromtimestamp(x["ts"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d"):
                  x["c"] for x in d}
        common = sorted(set(closes) & set(btc_close), reverse=True)
        if len(common) < MIN_CANDLES:
            continue
        ratio = [closes[k] / btc_close[k] for k in common if btc_close[k] != 0]
        usd = [closes[k] for k in common]
        if len(ratio) < MIN_CANDLES:
            continue

        h = fund.get(c["base"], {})
        s = supply.get(c["base"], {})
        sr = s.get("supply_ratio")
        oi_usd = h.get("oi_usd")
        oi_prev = prev_oi.get(c["base"])
        oi_delta = (oi_usd / oi_prev - 1) if (oi_usd and oi_prev) else None
        rs7 = pct_change(ratio, RS_SHORT)

        rows.append({
            "coin": c["base"], "instId": c["instId"], "harga_usd": c["last"],
            "btc_usd": btc_close[common[0]],
            "vol_usd_24h": c["vol_usd"],
            "rs_30d": pct_change(ratio, RS_LONG), "rs_7d": rs7,
            "usd_30d": pct_change(usd, RS_LONG), "usd_7d": pct_change(usd, RS_SHORT),
            "higher_low": min(ratio[0:30]) > min(ratio[30:60]),
            "funding_8h": h.get("funding_8h"), "oi_usd": oi_usd,
            "oi_delta_wow": oi_delta, "supply_ratio": sr,
            "funding_src": h.get("src"),
            "klasifikasi": classify(rs7, oi_delta, h.get("funding_8h")),
            "lolos_likuiditas": c["vol_usd"] >= MIN_VOL_USD_24H,
            # data supply hilang != aman. Ditandai eksplisit, tidak diloloskan diam-diam.
            "supply_checked": sr is not None,
            "flag_dilusi": (sr is not None and sr < SUPPLY_RATIO_MIN),
        })

    if not rows:
        sys.exit("[ABORT] lapis W: tidak ada baris valid.")

    u7 = [r["usd_7d"] for r in rows if r["usd_7d"] is not None]
    u30 = [r["usd_30d"] for r in rows if r["usd_30d"] is not None]
    bs = [btc_close[k] for k in sorted(btc_close, reverse=True)]

    pool = [r for r in rows if r["lolos_likuiditas"]
            and r["rs_30d"] is not None and not r["flag_dilusi"]]
    pool.sort(key=lambda r: r["rs_30d"], reverse=True)
    q = max(1, len(pool) // 5)
    top, bot = pool[:q], pool[-q:]

    # Kesesuaian arah: rs_30d dan rs_7d harus searah.
    # Tanpa ini, coin yang sudah berbalik tetap terpilih
    # (mis. rs_30d +88% tapi rs_7d -50% masih masuk kandidat LONG).
    n_top_raw, n_bot_raw = len(top), len(bot)
    if REQUIRE_RS_AGREEMENT:
        top = [r for r in top if r["rs_7d"] is not None and r["rs_7d"] > 0]
        bot = [r for r in bot if r["rs_7d"] is not None and r["rs_7d"] < 0]
    dropped_long = n_top_raw - len(top)
    dropped_short = n_bot_raw - len(bot)

    PL = {"RS_ASLI": 0, "TENTATIF": 1, "NETRAL": 2, "SQUEEZE": 3}
    PS = {"DISTRIBUSI": 0, "TENTATIF": 1, "NETRAL": 2, "KAPITULASI": 3, "SHORT_CROWDED": 4}
    longs = sorted(top, key=lambda r: (PL.get(r["klasifikasi"], 9),
                                       0 if r["higher_low"] else 1, -(r["rs_30d"] or 0)))[:3]
    shorts = sorted(bot, key=lambda r: (PS.get(r["klasifikasi"], 9),
                                        1 if r["higher_low"] else 0, (r["rs_30d"] or 0)))[:3]

    # CSV universe penuh
    fields = ["coin", "instId", "harga_usd", "vol_usd_24h", "rs_30d", "rs_7d",
              "usd_30d", "usd_7d", "higher_low", "funding_8h", "funding_src",
              "oi_usd", "oi_delta_wow", "supply_ratio", "supply_checked",
              "klasifikasi", "lolos_likuiditas", "flag_dilusi"]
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
            "coin": r["coin"], "instId": r["instId"],
            "sisi": "LONG" if r in longs else "SHORT",
            "price_at_selection": r["harga_usd"],
            "btc_at_selection": r["btc_usd"],
            "rs_30d_at_selection": r["rs_30d"],
            "klasifikasi_at_selection": r["klasifikasi"],
        })
    save_watchlist(wl)

    return {
        "rows": rows, "longs": longs, "shorts": shorts, "watchlist": wl,
        "dropped_long": dropped_long, "dropped_short": dropped_short,
        "q": q, "pool": len(pool),
        "n_hl": sum(1 for r in rows if r.get("funding_src") == "HL"),
        "n_okx": sum(1 for r in rows if r.get("funding_src") == "OKX"),
        "n_no_supply": sum(1 for r in rows if not r.get("supply_checked")),
        "med_7d": median(u7) if u7 else None,
        "med_30d": median(u30) if u30 else None,
        "btc_7d": pct_change(bs, RS_SHORT), "btc_30d": pct_change(bs, RS_LONG),
        "csv": os.path.basename(csv_path),
        "n_valid": len(rows),
        "baseline": prev_file,
    }


# ======================================================================
# LAPIS D — GATE KELAYAKAN HARIAN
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


def verdict_day(adr, a1h):
    if adr is None:
        return "?", "data ADR tidak ada"
    if adr >= DAY_ADR_MIN:
        return "OK", f"rentang harian {fmt(adr)}"
    return "TIDAK", f"rentang harian {fmt(adr)} di bawah {fmt(DAY_ADR_MIN)}"


def verdict_swing(funding_8h, sisi):
    if funding_8h is None:
        return "?", "funding tidak diketahui", None
    # long bayar kalau funding positif; short bayar kalau negatif
    cost = funding_8h * 3 * SWING_HOLD_DAYS
    borne = cost if sisi == "LONG" else -cost
    if borne > SWING_FUNDING_MAX:
        return "MAHAL", f"funding {SWING_HOLD_DAYS} hari ≈ {fmt(borne)} ditanggung kamu", borne
    if borne < 0:
        return "OK", f"funding justru membayar kamu ≈ {fmt(-borne)}", borne
    return "OK", f"funding {SWING_HOLD_DAYS} hari ≈ {fmt(borne)}", borne


def run_daily(watchlist, tickers, hl):
    prev_oi, prev_file = load_snapshot("oi-daily-")
    coins = watchlist.get("coins", [])
    fund = merge_funding([c["coin"] for c in coins],
                         {c["coin"]: c["instId"] for c in coins}, hl, tickers)
    same_day = watchlist.get("generated") == TODAY
    out = []
    for w in coins:
        inst, base = w["instId"], w["coin"]
        t = tickers.get(inst, {})
        h = fund.get(base, {})

        c15 = get_candles(inst, "15m", 60); time.sleep(0.1)
        c1h = get_candles(inst, "1H", 60); time.sleep(0.1)
        c1d = get_candles(inst, "1D", 30); time.sleep(0.1)

        a15 = atr_pct(c15)
        a1h = atr_pct(c1h)
        adr = adr_pct(c1d)
        vr = vol_ratio(c1d)
        spread = t.get("spread")
        last = t.get("last")

        # invalidasi: RS vs BTC sejak tanggal seleksi
        rs_since = None
        btc_now = tickers.get(BENCHMARK, {}).get("last")
        p0, b0 = w.get("price_at_selection"), w.get("btc_at_selection")
        if last and btc_now and p0 and b0 and p0 > 0 and b0 > 0:
            rs_since = (last / p0) / (btc_now / b0) - 1

        if same_day:
            invalid = "baru"
        elif rs_since is None:
            invalid = "?"
        elif w["sisi"] == "LONG":
            invalid = "INVALID" if rs_since < -INVALID_TOLERANCE else "aktif"
        else:
            invalid = "INVALID" if rs_since > INVALID_TOLERANCE else "aktif"

        oi_usd = h.get("oi_usd")
        oi_prev = prev_oi.get(base)
        oi_d = (oi_usd / oi_prev - 1) if (oi_usd and oi_prev) else None

        vs, vsn = verdict_scalp(a15, spread)
        vd, vdn = verdict_day(adr, a1h)
        vw, vwn, fcost = verdict_swing(h.get("funding_8h"), w["sisi"])

        out.append({
            **w, "last": last, "atr15": a15, "atr1h": a1h, "adr": adr,
            "spread": spread, "vol_ratio": vr, "chg24": t.get("chg24"),
            "funding_8h": h.get("funding_8h"), "funding_apr": h.get("funding_apr"),
            "funding_src": h.get("src"),
            "oi_usd": oi_usd, "oi_delta_dod": oi_d, "rs_since": rs_since,
            "status": invalid,
            "scalp": vs, "scalp_note": vsn,
            "day": vd, "day_note": vdn,
            "swing": vw, "swing_note": vwn, "swing_cost": fcost,
        })

    save_snapshot("oi-daily-", {r["coin"]: r["oi_usd"] for r in out if r.get("oi_usd")})
    return out, prev_file


# ======================================================================
# LAPIS M — MAKRO
# ======================================================================
def run_macro(tickers):
    g = http_get(f"{CG}/global")
    glob = {}
    if g and isinstance(g, dict) and "data" in g:
        d = g["data"]
        glob = {
            "mcap": d.get("total_market_cap", {}).get("usd"),
            "mcap_chg": d.get("market_cap_change_percentage_24h_usd"),
            "vol": d.get("total_volume", {}).get("usd"),
            "btc_d": d.get("market_cap_percentage", {}).get("btc"),
            "eth_d": d.get("market_cap_percentage", {}).get("eth"),
        }
    movers = sorted(
        [{"inst": k, **v} for k, v in tickers.items()
         if v.get("chg24") is not None and v["vol_usd"] >= MIN_VOL_USD_24H],
        key=lambda x: x["chg24"], reverse=True)
    return glob, movers[:5], movers[-5:]


# ======================================================================
# OUTPUT
# ======================================================================
def write_md(weekly, daily, prev_daily_file, glob, gainers, losers, why_weekly):
    m = []
    m.append(f"# DAILY SYSTEM — {TODAY}")
    m.append("")
    m.append(f"Lapis mingguan: **{'DIJALANKAN' if weekly else 'dilewati'}** — {why_weekly}")
    m.append("")

    # ---------- makro ----------
    m.append("## 1. KONTEKS PASAR")
    m.append("")
    if glob:
        m.append("| Metrik | Nilai |")
        m.append("|---|---|")
        m.append(f"| Total Market Cap | ${glob['mcap']:,.0f} |" if glob.get("mcap") else "| Total Market Cap | [N/A] |")
        m.append(f"| Perubahan 24h | {glob['mcap_chg']:.2f}% |" if glob.get("mcap_chg") is not None else "| Perubahan 24h | [N/A] |")
        m.append(f"| BTC Dominance | {glob['btc_d']:.2f}% |" if glob.get("btc_d") else "| BTC Dominance | [N/A] |")
        m.append(f"| ETH Dominance | {glob['eth_d']:.2f}% |" if glob.get("eth_d") else "| ETH Dominance | [N/A] |")
    else:
        m.append("[NOT FOUND] data global CoinGecko")
    m.append("")
    m.append("**Top 5 naik / turun 24h (universe likuid):**")
    m.append("")
    m.append("| Naik | % | Turun | % |")
    m.append("|---|---|---|---|")
    for a, b in zip(gainers, reversed(losers)):
        m.append(f"| {a['inst'].split('-')[0]} | {a['chg24']*100:+.2f}% | "
                 f"{b['inst'].split('-')[0]} | {b['chg24']*100:+.2f}% |")
    m.append("")

    # ---------- watchlist harian ----------
    m.append("## 2. WATCHLIST — GATE KELAYAKAN HARI INI")
    m.append("")
    if not daily:
        m.append("[TIDAK ADA WATCHLIST] jalankan `--weekly` untuk membuatnya.")
    else:
        m.append("| Coin | Sisi | Status | SCALP | DAY | SWING |")
        m.append("|---|---|---|---|---|---|")
        for d in daily:
            m.append(f"| {d['coin']} | {d['sisi']} | {d['status']} | "
                     f"{d['scalp']} | {d['day']} | {d['swing']} |")
        m.append("")
        m.append("### Detail per coin")
        m.append("")
        for d in daily:
            m.append(f"#### {d['coin']} — {d['sisi']} · {d['status']}")
            m.append("")
            m.append("| Metrik | Nilai | |")
            m.append("|---|---|---|")
            m.append(f"| Harga | {d['last']:,.6f} | 24h {fmt(d['chg24'])} |" if d.get("last") else "| Harga | [N/A] | |")
            m.append(f"| ATR 15m | {fmt(d['atr15'])} | ambang scalp maker {fmt(SCALP_ATR15_MAKER)} |")
            m.append(f"| ATR 1H | {fmt(d['atr1h'])} | |")
            m.append(f"| ADR 14d | {fmt(d['adr'])} | ambang day {fmt(DAY_ADR_MIN)} |")
            m.append(f"| Spread | {fmt(d['spread'],dec=3)} | maks {fmt(SPREAD_MAX,dec=3)} |")
            m.append(f"| Volume vs 20d | {fmt(d['vol_ratio'],pct=False)}x | |")
            m.append(f"| Funding 8h | {fmt(d['funding_8h'],dec=4)} | "
                     f"APR {fmt(d['funding_apr'])} · sumber {d.get('funding_src') or '[N/A]'} |")
            m.append(f"| OI Δ harian | {fmt(d['oi_delta_dod'])} | |")
            m.append(f"| RS sejak seleksi | {fmt(d['rs_since'])} | vs BTC |")
            m.append("")
            m.append(f"- **SCALP {d['scalp']}** — {d['scalp_note']}")
            m.append(f"- **DAY {d['day']}** — {d['day_note']}")
            m.append(f"- **SWING {d['swing']}** — {d['swing_note']}")
            m.append("")

    # ---------- lapis mingguan ----------
    if weekly:
        m.append("## 3. SCREEN MINGGUAN (baru)")
        m.append("")
        m.append("### Benchmark — baca dulu")
        m.append("")
        m.append("| Metrik | 7d | 30d |")
        m.append("|---|---|---|")
        m.append(f"| Median universe | {fmt(weekly['med_7d'])} | {fmt(weekly['med_30d'])} |")
        m.append(f"| BTC | {fmt(weekly['btc_7d'])} | {fmt(weekly['btc_30d'])} |")
        m.append("")
        m.append(f"Universe valid: {weekly['n_valid']} coin · "
                 f"pool lolos gate: {weekly['pool']} · kuintil: {weekly['q']}")
        m.append("")
        m.append(f"Sumber funding: Hyperliquid {weekly['n_hl']} · OKX {weekly['n_okx']} · "
                 f"baseline OI: {weekly['baseline'] or '[belum ada -> TENTATIF]'}")
        if weekly['n_no_supply']:
            m.append("")
            m.append(f"⚠ **{weekly['n_no_supply']} coin tanpa data supply** — lapis 4 "
                     "tidak diperiksa untuk coin tersebut. Kolom `supply_checked` di CSV "
                     "menandai mana saja. Verifikasi manual sebelum entry.")
        if weekly['dropped_long'] or weekly['dropped_short']:
            m.append("")
            m.append(f"Syarat kesesuaian arah membuang {weekly['dropped_long']} kandidat LONG "
                     f"(rs_7d negatif) dan {weekly['dropped_short']} kandidat SHORT "
                     f"(rs_7d positif) dari kuintil.")
        m.append("")
        m.append("> Finalis hanya bermakna kalau return-nya di atas median universe.")
        m.append("")
        for title, items in [("LONG — kuintil RS teratas", weekly["longs"]),
                             ("SHORT — kuintil RS terbawah", weekly["shorts"])]:
            m.append(f"### {title}")
            m.append("")
            if not items:
                m.append("**TIDAK ADA KANDIDAT** — hasil yang sah, bukan error.")
                m.append("")
                continue
            m.append("| # | Coin | RS 30d | RS 7d | HL | Funding 8h | OI Δ WoW | Klasifikasi |")
            m.append("|---|---|---|---|---|---|---|---|")
            for i, r in enumerate(items, 1):
                m.append(f"| {i} | {r['coin']} | {fmt(r['rs_30d'])} | {fmt(r['rs_7d'])} | "
                         f"{'ya' if r['higher_low'] else 'tidak'} | "
                         f"{fmt(r['funding_8h'],dec=4)} | {fmt(r['oi_delta_wow'])} | "
                         f"{r['klasifikasi']} |")
            m.append("")
        m.append(f"Universe penuh: `{weekly['csv']}`")
        m.append("")

    # ---------- catatan ----------
    m.append("## 4. CATATAN RUN")
    m.append("")
    m.append(f"- Baseline OI harian: {prev_daily_file or '[belum ada]'}")
    m.append(f"- Funding Hyperliquid sudah dinormalisasi ke basis 8 jam (per jam × 8).")
    m.append(f"- Ambang scalp: taker {fmt(SCALP_ATR15_TAKER)}, maker {fmt(SCALP_ATR15_MAKER)} "
             f"(5× fee round-trip {fmt(FEE_TAKER_RT,dec=3)} / {fmt(FEE_MAKER_RT,dec=3)}).")
    m.append(f"- Proyeksi funding swing pakai asumsi tahan {SWING_HOLD_DAYS} hari.")
    m.append(f"- Status: `baru` = watchlist dibuat hari ini · `aktif` = arah masih sesuai · "
             f"`INVALID` = RS vs BTC berbalik melewati toleransi {fmt(INVALID_TOLERANCE)}.")
    m.append("- Funding OKX sudah basis 8 jam (tidak dikali 8); funding Hyperliquid per jam "
             "dikali 8. Kolom sumber menunjukkan yang mana.")
    m.append("")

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

    print(f"# TRADING SYSTEM — {TODAY}", file=sys.stderr)
    print(f"[cek] lapis mingguan: {'JALAN' if due else 'lewat'} ({why})", file=sys.stderr)

    print("[data] tickers OKX ...", file=sys.stderr)
    tickers = get_tickers()
    if not tickers:
        sys.exit("[ABORT] tickers OKX gagal.")
    print("[data] funding + OI Hyperliquid ...", file=sys.stderr)
    hl = get_hyperliquid()

    weekly = None
    if due:
        supply = get_supply()
        weekly = run_weekly(tickers, hl, supply)

    wl = load_watchlist()
    if not wl:
        sys.exit("[ABORT] watchlist tidak ada. Jalankan: python3 trading_system.py --weekly")

    print("[D] gate kelayakan harian ...", file=sys.stderr)
    daily, prev_daily = run_daily(wl, tickers, hl)

    print("[M] konteks makro ...", file=sys.stderr)
    glob, gainers, losers = run_macro(tickers)

    path = write_md(weekly, daily, prev_daily, glob, gainers, losers, why)
    print(f"\nSELESAI -> {path}", file=sys.stderr)


if __name__ == "__main__":
    main()
