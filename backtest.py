"""
Walk-forward backtest for the stock screener.

For every trading day in the test window it asks: "which stocks would the
screener have picked on that day, using only data available that day?"
Each pick is bought at the NEXT day's open and followed until it hits its
target, hits its stop loss (Final SL), or the holding period runs out.

Signals, trade levels and filters come from stock_selection_v1.py, the same
code the Streamlit app uses, so the backtest tests exactly what the app shows.

Usage:
    python backtest.py                                    # Nifty 500 list, 3 years
    python backtest.py --limit 100                        # first 100 stocks only
    python backtest.py --tickers RELIANCE,TCS,INFY --years 2
    python backtest.py --min-target-pct 5 --hold 15 --top-n 5

Results are printed and every trade is saved to backtest_trades.csv.
"""

import argparse
import os
import sys

import numpy as np
import pandas as pd

from stock_selection_v1 import (
    download_batch,
    normalize_yf_data,
    clean_price_data,
    compute_signals,
    add_trade_metrics,
    apply_filters,
)

# Extra calendar days downloaded before the test window so that SMA50, the
# monthly pivots and the EMA-based indicators are warmed up on day one.
WARMUP_DAYS = 180

DEFAULT_TICKERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ind_nifty500list.csv")


# ---------------- DATA ---------------- #

def load_tickers(tickers_arg=None, tickers_file=DEFAULT_TICKERS_FILE, limit=None):
    if tickers_arg:
        raw = tickers_arg.split(",")
    else:
        df = pd.read_csv(tickers_file)
        cols = {c.lower(): c for c in df.columns}
        col = cols.get("symbol") or cols.get("ticker")
        if col is None:
            sys.exit(f"{tickers_file} needs a 'Symbol' or 'ticker' column")
        raw = df[col].dropna().astype(str).tolist()

    tickers = [t.strip().upper() for t in raw if t.strip()]
    tickers = [t if t.endswith(".NS") else f"{t}.NS" for t in tickers]
    tickers = list(dict.fromkeys(tickers))
    return tickers[:limit] if limit else tickers


def load_prices(tickers, start, end, chunk=100):
    """Download daily OHLC data in chunks; returns {ticker: DataFrame}."""
    prices = {}
    for i in range(0, len(tickers), chunk):
        batch = tickers[i:i + chunk]
        data = normalize_yf_data(download_batch(batch, start, end), batch)
        for t in batch:
            df = clean_price_data(data.get(t))
            if df is not None:
                prices[t] = df
        print(f"  downloaded {min(i + chunk, len(tickers))}/{len(tickers)}", flush=True)
    return prices


# ---------------- SIMULATION ---------------- #

def simulate_trade(o, h, l, c, entry_i, target, stop, hold):
    """Follow one long trade bought at the open of bar `entry_i`.

    Returns (exit_i, exit_price, reason), or None if the data ends before the
    trade is finished. If the stop and target are both touched on the same
    day we can't know which came first, so we assume the stop (conservative).
    A gap through a level fills at that day's open, not at the level.
    """
    last_i = entry_i + hold - 1

    for i in range(entry_i, min(last_i, len(c) - 1) + 1):
        if l[i] <= stop:
            price = stop if i == entry_i else min(o[i], stop)
            return i, price, "stop"
        if h[i] >= target:
            price = target if i == entry_i else max(o[i], target)
            return i, price, "target"

    if last_i >= len(c):
        return None
    return last_i, c[last_i], "time"


def build_signals(prices, test_start):
    """Screener output for every ticker on every day of the test window."""
    frames = []
    for ticker, df in prices.items():
        sig = add_trade_metrics(compute_signals(df))
        sig = sig[sig.index >= test_start]
        if not sig.empty:
            frames.append(sig.assign(ticker=ticker, date=sig.index))
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def run_backtest(prices, test_start, filters, hold=20, top_n=0, cost_pct=0.2):
    """Simulate every trade the screener would have taken.

    - One open trade per stock at a time (later signals in a stock you already
      hold are ignored until that trade exits).
    - top_n > 0 keeps only the best `top_n` new trades per day by RankScore,
      like the app's Top Trades tab; 0 takes every pick.
    - cost_pct is the round-trip cost (brokerage, STT, slippage) in % of entry.
    """
    skipped = {"already_holding": 0, "over_top_n": 0, "gap_past_level": 0, "not_finished": 0}

    signals = build_signals(prices, test_start)
    if signals.empty:
        return pd.DataFrame(), skipped, signals

    picks = apply_filters(signals, **filters)
    picks = picks.sort_values(["date", "RankScore"], ascending=[True, False])

    bars = {
        t: (df.index, df["Open"].to_numpy(), df["High"].to_numpy(),
            df["Low"].to_numpy(), df["Close"].to_numpy())
        for t, df in prices.items()
    }

    holding_until = {}
    trades = []

    for date, day in picks.groupby("date", sort=True):
        taken = 0
        for row in day.to_dict("records"):
            ticker = row["ticker"]

            if ticker in holding_until and date < holding_until[ticker]:
                skipped["already_holding"] += 1
                continue
            if top_n and taken >= top_n:
                skipped["over_top_n"] += 1
                continue

            idx, o, h, l, c = bars[ticker]
            entry_i = idx.get_loc(date) + 1
            if entry_i >= len(c):
                skipped["not_finished"] += 1
                continue

            entry = o[entry_i]
            target, stop = row["Target"], row["Final SL"]

            # Next open already beyond the stop or target: setup no longer valid
            if entry <= stop or entry >= target:
                skipped["gap_past_level"] += 1
                continue

            result = simulate_trade(o, h, l, c, entry_i, target, stop, hold)
            if result is None:
                skipped["not_finished"] += 1
                continue

            exit_i, exit_price, reason = result
            holding_until[ticker] = idx[exit_i]
            taken += 1

            cost = entry * cost_pct / 100
            trades.append({
                "ticker": ticker,
                "signal_date": date,
                "entry_date": idx[entry_i],
                "exit_date": idx[exit_i],
                "days_held": exit_i - entry_i + 1,
                "entry": round(entry, 2),
                "target": target,
                "stop": stop,
                "exit": round(exit_price, 2),
                "exit_reason": reason,
                "return_pct": round((exit_price - cost) / entry * 100 - 100, 2),
                "R": round((exit_price - entry - cost) / (entry - stop), 2),
                "Score": row["Score"],
                "RSI": row["RSI"],
                "RR_planned": row["RR"],
                "RankScore": round(row["RankScore"], 2),
            })

    return pd.DataFrame(trades), skipped, signals


def baseline_returns(prices, test_start, hold=20, cost_pct=0.2):
    """Return of buying ANY stock on ANY day and holding `hold` days.

    This is the bar the screener has to beat: same stocks, same period,
    same entry (next open), but no selection at all.
    """
    rets = []
    for df in prices.values():
        o, c = df["Open"].to_numpy(), df["Close"].to_numpy()
        first = int(np.searchsorted(df.index, test_start))
        days = np.arange(first, len(c) - hold)
        if len(days):
            entry, exit_ = o[days + 1], c[days + hold]
            rets.append((exit_ - entry * cost_pct / 100) / entry * 100 - 100)
    return np.concatenate(rets) if rets else np.array([])


# ---------------- REPORT ---------------- #

def trade_stats(trades):
    ret = trades["return_pct"]
    gains, losses = ret[ret > 0].sum(), -ret[ret < 0].sum()
    return {
        "trades": len(trades),
        "win_rate_%": round((ret > 0).mean() * 100, 1),
        "avg_return_%": round(ret.mean(), 2),
        "avg_R": round(trades["R"].mean(), 2),
        "profit_factor": round(gains / losses, 2) if losses else np.inf,
        "avg_days": round(trades["days_held"].mean(), 1),
    }


def grouped_stats(trades, key):
    rows = {k: trade_stats(g) for k, g in trades.groupby(key)}
    out = pd.DataFrame(rows).T.rename_axis(key)
    out["trades"] = out["trades"].astype(int)
    return out


def format_report(trades, skipped, baseline, args, n_stocks, test_start, end):
    lines = []
    add = lines.append

    add("=" * 64)
    add("BACKTEST RESULTS")
    add("=" * 64)
    add(f"Period          : {test_start.date()} -> {end.date()}  ({n_stocks} stocks with data)")
    add(f"Filters         : RSI >= {args.min_rsi}, RR >= {args.min_rr}, Target % >= {args.min_target_pct}, "
        f"bullish_only={not args.no_bullish_only}, macd_positive={not args.no_macd_positive}")
    add(f"Trade rules     : buy next open, exit at target / stop / after {args.hold} days, "
        f"top_n={args.top_n or 'all'}, cost={args.cost}% round trip")
    add("")

    if trades.empty:
        add("No trades. The filters are probably too strict for this period;")
        add("try e.g. --min-target-pct 5 or --min-rr 1.")
        add(f"Skipped signals: {skipped}")
        return "\n".join(lines)

    s = trade_stats(trades)
    ret = trades["return_pct"]
    reasons = trades["exit_reason"].value_counts(normalize=True).mul(100).round(1)
    cum_r = trades.sort_values("exit_date")["R"].cumsum()
    max_dd_r = (cum_r - cum_r.cummax()).min()

    add("SCREENER TRADES")
    add(f"  Trades            : {s['trades']}")
    add(f"  Win rate          : {s['win_rate_%']}%   (return > 0 after costs)")
    add(f"  Exits             : target {reasons.get('target', 0)}% | stop {reasons.get('stop', 0)}% "
        f"| time-out {reasons.get('time', 0)}%")
    add(f"  Avg return/trade  : {s['avg_return_%']}%   (median {ret.median():.2f}%)")
    add(f"  Avg R/trade       : {s['avg_R']}   (median {trades['R'].median():.2f}; R = profit / risk taken."
        " A few trades with a very tight stop can inflate the average)")
    add(f"  Profit factor     : {s['profit_factor']}   (gross gains / gross losses; >1 is profitable)")
    add(f"  Avg days held     : {s['avg_days']}")
    add(f"  Total R           : {trades['R'].sum():.1f}   (max drawdown {max_dd_r:.1f} R)")
    add("")

    if len(baseline):
        b_avg = baseline.mean()
        add(f"BASELINE: buy any stock, any day, hold {args.hold} days")
        add(f"  Avg return        : {b_avg:.2f}%   (median {np.median(baseline):.2f}%, "
            f"positive {(baseline > 0).mean() * 100:.1f}%, n={len(baseline)})")
        edge = s["avg_return_%"] - b_avg
        add(f"  Screener edge     : {edge:+.2f}% per trade vs baseline "
            f"({'better' if edge > 0 else 'worse'}; note trades are held {s['avg_days']} days on average)")
        add("")

    add("BY SCORE (does a higher score mean better trades?)")
    add(grouped_stats(trades, "Score").to_string())
    add("")

    add("BY YEAR (is it consistent, or did one year carry it?)")
    add(grouped_stats(trades.assign(year=trades["entry_date"].dt.year), "year").to_string())
    add("")

    add(f"Skipped signals: {skipped}")
    add("")
    add("Caveats (results are likely somewhat OPTIMISTIC):")
    add("  - uses today's Nifty 500 list; stocks that were dropped or delisted are missing")
    add("  - stops are filled exactly at the stop price; real stop orders often fill lower")
    add("    in fast moves (raise --cost to be more conservative)")
    add("  - if stop and target are touched on the same day, it counts as a stop")

    return "\n".join(lines)


# ---------------- CLI ---------------- #

def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Backtest the stock screener on historical data.")
    p.add_argument("--tickers", help="comma-separated tickers (default: all in --tickers-file)")
    p.add_argument("--tickers-file", default=DEFAULT_TICKERS_FILE, help="CSV with a Symbol or ticker column")
    p.add_argument("--limit", type=int, help="only use the first N tickers")
    p.add_argument("--years", type=float, default=3, help="length of the test window (default 3)")
    p.add_argument("--hold", type=int, default=20, help="max trading days to hold a trade (default 20)")
    p.add_argument("--top-n", type=int, default=0, help="max new trades per day, best RankScore first (0 = all)")
    p.add_argument("--cost", type=float, default=0.2, help="round-trip cost in %% (default 0.2)")
    p.add_argument("--min-rsi", type=float, default=55)
    p.add_argument("--min-rr", type=float, default=1.5)
    p.add_argument("--min-target-pct", type=float, default=20)
    p.add_argument("--no-bullish-only", action="store_true", help="don't require price above SMA9")
    p.add_argument("--no-macd-positive", action="store_true", help="don't require MACD above signal")
    p.add_argument("--out", default="backtest_trades.csv", help="where to save the trade list")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)

    tickers = load_tickers(args.tickers, args.tickers_file, args.limit)
    end = pd.Timestamp.today().normalize()
    test_start = end - pd.DateOffset(months=round(args.years * 12))
    download_start = test_start - pd.Timedelta(days=WARMUP_DAYS)

    print(f"Downloading {len(tickers)} tickers from {download_start.date()} ...")
    prices = load_prices(tickers, download_start, end)
    if not prices:
        sys.exit("No price data downloaded. Check your internet connection / Yahoo Finance.")

    filters = dict(
        min_rsi=args.min_rsi,
        min_rr=args.min_rr,
        min_target_pct=args.min_target_pct,
        bullish_only=not args.no_bullish_only,
        macd_positive=not args.no_macd_positive,
    )

    print("Running backtest ...")
    trades, skipped, _ = run_backtest(prices, test_start, filters, args.hold, args.top_n, args.cost)
    baseline = baseline_returns(prices, test_start, args.hold, args.cost)

    print()
    print(format_report(trades, skipped, baseline, args, len(prices), test_start, end))

    if not trades.empty:
        trades.to_csv(args.out, index=False)
        print(f"\nAll trades saved to {args.out}")


if __name__ == "__main__":
    main()
