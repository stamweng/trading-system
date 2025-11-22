import psycopg2
import os
from pathlib import Path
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

def migrate_columns():
    print("=== Migrating Score Columns to NUMERIC(10, 2) ===")
    conn = get_db_connection()
    if not conn:
        return

    try:
        with conn.cursor() as cur:
            # Alter columns to support larger values
            columns = ["entry_score", "exit_score", "position_score", "trade_score"]
            for col in columns:
                print(f"Altering {col}...")
                cur.execute(f'ALTER TABLE "PositionLog" ALTER COLUMN {col} TYPE NUMERIC(10, 2);')
            
            conn.commit()
            print("Migration successful.")
    except Exception as e:
        conn.rollback()
        print(f"Migration failed: {e}")
    finally:
        conn.close()

if __name__ == "__main__":
    migrate_columns()
