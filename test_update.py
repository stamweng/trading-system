import datetime as dt
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg2
import psycopg2.extras
import yfinance as yf

TICKER = "AAPL"
LOOKBACK_DAYS = 365
SOURCE_TZ = ZoneInfo("America/New_York")
TARGET_TZ = ZoneInfo("Asia/Taipei")

def as_float(val):
    return None if pd.isna(val) else float(val)

def as_int(val):
    return None if pd.isna(val) else int(val)

print(f"Downloading {TICKER} daily bars from yfinance…")
start = dt.date.today() - dt.timedelta(days=LOOKBACK_DAYS)
df = yf.download(
    tickers=TICKER,  # ← 注意這裡
    start=start,
    progress=False,
    auto_adjust=False,
    interval="1d",
)
print(f"downloaded rows = {len(df)}, columns = {list(df.columns)}")
if df.empty:
    raise SystemExit("yfinance 回傳空資料；檢查符號或網路狀態")

df = df.reset_index()

flat_cols = []
for col in df.columns:
    if isinstance(col, tuple):
        flat_cols.append(col[0] or col[-1])
    else:
        flat_cols.append(col)
df.columns = flat_cols

if "Date" not in df.columns:
    first_col = df.columns[0]
    df = df.rename(columns={first_col: "Date"})

rows = []
for record in df.itertuples(index=False):
    ts = getattr(record, "Date", None)
    if ts is None:
        continue
    if getattr(ts, "tzinfo", None) is None:
        ts = pd.Timestamp(ts).tz_localize(SOURCE_TZ)
    else:
        ts = ts.tz_convert(SOURCE_TZ)
    timestamp = ts.tz_convert(TARGET_TZ)
    rows.append(
        {
            "ticker": TICKER,
            "timestamp": timestamp,
            "open": as_float(getattr(record, "Open", None)),
            "high": as_float(getattr(record, "High", None)),
            "low": as_float(getattr(record, "Low", None)),
            "close": as_float(getattr(record, "Close", None)),
            "volume": as_int(getattr(record, "Volume", None)),
        }
    )

print(f"usable row count = {len(rows)}")
if not rows:
    raise SystemExit("沒有任何可用行（欄位可能抓錯）")

conn = psycopg2.connect(
    dbname="trading_system",
    user="postgres",
    password="AA2025aa",
    host="localhost",
)
with conn, conn.cursor() as cur:
    psycopg2.extras.execute_values(
        cur,
        """
        INSERT INTO "MarketData_OHLCV"
          (ticker, "timestamp", "open", high, low, "close", volume)
        VALUES %s
        ON CONFLICT (ticker, "timestamp") DO UPDATE SET
          "open"  = EXCLUDED."open",
          high    = EXCLUDED.high,
          low     = EXCLUDED.low,
          "close" = EXCLUDED."close",
          volume  = EXCLUDED.volume;
        """,
        [
            (
                r["ticker"],
                r["timestamp"],
                r["open"],
                r["high"],
                r["low"],
                r["close"],
                r["volume"],
            )
            for r in rows
        ],
        page_size=len(rows),
    )

with conn.cursor() as cur:
    cur.execute(
        'SELECT MAX("timestamp") FROM "MarketData_OHLCV" WHERE ticker = %s;',
        (TICKER,),
    )
    latest = cur.fetchone()[0]
print(f"DB 最新日期 = {latest}")
conn.close()
