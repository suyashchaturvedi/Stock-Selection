import datetime
import numpy as np
import pandas as pd
import yfinance as yf
import time

REQUIRED_COLS = ['Open', 'High', 'Low', 'Close']


# ---------------- DOWNLOAD ---------------- #

def download_batch(tickers, start, end, retries=2):
    for attempt in range(retries):
        try:
            return yf.download(
                tickers,
                start=start,
                end=end,
                group_by='ticker',
                auto_adjust=True,
                threads=True,
                progress=False
            )
        except Exception as e:
            print(f"Batch download failed ({attempt+1}): {e}")
            time.sleep(1)
    return None


def download_single(ticker, start, end):
    try:
        return yf.download(
            ticker,
            start=start,
            end=end,
            auto_adjust=True,
            progress=False
        )
    except Exception as e:
        print(f"Single download failed for {ticker}: {e}")
        return None


# ---------------- NORMALIZE ---------------- #

def normalize_yf_data(data, tickers):
    if data is None or data.empty:
        return {}

    if isinstance(data.columns, pd.MultiIndex):
        if 'Close' in data.columns.get_level_values(0):
            data = data.swaplevel(axis=1)

        out = {}
        for t in tickers:
            if t in data.columns.get_level_values(0):
                df = data[t].copy()
                df.columns = [c.capitalize() for c in df.columns]
                out[t] = df
        return out

    return {tickers[0]: data}


def clean_price_data(df):
    """Standardise one ticker's OHLC frame; return None if it is unusable."""
    if df is None or df.empty:
        return None

    df = df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df.columns = [c.capitalize() for c in df.columns]

    if not all(col in df.columns for col in REQUIRED_COLS):
        return None

    df = df.dropna()

    if len(df) < 50:
        return None

    return df


# ---------------- INDICATORS ---------------- #

def compute_indicators(df):
    close = df['Close']

    sma9 = close.rolling(9).mean()
    sma20 = close.rolling(20).mean()
    sma50 = close.rolling(50).mean()

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    signal = macd.ewm(span=9, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)

    avg_gain = gain.ewm(com=10).mean()
    avg_loss = loss.ewm(com=10).mean()

    rs = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))

    return sma9, sma20, sma50, macd, signal, rsi


# ---------------- PATTERNS ---------------- #
# Each returns a 0/1 Series: 1 on days where that day and the day before form
# the pattern.

def bullish_engulfing(df):
    prev_open, prev_close = df['Open'].shift(1), df['Close'].shift(1)
    curr_open, curr_close = df['Open'], df['Close']
    return (
        (prev_open > prev_close) &
        (curr_open < curr_close) &
        (curr_open <= prev_close) &
        (curr_close > prev_open)
    ).astype(int)


def bearish_engulfing(df):
    prev_open, prev_close = df['Open'].shift(1), df['Close'].shift(1)
    curr_open, curr_close = df['Open'], df['Close']
    return (
        (prev_open < prev_close) &
        (curr_open > curr_close) &
        (curr_open >= prev_close) &
        (curr_close < prev_open)
    ).astype(int)


# ---------------- PIVOTS ---------------- #

def compute_pivots(df):
    """Monthly pivot levels for every day, from the previous calendar month.

    Returns a DataFrame indexed like df with columns PP, R1-R3, S1-S3; rows are
    NaN where the previous month has no data.
    """
    months = df.index.to_period('M')

    monthly = df.groupby(months).agg(
        High=('High', 'max'),
        Low=('Low', 'min'),
        Close=('Close', 'last'),
    )
    prev = monthly.reindex(months - 1)

    high = prev['High'].to_numpy()
    low = prev['Low'].to_numpy()
    close = prev['Close'].to_numpy()
    rng = high - low

    pp = (high + low + close) / 3

    return pd.DataFrame({
        'PP': pp,
        'R1': pp + 0.382 * rng,
        'R2': pp + 0.618 * rng,
        'R3': pp + rng,
        'S1': pp - 0.382 * rng,
        'S2': pp - 0.618 * rng,
        'S3': pp - rng,
    }, index=df.index)


# ---------------- SIGNALS ---------------- #

def compute_signals(df):
    """Screener signals for every day of df.

    Row t uses only data up to and including day t (no look-ahead), so the
    last row is today's screen and earlier rows are what the screener would
    have said on those days. Days without enough history are dropped.
    """
    sma9, sma20, sma50, macd, signal, rsi = compute_indicators(df)
    piv = compute_pivots(df)

    cc = df['Close']
    pp, r1, r2, r3 = piv['PP'], piv['R1'], piv['R2'], piv['R3']
    s1, s2, s3 = piv['S1'], piv['S2'], piv['S3']

    # -------- TARGET + SL -------- #
    above = cc > pp
    conditions = [
        above & (cc < r1),
        above & (cc < r2),
        above & (cc < r3),
        above,
        cc > s1,
        cc > s2,
        cc > s3,
    ]
    target = np.select(conditions, [r1, r2, r3, cc * 1.07, s1, s2, s3], cc * 0.93)
    ssl = np.select(conditions, [pp, r1, r2, r3, pp, s1, s2], s3)

    rsi_r = rsi.round(2)

    out = pd.DataFrame({
        "cmp": cc.round(2),

        "Above_SMA9": np.where(cc > sma9, 1, -1),
        "MA_Cross": np.where(sma20 > sma50, 1, -1),
        "MACD": np.where(macd > signal, 1, -1),
        "RSI": rsi_r,

        "Bullish": bullish_engulfing(df),
        "Bearish": -bearish_engulfing(df),

        "Target": np.round(target, 2),
        "SSL": np.round(ssl, 2),
    }, index=df.index)

    out["Score"] = (
        out["Above_SMA9"] +
        out["MA_Cross"] +
        out["MACD"] +
        np.where(rsi_r > 60, 1, np.where(rsi_r < 40, -1, 0)) +
        out["Bullish"] +
        out["Bearish"]
    )

    valid = pd.concat([sma9, sma20, sma50, macd, signal, rsi, pp], axis=1).notna().all(axis=1)
    return out[valid]


def add_trade_metrics(df):
    """Add Target %, Final SL, SL % and RR columns to a signals frame."""
    df = df.copy()

    df.loc[:, 'Target %'] = ((df['Target'] / df['cmp']) * 100 - 100).round()
    df.loc[:, 'Final SL'] = ((df['SSL'] + df['cmp']) / 2).round()
    df.loc[:, 'SL %'] = (100 - (df['Final SL'] / df['cmp']) * 100).round()

    df['RR'] = np.where(
        (df['cmp'] > df['Final SL']) &
        (df['Target'] > df['cmp']),
        (df['Target'] - df['cmp']) /
        (df['cmp'] - df['Final SL']),
        np.nan
    )

    df['RR'] = df['RR'].round(2)

    return df


# ---------------- FILTER + RANK ---------------- #

def apply_filters(df, min_rsi, min_rr, min_target_pct,
                  bullish_only=True, macd_positive=True):
    """Apply the screener's trade filters and add RankScore.

    Shared by the Streamlit app and the backtest so both use the same rules.
    """
    df_filtered = df.copy()

    if bullish_only:
        df_filtered = df_filtered[df_filtered['Above_SMA9'] == 1]

    if macd_positive:
        df_filtered = df_filtered[df_filtered['MACD'] == 1]

    df_filtered = df_filtered[df_filtered['RSI'] >= min_rsi]
    df_filtered = df_filtered[df_filtered['Target %'] >= min_target_pct]

    df_filtered = df_filtered[df_filtered['RR'].notna()]
    df_filtered = df_filtered[df_filtered['RR'] >= min_rr].copy()

    df_filtered['RankScore'] = (
        df_filtered['Score'] * 0.6 +
        df_filtered['RR'].fillna(0) * 0.4
    )

    return df_filtered


# ---------------- MAIN ENGINE ---------------- #

def stock_status(tickers, start, end):

    results = []
    failed = []

    data_raw = download_batch(tickers, start, end)
    data = normalize_yf_data(data_raw, tickers)

    for tick in tickers:
        try:
            df = data.get(tick)

            if df is None or df.empty:
                df = download_single(tick, start, end)

            df = clean_price_data(df)
            if df is None:
                failed.append(tick)
                continue

            signals = compute_signals(df)

            # Today's screen needs a valid signal on the latest day
            if signals.empty or signals.index[-1] != df.index[-1]:
                failed.append(tick)
                continue

            row = signals.iloc[[-1]].reset_index(drop=True)
            row.insert(0, "ticker", tick)
            results.append(row)

        except Exception as e:
            print(f"Error processing {tick}: {e}")
            failed.append(tick)

    df_final = pd.concat(results, ignore_index=True) if results else pd.DataFrame()

    if not df_final.empty:
        df_final = add_trade_metrics(df_final)
        df_final = df_final.sort_values(by="Score", ascending=False).reset_index(drop=True)

    print(f"\nProcessed: {len(results)} | Failed: {len(failed)}")

    return df_final


# ---------------- WRAPPER ---------------- #

def run_stock_selection(tickers):
    end = datetime.datetime.today()
    start = end - datetime.timedelta(days=365)
    return stock_status(tickers, start, end)
