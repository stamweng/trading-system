import os
import psycopg2
import psycopg2.extras
from dotenv import load_dotenv
from pathlib import Path

# Load environment variables
env_path = Path('d:/Python Projects/Trading_system_project/.env')
load_dotenv(dotenv_path=env_path)

DB_USER = os.getenv('DB_USER')
DB_PASSWORD = os.getenv('DB_PASSWORD')
DB_HOST = os.getenv('DB_HOST')
DB_NAME = os.getenv('DB_NAME')

DB_CONNECT_STRING = f"dbname='{DB_NAME}' user='{DB_USER}' password='{DB_PASSWORD}' host='{DB_HOST}'"

def get_db_connection():
    try:
        return psycopg2.connect(DB_CONNECT_STRING)
    except Exception as e:
        print(f"Error connecting to DB: {e}")
        return None

def signed_quantity(action: str, qty: float) -> float:
    if action in ("Buy", "Buy To Open"):
        return +qty
    if action in ("Sell", "Sell To Close"):
        return -qty
    if action == "Sell To Open":
        return -qty
    if action == "Buy To Close":
        return +qty
    return 0.0

def analyze_ticker(ticker):
    conn = get_db_connection()
    if not conn:
        return

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            print(f"--- Analyzing {ticker} ---")
            cur.execute("""
                SELECT log_id, transaction_date, ticker, action, quantity, price, trade_number
                FROM "RawTradeLog"
                WHERE ticker = %s
                ORDER BY transaction_date ASC, log_id ASC;
            """, (ticker,))
            rows = cur.fetchall()

            running = 0.0
            for r in rows:
                q_raw = float(r["quantity"]) if r["quantity"] is not None else 0.0
                q_abs = abs(q_raw)
                q_signed = signed_quantity(r["action"], q_abs)
                running += q_signed
                print(f"Date: {r['transaction_date']}, TradeNum: {r['trade_number']}, Action: {r['action']}, Qty: {q_raw}, Signed: {q_signed}, Running: {running}")

            if abs(running) < 1e-12:
                print(f"Result: CLOSED (Running: {running})")
            else:
                print(f"Result: OPEN (Running: {running})")

    except Exception as e:
        print(f"Error: {e}")
    finally:
        conn.close()

if __name__ == "__main__":
    tickers = ["CFG", "NFLX", "THD", "CNC", "CSCO", "DASH", "FHN"]
    for t in tickers:
        analyze_ticker(t)
