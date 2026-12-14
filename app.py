import gzip
import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import streamlit as st

API = "https://api.upstox.com"
MASTER_URL = "https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz"

st.set_page_config(page_title="Options Strike Finder", page_icon="🎯", layout="wide")
st.title("🎯 Options Strike Finder")
st.caption("Search a stock or index → see suggested CALL / PUT strikes to BUY or SELL. Research only; no broker orders.")
st.markdown("""<style>
.block-container{max-width:1250px;padding-top:1rem}
[data-testid="stMetric"]{background:#F1F5F9;padding:12px;border:1px solid #CBD5E1;border-radius:10px}
[data-testid="stMetricLabel"],[data-testid="stMetricLabel"] *{color:#334155!important;opacity:1!important}
[data-testid="stMetricValue"],[data-testid="stMetricValue"] *{color:#0F172A!important}
</style>""", unsafe_allow_html=True)


def api_get(path, token, params=None):
    r = requests.get(API + path, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}, params=params, timeout=30)
    if r.status_code >= 400:
        try:
            detail = r.json().get("errors", r.text)
        except Exception:
            detail = r.text
        raise RuntimeError(f"Upstox HTTP {r.status_code}: {detail}")
    payload = r.json()
    if payload.get("status") == "error":
        raise RuntimeError(str(payload.get("errors", payload)))
    return payload.get("data", payload)


@st.cache_data(ttl=3600, show_spinner=False)
def load_master():
    r = requests.get(MASTER_URL, timeout=60)
    r.raise_for_status()
    return pd.DataFrame(json.loads(gzip.decompress(r.content).decode("utf-8")))


def fmt(v):
    try:
        return f"₹{float(v):,.2f}"
    except (TypeError, ValueError):
        return "—"


def technicals(token, instrument_key):
    end = date.today()
    start = end - timedelta(days=260)
    key = requests.utils.quote(str(instrument_key), safe="")
    data = api_get(f"/v3/historical-candle/{key}/days/1/{end.isoformat()}/{start.isoformat()}", token)
    candles = data.get("candles", []) if isinstance(data, dict) else []
    if len(candles) < 55:
        return {"trend": "MIXED", "close": None, "ema20": None, "ema50": None, "rsi": None, "atr": None}
    f = pd.DataFrame(candles, columns=["time", "open", "high", "low", "close", "volume", "oi"])
    f = f.sort_values("time")
    for c in ["open", "high", "low", "close", "volume"]:
        f[c] = pd.to_numeric(f[c], errors="coerce")
    f["ema20"] = f.close.ewm(span=20, adjust=False).mean()
    f["ema50"] = f.close.ewm(span=50, adjust=False).mean()
    ch = f.close.diff()
    gain = ch.clip(lower=0).rolling(14).mean()
    loss = -ch.clip(upper=0).rolling(14).mean()
    rs = gain / loss.replace(0, np.nan)
    f["rsi"] = 100 - 100 / (1 + rs)
    tr = pd.concat([f.high-f.low, (f.high-f.close.shift()).abs(), (f.low-f.close.shift()).abs()], axis=1).max(axis=1)
    f["atr"] = tr.rolling(14).mean()
    x = f.iloc[-1]
    trend = "BULLISH" if x.close > x.ema20 > x.ema50 else "BEARISH" if x.close < x.ema20 < x.ema50 else "MIXED"
    return {"trend": trend, "close": float(x.close), "ema20": float(x.ema20), "ema50": float(x.ema50), "rsi": float(x.rsi) if pd.notna(x.rsi) else None, "atr": float(x.atr) if pd.notna(x.atr) else None}


def qdetails(option):
    m = option.get("market_data") or {}
    g = option.get("option_greeks") or {}
    def n(x):
        try: return float(x or 0)
        except (TypeError, ValueError): return 0.0
    bid, ask, ltp = n(m.get("bid_price")), n(m.get("ask_price")), n(m.get("ltp"))
    vol, oi, delta, iv = n(m.get("volume")), n(m.get("oi")), n(g.get("delta")), n(g.get("iv"))
    mid = (bid+ask)/2 if bid > 0 and ask > 0 else 0
    spread = (ask-bid)/mid*100 if mid and ask >= bid else 999
    return {"bid": bid, "ask": ask, "ltp": ltp, "volume": vol, "oi": oi, "delta": delta, "iv": iv, "spread": spread}


def make_ideas(chain, trend, max_loss, target, lot_map):
    if not isinstance(chain, list) or not chain:
        return []
    spot = float(chain[0].get("underlying_spot_price") or 0)
    if spot <= 0:
        return []
    expiry = str(chain[0].get("expiry") or chain[0].get("expiry_date") or "")
    rows = sorted(chain, key=lambda r: float(r.get("strike_price") or 0))
    strikes = [float(r.get("strike_price") or 0) for r in rows]
    steps = [b-a for a,b in zip(strikes, strikes[1:]) if b>a]
    step = min(steps) if steps else max(1, spot*0.01)
    # MIXED trend deliberately keeps both directions visible, with lower ranking.
    allow_call = trend in ("BULLISH", "MIXED")
    allow_put = trend in ("BEARISH", "MIXED")
    ideas = []

    # Long options: ATM / up to two strikes ITM, flexible delta and liquidity filters.
    for row in rows:
        strike = float(row.get("strike_price") or 0)
        for typ, field in [("CALL", "call_options"), ("PUT", "put_options")]:
            if (typ == "CALL" and not allow_call) or (typ == "PUT" and not allow_put):
                continue
            opt = row.get(field) or {}
            key = opt.get("instrument_key")
            if not key:
                continue
            lot = int(row.get("lot_size") or lot_map.get(str(key), 0) or 0)
            if lot <= 0:
                continue
            q = qdetails(opt)
            strike_ok = (spot-2*step <= strike <= spot) if typ == "CALL" else (spot <= strike <= spot+2*step)
            if not strike_ok or q["ask"] <= 0:
                continue
            if not (0.30 <= abs(q["delta"]) <= 0.85):
                continue
            if q["volume"] < 100 or q["oi"] < 500 or q["spread"] > 18:
                continue
            entry = q["ask"]
            risk = entry*lot
            stop = max(0.05, entry - max_loss/lot)
            tgt = entry + target/lot
            score = 75 - abs(abs(q["delta"])-0.58)*35 - min(q["spread"],18)*1.0
            score += min(q["volume"]/3000,8) + min(q["oi"]/15000,8)
            aligned = (typ == "CALL" and trend == "BULLISH") or (typ == "PUT" and trend == "BEARISH")
            if aligned: score += 12
            elif trend == "MIXED": score -= 5
            if q["iv"] > 0 and q["iv"] > 60: score -= 5
            ideas.append({"action": f"BUY {typ}", "type": typ, "strike": strike, "hedge": None, "expiry": expiry,
                          "entry": entry, "lot": lot, "risk": risk, "max_profit": None, "breakeven": strike+entry if typ=="CALL" else strike-entry,
                          "delta": q["delta"], "iv": q["iv"], "volume": q["volume"], "oi": q["oi"], "spread": q["spread"],
                          "stop": stop, "target": tgt, "score": score, "key": key, "hedge_key": None,
                          "risk_flag": "Within risk limit" if risk <= max_loss else "Above your ₹ risk limit"})

    # Option selling is only shown as a defined-risk spread, never naked.
    for typ, field in [("PUT", "put_options"), ("CALL", "call_options")]:
        # Bullish view: sell a put spread. Bearish view: sell a call spread.
        if (typ == "PUT" and trend not in ("BULLISH", "MIXED")) or (typ == "CALL" and trend not in ("BEARISH", "MIXED")):
            continue
        for sr in rows:
            ss = float(sr.get("strike_price") or 0)
            if typ == "PUT" and not (spot-5*step <= ss < spot): continue
            if typ == "CALL" and not (spot < ss <= spot+5*step): continue
            so = sr.get(field) or {}
            skey = so.get("instrument_key")
            if not skey: continue
            lot = int(sr.get("lot_size") or lot_map.get(str(skey), 0) or 0)
            if lot <= 0: continue
            sq = qdetails(so)
            if sq["bid"] <= 0 or not (0.08 <= abs(sq["delta"]) <= 0.45): continue
            if sq["volume"] < 100 or sq["oi"] < 500 or sq["spread"] > 20: continue
            hedge_rows = [r for r in rows if (float(r.get("strike_price") or 0) < ss if typ=="PUT" else float(r.get("strike_price") or 0) > ss)]
            hedge_choice = None
            for hr in sorted(hedge_rows, key=lambda r: abs(float(r.get("strike_price") or 0)-ss)):
                ho = hr.get(field) or {}
                if not ho.get("instrument_key"): continue
                hq = qdetails(ho)
                if hq["ask"] > 0 and hq["spread"] <= 25:
                    hedge_choice = (hr, ho, hq); break
            if not hedge_choice: continue
            hr, ho, hq = hedge_choice
            hs = float(hr.get("strike_price") or 0)
            credit = sq["bid"] - hq["ask"]
            width = abs(ss-hs)
            if credit <= 0 or credit >= width: continue
            # Display approximate costs separately; do not reject otherwise valid candidates.
            costs = 100 + 0.002*((sq["bid"]+hq["ask"])*lot)*2
            profit = credit*lot-costs
            risk = (width-credit)*lot+costs
            score = 68 - abs(abs(sq["delta"])-0.22)*35 - min(sq["spread"],20)*0.8
            score += min(sq["volume"]/3000,7) + min(sq["oi"]/15000,7)
            aligned = (typ == "PUT" and trend == "BULLISH") or (typ == "CALL" and trend == "BEARISH")
            if aligned: score += 12
            elif trend == "MIXED": score -= 5
            ideas.append({"action": f"SELL {typ} + BUY HEDGE", "type": typ, "strike": ss, "hedge": hs, "expiry": expiry,
                          "entry": credit, "lot": lot, "risk": risk, "max_profit": profit, "breakeven": ss-credit if typ=="PUT" else ss+credit,
                          "delta": sq["delta"], "iv": sq["iv"], "volume": sq["volume"], "oi": sq["oi"], "spread": sq["spread"],
                          "stop": None, "target": None, "score": score, "key": skey, "hedge_key": ho.get("instrument_key"),
                          "risk_flag": "Within risk limit" if risk <= max_loss else "Above your ₹ risk limit"})
    ideas.sort(key=lambda x: (-x["score"], x["risk"]))
    return ideas[:20]


# Secure token is read from Streamlit secrets only.
try:
    token = str(st.secrets.get("UPSTOX_ANALYTICS_TOKEN", "")).strip()
except Exception:
    token = ""

with st.sidebar:
    st.subheader("Your risk preferences")
    max_loss = st.number_input("Maximum loss guide per trade (₹)", min_value=100, max_value=100000, value=1500, step=100)
    target = st.number_input("Profit target guide for BUY options (₹)", min_value=100, max_value=100000, value=4500, step=100)
    st.caption("These are guides, not filters. Candidates above the loss guide will still be shown and clearly flagged.")
    if token:
        st.success("Upstox connection configured securely")
    else:
        st.error("Add UPSTOX_ANALYTICS_TOKEN under Streamlit app Secrets.")

if not token:
    st.warning("Upstox token is not configured. Add UPSTOX_ANALYTICS_TOKEN in Streamlit Cloud → App settings → Secrets.")
    st.stop()

# Load the instrument list automatically; no separate 'load stock list' step.
try:
    with st.spinner("Preparing stock and index search..."):
        master = load_master()
except Exception as e:
    st.error(f"Could not load the Upstox instrument list: {e}")
    st.stop()

st.subheader("1. Search any company or index")
query = st.text_input("Type stock name or symbol", value="HDFCBANK", placeholder="Example: RELIANCE, INFY, NIFTY")
exchange = st.selectbox("Exchange", ["NSE", "BSE"], horizontal=True)
exchange_values = ["NSE", "NSE_EQ"] if exchange == "NSE" else ["BSE", "BSE_EQ"]
base = master[master.get("exchange", pd.Series(index=master.index, dtype=str)).astype(str).isin(exchange_values)].copy()
base = base[base.get("instrument_type", pd.Series(index=base.index, dtype=str)).astype(str).isin(["EQ", "INDEX"])]
q = query.strip().upper()
if q:
    sym = base.get("trading_symbol", pd.Series("", index=base.index)).astype(str).str.upper()
    name = base.get("name", pd.Series("", index=base.index)).astype(str).str.upper()
    matches = base[sym.str.contains(q, na=False) | name.str.contains(q, na=False)].head(30)
else:
    matches = base.head(30)

if matches.empty:
    st.info("No matching name in the Upstox instrument list. Try the exchange trading symbol or another spelling.")
else:
    labels = [f"{r.get('trading_symbol','')} — {r.get('name','')}" for _, r in matches.iterrows()]
    selected = st.selectbox("Choose the matching name", labels)
    underlying = matches.iloc[labels.index(selected)]
    if st.button("FIND BUY / SELL STRIKES", type="primary", use_container_width=True):
        try:
            with st.spinner("Reading available expiries, option chain and market trend..."):
                contracts = api_get("/v2/option/contract", token, {"instrument_key": underlying["instrument_key"]})
                expiries = sorted({str(c.get("expiry")) for c in contracts if c.get("expiry")})
                eligible = []
                for exp in expiries:
                    try:
                        dte = (date.fromisoformat(exp[:10])-date.today()).days
                        if dte >= 7: eligible.append((dte, exp))
                    except Exception:
                        pass
                if not eligible:
                    raise RuntimeError("No future option expiry was returned for this name. This name may not have listed options on the selected exchange.")
                preferred = [x for x in eligible if x[0] >= 14]
                expiry = (preferred or eligible)[0][1]
                chain = api_get("/v2/option/chain", token, {"instrument_key": underlying["instrument_key"], "expiry_date": expiry})
                tech = technicals(token, underlying["instrument_key"])
            lot_map = {str(c.get("instrument_key")): int(c.get("lot_size") or 0) for c in contracts if c.get("instrument_key")}
            ideas = make_ideas(chain, tech["trend"], float(max_loss), float(target), lot_map)
            st.session_state["strike_result"] = {"symbol": str(underlying.get("trading_symbol", "")), "name": str(underlying.get("name", "")),
                                                  "spot": float(chain[0].get("underlying_spot_price") or 0) if chain else 0,
                                                  "expiry": expiry, "tech": tech, "ideas": ideas}
        except Exception as e:
            st.session_state.pop("strike_result", None)
            st.error(f"Could not retrieve the option recommendations: {e}")

result = st.session_state.get("strike_result")
if result:
    st.divider()
    st.subheader(f"2. Strike recommendations — {result['symbol']} ({result['name']})")
    tech = result["tech"]
    a,b,c,d = st.columns(4)
    a.metric("Spot price", fmt(result["spot"]))
    b.metric("Daily trend", tech["trend"])
    c.metric("RSI", f"{tech['rsi']:.1f}" if tech.get("rsi") is not None else "—")
    d.metric("Expiry", result["expiry"])
    st.caption(f"EMA20: {fmt(tech.get('ema20'))}  |  EMA50: {fmt(tech.get('ema50'))}  |  ATR: {fmt(tech.get('atr'))}  |  Expiry selected: nearest available expiry at least 14 days away where possible (otherwise 7+ days).")
    ideas = result["ideas"]
    if not ideas:
        st.warning("No option contracts with usable live bid/ask, delta and liquidity data were returned for this expiry. Try another expiry or search another name. The app will not invent strike prices.")
    else:
        best = ideas[0]
        st.success(f"Highest-ranked available idea: {best['action']} {best['strike']:g} {best['type']}" + (f" | hedge BUY {best['hedge']:g}" if best["hedge"] is not None else ""))
        st.caption("Recommendations are ranked, not blocked by a fixed profit target or risk cap. 'SELL' always includes a protective hedge; naked option selling is not recommended.")
        view = []
        for x in ideas:
            view.append({"Action": x["action"], "Option": x["type"], "Strike to trade": x["strike"], "Protective hedge": x["hedge"] if x["hedge"] is not None else "—",
                         "Expiry": x["expiry"], "Entry premium / net credit": fmt(x["entry"]), "Lot size": x["lot"],
                         "Max loss (approx.)": fmt(x["risk"]), "Max profit (approx.)": fmt(x["max_profit"]) if x["max_profit"] is not None else "Not capped",
                         "Breakeven": fmt(x["breakeven"]), "Delta": f"{x['delta']:.2f}", "IV": f"{x['iv']:.1f}" if x["iv"] else "—",
                         "Volume": f"{x['volume']:,.0f}", "OI": f"{x['oi']:,.0f}", "Risk guide": x["risk_flag"]})
        st.dataframe(pd.DataFrame(view), use_container_width=True, hide_index=True)
        labels = [f"{i+1}. {x['action']} {x['strike']:g} {x['type']}" + (f" (hedge {x['hedge']:g})" if x["hedge"] is not None else "") for i,x in enumerate(ideas)]
        chosen = st.selectbox("See details for a strike", labels)
        x = ideas[labels.index(chosen)]
        l,r = st.columns(2)
        with l:
            st.markdown(f"**Recommended action:** {x['action']} {x['strike']:g} {x['type']}")
            if x["hedge"] is not None: st.markdown(f"**Protective hedge:** BUY {x['hedge']:g} {x['type']}")
            st.write(f"**Entry premium / credit:** {fmt(x['entry'])}")
            st.write(f"**Breakeven:** {fmt(x['breakeven'])}")
            st.write(f"**Delta:** {x['delta']:.2f}  |  **IV:** {x['iv']:.1f}" if x["iv"] else f"**Delta:** {x['delta']:.2f}  |  **IV:** unavailable")
        with r:
            st.write(f"**Approx. maximum loss:** {fmt(x['risk'])}")
            st.write(f"**Approx. maximum profit:** {fmt(x['max_profit'])}" if x["max_profit"] is not None else "**Maximum profit:** Not capped (long option)")
            if x["stop"] is not None:
                st.write(f"**Indicative option stop premium:** {fmt(x['stop'])}")
                st.write(f"**Option premium target for ₹{target:,.0f} gross gain:** {fmt(x['target'])}")
            st.write(f"**Risk guide:** {x['risk_flag']}")
        st.caption("The app uses available live option-chain delta, IV, bid/ask, volume and OI, plus daily EMA trend and RSI. Historical IV rank, company-result/news calendar, intraday VWAP, and statistically measured expected move are not supplied by this data feed here; check these before trading. Option premiums and Greeks change quickly. All selling ideas are hedged spreads, not naked shorts.")

st.divider()
st.caption("Research tool only. It does not place orders or guarantee profit. Buy-option risk is the premium paid; short-option risk is shown for a defined-risk spread with a hedge. Costs are approximate and actual brokerage, taxes, slippage and lot sizes must be checked with the broker.")
