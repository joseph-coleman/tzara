---
Title: Ticker Analysis
Created: 2026-09-20T12:11:46-05:00
Tags: python, demonstration, yfinance, stock-analysis, time-series, data-visualization
Summary: The notebook implements a comprehensive, interactive investment dashboard that pulls a ticker’s price, dividend, and fundamental data from Yahoo Finance, calculates key performance metrics, and visualizes trends, volatility, drawdowns, and dividend history with Plotly. It also detects seasonal patterns, and provides supplemental information such as upcoming events, analyst recommendations, news, major holders, and financial statements, all organized into tabbed ipywidgets for easy exploration.
AutoTags: finance, stock-analysis, python, yfinance, time-series, plotly
GenerateMetadata: false
---

# How To:

1. Press Run (▶️) on the jupyter code block.
2. Type in a ticker.
3. Click Analyze.

```jupyter
"""Personal investment analysis for a single ticker via Yahoo Finance.

Covers trend, volatility, drawdowns, dividends / total return,
cycles.

Usage: Press the run button. 
"""

import sys

import plotly.io as pio; pio.renderers.default = "notebook"
import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import yfinance as yf
#import humanfriendly

try:
    from IPython.display import display, HTML
    _IN_NOTEBOOK = True
except ImportError:
    _IN_NOTEBOOK = False


TRADING_DAYS = 252


def explain(html: str) -> None:
    """Render an HTML interpretation block in a notebook, or plain text in a shell."""
    if _IN_NOTEBOOK:
        display(HTML(html))
    else:
        import re
        print("\n" + re.sub(r"<[^>]+>", "", html).strip() + "\n")


# ---------------------------------------------------------------------------
# Company / fund metadata
# ---------------------------------------------------------------------------


# def _fmt_big(n):
#     """Format a large number using humanfriendly, or '—' if missing."""
#     if n is None or (isinstance(n, float) and np.isnan(n)):
#         return "—"
#     try:
#         # humanfriendly.format_number returns a string like '1.23 B'
#         # Prepend a dollar sign for monetary values.
#         return f"${humanfriendly.format_number(n)}"
#     except Exception:
#         # Fallback to original formatting logic.
#         for div, suffix in [(1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")]:
#             if abs(n) >= div:
#                 return f"${n / div:,.2f}{suffix}"
#         return f"${n:,.0f}"

def _fmt_big(n):
    """Format a large number as $1.23T / $425.0B / $12.3M, or '—' if missing."""
    if n is None or (isinstance(n, float) and np.isnan(n)):
        return "—"
    for div, suffix in [(1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")]:
        if abs(n) >= div:
            return f"${n / div:,.2f}{suffix}"
    return f"${n:,.0f}"


def _fmt_pct(x):
    if x is None or (isinstance(x, float) and np.isnan(x)):
        return "—"
    # yfinance returns yields as fractions (0.0124) but a few legacy fields
    # come through as percentages (1.24). Heuristic: anything > 1 is a percent.
    return f"{x:.2%}" if abs(x) <= 1 else f"{x:.2f}%"


def company_info(ticker: str) -> dict:
    """Raw `.info` dict from yfinance. Keys vary; use .get() on the result."""
    return yf.Ticker(ticker).info


# Curated key → label maps. Order is display order. Missing fields are skipped.
_EQUITY_FIELDS = [
    ("sector",              "Sector"),
    ("industry",            "Industry"),
    ("country",             "Country"),
    ("fullTimeEmployees",   "Employees"),
    ("marketCap",           "Market cap"),
    ("trailingPE",          "Trailing P/E"),
    ("forwardPE",           "Forward P/E"),
    ("priceToBook",         "Price / Book"),
    ("beta",                "Beta (vs SPY)"),
    ("dividendYield",       "Dividend yield"),
    ("payoutRatio",         "Payout ratio"),
    ("fiftyTwoWeekHigh",    "52-week high"),
    ("fiftyTwoWeekLow",     "52-week low"),
    ("website",             "Website"),
]
_FUND_FIELDS = [
    ("category",                  "Category"),
    ("fundFamily",                "Fund family"),
    ("totalAssets",               "AUM"),
    ("yield",                     "Yield"),
    ("ytdReturn",                 "YTD return"),
    ("threeYearAverageReturn",    "3y avg return"),
    ("fiveYearAverageReturn",     "5y avg return"),
    ("annualReportExpenseRatio",  "Expense ratio"),
    ("navPrice",                  "NAV"),
]


def show_info(ticker: str) -> None:
    """Render a metadata card for `ticker` (equity, ETF, or mutual fund)."""
    info = company_info(ticker)
    if not info or not info.get("symbol") and not info.get("shortName"):
        explain(f"<p>No info available for <b>{ticker}</b>.</p>")
        return

    qtype = (info.get("quoteType") or "").upper()
    name = info.get("longName") or info.get("shortName") or ticker
    exchange = info.get("exchange") or info.get("fullExchangeName") or "—"
    currency = info.get("currency") or "—"

    is_fund = qtype in {"ETF", "MUTUALFUND"}
    fields = _FUND_FIELDS if is_fund else _EQUITY_FIELDS

    money_keys = {"marketCap", "totalAssets", "fiftyTwoWeekHigh",
                  "fiftyTwoWeekLow", "navPrice"}
    pct_keys   = {"dividendYield", "payoutRatio", "yield", "ytdReturn",
                  "threeYearAverageReturn", "fiveYearAverageReturn",
                  "annualReportExpenseRatio"}

    rows = []
    for key, label in fields:
        v = info.get(key)
        if v is None or v == "":
            continue
        if key in money_keys:
            cell = _fmt_big(v)
        elif key in pct_keys:
            cell = _fmt_pct(v)
        elif key == "website":
            cell = f'<a href="{v}" target="_blank">{v}</a>'
        elif isinstance(v, float):
            cell = f"{v:.2f}"
        else:
            cell = f"{v:,}" if isinstance(v, int) else str(v)
        rows.append(f"<tr><td style='padding:2px 12px 2px 0; color:#666;'>{label}</td>"
                    f"<td style='padding:2px 0;'>{cell}</td></tr>")

    summary = info.get("longBusinessSummary") or ""
    explain(f"""
        <div style="border:1px solid #ddd; border-radius:6px; padding:12px 16px; margin:4px 0;">
          <div style="font-size:1.2em; font-weight:600;">{name}
            <span style="color:#888; font-weight:400;">({ticker} · {qtype or '—'} · {exchange} · {currency})</span>
          </div>
          <table style="margin-top:8px; border-collapse:collapse;">
            {''.join(rows) or '<tr><td><i>No curated fields available.</i></td></tr>'}
          </table>
          {f'<p style="margin-top:12px; max-width:900px; line-height:1.4;">{summary}</p>' if summary else ''}
        </div>
    """)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def load_history(ticker: str, period: str = "5y"):
    """Return (price dataframe, dividend series) for `ticker`.

    `auto_adjust=False` keeps the raw Close column so we can compare price-only
    vs. total-return performance — important for dividend payers, where a
    chunk of the return never shows up on the price chart.
    """
    t = yf.Ticker(ticker)
    df = t.history(period=period, auto_adjust=False)
    if df.empty:
        raise ValueError(f"No data returned for {ticker!r}")

    # Total-return uses Adj Close (folds in dividends + splits); price-only
    # uses raw Close.
    df["LogReturn"]   = np.log(df["Adj Close"]).diff()
    df["PriceReturn"] = np.log(df["Close"]).diff()

    df["MA30"]  = df["Close"].rolling(30).mean()
    df["MA200"] = df["Close"].rolling(200).mean()

    # Lagged returns — kept for any downstream feature work.
    for lag in range(1, 6):
        df[f"lag_{lag}"] = df["LogReturn"].shift(lag)

    df = df.dropna(subset=["LogReturn"])
    divs = df["Dividends"][df["Dividends"] > 0]
    return df, divs


# ---------------------------------------------------------------------------
# Headline numbers
# ---------------------------------------------------------------------------

def summary_stats(df: pd.DataFrame, divs: pd.Series) -> dict:
    r = df["LogReturn"]
    ann_ret = r.mean() * TRADING_DAYS
    ann_vol = r.std()  * np.sqrt(TRADING_DAYS)
    # √252 annualises a daily stdev under the usual iid assumption — variance
    # of a sum of n iid returns scales with n, so stdev scales with √n.

    total_return = np.exp(df["LogReturn"].sum())   - 1
    price_return = np.exp(df["PriceReturn"].sum()) - 1

    # Trailing-12-month dividend yield at the latest close.
    last_price = df["Close"].iloc[-1]
    cutoff = df.index[-1] - pd.Timedelta(days=365)
    ttm_divs = divs[divs.index >= cutoff].sum() if not divs.empty else 0.0
    div_yield = ttm_divs / last_price if last_price else 0.0

    # Max drawdown on the total-return equity curve.
    eq = np.exp(df["LogReturn"].cumsum())
    max_dd = (eq / eq.cummax() - 1).min()

    return {
        "start":                df.index[0].date(),
        "end":                  df.index[-1].date(),
        "ann_return":           ann_ret,
        "ann_volatility":       ann_vol,
        "return_vol_ratio":     ann_ret / ann_vol if ann_vol else np.nan,
        "total_return_period":  total_return,
        "price_return_period":  price_return,
        "dividend_contribution":total_return - price_return,
        "ttm_dividend_yield":   div_yield,
        "max_drawdown":         max_dd,
        "dividend_events":      int(len(divs)),
    }


def print_summary(ticker: str, stats: dict) -> None:
    explain(f"""
        <h1>{ticker}: headline numbers</h1>
        <p>One-line read of the holding over the window. The key fields:</p>
        <ul>
          <li><b>ann_return / ann_volatility</b> — annualised mean and stdev of daily
              log returns. Useful for comparing assets on the same scale.</li>
          <li><b>return_vol_ratio</b> — rough Sharpe-style ratio (no risk-free subtraction).
              &gt;1 is strong, &lt;0 means you lost money on average.</li>
          <li><b>total_return_period</b> vs <b>price_return_period</b> — the gap is
              <b>dividend_contribution</b>. For dividend payers this gap can be a large
              share of total return; price charts alone will understate the holding.</li>
          <li><b>ttm_dividend_yield</b> — trailing-12-month dividends ÷ current price.</li>
          <li><b>max_drawdown</b> — worst peak-to-trough loss on the total-return curve.
              A useful gut-check for position sizing.</li>
        </ul>
    """)
    pct_keys = {"ann_return", "ann_volatility", "total_return_period",
                "price_return_period", "dividend_contribution",
                "ttm_dividend_yield", "max_drawdown"}
    print(f"\n=== {ticker} — {stats['start']} to {stats['end']} ===")
    for k, v in stats.items():
        if k in pct_keys:
            print(f"  {k:>22}: {v:>8.2%}")
        elif isinstance(v, float):
            print(f"  {k:>22}: {v:>8.3f}")
        else:
            print(f"  {k:>22}: {v}")


# ---------------------------------------------------------------------------
# Plots
# ---------------------------------------------------------------------------

def plot_trend(df: pd.DataFrame, ticker: str) -> None:
    explain(f"""
        <h1>{ticker}: trend</h1>
        <p><b>Top panel</b> — price with a 30-day (short-term) and 200-day (long-term)
           moving average. Price above both MAs and the 30-day above the 200-day is the
           classic uptrend; the reverse is a downtrend. Crossovers ("golden cross" /
           "death cross") are widely watched but lag actual turns by weeks.</p>
        <p><b>Bottom panel</b> — growth of $1 invested at the start of the window, on
           a <b>total-return</b> basis (dividends reinvested) vs <b>price-only</b>. The
           gap between the two lines <i>is</i> what dividends contributed. Flat price
           with a rising total-return line means you're being paid to hold.</p>
    """)
    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.08,
        subplot_titles=(f"{ticker}: price with 30 / 200-day MAs",
                        "Growth of $1 — total return vs price only"))
    for col in ("Close", "MA30", "MA200"):
        fig.add_trace(go.Scatter(x=df.index, y=df[col], name=col), row=1, col=1)
    eq = np.exp(df["LogReturn"].cumsum())
    pr = np.exp(df["PriceReturn"].cumsum())
    fig.add_trace(go.Scatter(x=df.index, y=eq, name="Total return"), row=2, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=pr, name="Price only"),  row=2, col=1)
    fig.update_layout(height=700, hovermode="x unified",
                      legend=dict(orientation="h", y=-0.08))
    fig.show()


def plot_ohlc(df: pd.DataFrame, ticker: str, lookback: int = 120) -> None:
    """Candlestick chart with a volume subplot, over the last `lookback` sessions.

    5y of daily candles is unreadable; default window is ~6 months. Pass
    `lookback=len(df)` to see everything.
    """
    explain(f"""
        <h1>{ticker}: OHLC candles + volume (last {lookback} sessions)</h1>
        <p>Each candle is one trading day:</p>
        <ul>
          <li><b>Body</b> spans open → close. Filled / red = down day (close &lt; open);
              hollow / green = up day.</li>
          <li><b>Wicks</b> mark the intraday high and low — long wicks signal rejected
              moves, where price went somewhere and was pushed back before the close.</li>
          <li><b>Overlays</b> are the 30- and 200-day moving averages, same as the
              trend plot but at candle-level resolution.</li>
        </ul>
        <p>The <b>volume</b> subplot shows shares traded per day. What to look for:
           volume spikes that align with big candles (confirms the move had real
           participation), or breakouts on weak volume (often fail). Volume tends
           to climb on selloffs and around earnings.</p>
    """)
    window = df.tail(lookback)
    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.03,
        row_heights=[0.72, 0.28],
        subplot_titles=(f"{ticker}: OHLC", "Volume"))
    fig.add_trace(go.Candlestick(
        x=window.index, open=window["Open"], high=window["High"],
        low=window["Low"], close=window["Close"], name="OHLC",
        increasing_line_color="#26a69a", decreasing_line_color="#ef5350",
    ), row=1, col=1)
    for col in ("MA30", "MA200"):
        fig.add_trace(go.Scatter(x=window.index, y=window[col], name=col,
                                 line=dict(width=1)), row=1, col=1)
    bar_colors = np.where(window["Close"] >= window["Open"], "#26a69a", "#ef5350")
    fig.add_trace(go.Bar(x=window.index, y=window["Volume"],
                         marker_color=bar_colors, name="Volume",
                         showlegend=False), row=2, col=1)
    # Skip the small slider plotly adds by default — the parent figure's hover/zoom
    # is enough and the slider gets in the way of the volume panel.
    fig.update_layout(height=700, hovermode="x unified",
                      xaxis_rangeslider_visible=False,
                      legend=dict(orientation="h", y=-0.08))
    fig.show()


def plot_volatility(df: pd.DataFrame, ticker: str) -> None:
    explain(f"""
        <h1>{ticker}: rolling volatility</h1>
        <p>30-day stdev of daily log returns, rescaled to an annual figure with √252.
           Read it as: "if recent behavior continued, the annual standard deviation of
           returns would be roughly this." For context: broad equity indices sit around
           15–20%; single stocks 25–50%; speculative names 60%+.</p>
        <p>Spikes mark regimes of stress or news — useful to overlay mentally with the
           drawdown chart. Persistent high vol typically also coincides with weaker
           risk-adjusted returns.</p>
    """)
    vol = df["LogReturn"].rolling(30).std() * np.sqrt(TRADING_DAYS)
    fig = go.Figure(go.Scatter(x=vol.index, y=vol, name="Ann. vol",
                               line=dict(color="#1f77b4")))
    fig.update_layout(title=f"{ticker}: annualised 30-day rolling volatility",
                      height=400, hovermode="x unified",
                      yaxis_tickformat=".0%")
    fig.show()


def plot_drawdown(df: pd.DataFrame, ticker: str) -> None:
    explain(f"""
        <h1>{ticker}: drawdown</h1>
        <p>Distance below the running peak of the total-return curve — i.e. "if I'd
           bought at the worst possible moment so far, how far underwater would I be
           right now?" Always ≤ 0; the trough is the worst historical loss.</p>
        <p>What to look for: <b>depth</b> (how bad), <b>duration</b> (how long
           underwater), and <b>recovery</b> (does it come back, or is it still
           grinding down?). A holding with high return but ugly drawdowns may still
           be a bad fit if you can't stomach the trough.</p>
    """)
    eq = np.exp(df["LogReturn"].cumsum())
    dd = eq / eq.cummax() - 1
    fig = go.Figure(go.Scatter(
        x=dd.index, y=dd, name="Drawdown",
        fill="tozeroy", line=dict(color="crimson"),
        fillcolor="rgba(220, 20, 60, 0.3)"))
    fig.update_layout(
        title=f"{ticker}: drawdown from running peak (total return)",
        height=400, hovermode="x unified", yaxis_tickformat=".0%")
    fig.show()


def plot_dividends(divs: pd.Series, ticker: str) -> None:
    explain(f"""
        <h1>{ticker}: dividend history</h1>
        <p>Total dividends per share paid in each calendar year. For an income holding,
           the questions are:</p>
        <ul>
           <li><b>Is it growing?</b> A steady year-over-year rise is the hallmark of a
               quality dividend payer (the "dividend growers" cohort).</li>
           <li><b>Was it ever cut?</b> A drop or skipped year is a serious red flag —
               dividend cuts usually coincide with capital-allocation stress.</li>
           <li><b>Partial-year edges.</b> The first and last bars may be partial years
               depending on the window; don't read a trend into them alone.</li>
        </ul>
    """)
    if divs.empty:
        print(f"{ticker}: no dividend events in window")
        return
    annual = divs.groupby(divs.index.year).sum()
    fig = go.Figure(go.Bar(x=annual.index.astype(str), y=annual.values,
                           marker_color="#2ca02c"))
    fig.update_layout(title=f"{ticker}: dividends per share, by calendar year",
                      yaxis_title="$ / share", xaxis_title="Year", height=400)
    fig.show()


# ---------------------------------------------------------------------------
# Cycles & patterns
# ---------------------------------------------------------------------------

def detect_cycles(df: pd.DataFrame, ticker: str) -> None:
    """Two complementary views on cyclicality.

    STL decomposition on the price series exposes any persistent seasonal
    swing; ACF on daily returns flags short-horizon autocorrelation
    (mean reversion < 0, momentum > 0).
    """
    from statsmodels.tsa.seasonal import STL
    from statsmodels.tsa.stattools import acf

    explain(f"""
        <h1>{ticker}: cycles &amp; patterns</h1>
        <p>Two views, because "cycle" can mean two different things:</p>
        <p><b>STL decomposition</b> (next plot) splits price into <i>trend</i>,
           <i>seasonal</i>, and <i>residual</i> components at a 21-trading-day period
           (≈ 1 month). The seasonal panel shows any persistent monthly swing — for
           most single equities this is small and noisy, which is itself the answer:
           there's no reliable short-cycle pattern. A clean, repeating seasonal panel
           is the interesting case.</p>
        <p><b>ACF of daily returns</b> (the plot after) shows correlation of today's
           return with N days ago. Bars inside the shaded band are statistically
           indistinguishable from zero — that's the usual case for daily equity
           returns (markets are roughly efficient at this horizon). Significant
           <b>positive</b> bars at small lags = momentum; significant
           <b>negative</b> bars = mean reversion.</p>
    """)

    # Period = ~1 trading month. Avoid period=252 here: STL needs several full
    # cycles, and 5y of daily data barely gives you that.
    stl = STL(df["Close"], period=21, robust=True).fit()
    fig = make_subplots(
        rows=4, cols=1, shared_xaxes=True, vertical_spacing=0.04,
        subplot_titles=("Observed", "Trend", "Seasonal", "Residual"))
    fig.add_trace(go.Scatter(x=df.index, y=stl.observed, showlegend=False), row=1, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=stl.trend,    showlegend=False), row=2, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=stl.seasonal, showlegend=False), row=3, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=stl.resid, mode="markers",
                             marker=dict(size=3), showlegend=False), row=4, col=1)
    fig.update_layout(
        height=800,
        title=f"{ticker}: STL decomposition (period = 21 trading days)")
    fig.show()

    # ACF as bars with a ±1.96/√n significance band (Bartlett, lag-independent).
    r = df["LogReturn"].dropna()
    nlags = 40
    acf_vals = acf(r, nlags=nlags, fft=True)
    lags = np.arange(nlags + 1)
    ci = 1.96 / np.sqrt(len(r))
    fig = go.Figure()
    fig.add_trace(go.Bar(x=lags, y=acf_vals, marker_color="steelblue",
                         name="ACF"))
    fig.add_hrect(y0=-ci, y1=ci, fillcolor="lightgray", opacity=0.35,
                  line_width=0, layer="below")
    fig.add_hline(y=0, line=dict(color="black", width=1))
    fig.update_layout(
        title=f"{ticker}: ACF of daily log returns (band = 95% under iid null)",
        xaxis_title="Lag (days)", yaxis_title="Autocorrelation", height=400)
    fig.show()


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

def fit_arima(df: pd.DataFrame) -> None:
    """ARIMA(1,0,1) on daily log returns.

    d=0 because log returns are already (typically) stationary — model the
    raw price series and you'd want d=1.
    """
    import statsmodels.api as sm
    explain("""
        <h1>ARIMA(1, 0, 1) on daily log returns</h1>
        <p>Fits a small linear model: today's return as a function of yesterday's
           return (the AR(1) term, <code>ar.L1</code>) and yesterday's shock
           (the MA(1) term, <code>ma.L1</code>). What to read in the summary:</p>
        <ul>
           <li><b>coef + P&gt;|z|</b> for ar.L1 / ma.L1 — if p-values are above ~0.05,
               the model is saying "I can't reliably predict tomorrow's return from
               yesterday's." That's the typical result for liquid stocks.</li>
           <li><b>sigma2</b> — variance of the residuals; basically daily noise.</li>
           <li><b>Ljung-Box</b> (Q) — if p &gt; 0.05, residuals look like white
               noise (good — model captured what little structure was there).</li>
           <li><b>Jarque-Bera</b> — almost always rejects normality for returns
               (fat tails). Expected, not a flaw of the model.</li>
        </ul>
    """)
    r = df["LogReturn"].dropna().reset_index(drop=True)
    res = sm.tsa.SARIMAX(r, order=(1, 0, 1)).fit(disp=False)
    print(res.summary())


def fit_garch(df: pd.DataFrame) -> None:
    """GARCH(1,1) for volatility clustering. Scale returns by 100 to help the
    optimizer converge."""
    from arch import arch_model
    explain("""
        <h1>GARCH(1, 1) — volatility clustering</h1>
        <p>ARIMA models the <i>level</i> of returns; GARCH models the <i>variance</i>.
           It captures the well-known fact that volatile days cluster — a big move
           today raises the odds of a big move tomorrow, in either direction.
           Key coefficients in the summary:</p>
        <ul>
           <li><b>omega</b> — long-run baseline variance.</li>
           <li><b>alpha[1]</b> — reactivity to recent shocks. Higher = vol jumps fast
               on news.</li>
           <li><b>beta[1]</b> — persistence. Higher = vol regimes last longer.</li>
           <li><b>alpha + beta</b> — total persistence. Close to 1 (typical: 0.95–0.99)
               means shocks decay slowly; calm and stormy regimes both linger.</li>
        </ul>
        <p>Practical use: GARCH gives a forward-looking vol estimate that adapts faster
           than a trailing 30-day stdev, which matters when sizing into a name during
           or just after a vol spike.</p>
    """)
    am = arch_model(df["LogReturn"].dropna() * 100, vol="Garch", p=1, q=1, mean="Zero")
    print(am.fit(disp="off").summary())


# ---------------------------------------------------------------------------
# Extras: calendar, analysts, news, holders, financials
# ---------------------------------------------------------------------------

def _show_df(obj, empty_msg: str = "No data.") -> None:
    """Display a DataFrame in a notebook; print otherwise."""
    if obj is None or (hasattr(obj, "empty") and obj.empty) or (isinstance(obj, dict) and not obj):
        print(empty_msg)
        return
    if _IN_NOTEBOOK:
        from IPython.display import display as _display
        _display(obj)
    else:
        print(obj)


def show_calendar(ticker: str) -> None:
    """Upcoming earnings / ex-dividend dates from yfinance."""
    explain(f"<h2>{ticker}: upcoming events</h2>")
    cal = yf.Ticker(ticker).calendar
    if isinstance(cal, dict):
        # Newer yfinance returns a dict; render as a small key/value table.
        if not cal:
            print("No calendar data.")
            return
        rows = "".join(
            f"<tr><td style='color:#666;padding-right:16px;'>{k}</td>"
            f"<td>{v}</td></tr>" for k, v in cal.items())
        explain(f"<table>{rows}</table>")
    else:
        _show_df(cal, "No calendar data.")


def show_recommendations(ticker: str) -> None:
    """Analyst recommendation history."""
    explain(f"<h2>{ticker}: analyst recommendations</h2>")
    explain("""<p>Wall Street analyst ratings over time. Trend matters more than
        any single rating: drift toward Buy/Strong Buy is bullish sentiment;
        drift toward Hold/Sell is the opposite. Take with salt — analyst
        ratings are famously biased upward and slow to react.</p>""")
    rec = yf.Ticker(ticker).recommendations
    if rec is None or (hasattr(rec, "empty") and rec.empty):
        print("No recommendation data.")
        return
    _show_df(rec.tail(30) if hasattr(rec, "tail") else rec)


def show_news(ticker: str, limit: int = 15) -> None:
    """Recent news headlines as a clickable list."""
    explain(f"<h2>{ticker}: recent news</h2>")
    news = yf.Ticker(ticker).news or []
    if not news:
        print("No news.")
        return
    items = []
    for n in news[:limit]:
        # yfinance changed the news schema; new format wraps fields in `content`.
        content = n.get("content") or {}
        title = n.get("title") or content.get("title") or "(no title)"
        link = (n.get("link")
                or content.get("canonicalUrl", {}).get("url")
                or content.get("clickThroughUrl", {}).get("url")
                or "#")
        publisher = (n.get("publisher")
                     or content.get("provider", {}).get("displayName")
                     or "—")
        ts = n.get("providerPublishTime") or content.get("pubDate")
        if isinstance(ts, (int, float)):
            when = pd.Timestamp(ts, unit="s").strftime("%Y-%m-%d")
        elif isinstance(ts, str):
            when = ts[:10]
        else:
            when = "—"
        items.append(
            f'<li style="margin:4px 0;"><a href="{link}" target="_blank">{title}</a>'
            f' <span style="color:#888;font-size:0.9em;">— {publisher} · {when}</span></li>')
    explain(f"<ul style='line-height:1.4;'>{''.join(items)}</ul>")


def show_holders(ticker: str) -> None:
    """Major + institutional holders."""
    yt = yf.Ticker(ticker)
    explain(f"<h2>{ticker}: major holders</h2>")
    _show_df(yt.major_holders, "No major-holder data.")
    explain(f"<h2>{ticker}: institutional holders</h2>")
    _show_df(yt.institutional_holders, "No institutional-holder data.")


def show_financials(ticker: str) -> None:
    """Annual income statement / balance sheet / cash flow."""
    yt = yf.Ticker(ticker)
    explain("""<p>Annual statements (most recent on the left). For funds these
        will be empty — fundamentals only exist for operating companies.</p>""")
    for title, attr in [("Income statement", "financials"),
                        ("Balance sheet",    "balance_sheet"),
                        ("Cash flow",        "cashflow")]:
        explain(f"<h2>{ticker}: {title}</h2>")
        df = getattr(yt, attr, None)
        for each in df.columns:
            df[each] = df[each].apply(_fmt_big)
        _show_df(df)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def dashboard(default_ticker: str = "AAPL") -> None:
    """Tabbed ipywidgets panel for the notebook.

    Ticker textbox + sliders at top; tabs below for each section. Tabs render
    lazily — content is fetched / computed the first time you click a tab,
    so loading a new ticker is fast and you only pay for the tabs you visit.
    """
    import ipywidgets as widgets
    from IPython.display import clear_output

    state = {"df": None, "divs": None, "ticker": None}

    ticker_w = widgets.Text(
        value=default_ticker, description="Ticker:",
        placeholder="e.g. AAPL, VYM, SCHD",
        continuous_update=False,
        layout=widgets.Layout(width="220px"))
    period_w = widgets.SelectionSlider(
        options=["3mo", "6mo", "1y", "2y", "5y", "10y", "max"],
        value="5y", description="History:",
        layout=widgets.Layout(width="320px"))
    lookback_w = widgets.IntSlider(
        value=120, min=30, max=500, step=10,
        description="Candles:",
        layout=widgets.Layout(width="320px"))
    run_btn = widgets.Button(description="Analyze", button_style="primary",
                             icon="play")
    status_w = widgets.HTML(value="")

    def _overview(df, divs, t):
        show_info(t)
        print_summary(t, summary_stats(df, divs))

    def _candles(df, divs, t):
        plot_ohlc(df, t, lookback=min(lookback_w.value, len(df)))

    def _models(df, divs, t):
        fit_arima(df)
        fit_garch(df)

    # (title, renderer(df, divs, ticker)) — order = tab order.
    tab_specs = [
        ("Overview",    _overview),
        ("Trend",       lambda d, dv, t: plot_trend(d, t)),
        ("Candles",     _candles),
        ("Volatility",  lambda d, dv, t: plot_volatility(d, t)),
        ("Drawdown",    lambda d, dv, t: plot_drawdown(d, t)),
        ("Dividends",   lambda d, dv, t: plot_dividends(dv, t)),
        ("Cycles",      lambda d, dv, t: detect_cycles(d, t)),
        # ("Models",      _models),
        ("Calendar",    lambda d, dv, t: show_calendar(t)),
        ("Analysts",    lambda d, dv, t: show_recommendations(t)),
        ("News",        lambda d, dv, t: show_news(t)),
        ("Holders",     lambda d, dv, t: show_holders(t)),
        ("Financials",  lambda d, dv, t: show_financials(t)),
    ]
    outs = [widgets.Output() for _ in tab_specs]
    rendered = [False] * len(tab_specs)
    tabs = widgets.Tab(children=outs)
    for i, (title, _) in enumerate(tab_specs):
        tabs.set_title(i, title)

    candles_idx = next(i for i, (t, _) in enumerate(tab_specs) if t == "Candles")

    def render_tab(i: int) -> None:
        if state["df"] is None or rendered[i]:
            return
        with outs[i]:
            clear_output(wait=True)
            try:
                tab_specs[i][1](state["df"], state["divs"], state["ticker"])
            except Exception as e:
                print(f"Error rendering '{tab_specs[i][0]}': {e}")
        rendered[i] = True

    def invalidate_all() -> None:
        for i in range(len(rendered)):
            rendered[i] = False
            with outs[i]:
                clear_output(wait=True)

    def on_run(_=None) -> None:
        ticker = ticker_w.value.strip().upper()
        if not ticker:
            status_w.value = "<i>Enter a ticker.</i>"
            return
        status_w.value = f"<span style='color:#666;'>Loading {ticker}…</span>"
        try:
            df, divs = load_history(ticker, period_w.value)
        except Exception as e:
            status_w.value = f"<span style='color:crimson;'>Failed: {e}</span>"
            return
        state["df"], state["divs"], state["ticker"] = df, divs, ticker
        status_w.value = (
            f"<span style='color:#666;'>{ticker} — "
            f"{df.index[0].date()} → {df.index[-1].date()} "
            f"({len(df)} sessions)</span>")
        invalidate_all()
        # Force a render of whichever tab is currently selected (observe won't
        # fire if the index doesn't change).
        render_tab(tabs.selected_index)

    def on_tab_change(change) -> None:
        if change["name"] == "selected_index":
            render_tab(change["new"])

    def on_lookback_change(_change) -> None:
        rendered[candles_idx] = False
        if tabs.selected_index == candles_idx:
            render_tab(candles_idx)

    run_btn.on_click(on_run)
    ticker_w.observe(lambda c: on_run(), names="value")
    tabs.observe(on_tab_change, names="selected_index")
    lookback_w.observe(on_lookback_change, names="value")

    controls = widgets.VBox([
        widgets.HBox([ticker_w, run_btn, status_w]),
        period_w,
        lookback_w,
    ])
    display(widgets.VBox([controls, tabs]))


def analyze(ticker: str, period: str = "5y") -> None:
    df, divs = load_history(ticker, period)
    show_info(ticker)
    print_summary(ticker, summary_stats(df, divs))
    plot_trend(df, ticker)
    plot_ohlc(df, ticker)
    plot_volatility(df, ticker)
    plot_drawdown(df, ticker)
    plot_dividends(divs, ticker)
    detect_cycles(df, ticker)
    fit_arima(df)
    fit_garch(df)



dashboard()
```
