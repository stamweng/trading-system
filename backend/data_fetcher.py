# data_fetcher.py
import os
import time
import requests
import psycopg2
import psycopg2.extras
from datetime import datetime, timedelta, date
from dotenv import load_dotenv
from pathlib import Path
from typing import Optional, List, Dict

# --- 載入 .env ---
current_dir = Path(__file__).parent
env_path = current_dir / '.env'
if not env_path.exists():
    # 若腳本放在專案根以外，試著讀父層
    parent_env = current_dir.parent / '.env'
    if parent_env.exists():
        env_path = parent_env
load_dotenv(dotenv_path=env_path)

# --- 環境變數 ---
POLYGON_API_KEY = os.getenv('POLYGON_API_KEY', '')
DB_USER = os.getenv('DB_USER', '')
DB_PASSWORD = os.getenv('DB_PASSWORD', '')
DB_HOST = os.getenv('DB_HOST', 'localhost')
DB_NAME = os.getenv('DB_NAME', '')
RATE_DELAY = float(os.getenv('POLYGON_RATE_DELAY', '13'))  # 秒；免費方案建議 >= 12~13

DB_CONNECT_STRING = f"dbname='{DB_NAME}' user='{DB_USER}' password='{DB_PASSWORD}' host='{DB_HOST}'"

# ---------- DB Helpers ----------
def get_db_connection():
    try:
        return psycopg2.connect(DB_CONNECT_STRING)
    except psycopg2.OperationalError as e:
        print("錯誤：無法連接到 PostgreSQL。請檢查連線設定/服務狀態。")
        print(f"詳細錯誤: {e}")
        return None

def save_market_data(conn, rows: List[Dict]):
    """批量寫入 MarketData_OHLCV；已有即略過。"""
    if not rows:
        return
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO "MarketData_OHLCV"(ticker, "timestamp", "open", high, low, "close", volume)
            VALUES %s
            ON CONFLICT (ticker, "timestamp") DO NOTHING;
            """,
            [
                (
                    r["ticker"],
                    r["timestamp"],
                    r.get("open"),
                    r.get("high"),
                    r.get("low"),
                    r.get("close"),
                    r.get("volume"),
                )
                for r in rows
            ],
            page_size=len(rows),
        )
    conn.commit()
    print(f"✅ 已寫入 {len(rows)} 筆 {rows[0]['ticker']} 的行情資料。")

def get_asset_pool(conn) -> List[str]:
    """抓取資產池中的代碼（排除看起來像選擇權/點號代碼）。"""
    tickers: List[str] = []
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute('SELECT ticker FROM "AssetPool";')
        for row in cur.fetchall():
            t = (row["ticker"] or "").strip().upper()
            if not t or t.startswith("."):  # 選擇權/特殊代碼不走 polygon 股票端點
                continue
            tickers.append(t)
    return sorted(set(tickers))

def sync_open_positions_to_asset_pool(conn):
    """把未平倉股票同步到資產池（忽略以 . 開頭的選擇權代碼）。"""
    print("↻ 同步未平倉部位到資產池...")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute('SELECT DISTINCT ticker FROM "PositionLog" WHERE status = %s;', ('Open',))
            open_tickers = {r["ticker"].upper() for r in cur.fetchall() if r["ticker"] and not r["ticker"].startswith(".")}
            if not open_tickers:
                print("・目前無未平倉股票需要同步。")
                return
            cur.execute('SELECT ticker FROM "AssetPool";')
            pool = {r["ticker"].upper() for r in cur.fetchall()}
            to_add = sorted(open_tickers - pool)
            if not to_add:
                print("・資產池已包含所有未平倉股票。")
                return
            psycopg2.extras.execute_values(
                cur,
                'INSERT INTO "AssetPool"(ticker, description, asset_class) VALUES %s ON CONFLICT (ticker) DO NOTHING;',
                [(t, "Auto-added from open positions", "Stock") for t in to_add],
            )
            conn.commit()
            print(f"・已新增至資產池：{', '.join(to_add)}")
    except psycopg2.Error as e:
        conn.rollback()
        print(f"同步資產池時發生錯誤：{e}")

def get_latest_stored_date(conn, ticker: str) -> Optional[date]:
    """回傳 DB 內該 ticker 最新一筆日期（UTC），若無則回傳 None。"""
    with conn.cursor() as cur:
        cur.execute(
            'SELECT MAX(DATE("timestamp")) FROM "MarketData_OHLCV" WHERE ticker = %s;',
            (ticker,),
        )
        row = cur.fetchone()
        return row[0] if row and row[0] else None

# ---------- Polygon Helpers ----------
def backoff_sleep(attempt: int):
    time_to_sleep = min(RATE_DELAY * (1.5 ** (attempt - 1)), 60)
    time.sleep(time_to_sleep)

def fetch_polygon_single_day_data(session: requests.Session, ticker: str, target_date: date) -> Optional[Dict]:
    """
    使用 Polygon Open-Close API 取單日日線。
    https://api.polygon.io/v1/open-close/{ticker}/{date}?adjusted=true
    """
    if not POLYGON_API_KEY:
        print("錯誤：未設定 POLYGON_API_KEY。請於 .env 中設定。")
        return None

    url = f"https://api.polygon.io/v1/open-close/{ticker}/{target_date:%Y-%m-%d}"
    params = {"adjusted": "true", "apiKey": POLYGON_API_KEY}

    for attempt in range(1, 5):  # 最多重試 4 次
        try:
            res = session.get(url, params=params, timeout=20)
            if res.status_code == 403:
                print(f"⚠️ 403 Forbidden：API 方案無權限或金鑰受限（{ticker} {target_date}）。")
                return None
            if res.status_code == 429:
                print("⏳ 命中速率限制，稍後重試...")
                backoff_sleep(attempt)
                continue
            res.raise_for_status()
            data = res.json()
            if data.get("status") != "OK" or not data.get("from"):
                return None
            return {
                "ticker": ticker,
                "timestamp": datetime.strptime(data["from"], "%Y-%m-%d"),
                "open": data.get("open"),
                "high": data.get("high"),
                "low": data.get("low"),
                "close": data.get("close"),
                "volume": data.get("volume"),
            }
        except requests.RequestException as e:
            print(f"抓取 {ticker} {target_date} 失敗：{e}")
            backoff_sleep(attempt)
    return None

def recent_business_days(n: int = 5) -> List[date]:
    """回傳「往回」最近 n 個可能的交易日（排週末）。"""
    days: List[date] = []
    d = date.today() - timedelta(days=1)  # 從昨天開始找
    while len(days) < n:
        if d.weekday() < 5:  # 0~4: Mon~Fri
            days.append(d)
        d -= timedelta(days=1)
    return days

def fetch_and_store_for_ticker(conn, session: requests.Session, ticker: str, lookback_days: int = 5):
    """為單一 ticker 嘗試抓取最近可用的 1 個交易日資料並入庫。"""
    # 若 DB 已有最新日期，先跳過相同日
    latest_db_date = get_latest_stored_date(conn, ticker)
    for d in recent_business_days(lookback_days):
        if latest_db_date and d <= latest_db_date:
            # DB 已經有當日或更新的資料，不需抓更舊
            continue
        print(f"→ 嘗試 {ticker} @ {d}")
        row = fetch_polygon_single_day_data(session, ticker, d)
        if row:
            save_market_data(conn, [row])
            # 一次找到就收手（只補最近一個交易日）
            time.sleep(RATE_DELAY)
            return
        else:
            print(f"・{ticker} {d} 無資料（可能是假日或停牌），繼續回溯…")
            time.sleep(RATE_DELAY)
    print(f"✋ 最近 {lookback_days} 個交易日未取得到 {ticker} 的資料。")

# ---------- Main ----------
def main():
    if not POLYGON_API_KEY or "YOUR" in POLYGON_API_KEY:
        print("錯誤：請在 .env 設定有效的 POLYGON_API_KEY。")
        return

    conn = get_db_connection()
    if not conn:
        return

    try:
        sync_open_positions_to_asset_pool(conn)
        tickers = get_asset_pool(conn)
        if not tickers:
            print("資產池為空，無需更新。")
            return

        print(f"開始使用 Polygon.io 更新 {len(tickers)} 檔股票（以最近可交易日為目標）…")
        with requests.Session() as session:
            for i, t in enumerate(tickers, 1):
                print(f"[{i}/{len(tickers)}] {t}")
                fetch_and_store_for_ticker(conn, session, t, lookback_days=5)

        print("🎉 行情資料更新完成。")
    finally:
        try:
            conn.close()
        except Exception:
            pass

if __name__ == "__main__":
    main()
