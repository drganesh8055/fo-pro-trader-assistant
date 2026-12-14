import gzip
import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import requests
import streamlit as st

APP_DIR = Path(__file__).parent
DB_PATH = APP_DIR / "paper_trades.db"
API = "https://api.upstox.com"
MASTER_URL = "https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz"

st.set_page_config(page_title="India Options Research", page_icon="📈", layout="wide")
st.title("📈 India Options Research & Paper Trading")
st.caption("Simple research • Upstox data • Paper trading only • No real orders")
st.markdown("""<style>
.block-container {
    max-width: 1250px;
    padding-top: 1.2rem;
}

/* High-contrast, easy-to-read metric cards */
[data-testid="stMetric"] {
    background: #F1F5F9 !important;
    padding: 16px 18px !important;
    border: 1px solid #CBD5E1 !important;
    border-radius: 12px !important;
}

/* Metric labels: Daily close, Trend, RSI, ATR, PCR, etc. */
[data-testid="stMetricLabel"],
[data-testid="stMetricLabel"] *,
[data-testid="stMetric"] label,
[data-testid="stMetric"] label * {
    color: #334155 !important;
    opacity: 1 !important;
    font-weight: 600 !important;
}

/* Metric values: prices and indicator readings */
[data-testid="stMetricValue"],
[data-testid="stMetricValue"] *,
[data-testid="stMetric"] [data-testid="stMetricDelta"] {
    color: #0F172A !important;
    opacity: 1 !important;
    font-weight: 700 !important;
}

/* Keep metric card text readable in both light and dark app themes */
[data-testid="stMetric"] svg {
    color: #0F172A !important;
    fill: #0F172A !important;
}
</style>""", unsafe_allow_html=True)


def get_db():
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.execute("""CREATE TABLE IF NOT EXISTS paper_ideas (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL, symbol TEXT NOT NULL, exchange TEXT NOT NULL,
        strategy TEXT NOT NULL, expiry TEXT, short_strike REAL, hedge_strike REAL,
        entry_price REAL NOT NULL, qty INTEGER NOT NULL, lot_size INTEGER NOT NULL,
        max_loss REAL NOT NULL, max_profit REAL NOT NULL, status TEXT DEFAULT 'OPEN',
        exit_price REAL, exit_at TEXT, notes TEXT
    )""")
    con.commit()
    return con


def api_get(path, token, params=None):
    response = requests.get(
        API + path,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        params=params,
        timeout=30,
    )
    if response.status_code >= 400:
        try:
            detail = response.json().get("errors", response.text)
        except Exception:
            detail = response.text
        raise RuntimeError(f"Upstox returned HTTP {response.status_code}: {detail}")
    payload = response.json()
    if payload.get("status") == "error":
        raise RuntimeError(str(payload.get("errors", payload)))
    return payload.get("data", payload)


@st.cache_data(ttl=3600, show_spinner=False)
def load_master():
    response = requests.get(MASTER_URL, timeout=60)
    response.raise_for_status()
    return pd.DataFrame(json.loads(gzip.decompress(response.content).decode("utf-8")))


def fmt(value):
    try:
        return f"₹{float(value):,.2f}"
    except (TypeError, ValueError):
        return "—"


def get_technical_data(token, instrument_key):
    end = date.today()
    start = end - timedelta(days=260)
    encoded_key = requests.utils.quote(instrument_key, safe="")
    path = f"/v3/historical-candle/{encoded_key}/days/1/{end.isoformat()}/{start.isoformat()}"
    raw = api_get(path, token)
    candles = raw.get("candles", []) if isinstance(raw, dict) else []
    if len(candles) < 55:
        raise RuntimeError("Upstox returned fewer than 55 daily candles. Technical analysis is unavailable.")
    frame = pd.DataFrame(candles, columns=["time", "open", "high", "low", "close", "volume", "oi"])
    frame = frame.sort_values("time").reset_index(drop=True)
    for col in ["open", "high", "low", "close", "volume"]:
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    frame["ema20"] = frame.close.ewm(span=20, adjust=False).mean()
    frame["ema50"] = frame.close.ewm(span=50, adjust=False).mean()
    change = frame.close.diff()
    avg_gain = change.clip(lower=0).rolling(14).mean()
    avg_loss = -change.clip(upper=0).rolling(14).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    frame["rsi"] = 100 - (100 / (1 + rs))
    true_range = pd.concat([
        frame.high - frame.low,
        (frame.high - frame.close.shift()).abs(),
        (frame.low - frame.close.shift()).abs(),
    ], axis=1).max(axis=1)
    frame["atr"] = true_range.rolling(14).mean()
    latest = frame.iloc[-1]
    if latest.close > latest.ema20 > latest.ema50:
        trend = "BULLISH"
    elif latest.close < latest.ema20 < latest.ema50:
        trend = "BEARISH"
    else:
        trend = "MIXED"
    return {
        "close": float(latest.close), "ema20": float(latest.ema20),
        "ema50": float(latest.ema50), "rsi": float(latest.rsi),
        "atr": float(latest.atr), "trend": trend,
    }


def quote_details(option):
    market = option.get("market_data") or {}
    greeks = option.get("option_greeks") or {}
    def number(value):
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0
    bid = number(market.get("bid_price"))
    ask = number(market.get("ask_price"))
    ltp = number(market.get("ltp"))
    volume = number(market.get("volume"))
    oi = number(market.get("oi"))
    delta = number(greeks.get("delta"))
    iv = number(greeks.get("iv"))
    mid = (bid + ask) / 2 if bid > 0 and ask > 0 else 0
    spread_pct = ((ask - bid) / mid * 100) if mid > 0 and ask >= bid else 999
    return {"bid": bid, "ask": ask, "ltp": ltp, "volume": volume,
            "oi": oi, "delta": delta, "iv": iv, "spread_pct": spread_pct}


def estimate_costs(entry_turnover, exit_turnover=None):
    """Conservative placeholder, not a broker-accurate contract-note calculation.
    Uses ₹100 fixed buffer plus 0.20% of estimated round-trip premium turnover.
    User must verify actual brokerage, STT, exchange, GST, SEBI and stamp charges.
    """
    exit_turnover = entry_turnover if exit_turnover is None else exit_turnover
    return 100.0 + 0.002 * (float(entry_turnover) + float(exit_turnover))


def make_candidates(chain, trend, max_loss, target, lot_map=None,
                    event_confirmed=True, iv_confirmed=True):
    """Simple, ranked ideas. Selling is always hedged; never suggest naked options.
    Filters are deliberately flexible so the app can show watchable candidates.
    """
    lot_map = lot_map or {}
    if not isinstance(chain, list) or not chain:
        return []
    spot = float(chain[0].get("underlying_spot_price") or 0)
    if spot <= 0:
        return []
    try:
        expiry = str(chain[0].get("expiry") or chain[0].get("expiry_date"))
        expiry_date = date.fromisoformat(expiry[:10])
        dte = (expiry_date - date.today()).days
    except Exception:
        return []
    if dte < 7:
        return []
    rows = sorted(chain, key=lambda r: float(r.get("strike_price") or 0))
    strikes = [float(r.get("strike_price") or 0) for r in rows]
    step = min((b-a for a,b in zip(strikes, strikes[1:]) if b>a), default=max(1, spot*0.01))
    ideas=[]

    # Permit a little flexibility around a mixed trend; rank aligned trades first.
    bullish = trend == "BULLISH"
    bearish = trend == "BEARISH"
    if trend == "MIXED":
        bullish = True
        bearish = True

    for row in rows:
        strike=float(row.get("strike_price") or 0)
        lot=int(row.get("lot_size") or 0)
        for typ, field in [("CALL","call_options"),("PUT","put_options")]:
            opt=row.get(field) or {}
            if not opt.get("instrument_key"):
                continue
            lot=lot or int(lot_map.get(str(opt.get("instrument_key")),0) or 0)
            if lot<=0: continue
            q=quote_details(opt)
            direction_ok=(typ=="CALL" and bullish) or (typ=="PUT" and bearish)
            if not direction_ok or q["ask"]<=0 or q["bid"]<=0: continue
            # ATM or up to 2 strikes ITM; allow a wider delta band than before.
            if typ=="CALL" and not (spot-2*step <= strike <= spot): continue
            if typ=="PUT" and not (spot <= strike <= spot+2*step): continue
            if not (0.35 <= abs(q["delta"]) <= 0.80): continue
            if q["volume"] < 300 or q["oi"] < 1500 or q["spread_pct"] > 10: continue
            entry=q["ask"]
            costs=estimate_costs(entry*lot)
            risk=entry*lot+costs
            if risk<=0 or risk>max_loss: continue
            # Simple premium levels corresponding to user's rupee risk/target.
            stop=max(0.05, entry-max(0,(max_loss-costs)/lot))
            target_premium=entry+(target/lot)
            score=100 - abs(abs(q["delta"])-0.60)*45 - min(q["spread_pct"],10)*2
            score += min(q["volume"]/5000,10) + min(q["oi"]/25000,10)
            if (typ=="CALL" and trend=="BULLISH") or (typ=="PUT" and trend=="BEARISH"): score+=8
            ideas.append({
                "Strategy":f"BUY {typ}","Action":"BUY","Option type":typ,
                "Short strike":strike,"Hedge strike":None,"Expiry":expiry,
                "Entry price":entry,"Lot size":lot,"Max loss":risk,
                "Estimated costs":costs,"Max profit":None,
                "Breakeven":strike+entry if typ=="CALL" else strike-entry,
                "Delta":q["delta"],"Volume":q["volume"],"OI":q["oi"],
                "Target premium":target_premium,"Stop premium":stop,
                "Instrument key":opt.get("instrument_key"),"Trading symbol":opt.get("trading_symbol",""),
                "Hedge key":"","Score":score,
                "Notes":f"Buy {typ} {strike:g}. Entry near ₹{entry:.2f}; indicative stop ₹{stop:.2f}; target premium ₹{target_premium:.2f}. Premium risk is capped, but target is not guaranteed."
            })

    # Credit spreads only: short put in bullish/mixed trend, short call in bearish/mixed trend.
    for typ, field in [("PUT","put_options"),("CALL","call_options")]:
        if (typ=="PUT" and not bullish) or (typ=="CALL" and not bearish): continue
        for sr in rows:
            ss=float(sr.get("strike_price") or 0)
            so=sr.get(field) or {}
            if not so.get("instrument_key"): continue
            lot=int(sr.get("lot_size") or lot_map.get(str(so.get("instrument_key")),0) or 0)
            if lot<=0: continue
            # Sell OTM options, but do not insist on the old narrow delta band.
            if typ=="PUT" and not (spot-5*step <= ss < spot): continue
            if typ=="CALL" and not (spot < ss <= spot+5*step): continue
            sq=quote_details(so)
            if not (0.08 <= abs(sq["delta"]) <= 0.40): continue
            if sq["bid"]<=0 or sq["ask"]<=0 or sq["volume"]<300 or sq["oi"]<1500 or sq["spread_pct"]>12: continue
            hedge_rows=[r for r in rows if (float(r.get("strike_price") or 0)<ss if typ=="PUT" else float(r.get("strike_price") or 0)>ss)]
            hedge_choice=None
            for hr in sorted(hedge_rows,key=lambda r:abs(float(r.get("strike_price") or 0)-ss)):
                ho=hr.get(field) or {}; hq=quote_details(ho)
                if ho.get("instrument_key") and hq["ask"]>0 and hq["bid"]>0 and hq["spread_pct"]<=15:
                    hedge_choice=(hr,ho,hq); break
            if not hedge_choice: continue
            hr,ho,hq=hedge_choice
            hs=float(hr.get("strike_price") or 0)
            credit=sq["bid"]-hq["ask"]
            width=abs(ss-hs)
            if credit<=0 or credit>=width: continue
            costs=estimate_costs((sq["bid"]+hq["ask"])*lot)
            max_profit=credit*lot-costs
            max_risk=(width-credit)*lot+costs
            if max_risk<=0 or max_risk>max_loss: continue
            score=90-abs(abs(sq["delta"])-0.22)*55-min(sq["spread_pct"],12)*1.5
            score+=min(sq["volume"]/5000,8)+min(sq["oi"]/25000,8)
            if (typ=="PUT" and trend=="BULLISH") or (typ=="CALL" and trend=="BEARISH"): score+=8
            ideas.append({
                "Strategy":f"SELL {typ} SPREAD","Action":"SELL (HEDGED)","Option type":typ,
                "Short strike":ss,"Hedge strike":hs,"Expiry":expiry,
                "Entry price":credit,"Lot size":lot,"Max loss":max_risk,
                "Estimated costs":costs,"Max profit":max_profit,
                "Breakeven":ss-credit if typ=="PUT" else ss+credit,
                "Delta":sq["delta"],"Volume":sq["volume"],"OI":sq["oi"],
                "Target premium":None,"Stop premium":None,
                "Instrument key":so.get("instrument_key"),"Trading symbol":so.get("trading_symbol",""),
                "Hedge key":ho.get("instrument_key"),"Score":score,
                "Notes":f"Sell {typ} {ss:g} and BUY hedge {hs:g}. Defined risk; estimated max loss ₹{max_risk:,.0f}, max profit ₹{max_profit:,.0f}. Credit spreads usually do not offer a 1:3 reward/risk ratio; compare the actual amounts before trading."
            })
    ideas.sort(key=lambda x:(-x["Score"],x["Max loss"]))
    return ideas[:8]

def get_underlying_rows(master, exchange, query):
    if master.empty:
        return pd.DataFrame()
    exchange_values = {"NSE": ["NSE", "NSE_EQ"], "BSE": ["BSE", "BSE_EQ"]}[exchange]
    if "exchange" not in master.columns or "instrument_type" not in master.columns:
        return pd.DataFrame()
    frame = master[master["exchange"].astype(str).isin(exchange_values)].copy()
    frame = frame[frame["instrument_type"].astype(str).isin(["EQ", "INDEX"]) ]
    q = query.strip().upper()
    if q:
        symbol = frame.get("trading_symbol", pd.Series("", index=frame.index)).astype(str).str.upper()
        name = frame.get("name", pd.Series("", index=frame.index)).astype(str).str.upper()
        frame = frame[symbol.str.contains(q, na=False) | name.str.contains(q, na=False)]
    return frame.head(40)


def save_idea(symbol, exchange, item):
    con = get_db()
    con.execute("""INSERT INTO paper_ideas
        (created_at, symbol, exchange, strategy, expiry, short_strike, hedge_strike,
         entry_price, qty, lot_size, max_loss, max_profit, status, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)""",
        (datetime.now().isoformat(timespec="seconds"), symbol, exchange,
         item["Strategy"], str(item.get("Expiry") or ""), item.get("Short strike"),
         item.get("Hedge strike"), float(item["Entry price"]), int(item["Lot size"]),
         int(item["Lot size"]), float(item["Max loss"]), float(item.get("Max profit") or 0),
         item.get("Notes", "")))
    con.commit()
    con.close()


# Sidebar: only essential settings.
with st.sidebar:
    st.header("Connection and risk")
    try:
        token = str(st.secrets.get("UPSTOX_ANALYTICS_TOKEN", "")).strip()
    except Exception:
        token = ""
    if token:
        st.success("Upstox token is configured securely on the server. It is not displayed in the app.")
    else:
        st.error("Upstox token is not configured. Add UPSTOX_ANALYTICS_TOKEN in Streamlit App settings → Secrets.")
    max_loss = st.number_input("Maximum loss per trade (₹)", min_value=100, max_value=100000,
                               value=1500, step=100)
    target = st.number_input("Desired profit target for bought options (₹)", min_value=100, max_value=100000,
                             value=4500, step=100)
    st.caption("One lot only. Risk cap includes a conservative estimated cost/slippage buffer; actual charges may differ.")
    st.caption("The app ranks available candidates instead of blocking every trade for missing IV/event-history data. Check company results/news and unusual IV before placing any trade.")

if "master" not in st.session_state:
    st.session_state.master = None
if "analysis" not in st.session_state:
    st.session_state.analysis = None

research_tab, paper_tab = st.tabs(["1. Stock research", "2. Paper trades"])

with research_tab:
    st.subheader("Step 1 — Find a stock")
    c1, c2 = st.columns([3, 1])
    with c1:
        search_text = st.text_input("Company or symbol", value="HDFCBANK", placeholder="Example: HDFCBANK")
    with c2:
        exchange = st.selectbox("Exchange", ["NSE", "BSE"])

    if st.button("Load stock list", type="primary"):
        if not token.strip():
            st.error("Please enter your Upstox token in the left sidebar.")
        else:
            try:
                with st.spinner("Loading Upstox instrument list..."):
                    st.session_state.master = load_master()
                st.success(f"Loaded {len(st.session_state.master):,} contracts from Upstox.")
            except Exception as exc:
                st.error(f"Could not load the instrument list: {exc}")

    master = st.session_state.master
    if master is not None:
        matches = get_underlying_rows(master, exchange, search_text)
        if matches.empty:
            st.warning("No matching stock found. Try its exact trading symbol, such as HDFCBANK.")
        else:
            labels = [f"{row.get('trading_symbol', '')} — {row.get('name', '')}" for _, row in matches.iterrows()]
            chosen_label = st.selectbox("Step 2 — Select the correct stock", labels)
            chosen_row = matches.iloc[labels.index(chosen_label)]
            if st.button("Run research", type="primary"):
                if not token.strip():
                    st.error("Please enter your Upstox token in the left sidebar.")
                else:
                    try:
                        with st.spinner("Checking daily trend and option chain..."):
                            contracts = api_get("/v2/option/contract", token, {"instrument_key": chosen_row["instrument_key"]})
                            expiries = sorted({str(c.get("expiry")) for c in contracts if c.get("expiry")})
                            if not expiries:
                                raise RuntimeError("No option expiry was returned for this stock. It may not currently have an option contract available.")
                            today = date.today()
                            eligible_expiries = []
                            for exp in expiries:
                                try:
                                    dte = (date.fromisoformat(str(exp)[:10]) - today).days
                                    if dte >= 14:
                                        eligible_expiries.append((dte, exp))
                                except Exception:
                                    continue
                            if not eligible_expiries:
                                raise RuntimeError("No listed expiry is at least 14 calendar days away. The app avoids the final week and near-expiry trades.")
                            # Prefer 21+ days where available; otherwise use the earliest expiry >=14 days.
                            preferred = [x for x in eligible_expiries if x[0] >= 21]
                            expiry = (preferred or eligible_expiries)[0][1]
                            chain = api_get("/v2/option/chain", token, {
                                "instrument_key": chosen_row["instrument_key"], "expiry_date": expiry
                            })
                            technical = get_technical_data(token, chosen_row["instrument_key"])
                        st.session_state.analysis = {
                            "symbol": str(chosen_row.get("trading_symbol", "")),
                            "name": str(chosen_row.get("name", "")),
                            "exchange": exchange, "expiry": expiry, "key": str(chosen_row["instrument_key"]),
                            "chain": chain, "contracts": contracts, "technical": technical,
                        }
                        st.success("Research completed.")
                    except Exception as exc:
                        st.error(f"Research could not be completed: {exc}")

    analysis = st.session_state.analysis
    if analysis:
        st.divider()
        st.subheader(f"Research summary — {analysis['symbol']}")
        tech = analysis["technical"]
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Daily close", fmt(tech["close"]))
        m2.metric("Trend", tech["trend"])
        m3.metric("RSI", f"{tech['rsi']:.1f}" if np.isfinite(tech["rsi"]) else "—")
        m4.metric("ATR", fmt(tech["atr"]))
        try:
            dte = (date.fromisoformat(str(analysis['expiry'])[:10]) - date.today()).days
        except Exception:
            dte = None
        st.caption(f"EMA 20: {fmt(tech['ema20'])}  |  EMA 50: {fmt(tech['ema50'])}  |  Expiry: {analysis['expiry']}  |  Days to expiry: {dte if dte is not None else 'not verified'}")
        chain = analysis["chain"]
        if isinstance(chain, list) and chain:
            spot = float(chain[0].get("underlying_spot_price") or 0)
            pcr = float(chain[0].get("pcr") or 0)
            a, b = st.columns(2)
            a.metric("Option-chain spot", fmt(spot))
            b.metric("PCR", f"{pcr:.2f}" if pcr else "—")
            st.subheader("Trade ideas that pass the safety filters")
            contract_lots = {str(c.get("instrument_key")): int(c.get("lot_size") or 0) for c in analysis.get("contracts", []) if c.get("instrument_key")}
            ideas = make_candidates(chain, tech["trend"], float(max_loss), float(target), contract_lots)
            if not ideas:
                st.warning("No suitable contract is available in the live chain right now. Try another liquid stock/index or refresh quotes. The app will not invent a strike or recommend an illiquid contract.")
            else:
                best = ideas[0]
                st.success(f"TOP IDEA: {best['Strategy']} — {best['Short strike']:g} {best['Option type']} | Expiry {best['Expiry']}")
                st.write(f"**Entry:** {fmt(best['Entry price'])} per unit  |  **Lot size:** {best['Lot size']}  |  **Maximum loss:** {fmt(best['Max loss'])}  |  **Estimated maximum profit:** {fmt(best['Max profit']) if best['Max profit'] is not None else 'Not capped'}")
                if best.get("Hedge strike") is not None:
                    st.write(f"**Hedge:** BUY {best['Option type']} {best['Hedge strike']:g}")
                else:
                    st.write(f"**Stop premium:** {fmt(best.get('Stop premium'))}  |  **Target premium:** {fmt(best.get('Target premium'))}")
                st.caption(best["Notes"])
                display = []
                for idea in ideas:
                    display.append({
                        "Strategy": idea["Strategy"],
                        "Short / buy strike": idea["Short strike"],
                        "Hedge strike": idea["Hedge strike"] if idea["Hedge strike"] is not None else "—",
                        "Expiry": idea["Expiry"],
                        "Entry premium / credit": fmt(idea["Entry price"]),
                        "Lot": idea["Lot size"],
                        "Maximum loss incl. estimated costs": fmt(idea["Max loss"]),
                        "Estimated costs": fmt(idea.get("Estimated costs", 0)),
                        "Breakeven": fmt(idea.get("Breakeven")),
                        "Stop premium": fmt(idea.get("Stop premium")) if idea.get("Stop premium") else "—",
                        "Target premium": fmt(idea.get("Target premium")) if idea.get("Target premium") else "—",
                        "Maximum profit after estimated costs": fmt(idea["Max profit"]) if idea["Max profit"] is not None else "Unlimited potential; loss capped at premium",
                        "Short-leg delta": f"{idea['Delta']:.2f}",
                    })
                st.dataframe(pd.DataFrame(display), use_container_width=True, hide_index=True)
                choice_labels = [f"{i+1}. {x['Strategy']} | {x['Short strike']:g}" + (f" / hedge {x['Hedge strike']:g}" if x.get('Hedge strike') is not None else "") + f" | max loss {fmt(x['Max loss'])}" for i, x in enumerate(ideas)]
                selected_label = st.selectbox("Select one idea to inspect", choice_labels)
                selected_idea = ideas[choice_labels.index(selected_label)]
                st.info(selected_idea["Notes"])
                st.write(f"**Maximum loss incl. estimated costs:** {fmt(selected_idea['Max loss'])}  |  **Maximum profit after estimated costs:** {fmt(selected_idea['Max profit']) if selected_idea['Max profit'] is not None else 'Not capped'}")
                st.write(f"**Breakeven:** {fmt(selected_idea.get('Breakeven'))}  |  **Estimated costs/slippage buffer:** {fmt(selected_idea.get('Estimated costs', 0))}")
                if selected_idea.get("Target premium"):
                    st.write(f"**Option premium needed for ₹{target:,.0f} gross target:** {fmt(selected_idea['Target premium'])} (target is not guaranteed).")
                st.caption("The filters are screening rules, not a probability of profit. Quotes can change; this is not a trade instruction.")
                if st.button("Save as paper idea", type="primary"):
                    save_idea(analysis["symbol"], analysis["exchange"], selected_idea)
                    st.success("Saved to Paper Trades. No broker order was placed.")
        else:
            st.warning("The option chain returned no contracts for this expiry.")

with paper_tab:
    st.subheader("Paper trades — practice only")
    con = get_db()
    trades = pd.read_sql_query("SELECT * FROM paper_ideas ORDER BY id DESC", con)
    con.close()
    if trades.empty:
        st.info("No paper ideas saved yet. Run research and select 'Save as paper idea'.")
    else:
        open_trades = trades[trades.status == "OPEN"].copy()
        if not open_trades.empty:
            st.markdown("**Open paper ideas**")
            st.dataframe(open_trades[["id", "created_at", "symbol", "strategy", "expiry", "short_strike", "hedge_strike", "entry_price", "lot_size", "max_loss", "max_profit"]], use_container_width=True, hide_index=True)
            st.caption("For a credit spread, exit price means the combined debit to close both legs. For a bought option, it means the option's sale premium.")
            trade_id = st.selectbox("Choose an open paper trade to close", open_trades.id.tolist())
            exit_price = st.number_input("Exit premium / combined debit (₹)", min_value=0.0, value=0.0, step=0.05)
            if st.button("Close selected paper trade"):
                con = get_db()
                con.execute("UPDATE paper_ideas SET status='CLOSED', exit_price=?, exit_at=? WHERE id=?",
                            (float(exit_price), datetime.now().isoformat(timespec="seconds"), int(trade_id)))
                con.commit()
                con.close()
                st.success("Paper trade closed.")
                st.rerun()
        closed = trades[trades.status == "CLOSED"].copy()
        if not closed.empty:
            closed["P&L before charges"] = np.where(
                closed.strategy.str.startswith("BUY"),
                (closed.exit_price - closed.entry_price) * closed.lot_size,
                (closed.entry_price - closed.exit_price) * closed.lot_size,
            )
            st.markdown("**Closed paper trades**")
            st.dataframe(closed[["id", "symbol", "strategy", "entry_price", "exit_price", "lot_size", "P&L before charges"]], use_container_width=True, hide_index=True)
            st.metric("Total closed P&L before charges", fmt(closed["P&L before charges"].sum()))

st.divider()
st.caption("Important: Research and paper trading only; no broker orders are possible. Strategy coverage: long calls/puts and hedged bull-put/bear-call credit spreads only. Naked option selling is prohibited. The app shows a ranked shortlist, not a guaranteed trade. Historical IV rank, complete event calendar, intraday trend, support/resistance and a statistically validated typical-move model are not available from this data flow; check these manually. Estimated costs are approximate. For credit spreads, maximum profit is capped and a 1:3 reward/risk target may not be feasible. Verify live quotes before acting.")
