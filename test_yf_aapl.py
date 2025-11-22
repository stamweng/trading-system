# pip install yfinance pandas
import datetime as dt
import pandas as pd
import yfinance as yf

def fetch_with_download():
    end = dt.date.today()
    start = end - dt.timedelta(days=365)

    df = yf.download(
        tickers="AAPL",
        start=start,
        end=end,
        interval="1d",
        auto_adjust=False,
        group_by="column",   # 關鍵：避免 MultiIndex 欄位
        progress=False,
        threads=True
    )

    # 若仍是 MultiIndex，展平
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [' '.join([c for c in col if c]).strip() for col in df.columns.values]
        # 例如會變成 "AAPL Open" ...，那就取出 AAPL 前綴
        df = df[[c for c in df.columns if c.startswith("AAPL ")]]
        df.columns = [c.replace("AAPL ", "") for c in df.columns]

    return df

def fetch_with_history():
    # 有時 Ticker().history 比 download 更穩
    end = dt.date.today()
    start = end - dt.timedelta(days=365)
    tkr = yf.Ticker("AAPL")
    df = tkr.history(start=start, end=end, interval="1d", auto_adjust=False)
    # history 回來通常就是單層欄位
    return df

def main():
    # 方案 A
    df = fetch_with_download()

    # 若 A 拿不到，再嘗試方案 B
    if df is None or df.empty or not set(["Open","High","Low","Close","Volume"]).issubset(df.columns):
        df = fetch_with_history()

    # 基本檢查
    assert not df.empty, "下載結果是空的（可能網路或 Yahoo 風控暫時阻擋）"
    required_cols = {"Open", "High", "Low", "Close", "Volume"}
    # Adj Close 有時不存在（例如某些來源/參數），先不硬性要求
    assert required_cols.issubset(df.columns), f"缺少欄位：{required_cols - set(df.columns)}"
    assert len(df) > 150, f"資料筆數異常：{len(df)}"

    print("=== COLUMNS ===")
    print(df.columns.tolist())
    print("=== HEAD ===")
    print(df.head())
    print("\n=== TAIL ===")
    print(df.tail())
    print(f"\nRows: {len(df)}, Range: {df.index.min().date()} -> {df.index.max().date()}")

    out = f"AAPL_ohlcv_{df.index.min().date()}_{df.index.max().date()}.csv"
    df.to_csv(out, index=True, encoding="utf-8")
    print(f"Saved to {out}")

if __name__ == "__main__":
    main()
