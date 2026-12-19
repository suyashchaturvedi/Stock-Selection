# Stock-Selection

A stock screener for NSE stocks (Nifty 500 by default). It scores each stock
on trend, momentum and candlestick signals, sets a target and stop loss from
monthly pivot levels, and ranks the best trade setups. It also includes a
backtest that measures how the screener's picks would have performed in the past.

## Files

| File | What it does |
|---|---|
| `app.py` | Streamlit dashboard: pick tickers, set filters, see ranked trades and charts |
| `stock_selection_v1.py` | The engine: downloads prices (Yahoo Finance), computes signals, targets, stops, filters |
| `backtest.py` | Walk-forward backtest of the screener on past data |
| `ind_nifty500list.csv` | Nifty 500 constituents (upload in the app, used by the backtest by default) |

## Setup

```bash
pip install -r requirements.txt
```

## Run the dashboard

```bash
streamlit run app.py
```

Opens at http://localhost:8501.

## Run the backtest

```bash
python backtest.py
```

By default this tests all Nifty 500 stocks over the last 3 years with the
app's default filters, prints a report and saves every trade to
`backtest_trades.csv`. Useful options:

```bash
python backtest.py --limit 100                          # first 100 stocks only (faster)
python backtest.py --tickers RELIANCE,TCS,INFY --years 2
python backtest.py --min-target-pct 5 --min-rr 1        # looser filters
python backtest.py --top-n 5 --hold 15 --cost 0.3       # 5 new trades/day, 15-day max hold
python backtest.py --help                               # all options
```

How it works: for every past trading day it runs the screener using only data
available on that day, buys each pick at the next day's open, and exits at the
target, the stop loss (`Final SL`), or after `--hold` days. One open trade per
stock at a time. The report compares the trades with a baseline of buying any
stock on any day, and breaks results down by Score and by year.

Reading the report:
- **Profit factor** above 1 and a positive **Screener edge** vs the baseline are
  what you want to see.
- **By Score**: if higher scores don't produce better trades, the score isn't
  adding information.
- Results are somewhat optimistic: today's index list ignores stocks that were
  removed (survivorship bias), and stops are assumed to fill exactly at the stop
  price.
