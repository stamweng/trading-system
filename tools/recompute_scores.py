import sys
import os
from pathlib import Path

# Add backend to path
current_dir = Path(__file__).parent
backend_dir = current_dir.parent / 'backend'
sys.path.append(str(backend_dir))

import psycopg2
from dotenv import load_dotenv

# Load env vars
current_dir = Path(__file__).parent
env_path = current_dir.parent / '.env'
load_dotenv(dotenv_path=env_path)

DB_USER = os.getenv('DB_USER')
DB_PASSWORD = os.getenv('DB_PASSWORD')
DB_HOST = os.getenv('DB_HOST')
DB_NAME = os.getenv('DB_NAME')

def get_db_connection():
    try:
        if DB_USER and DB_PASSWORD and DB_HOST and DB_NAME:
            conn_string = f"dbname='{DB_NAME}' user='{DB_USER}' password='{DB_PASSWORD}' host='{DB_HOST}'"
        else:
            conn_string = os.getenv("DB_CONNECT_STRING")
            
        conn = psycopg2.connect(conn_string)
        return conn
    except Exception as e:
        print(f"Database connection failed: {e}")
        return None

from processing import recompute_metrics_for_positions

def run_recompute():
    print("=== Recomputing Position Metrics ===")
    conn = get_db_connection()
    if not conn:
        print("Failed to connect to database")
        return

    try:
        result = recompute_metrics_for_positions(conn)
        print(f"Recompute complete. Updated {result.get('updated')} positions.")
    except Exception as e:
        print(f"Error during recompute: {e}")
    finally:
        conn.close()

if __name__ == "__main__":
    run_recompute()
