# backend/main.py
import os, io, re, traceback
import pandas as pd
import numpy as np
import psycopg2
import psycopg2.extras
from datetime import datetime, date, timezone, timedelta
from typing import List
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
from pathlib import Path
from pydantic import BaseModel
import yfinance as yf
from zoneinfo import ZoneInfo

from backend.database import initialize_database, DB_CONNECT_STRING
from backend.processing import process_and_update_positions, recompute_metrics_for_positions
from backend.data_fetcher import save_market_data
from backend.settings import (
    get_info_sources, set_info_sources, 
    get_cash_settings, set_cash_settings,
    get_portfolios, set_portfolios
)
from backend import dashboard
from backend import system
from backend.integrity import run_integrity_check, get_database_stats

# --- Helper Functions & Models ---

def to_float(value):
    if value is None: return None
    try: return float(value)
    except (ValueError, TypeError): return None

class AssetTicker(BaseModel):
    ticker: str

class InfoSourcesUpdate(BaseModel):
    sources: List[str]

class PositionUpdate(BaseModel):
    info_source: str | None = None
    portfolio: str | None = None

class PortfoliosUpdate(BaseModel):
    portfolios: List[str]

class CashSettingsUpdate(BaseModel):
    total_cash: float
    investing_cash: float
    updated_at: str | None = None

def get_db_connection():
    try:
        return psycopg2.connect(DB_CONNECT_STRING)
    except psycopg2.OperationalError as e:
        print(f"錯誤：無法連接到 PostgreSQL 數據庫。詳細錯誤: {e}")
        return None

# --- App Setup ---

current_dir = Path(__file__).parent
env_path = current_dir.parent / '.env'
load_dotenv(dotenv_path=env_path)

app = FastAPI(title="交易系統後端 API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost", "http://localhost:3000"],
    allow_credentials=True, allow_methods=["*"], allow_headers=["*"],
)

app.include_router(dashboard.router)
app.include_router(system.router, prefix="/api/system", tags=["system"])

# --- File Parsing ---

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
                    'B': 'Buy',
                    'S': 'Sell',
                    'BTO': 'Buy To Open',
                    'BTC': 'Buy To Close',
                    'STO': 'Sell To Open',
                    'STC': 'Sell To Close',
                    'BC': 'Buy To Close',
                    'B/C': 'Buy To Close',
                    'BUYTOCOVER': 'Buy To Close',
                    'BUY TO COVER': 'Buy To Close',
                    'SELLSHORT': 'Sell To Open',
                    'SELL SHORT': 'Sell To Open',
                }
                raw_action = str(row.get('buy_sell', '')).strip().upper()
                action = action_map.get(raw_action, 'Unknown')

                quantity = pd.to_numeric(row.get('qty'), errors='coerce')
                price = pd.to_numeric(row.get('price'), errors='coerce')
                if pd.isna(quantity) or pd.isna(price):
                    continue
                quantity = abs(float(quantity))  # ← 這行新增，避免把券商的負號帶進後續

                trade_number = str(row.get('trade_number', '') or row.get('trade_num', '')).strip() or None

                trades.append({
                    "source": "Sogotrade",
                    "broker_account": str(row.get('account_type', '')),
                    "trade_number": trade_number,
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

# --- Routes ---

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
                (source, broker_account, trade_number, transaction_date, ticker, action, quantity, price, commission, fees, option_type, expiration_date)
                VALUES %s
                ON CONFLICT (transaction_date, ticker, quantity, price, action, trade_number) DO NOTHING
                RETURNING 1;
            """
            values = [
                (
                    t['source'], t['broker_account'], t['trade_number'], t['transaction_date'], t['ticker'], t['action'],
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
                SELECT DISTINCT ticker
                FROM "RawTradeLog"
                WHERE ticker IS NOT NULL AND ticker <> ''
            """)
            affected_tickers = [row['ticker'] for row in cur.fetchall()]

        if not affected_tickers:
            return {"message": "沒有需要重算的倉位。"}

        process_and_update_positions(conn, affected_tickers)
        recompute_metrics_for_positions(conn)

    except Exception as e:
        conn.rollback()
        print("--- AN ERROR OCCURRED DURING RECALCULATION ---"); traceback.print_exc(); print("------------------------------------")
        raise HTTPException(status_code=500, detail=f"倉位重算失敗: {e}")
    finally:
        conn.close()

@app.patch("/api/positions/{position_id}")
def update_position(position_id: str, update: PositionUpdate):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")
    try:
        with conn.cursor() as cur:
            # Check if position exists
            cur.execute('SELECT position_id FROM "PositionLog" WHERE position_id = %s', (position_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail=f"Position {position_id} not found")

            if update.info_source is not None:
                cur.execute(
                    'UPDATE "PositionLog" SET info_source = %s WHERE position_id = %s',
                    (update.info_source, position_id)
                )
            if update.portfolio is not None:
                cur.execute(
                    'UPDATE "PositionLog" SET portfolio = %s WHERE position_id = %s',
                    (update.portfolio, position_id)
                )
            conn.commit()
            return {"message": f"Position {position_id} updated successfully"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Update failed: {e}")
    finally:
        conn.close()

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
def get_raw_trades(
    page: int = 1, 
    limit: int = 50, 
    sort_by: str = "transaction_date", 
    order: str = "desc",
    ticker: str = None,
    start_date: str = None,
    end_date: str = None
):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            allowed_sort_columns = ["log_id", "transaction_date", "ticker", "action", "quantity", "price", "commission", "fees", "imported_at"]
            if sort_by not in allowed_sort_columns: sort_by = "transaction_date"
            if order.lower() not in ["asc", "desc"]: order = "desc"
            
            offset = (page - 1) * limit
            
            where_clauses = []
            params = []
            if ticker:
                where_clauses.append("ticker ILIKE %s")
                params.append(f"%{ticker}%")
            if start_date:
                where_clauses.append("transaction_date >= %s")
                params.append(start_date)
            if end_date:
                where_clauses.append("transaction_date <= %s")
                params.append(end_date + " 23:59:59")
            
            where_str = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""
            
            cur.execute(f'SELECT COUNT(*) FROM "RawTradeLog" {where_str};', params)
            total_records = cur.fetchone()['count']
            
            # Handle export (limit=-1 or very large)
            limit_clause = "LIMIT %s"
            offset_clause = "OFFSET %s"
            query_params = params + [limit, offset]
            
            if limit < 0:
                limit_clause = ""
                offset_clause = ""
                query_params = params

            query = f'SELECT * FROM "RawTradeLog" {where_str} ORDER BY "{sort_by}" {order} {limit_clause} {offset_clause};'
            cur.execute(query, query_params)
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
            cur.execute("""
                SELECT 
                    ap.*, 
                    MIN(md.timestamp) as start_date, 
                    MAX(md.timestamp) as end_date, 
                    COUNT(md.timestamp) as data_count 
                FROM "AssetPool" ap
                LEFT JOIN "MarketData_OHLCV" md ON ap.ticker = md.ticker
                GROUP BY ap.ticker
                ORDER BY ap.ticker ASC;
            """)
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

@app.post("/api/market-data/backfill-2y-yf")
def backfill_two_years():
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database connection failed")

    def as_float(val):
        return None if pd.isna(val) else float(val)

    def as_int(val):
        return None if pd.isna(val) else int(val)

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                'SELECT DISTINCT ticker FROM "PositionLog" '
                "WHERE ticker IS NOT NULL AND ticker <> '' AND ticker NOT LIKE '.%';"
            )
            tickers = {row["ticker"].strip().upper() for row in cur.fetchall()}

            cur.execute(
                'SELECT ticker FROM "AssetPool" '
                "WHERE ticker IS NOT NULL AND ticker <> '' AND ticker NOT LIKE '.%';"
            )
            tickers |= {row["ticker"].strip().upper() for row in cur.fetchall()}

        if not tickers:
            return {"message": "No tickers to backfill"}

        start = date.today() - timedelta(days=2 * 365)
        inserted = 0
        skipped = []

        source_tz = ZoneInfo("America/New_York")
        target_tz = ZoneInfo("Asia/Taipei")

        for ticker in sorted(tickers):
            try:
                df = yf.download(
                    tickers=ticker,
                    start=start,
                    progress=False,
                    auto_adjust=False,
                    interval="1d",
                )
            except Exception as fetch_error:
                skipped.append({"ticker": ticker, "reason": str(fetch_error)})
                continue

            if df.empty:
                skipped.append({"ticker": ticker, "reason": "no data returned"})
                continue

            df = df.reset_index()

            flat_cols = []
            for col in df.columns:
                if isinstance(col, tuple):
                    flat_cols.append(col[0] or col[-1])
                else:
                    flat_cols.append(col)
            df.columns = flat_cols

            if "Date" not in df.columns:
                df = df.rename(columns={df.columns[0]: "Date"})

            rows = []
            for record in df.itertuples(index=False):
                ts = getattr(record, "Date", None)
                if ts is None:
                    continue

                if getattr(ts, "tzinfo", None) is None:
                    ts = pd.Timestamp(ts).tz_localize(source_tz)
                else:
                    ts = ts.tz_convert(source_tz)

                timestamp = ts.tz_convert(target_tz)

                rows.append(
                    {
                        "ticker": ticker,
                        "timestamp": timestamp,
                        "open": as_float(getattr(record, "Open", None)),
                        "high": as_float(getattr(record, "High", None)),
                        "low": as_float(getattr(record, "Low", None)),
                        "close": as_float(getattr(record, "Close", None)),
                        "volume": as_int(getattr(record, "Volume", None)),
                    }
                )

            if not rows:
                skipped.append({"ticker": ticker, "reason": "no usable rows"})
                continue

            psycopg2.extras.execute_values(
                conn.cursor(),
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
            conn.commit()
            inserted += len(rows)

        return {
            "message": "Backfill complete",
            "tickers_processed": len(tickers),
            "rows_inserted": inserted,
            "skipped": skipped,
        }
    except Exception as exc:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Backfill failed: {exc}")
    finally:
        conn.close()

@app.post("/api/asset-pool/sync-from-positions")
def sync_asset_pool_from_positions():
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database connection failed")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute('SELECT DISTINCT ticker FROM "PositionLog";')
            position_tickers = {
                (row["ticker"] or "").strip().upper()
                for row in cur.fetchall()
                if row["ticker"] and not row["ticker"].startswith(".")
            }
            if not position_tickers:
                return {"message": "No tickers found in PositionLog"}

            cur.execute('SELECT ticker FROM "AssetPool";')
            existing = {
                (row["ticker"] or "").strip().upper()
                for row in cur.fetchall()
                if row["ticker"]
            }

        to_add = sorted(position_tickers - existing)
        if not to_add:
            return {"message": "Asset pool already contains all position tickers"}

        with conn.cursor() as cur:
            psycopg2.extras.execute_values(
                cur,
                'INSERT INTO "AssetPool" (ticker, description, asset_class) '
                'VALUES %s ON CONFLICT (ticker) DO NOTHING;',
                [(ticker, "Auto-added from positions", "Stock") for ticker in to_add],
            )
            conn.commit()

        return {"message": f"Added {len(to_add)} tickers", "added": to_add}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Sync failed: {e}")
    finally:
        conn.close()

@app.post("/api/channels/recompute")
def recompute_channels(
    method: str,
    window: int = 21,
    cover: float = 0.95,
    lookback_mult: float = 3.0,
):
    if method != "elder_range":
        raise HTTPException(status_code=400, detail="Unsupported channel method")

    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database connection failed")

    def as_float(val):
        return None if pd.isna(val) else float(val)

    try:
        lookback = max(window, int(round(window * lookback_mult)))

        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute('SELECT DISTINCT ticker FROM "RawTradeLog" WHERE ticker IS NOT NULL')
            tickers = [r['ticker'] for r in cur.fetchall()]

        daily_rows = []
        latest_rows = []

        for ticker in tickers:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute('SELECT * FROM "MarketData" WHERE ticker = %s ORDER BY d ASC', (ticker,))
                rows = cur.fetchall()
            
            if not rows:
                continue
            
            df = pd.DataFrame(rows)
            if len(df) < window:
                continue

                for idx in range(window - 1, len(df)):
                    window_slice = df.iloc[idx - window + 1 : idx + 1]

                    upper = window_slice["high"].quantile(cover)
                    lower = window_slice["low"].quantile(1 - cover)
                    if pd.isna(upper) or pd.isna(lower) or upper <= lower:
                        continue

                    close_today = df.iloc[idx]["close"]
                    if pd.isna(close_today) or close_today <= 0:
                        continue

                    width = upper - lower
                    pct = width / float(close_today)
                    mid = (upper + lower) / 2.0
                    day = df.iloc[idx]["d"]

                    daily_rows.append(
                        (
                            ticker,
                            method,
                            window,
                            day,
                            as_float(upper),
                            as_float(lower),
                            as_float(mid),
                            as_float(width),
                            as_float(pct),
                        )
                    )

                if not daily_rows or daily_rows[-1][0] != ticker:
                    continue

                # last tuple added for this ticker
                _, _, _, _, up, low, mid, width_val, pct_val = daily_rows[-1]
                latest_rows.append(
                    (
                        ticker,
                        method,
                        window,
                        datetime.utcnow(),
                        up,
                        low,
                        mid,
                        width_val,
                        pct_val,
                    )
                )

        if not daily_rows:
            return {"message": "No tickers had enough data to recompute"}

        with conn.cursor() as cur:
            cur.execute(
                'DELETE FROM "AssetChannelsDaily" WHERE method = %s AND window_size = %s;',
                (method, window),
            )
            psycopg2.extras.execute_values(
                cur,
                'INSERT INTO "AssetChannelsDaily" '
                '(ticker, method, window_size, d, upper, lower, mid, width, pct) '
                'VALUES %s;',
                daily_rows,
                page_size=1000,
            )

            psycopg2.extras.execute_values(
                cur,
                'INSERT INTO "AssetChannels" '
                '(ticker, method, window_size, computed_at, upper, lower, mid, width, pct) '
                'VALUES %s '
                'ON CONFLICT (ticker, method, window_size) DO UPDATE SET '
                'upper = EXCLUDED.upper, '
                'lower = EXCLUDED.lower, '
                'mid = EXCLUDED.mid, '
                'width = EXCLUDED.width, '
                'pct = EXCLUDED.pct, '
                'computed_at = EXCLUDED.computed_at;',
                latest_rows,
                page_size=500,
            )

        conn.commit()
        return {
            "message": "Elder channels recomputed",
            "tickers_processed": len(latest_rows),
            "total_daily_rows": len(daily_rows),
        }
    except Exception as exc:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Channel recompute failed: {exc}")
    finally:
        conn.close()

@app.get("/api/channels")
def get_channels(
    method: str,
    window: int = 21,
    ticker: str | None = None,
    limit: int = 5000,
):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database connection failed")
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            base_sql = (
                'SELECT ticker, method, window_size, d, upper, lower, mid, pct, computed_at '
                'FROM "AssetChannelsDaily" '
                'WHERE method = %s AND window_size = %s'
            )
            params = [method, window]
            if ticker:
                base_sql += " AND ticker = %s"
                params.append(ticker.upper())
            base_sql += " ORDER BY ticker ASC, d DESC LIMIT %s"
            params.append(limit)

            cur.execute(base_sql, params)
            rows = cur.fetchall()
            return rows
    finally:
        conn.close()

@app.post("/api/positions/rebuild-all")
def rebuild_all_positions():
    """
    Clears existing PositionLog data, unassigns RawTradeLog links,
    and rebuilds every ticker from scratch. Use with caution—this
    wipes current position rows before regenerating them.
    """
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="數據庫連接失敗。")

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # remove existing positions and detach trade links
            cur.execute('DELETE FROM "PositionLog";')
            cur.execute('UPDATE "RawTradeLog" SET position_id = NULL;')
            conn.commit()

            # gather all tickers still present in RawTradeLog
            cur.execute('SELECT DISTINCT ticker FROM "RawTradeLog" ORDER BY ticker;')
            tickers = [row["ticker"] for row in cur.fetchall()]

        if not tickers:
            return {"message": "RawTradeLog 中沒有可重建的代碼。"}

        process_and_update_positions(conn, tickers)
        recompute_metrics_for_positions(conn)
        conn.commit()

        return {"message": f"已重建倉位，共處理 {len(tickers)} 檔股票。"}
    except Exception as e:
        conn.rollback()
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"重建倉位失敗: {e}")
    finally:
        conn.close()

# --- System Integrity ---

@app.post('/api/system/integrity-check')
def api_integrity_check():
    conn = get_db_connection()
    try:
        results = run_integrity_check(conn)
        return results
    finally:
        conn.close()

@app.get('/api/system/stats')
def api_system_stats():
    conn = get_db_connection()
    try:
        stats = get_database_stats(conn)
        return stats
    finally:
        conn.close()

# --- Settings ---

@app.get("/api/settings/info-sources")
def api_get_info_sources():
    return get_info_sources()

@app.post("/api/settings/info-sources")
def api_update_info_sources(update: InfoSourcesUpdate):
    # Ensure the list is unique and non-empty strings
    cleaned = [s.strip() for s in update.sources if s.strip()]
    unique_sources = list(dict.fromkeys(cleaned))
    set_info_sources(unique_sources)
    # Return the updated list for frontend synchronization
    return {"message": "Info sources updated", "sources": unique_sources}

@app.get("/api/settings/portfolios")
def api_get_portfolios():
    return get_portfolios()

@app.post("/api/settings/portfolios")
def api_update_portfolios(update: PortfoliosUpdate):
    # Ensure the list is unique and non-empty strings
    cleaned = [s.strip() for s in update.portfolios if s.strip()]
    unique_portfolios = list(dict.fromkeys(cleaned))
    set_portfolios(unique_portfolios)
    return {"message": "Portfolios updated", "portfolios": unique_portfolios}

@app.get("/api/settings/cash")
def api_get_cash_settings():
    return get_cash_settings()

@app.post("/api/settings/cash")
def api_update_cash_settings(update: CashSettingsUpdate):
    data = {
        "total_cash": update.total_cash,
        "investing_cash": update.investing_cash,
        "updated_at": update.updated_at or datetime.now().isoformat()
    }
    set_cash_settings(data)
    return {"message": "Cash settings updated", "cash": data}

if __name__ == "__main__":
    import uvicorn
    print("若要啟動後端服務，請在終端機中執行以下指令：")
    print("uvicorn backend.main:app --reload")
