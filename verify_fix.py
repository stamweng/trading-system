import os
import psycopg2
import psycopg2.extras
from dotenv import load_dotenv
from pathlib import Path
from backend.processing import process_and_update_positions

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

def verify_ticker(ticker):
    conn = get_db_connection()
    if not conn:
        return

    try:
        print(f"--- Verifying {ticker} ---")
        # Run the processing logic
        process_and_update_positions(conn, [ticker])
        
        # Check the PositionLog
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT * FROM "PositionLog"
                WHERE ticker = %s
                ORDER BY entry_time DESC;
            """, (ticker,))
            rows = cur.fetchall()
            
            for r in rows:
                print(f"Position ID: {r['position_id']}")
                print(f"Status: {r['status']}")
                print(f"Quantity: {r['quantity']}")
                print(f"Entry: {r['entry_time']}")
                print(f"Exit: {r['exit_time']}")
                print("-" * 20)

    except Exception as e:
        print(f"Error: {e}")
    finally:
        conn.close()

if __name__ == "__main__":
    tickers = ["CFG", "NFLX", "THD", "CNC", "CSCO", "DASH", "FHN"]
    for t in tickers:
        verify_ticker(t)
