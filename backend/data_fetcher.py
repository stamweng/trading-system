import os
import requests
import psycopg2
import psycopg2.extras # 用於字典游標
import time
from datetime import datetime, timedelta, date
from dotenv import load_dotenv
from pathlib import Path

# --- 在程式碼開頭加載 .env 檔案中的環境變數 ---
current_dir = Path(__file__).parent
env_path = current_dir / '.env'
load_dotenv(dotenv_path=env_path)

# --- 從環境變數讀取設定 ---
POLYGON_API_KEY = os.getenv('POLYGON_API_KEY')
DB_USER = os.getenv('DB_USER')
DB_PASSWORD = os.getenv('DB_PASSWORD')
DB_HOST = os.getenv('DB_HOST')
DB_NAME = os.getenv('DB_NAME')

# 組成數據庫連接字符串
DB_CONNECT_STRING = f"dbname='{DB_NAME}' user='{DB_USER}' password='{DB_PASSWORD}' host='{DB_HOST}'"

def get_db_connection():
    """建立並返回數據庫連接"""
    try:
        conn = psycopg2.connect(DB_CONNECT_STRING)
        return conn
    except psycopg2.OperationalError as e:
        print(f"錯誤：無法連接到 PostgreSQL 數據庫。請檢查您的連接設定與數據庫服務狀態。")
        print(f"詳細錯誤: {e}")
        return None

def get_asset_pool(conn):
    """從數據庫獲取資產池列表"""
    tickers = []
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT ticker FROM \"AssetPool\";")
        results = cur.fetchall()
        for row in results:
            tickers.append(row['ticker'])
    return tickers

def fetch_polygon_single_day_data(ticker, target_date):
    """
    [新] 從 Polygon.io API 獲取指定某一天的日線數據 (Open/Close API)。
    這是免費方案最有可能支援的接口。
    """
    date_str = target_date.strftime('%Y-%m-%d')
    url = f"https://api.polygon.io/v1/open-close/{ticker}/{date_str}?adjusted=true&apiKey={POLYGON_API_KEY}"
    
    try:
        res = requests.get(url)
        # 針對 403 Forbidden 錯誤提供更明確的提示
        if res.status_code == 403:
            print(f"錯誤 403 - Forbidden: 您的 API 金鑰 '{POLYGON_API_KEY[:4]}...{POLYGON_API_KEY[-4:]}' 可能沒有權限訪問此數據接口。請檢查您在 Polygon.io 上的訂閱方案。")
            return None
        res.raise_for_status()
        data = res.json()
        
        if data.get('status') != 'OK' or data.get('from') is None:
            return None
        
        # 將返回的數據轉換為我們需要的格式
        return {
            'ticker': ticker,
            'timestamp': datetime.strptime(data['from'], '%Y-%m-%d'),
            'open': data['open'],
            'high': data['high'],
            'low': data['low'],
            'close': data['close'],
            'volume': data['volume']
        }
    except requests.exceptions.RequestException as e:
        print(f"獲取 {ticker} 在 {date_str} 的數據時出錯: {e}")
        return None

def save_market_data(conn, data_list):
    """將市場數據批量存入數據庫，使用 ON CONFLICT 避免重複"""
    if not data_list:
        return
        
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            """INSERT INTO "MarketData_OHLCV" (ticker, "timestamp", "open", high, low, "close", volume) 
               VALUES %s ON CONFLICT (ticker, "timestamp") DO NOTHING""",
            [(d['ticker'], d['timestamp'], d['open'], d['high'], d['low'], d['close'], d['volume']) for d in data_list]
        )
    conn.commit()
    print(f"成功處理 {len(data_list)} 筆來自 Polygon.io 的 {data_list[0]['ticker']} 市場數據。")

def main():
    """主執行函數"""
    if not POLYGON_API_KEY or "YOUR" in POLYGON_API_KEY:
        print("錯誤：請在 .env 檔案中設定您個人的、有效的 POLYGON_API_KEY。")
        return

    conn = get_db_connection()
    if not conn:
        return

    try:
        tickers = get_asset_pool(conn)
        if not tickers:
            print("資產池為空，沒有需要更新的標的。請先使用 pgAdmin 在 AssetPool 表中加入資產。")
            return
            
        print(f"開始使用 Polygon.io 更新資產池中的 {len(tickers)} 個標的...")
        
        for ticker in tickers:
            # --- 簡化邏輯：只嘗試獲取前一天的數據 ---
            # 為了確保是已收盤的交易日，我們回溯幾天尋找
            data_found = False
            for i in range(1, 5): # 最多回溯4天
                previous_day = date.today() - timedelta(days=i)
                # 跳過週末
                if previous_day.weekday() >= 5:
                    continue
                
                print(f"正在嘗試獲取 {ticker} 在 {previous_day.strftime('%Y-%m-%d')} 的數據...")
                market_data = fetch_polygon_single_day_data(ticker, previous_day)
                
                if market_data:
                    save_market_data(conn, [market_data])
                    data_found = True
                    break # 找到數據後就停止回溯
                else:
                    print(f"在 {previous_day.strftime('%Y-%m-%d')} 沒有為 {ticker} 找到數據，可能當天為假日或無交易。")
                    time.sleep(13) # 每次請求後等待，避免觸發 API 速率限制

            if not data_found:
                print(f"在最近幾個交易日都未能為 {ticker} 獲取到數據。")

    finally:
        if conn:
            conn.close()
        print("數據更新完成。")

if __name__ == "__main__":
    main()