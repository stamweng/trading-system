import psycopg2
import psycopg2
import os
from dotenv import load_dotenv
from pathlib import Path

current_dir = Path(__file__).parent
env_path = current_dir.parent / '.env'
load_dotenv(dotenv_path=env_path)

DB_USER, DB_PASSWORD, DB_HOST, DB_NAME = os.getenv('DB_USER'), os.getenv('DB_PASSWORD'), os.getenv('DB_HOST'), os.getenv('DB_NAME')
DB_CONNECT_STRING = f"dbname='{DB_NAME}' user='{DB_USER}' password='{DB_PASSWORD}' host='{DB_HOST}'"

def add_portfolio_column():
    conn = psycopg2.connect(DB_CONNECT_STRING)
    try:
        with conn.cursor() as cur:
            print("Checking if 'portfolio' column exists in 'PositionLog'...")
            cur.execute("""
                SELECT column_name 
                FROM information_schema.columns 
                WHERE table_name='PositionLog' AND column_name='portfolio';
            """)
            if cur.fetchone():
                print("'portfolio' column already exists.")
            else:
                print("Adding 'portfolio' column to 'PositionLog'...")
                cur.execute('ALTER TABLE "PositionLog" ADD COLUMN portfolio TEXT;')
                conn.commit()
                print("Column added successfully.")
    except Exception as e:
        print(f"Error: {e}")
        conn.rollback()
    finally:
        conn.close()

if __name__ == "__main__":
    add_portfolio_column()
