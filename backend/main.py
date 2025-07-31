import os
import io
import pandas as pd
import psycopg2
import psycopg2.extras
from datetime import datetime
from typing import List
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
from pathlib import Path

# 1. 導入我們的倉位處理函數
from backend.processing import process_and_update_positions
from backend.database import initialize_database

# --- 在程式碼開頭加載 .env 檔案中的環境變數 ---
current_dir = Path(__file__).parent
env_path = current_dir / '.env'
load_dotenv(dotenv_path=env_path)

# --- 從環境變數讀取設定 ---
DB_USER = os.getenv('DB_USER')
DB_PASSWORD = os.getenv('DB_PASSWORD')
DB_HOST = os.getenv('DB_HOST')
DB_NAME = os.getenv('DB_NAME')

# 組成數據庫連接字符串
DB_CONNECT_STRING = f"dbname='{DB_NAME}' user='{DB_USER}' password='{DB_PASSWORD}' host='{DB_HOST}'"

# 初始化 FastAPI 應用
app = FastAPI(title="交易系統後端 API")

# --- 設定 CORS ---
origins = [
    "http://localhost",
    "http://localhost:3000",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.on_event("startup")
def on_startup():
    """應用啟動時，初始化數據庫"""
    conn = get_db_connection()
    if conn:
        initialize_database(conn)
        conn.close()

def get_db_connection():
    """建立並返回數據庫連接"""
    try:
        conn = psycopg2.connect(DB_CONNECT_STRING)
        return conn
    except psycopg2.OperationalError as e:
        print(f"錯誤：無法連接到 PostgreSQL 數據庫。詳細錯誤: {e}")
        return None

def parse_trade_file(file_content: bytes, filename: str) -> List[dict]:
    """
    根據文件擴展名解析交易紀錄文件 (支持 .xlsx 和 .txt/.csv)。
    """
    try:
        if filename.endswith('.xlsx'):
            df = pd.read_excel(io.BytesIO(file_content), engine='openpyxl')
        else:
            df = pd.read_csv(io.StringIO(file_content.decode('utf-8')), sep='\s\s+', engine='python')

        print(f"Original columns: {list(df.columns)}")
        print(f"DataFrame shape: {df.shape}")
        print(f"First few rows:\n{df.head()}")

        # Normalize column names and remove duplicates
        cols = pd.Series([str(col).strip().lower().replace(' ', '_').replace('/', '_').replace('.', '_') for col in df.columns])
        seen = {}
        new_cols = []
        for i, col in enumerate(cols):
            if col in seen:
                new_cols.append(f"{col}_{seen[col]}")
                seen[col] += 1
            else:
                new_cols.append(col)
                seen[col] = 1
        df.columns = new_cols
        
        # Let's select the first symbol column if duplicates exist
        if 'symbol_1' in df.columns:
            df['symbol'] = df['symbol'].fillna(df['symbol_1'])
            df = df.drop(columns=['symbol_1'])

        print(f"Normalized and de-duplicated columns: {list(df.columns)}")
        
        trades = []
        for index, row in df.iterrows():
            print(f"Processing row {index + 1}: {row.to_dict()}")
            try:
                # --- Validate essential fields ---
                if pd.isna(row.get('trade_date')) or pd.isna(row.get('buy_sell')):
                    print(f"Skipping row {index + 1}: Missing essential fields (date or buy_sell)")
                    continue
                
                # --- Extract ticker symbol ---
                ticker = row.get('symbol')
                if pd.isna(ticker):
                    # Try to extract ticker from description
                    description = str(row.get('description', ''))
                    if description and description != 'nan':
                        # For most stocks, use the first word of description as ticker
                        # For options, extract the underlying symbol
                        if '@' in description:  # Options format like "AAPL 2025 Jun 20 P @ 175.000"
                            ticker = description.split()[0]
                        else:
                            # For regular stocks, try to extract from description
                            # Examples: "TESLA INC" -> "TSLA", "APPLE INC" -> "AAPL"
                            desc_words = description.split()
                            if len(desc_words) > 0:
                                ticker = desc_words[0]  # Use first word as ticker approximation
                    
                    if not ticker or pd.isna(ticker) or str(ticker) == 'nan':
                        print(f"Skipping row {index + 1}: No ticker symbol available")
                        continue

                # --- Parse date and time ---
                trade_date = pd.to_datetime(row['trade_date'])
                exec_time_str = ''.join(filter(str.isdigit, str(row.get('exec_time', '0')))).zfill(6)
                
                trade_datetime = trade_date.replace(
                    hour=int(exec_time_str[0:2]),
                    minute=int(exec_time_str[2:4]),
                    second=int(exec_time_str[4:6])
                )
                
                # --- Parse action ---
                action_map = {'B': 'Buy', 'S': 'Sell', 'BTO': 'Buy To Open', 'BTC': 'Buy To Close', 'STO': 'Sell To Open', 'STC': 'Sell To Close'}
                action = action_map.get(str(row['buy_sell']).strip(), 'Unknown')

                # --- Parse numeric values ---
                quantity = abs(pd.to_numeric(row.get('qty'), errors='coerce'))
                price = pd.to_numeric(row.get('price'), errors='coerce')
                
                # Handle 'comm.' -> 'comm_' normalization
                commission_val = row.get('comm_')
                if pd.isna(commission_val):
                    commission_val = row.get('comm') # Fallback to 'comm'
                commission = pd.to_numeric(commission_val, errors='coerce')

                fees = pd.to_numeric(row.get('fees'), errors='coerce')

                # Skip row if essential numeric values are invalid
                if pd.isna(quantity) or pd.isna(price):
                    print(f"Skipping row {index + 1}: Invalid numeric values - qty: {quantity}, price: {price}")
                    continue

                print(f"Successfully parsed row {index + 1}")
                trades.append({
                    "source": "Sogotrade",
                    "broker_account": str(row.get('account_type', '')),
                    "transaction_date": trade_datetime,
                    "ticker": str(ticker),
                    "action": action,
                    "quantity": quantity,
                    "price": price,
                    "commission": commission if not pd.isna(commission) else 0,
                    "fees": fees if not pd.isna(fees) else 0,
                })
            except Exception as e:
                print(f"Error processing row {index + 2}: {e}. Row data: {row.to_dict()}")
                continue

        print(f"Total trades parsed: {len(trades)}")
        return trades
    except Exception as e:
        print(f"Failed to parse file: {e}")
        raise HTTPException(status_code=400, detail=f"文件解析失敗: {e}")

@app.get("/api/status")
def get_status():
    """一個簡單的測試端點，用於檢查 API 服務和數據庫連接狀態"""
    conn = get_db_connection()
    if conn:
        conn.close()
        return {"status": "ok", "message": "API 服務正常，數據庫連接成功。"}
    else:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")

@app.post("/api/trades/upload")
async def upload_trades(file: UploadFile = File(...)):
    """
    接收前端上傳的交易紀錄文件，解析後存入 RawTradeLog 表。
    """
    file_content = await file.read()
    
    parsed_trades = parse_trade_file(file_content, file.filename)
    
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")

    try:
        with conn.cursor() as cur:
            insert_query = """
                INSERT INTO "RawTradeLog" (source, broker_account, transaction_date, ticker, action, quantity, price, commission, fees)
                VALUES %s;
            """
            values = [(t['source'], t['broker_account'], t['transaction_date'], t['ticker'], t['action'], t['quantity'], t['price'], t['commission'], t['fees']) for t in parsed_trades]
            psycopg2.extras.execute_values(cur, insert_query, values)
        conn.commit()
        
        # 2. 在導入成功後，立即觸發倉位彙總引擎
        process_and_update_positions(conn)
        
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"數據庫寫入失敗: {e}")
    finally:
        conn.close()
        
    return {"message": f"成功導入 {len(parsed_trades)} 筆交易紀錄，並已更新倉位。"}

# --- 3. 新增查詢 API 端點 ---
@app.get("/api/positions")
def get_all_positions():
    """獲取所有倉位紀錄"""
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM \"PositionLog\" ORDER BY entry_time DESC;")
            positions = cur.fetchall()
            return positions
    finally:
        conn.close()

@app.get("/api/positions/{position_id}")
def get_position_by_id(position_id: str):
    """根據 ID 獲取單個倉位的詳細信息"""
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM \"PositionLog\" WHERE position_id = %s;", (position_id,))
            position = cur.fetchone()
            if not position:
                raise HTTPException(status_code=404, detail="找不到指定的倉位。")
            return position
    finally:
        conn.close()

# 提示如何在終端機中運行此服務
if __name__ == "__main__":
    import uvicorn
    print("若要啟動後端服務，請在終端機中執行以下指令：")
    print("uvicorn main:app --reload")
