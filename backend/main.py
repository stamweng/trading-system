# backend/main.py
import os, io, re, traceback
import pandas as pd
import psycopg2
import psycopg2.extras
from datetime import datetime, date
from typing import List
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
from pathlib import Path
from pydantic import BaseModel

from backend.processing import process_and_update_positions
from backend.database import initialize_database

def to_float(value):
    if value is None: return None
    try: return float(value)
    except (ValueError, TypeError): return None

class AssetTicker(BaseModel):
    ticker: str

current_dir = Path(__file__).parent
env_path = current_dir.parent / '.env'
load_dotenv(dotenv_path=env_path)

DB_USER, DB_PASSWORD, DB_HOST, DB_NAME = os.getenv('DB_USER'), os.getenv('DB_PASSWORD'), os.getenv('DB_HOST'), os.getenv('DB_NAME')
DB_CONNECT_STRING = f"dbname='{DB_NAME}' user='{DB_USER}' password='{DB_PASSWORD}' host='{DB_HOST}'"

app = FastAPI(title="交易系統後端 API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost", "http://localhost:3000"],
    allow_credentials=True, allow_methods=["*"], allow_headers=["*"],
)

@app.on_event("startup")
def on_startup():
    conn = get_db_connection()
    if conn:
        initialize_database(conn)
        conn.close()

def get_db_connection():
    try:
        return psycopg2.connect(DB_CONNECT_STRING)
    except psycopg2.OperationalError as e:
        print(f"錯誤：無法連接到 PostgreSQL 數據庫。詳細錯誤: {e}")
        return None

def parse_trade_file(file_content: bytes, filename: str) -> List[dict]:
    """
    Parses trade files using a robust option detail extractor
    that handles multiple date formats in the description.
    """
    try:
        if filename.endswith('.xlsx'):
            df = pd.read_excel(io.BytesIO(file_content), engine='openpyxl')
        else:
            try:
                decoded_content = file_content.decode('utf-8')
            except UnicodeDecodeError:
                decoded_content = file_content.decode('latin1')

            df = pd.read_csv(io.StringIO(decoded_content), delim_whitespace=True, header=None)
            header_row_index = df[df[0].astype(str).str.contains('Account|account_type', case=False, na=False)].index.min()
            if pd.isna(header_row_index):
                print("Error: Could not locate the header row in the file.")
                return []
            df.columns = df.iloc[header_row_index]
            df = df.drop(df.index[:header_row_index + 1]).reset_index(drop=True)

        # normalize columns & dedup duplicate names
        cols = pd.Series([str(col).strip().lower().replace(' ', '_').replace('/', '_').replace('.', '_') for col in df.columns])
        seen, new_cols = {}, []
        for col in cols:
            if col in seen:
                new_cols.append(f"{col}_{seen.get(col, 0)}")
                seen[col] = seen.get(col, 0) + 1
            else:
                new_cols.append(col)
                seen[col] = 1
        df.columns = new_cols

        trades = []
        for index, row in df.iterrows():
            try:
                ticker_str = str(row.get('symbol', '')).strip()
                if not ticker_str: 
                    continue

                description = str(row.get('description', ''))
                option_type, expiration_date = None, None
                # Sogo/IB 常見的選擇權樣式
                if ticker_str.startswith('.'):
                    match1 = re.search(r'(\d{4}\s\w{3}\s\d{1,2})\s([PC])', description)
                    match2 = re.search(r'(\w{3}\s\d{1,2}\s\d{4})\s.*?([PC])', description)
                    if match1:
                        date_str, pc_char = match1.group(1), match1.group(2)
                        expiration_date = datetime.strptime(date_str, '%Y %b %d').date()
                        option_type = 'Put' if pc_char == 'P' else 'Call'
                    elif match2:
                        date_str, pc_char = match2.group(1), match2.group(2)
                        expiration_date = datetime.strptime(date_str, '%b %d %Y').date()
                        option_type = 'Put' if pc_char == 'P' else 'Call'

                trade_date = pd.to_datetime(row['trade_date'])
                exec_time_str = ''.join(filter(str.isdigit, str(row.get('exec_time', '0')))).zfill(6)
                trade_datetime = trade_date.replace(
                    hour=int(exec_time_str[0:2]), minute=int(exec_time_str[2:4]), second=int(exec_time_str[4:6])
                )
                # 轉成 Python datetime 並指定 UTC（避免 naive 寫入 TIMESTAMPTZ 時區混亂）
                trade_datetime = pd.Timestamp(trade_datetime).to_pydatetime().replace(tzinfo=timezone.utc)
                action_map = {
                    'B': 'Buy', 'S': 'Sell',
                    'BTO': 'Buy To Open', 'BTC': 'Buy To Close',
                    'STO': 'Sell To Open', 'STC': 'Sell To Close'
                }
                action = action_map.get(str(row.get('buy_sell', '')).strip(), 'Unknown')

                quantity = pd.to_numeric(row.get('qty'), errors='coerce')
                price = pd.to_numeric(row.get('price'), errors='coerce')
                if pd.isna(quantity) or pd.isna(price):
                    continue
                quantity = abs(float(quantity))  # ← 這行新增，避免把券商的負號帶進後續

                trades.append({
                    "source": "Sogotrade",
                    "broker_account": str(row.get('account_type', '')),
                    "transaction_date": trade_datetime,
                    "ticker": ticker_str,
                    "action": action,
                    "quantity": quantity,
                    "price": price,
                    "commission": to_float(row.get('comm_')) or 0,
                    "fees": to_float(row.get('fees')) or 0,
                    "option_type": option_type,
                    "expiration_date": expiration_date,
                })
            except Exception as e:
                print(f"Error processing row {index + 1}: {e}. Row data: {row.to_dict()}")
                continue

        print(f"Total trades parsed: {len(trades)}")
        return trades
    except Exception as e:
        print(f"Failed to parse file: {e}")
        traceback.print_exc()
        return []

@app.post("/api/trades/upload")
async def upload_trades(file: UploadFile = File(...)):
    """Step 1: Receives a file, parses it, and inserts only new, non-duplicate trades."""
    file_content = await file.read()
    parsed_trades = parse_trade_file(file_content, file.filename)
    if not parsed_trades:
        return {"message": "文件中沒有解析到有效的交易紀錄。"}

    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")
    try:
        with conn.cursor() as cur:
            insert_sql = """
                INSERT INTO "RawTradeLog"
                (source, broker_account, transaction_date, ticker, action, quantity, price, commission, fees, option_type, expiration_date)
                VALUES %s
                ON CONFLICT (transaction_date, ticker, quantity, price, action) DO NOTHING
                RETURNING 1;
            """
            values = [
                (
                    t['source'], t['broker_account'], t['transaction_date'], t['ticker'], t['action'],
                    t['quantity'], t['price'], t['commission'], t['fees'],
                    t.get('option_type'), t.get('expiration_date')
                )
                for t in parsed_trades
            ]
            # 為了讓 RETURNING 能一次回傳完整筆數，將 page_size 設為總筆數，合併成單一 INSERT
            psycopg2.extras.execute_values(cur, insert_sql, values, page_size=len(values))
            inserted_rows = cur.fetchall()  # 每插入一筆會回傳一行「1」
            inserted_count = len(inserted_rows)
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"數據庫寫入失敗: {e}")
    finally:
        conn.close()

    return {"message": f"文件處理完成。總共 {len(parsed_trades)} 筆交易，新增了 {inserted_count} 筆新紀錄。請觸發倉位重算。"}

@app.post("/api/positions/recalculate")
def trigger_recalculation():
    """Step 2: Independently triggers a recalculation for all relevant tickers."""
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")

    affected_tickers = []
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT DISTINCT ticker FROM "RawTradeLog" WHERE position_id IS NULL
                UNION
                SELECT DISTINCT ticker FROM "PositionLog" WHERE status = 'Open';
            """)
            affected_tickers = [row['ticker'] for row in cur.fetchall()]

        if not affected_tickers:
            return {"message": "沒有需要重算的倉位。"}

        process_and_update_positions(conn, affected_tickers)

    except Exception as e:
        conn.rollback()
        print("--- AN ERROR OCCURRED DURING RECALCULATION ---"); traceback.print_exc(); print("------------------------------------")
        raise HTTPException(status_code=500, detail=f"倉位重算失敗: {e}")
    finally:
        conn.close()

    return {"message": f"已成功為 {len(affected_tickers)} 個股票重算倉位。"}

@app.get("/api/positions")
def get_all_positions():
    """Gets all positions and applies the auto-expire logic for options."""
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM \"PositionLog\" ORDER BY entry_time DESC;")
            positions = cur.fetchall()

            # 臨時：前端顯示所需的到期狀態（最終會改由 processing 落庫）
            today = date.today()
            for p in positions:
                expiration_date = p.get('expiration_date')
                if p['status'] == 'Open' and expiration_date and expiration_date < today:
                    p['status'] = 'Closed (Expired)'
                    exit_dt = datetime.combine(expiration_date, datetime.min.time())
                    if p.get('entry_time') and getattr(p['entry_time'], "tzinfo", None) is not None and exit_dt.tzinfo is None:
                        exit_dt = exit_dt.replace(tzinfo=p['entry_time'].tzinfo)
                    p['exit_time'] = exit_dt
                    p['avg_exit_price'] = 0
                    gross_pnl = -(p['avg_entry_price'] * p['max_position_size'])
                    if p['ticker'].startswith('.'):
                        gross_pnl *= 100
                    p['gross_pnl'] = gross_pnl
                    p['net_pnl'] = gross_pnl - p['total_commission'] - p['total_fees']

            open_stock_tickers = [p['ticker'] for p in positions if p['status'] == 'Open' and not p['ticker'].startswith('.')]
            latest_prices = {}
            if open_stock_tickers:
                price_query = 'SELECT DISTINCT ON (ticker) ticker, "close" AS latest_price FROM "MarketData_OHLCV" WHERE ticker = ANY(%s) ORDER BY ticker, "timestamp" DESC;'
                cur.execute(price_query, (open_stock_tickers,))
                price_results = cur.fetchall()
                for row in price_results:
                    latest_prices[row['ticker']] = row['latest_price']

            for p in positions:
                if p['status'] == 'Open':
                    latest_price = latest_prices.get(p['ticker'])
                    p['latest_price'] = latest_price
                    if p.get('quantity') is not None and latest_price is not None:
                        p['market_value'] = float(p['quantity']) * float(latest_price)
                    else:
                        p['market_value'] = None
            return positions
    finally:
        conn.close()

@app.get("/api/raw-trades")
def get_raw_trades(page: int = 1, limit: int = 50, sort_by: str = "transaction_date", order: str = "desc"):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            allowed_sort_columns = ["log_id", "transaction_date", "ticker", "action", "quantity", "price", "commission", "fees", "imported_at"]
            if sort_by not in allowed_sort_columns: sort_by = "transaction_date"
            if order.lower() not in ["asc", "desc"]: order = "desc"
            offset = (page - 1) * limit
            cur.execute('SELECT COUNT(*) FROM "RawTradeLog";')
            total_records = cur.fetchone()['count']
            query = f'SELECT * FROM "RawTradeLog" ORDER BY "{sort_by}" {order} LIMIT %s OFFSET %s;'
            cur.execute(query, (limit, offset))
            trades = cur.fetchall()
            return {"total_records": total_records, "page": page, "limit": limit, "data": trades}
    finally:
        conn.close()

@app.get("/api/asset-pool")
def get_asset_pool_api():
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute('SELECT * FROM "AssetPool" ORDER BY ticker ASC;')
            assets = cur.fetchall()
            return assets
    finally:
        conn.close()

@app.post("/api/asset-pool")
async def add_to_asset_pool(asset: AssetTicker):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")
    try:
        with conn.cursor() as cur:
            cur.execute(
                'INSERT INTO "AssetPool" (ticker, description, asset_class) VALUES (%s, %s, %s) ON CONFLICT (ticker) DO NOTHING;',
                (asset.ticker.upper(), 'Manually added', 'Stock')
            )
            conn.commit()
            return {"message": f"操作成功。{asset.ticker.upper()} 已被加入或已存在於資產池中。"}
    except psycopg2.Error as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"數據庫寫入錯誤: {str(e)}")
    finally:
        conn.close()

@app.delete("/api/asset-pool/{ticker}")
async def remove_from_asset_pool(ticker: str):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")
    try:
        with conn.cursor() as cur:
            cur.execute('DELETE FROM "AssetPool" WHERE ticker = %s;', (ticker.upper(),))
            conn.commit()
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail=f"在資產池中找不到代碼: {ticker.upper()}")
            return {"message": f"成功從資產池中刪除 {ticker.upper()}"}
    except psycopg2.Error as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"數據庫操作失敗: {e}")
    finally:
        conn.close()

if __name__ == "__main__":
    import uvicorn
    print("若要啟動後端服務，請在終端機中執行以下指令：")
    print("uvicorn backend.main:app --reload")
