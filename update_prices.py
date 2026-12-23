"""
Daily NSE Closing-Price Updater for Nifty 500 Quant Strategy Lab (v1.0)
Runs automatically every weekday ~4:25 PM IST via GitHub Actions.
Updates live_prices.json safely with previous-price fallback, split/glitch guard (>40% 1D),
and pro-rated Nifty 500 (est. TRI) daily dividend accrual (~1.2%/252 trading days).
"""
import json
import math
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    import yfinance as yf
except ImportError:
    raise SystemExit("yfinance not installed. Run: pip install yfinance")

IST = timezone(timedelta(hours=5, minutes=30))
DATA_PATH = Path(__file__).parent / "live_prices.json"
EST_DIV_YIELD_DAILY = 0.012 / 252.0  # ~1.2% annual dividend accrual between quarterly official TRI trues-ups
SPLIT_GUARD_PCT = 40.0


def fetch_batch_closes(symbols):
    """Fetch last 5 daily closes for NSE symbols in chunks; returns dict sym -> (last_close, prev_close, trade_date)."""
    out = {}
    chunk_size = 100
    for i in range(0, len(symbols), chunk_size):
        chunk = symbols[i : i + chunk_size]
        tickers = [f"{s}.NS" for s in chunk]
        try:
            df = yf.download(
                tickers=tickers,
                period="5d",
                interval="1d",
                auto_adjust=True,
                progress=False,
                group_by="ticker",
                threads=True,
            )
        except Exception as e:
            print(f"[WARN] Chunk {i}..{i+len(chunk)} failed: {e}")
            continue

        if df is None or df.empty:
            continue

        for sym in chunk:
            tkr = f"{sym}.NS"
            try:
                series = df["Close"] if len(chunk) == 1 else df[tkr]["Close"]
                series = series.dropna()
                if len(series) == 0:
                    continue
                last_px = float(series.iloc[-1])
                prev_px = float(series.iloc[-2]) if len(series) >= 2 else last_px
                trade_dt = str(series.index[-1])[:10]
                if math.isfinite(last_px) and last_px > 0:
                    out[sym] = (round(last_px, 2), round(prev_px, 2), trade_dt)
            except Exception:
                continue
    return out


def fetch_nifty500_price():
    """Fetch Nifty 500 Price Index (^CRSLDX) latest close & prev close."""
    try:
        df = yf.download("^CRSLDX", period="5d", interval="1d", progress=False, auto_adjust=False)
        if df is None or df.empty:
            return None
        s = df["Close"].dropna()
        # yfinance sometimes returns a DataFrame with 1 column
        if hasattr(s, "iloc") and getattr(s, "ndim", 1) > 1:
            s = s.iloc[:, 0].dropna()
        if len(s) == 0:
            return None
        last_val = float(s.iloc[-1])
        prev_val = float(s.iloc[-2]) if len(s) >= 2 else last_val
        trade_dt = str(s.index[-1])[:10]
        return (round(last_val, 2), round(prev_val, 2), trade_dt)
    except Exception as e:
        print(f"[WARN] ^CRSLDX fetch failed: {e}")
        return None


def mark_account(acct, prices, prev_prices):
    val = float(acct.get("cashRs", 0.0))
    prev_val = float(acct.get("cashRs", 0.0))
    for h in acct.get("holdings", []):
        sym = h["sym"]
        shares = float(h["shares"])
        px = float(prices.get(sym, h["buyPx"]))
        ppx = float(prev_prices.get(sym, px))
        val += shares * px
        prev_val += shares * ppx
    return round(val, 2), round(prev_val, 2)


def main():
    if not DATA_PATH.exists():
        raise SystemExit(f"Missing {DATA_PATH}")

    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    prices = dict(data.get("prices", {}))
    prev_prices = dict(data.get("prevPrices", prices))
    day_chg = {}
    split_flags = {}

    syms = sorted(prices.keys())
    print(f"Fetching latest NSE closes for {len(syms)} symbols...")
    fetched = fetch_batch_closes(syms)
    print(f"Successfully fetched {len(fetched)} / {len(syms)} symbols.")

    latest_date = data.get("lastUpdatedDate", "")
    for sym in syms:
        if sym in fetched:
            last_px, p_px, t_dt = fetched[sym]
            if t_dt > latest_date:
                latest_date = t_dt
            chg = ((last_px - p_px) / p_px * 100.0) if p_px > 0 else 0.0
            # Guard against >40% 1-day jump/drop (possible split/bonus before adjustment)
            if abs(chg) > SPLIT_GUARD_PCT:
                split_flags[sym] = round(chg, 2)
                print(f"[SPLIT GUARD] {sym}: {chg:+.2f}% 1D ({p_px} -> {last_px})")
            prices[sym] = last_px
            prev_prices[sym] = p_px
            day_chg[sym] = round(chg, 2)
        else:
            # Keep previous price safely on glitch
            day_chg[sym] = 0.0

    # Benchmark update (^CRSLDX + est. daily dividend accrual)
    bm = data.get("benchmark", {})
    bm_res = fetch_nifty500_price()
    if bm_res:
        bm_last, bm_prev, bm_dt = bm_res
        if bm_dt > latest_date:
            latest_date = bm_dt
        bm_chg = ((bm_last - bm_prev) / bm_prev) if bm_prev > 0 else 0.0
        prev_idx = bm.get("lastCloseIdx")
        if prev_idx is None:
            # First live run: anchor current est TRI with 1-day move + daily div
            bm["estTriCurrent"] = round(float(bm.get("estTriCurrent", bm.get("baseTriB", 38840.19))) * (1.0 + bm_chg + EST_DIV_YIELD_DAILY), 2)
        elif bm_last != prev_idx:
            step = (bm_last - prev_idx) / prev_idx if prev_idx > 0 else bm_chg
            bm["estTriCurrent"] = round(float(bm.get("estTriCurrent", 38840.19)) * (1.0 + step + EST_DIV_YIELD_DAILY), 2)
        bm["lastCloseIdx"] = bm_last
        bm["dayChgPct"] = round(bm_chg * 100.0, 2)
        data["benchmark"] = bm

    now_dt = datetime.now(IST)
    now_date = now_dt.strftime("%Y-%m-%d")
    now_ist = now_dt.strftime("%Y-%m-%d %H:%M IST")
    is_after_close = (now_dt.hour > 15) or (now_dt.hour == 15 and now_dt.minute >= 45)
    is_weekend = now_dt.weekday() >= 5
    market_status = "Official Close" if (is_after_close or is_weekend or latest_date < now_date) else "Intraday"

    # One-time Account B close-anchor reset so Day 1 begins cleanly at Rs. 1,00,000 (0.00%)
    acct_b = data["accountB"]
    if acct_b.get("needsCloseReset", False) and (is_after_close or is_weekend or latest_date > "2026-12-23") and len(fetched) >= 400:
        cap_b = float(acct_b.get("capital", 100000.0))
        used_b = 0.0
        for h in acct_b.get("holdings", []):
            sym = h["sym"]
            new_buy = float(prices.get(sym, h["buyPx"]))
            wt = float(h.get("wt", 0.0))
            if new_buy > 0 and wt > 0:
                sh = round((cap_b * (wt / 100.0)) / new_buy, 4)
                h["buyPx"] = round(new_buy, 2)
                h["shares"] = sh
                used_b += sh * h["buyPx"]
        acct_b["cashRs"] = round(max(0.0, cap_b - used_b), 2)
        acct_b["cashPct"] = round((acct_b["cashRs"] / cap_b) * 100.0, 2) if cap_b > 0 else 0.0
        acct_b["freezeDate"] = latest_date
        acct_b["baseBmTri"] = float(bm.get("estTriCurrent", bm.get("baseTriB", 38840.19)))
        acct_b["needsCloseReset"] = False
        acct_b["anchoredToClose"] = True
        bm["baseDateB"] = latest_date
        bm["baseTriB"] = acct_b["baseBmTri"]
        data["benchmark"] = bm
        data["accountB"] = acct_b
        print(f"[ANCHOR RESET] Account B anchored to {latest_date} official close (capital Rs.{cap_b:,.2f}).")

    # Mark Account A & Account B to market
    a_val, a_prev = mark_account(data["accountA"], prices, prev_prices)
    b_val, b_prev = mark_account(data["accountB"], prices, prev_prices)

    data["lastUpdatedDate"] = latest_date
    data["lastUpdatedIST"] = now_ist
    data["marketStatus"] = market_status
    data["source"] = f"Yahoo Finance NSE ({len(fetched)}/{len(syms)} updated)"
    data["prices"] = prices
    data["prevPrices"] = prev_prices
    data["dayChgPct"] = day_chg
    data["splitFlags"] = split_flags

    # Append/replace today's history row
    hist = data.get("history", [])
    entry = {
        "date": latest_date,
        "acctAVal": a_val,
        "acctBVal": b_val,
        "bmTri": bm.get("estTriCurrent", bm.get("baseTriB", 0)),
    }
    if hist and hist[-1].get("date") == latest_date:
        hist[-1] = entry
    else:
        hist.append(entry)
    data["history"] = hist

    DATA_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"Updated {DATA_PATH.name} | Date={latest_date} | A=Rs.{a_val:,.2f} | B=Rs.{b_val:,.2f} | Splits flagged={len(split_flags)}")


if __name__ == "__main__":
    main()