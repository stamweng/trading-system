# backend/database.py
import psycopg2
import os
from dotenv import load_dotenv
from pathlib import Path

# Load env vars
current_dir = Path(__file__).parent
env_path = current_dir.parent / '.env'
load_dotenv(dotenv_path=env_path)

DB_USER = os.getenv('DB_USER')
DB_PASSWORD = os.getenv('DB_PASSWORD')
DB_HOST = os.getenv('DB_HOST')
DB_NAME = os.getenv('DB_NAME')

# Construct connection string
if DB_USER and DB_PASSWORD and DB_HOST and DB_NAME:
    DB_CONNECT_STRING = f"dbname='{DB_NAME}' user='{DB_USER}' password='{DB_PASSWORD}' host='{DB_HOST}'"
else:
    DB_CONNECT_STRING = os.getenv("DB_CONNECT_STRING", "")

def initialize_database(conn):
    """
    建立/校驗資料庫最終版結構（可重入）。
    - 新增 RawTradeLog.option_type / expiration_date 欄位
    - 建立每日 Elder 通道表（AssetChannelsDaily）
    - 補齊常用索引
    """
    queries = [
        # 1) 原始交易表
        """
        CREATE TABLE IF NOT EXISTS "RawTradeLog" (
            log_id SERIAL PRIMARY KEY,
            source VARCHAR(50),
            broker_account VARCHAR(50),
            trade_number VARCHAR(50),
            transaction_date TIMESTAMPTZ,
            ticker VARCHAR(100),
            action VARCHAR(30),
            quantity NUMERIC(18, 8),
            price NUMERIC(18, 8),
            commission NUMERIC(18, 8),
            fees NUMERIC(18, 8),
            imported_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
            position_id VARCHAR(100),
            CONSTRAINT unique_trade UNIQUE (transaction_date, ticker, quantity, price, action, trade_number)
        );
        """,
        'ALTER TABLE "RawTradeLog" ADD COLUMN IF NOT EXISTS trade_number VARCHAR(50);',
        'ALTER TABLE "RawTradeLog" ADD COLUMN IF NOT EXISTS option_type VARCHAR(10);',
        'ALTER TABLE "RawTradeLog" ADD COLUMN IF NOT EXISTS expiration_date DATE;',
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1
            FROM information_schema.table_constraints
            WHERE constraint_name = 'unique_trade'
            AND table_name = 'RawTradeLog'
            AND table_schema = 'public'
          ) THEN
            ALTER TABLE "RawTradeLog" DROP CONSTRAINT unique_trade;
          END IF;
        END$$;
        """,
        'ALTER TABLE "RawTradeLog" ADD CONSTRAINT unique_trade UNIQUE (transaction_date, ticker, quantity, price, action, trade_number);',

        # 2) 倉位彙總表
        """
        CREATE TABLE IF NOT EXISTS "PositionLog" (
            position_id VARCHAR(100) PRIMARY KEY,
            ticker VARCHAR(100) NOT NULL,
            status VARCHAR(30) NOT NULL,
            strategy VARCHAR(100),
            entry_time TIMESTAMPTZ NOT NULL,
            exit_time TIMESTAMPTZ,
            holding_days INTEGER,
            quantity NUMERIC(18, 8),
            avg_entry_price NUMERIC(18, 8),
            avg_exit_price NUMERIC(18, 8),
            total_commission NUMERIC(18, 8),
            total_fees NUMERIC(18, 8),
            gross_pnl NUMERIC(18, 8),
            net_pnl NUMERIC(18, 8),
            last_update_time TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
            position_direction VARCHAR(30),
            entry_commission NUMERIC(18, 8),
            exit_commission NUMERIC(18, 8),
            entry_fees NUMERIC(18, 8),
            exit_fees NUMERIC(18, 8),
            info_source TEXT,
            entry_score NUMERIC(5, 4),
            exit_score NUMERIC(5, 4),
            position_score NUMERIC(5, 4),
            trade_score NUMERIC(5, 4),
            max_position_size NUMERIC(18, 8),
            expiration_date DATE,
            portfolio VARCHAR(100)
        );
        """,
        # 2.1) 交易評等 & Portfolio
        'ALTER TABLE "PositionLog" ADD COLUMN IF NOT EXISTS trade_grade VARCHAR(2);',
        'ALTER TABLE "PositionLog" ADD COLUMN IF NOT EXISTS portfolio VARCHAR(100);',

        # 3) 交易日誌
        """
        CREATE TABLE IF NOT EXISTS "DiaryEntries" (
            entry_id SERIAL PRIMARY KEY,
            position_id VARCHAR(100) NOT NULL,
            entry_date TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            title VARCHAR(255),
            content TEXT,
            CONSTRAINT fk_position
                FOREIGN KEY(position_id)
                REFERENCES "PositionLog"(position_id)
                ON DELETE CASCADE
        );
        """,

        # 3.1) 現金餘額紀錄
        """
        CREATE TABLE IF NOT EXISTS "CashBalanceLog" (
            log_id SERIAL PRIMARY KEY,
            total_cash NUMERIC(18, 8) NOT NULL,
            investing_cash NUMERIC(18, 8) NOT NULL,
            updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
        );
        """,

        # 4) 資產池
        """
        CREATE TABLE IF NOT EXISTS "AssetPool" (
            ticker VARCHAR(100) PRIMARY KEY,
            description TEXT,
            asset_class VARCHAR(50),
            added_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
        );
        """,

        # 5) 行情（日）
        """
        CREATE TABLE IF NOT EXISTS "MarketData_OHLCV" (
            ticker VARCHAR(20) NOT NULL,
            "timestamp" TIMESTAMPTZ NOT NULL,
            "open" NUMERIC(18, 8),
            high NUMERIC(18, 8),
            low NUMERIC(18, 8),
            "close" NUMERIC(18, 8),
            volume BIGINT,
            PRIMARY KEY (ticker, "timestamp")
        );
        """,

        # 6) 通道快照（最新）
        """
        CREATE TABLE IF NOT EXISTS "AssetChannels" (
            ticker VARCHAR(100) NOT NULL,
            method VARCHAR(30) NOT NULL DEFAULT 'donchian',
            window_size INTEGER NOT NULL,
            computed_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
            upper NUMERIC(18,8),
            lower NUMERIC(18,8),
            mid   NUMERIC(18,8),
            pct   NUMERIC(10,6),
            PRIMARY KEY (ticker, method, window_size)
        );
        """,
        # 舊專案相容：若曾經是 window → 改名 window_size
        """
        DO $$
        BEGIN
          IF to_regclass('public."AssetChannels"') IS NOT NULL THEN
            IF EXISTS (
              SELECT 1
              FROM information_schema.columns
              WHERE table_schema='public'
                AND table_name='AssetChannels'
                AND column_name='window'
            ) THEN
              ALTER TABLE "AssetChannels" RENAME COLUMN "window" TO window_size;
            END IF;
          END IF;
        END$$;
        """,
        'ALTER TABLE "AssetChannels" ADD COLUMN IF NOT EXISTS pct NUMERIC(10,6);',

        # 7) 通道逐日（用於打分）
        """
        CREATE TABLE IF NOT EXISTS "AssetChannelsDaily" (
            ticker       VARCHAR(100) NOT NULL,
            method       VARCHAR(30)  NOT NULL DEFAULT 'elder_range',
            window_size  INTEGER      NOT NULL,
            d            DATE         NOT NULL,
            upper        NUMERIC(18,8),
            lower        NUMERIC(18,8),
            mid          NUMERIC(18,8),
            pct          NUMERIC(10,6),
            computed_at  TIMESTAMPTZ  DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (ticker, method, window_size, d)
        );
        """,
        
        # 擴大分數欄位精度（可重入）
        'ALTER TABLE "PositionLog" ALTER COLUMN entry_score TYPE NUMERIC(6,2) USING entry_score;',
        'ALTER TABLE "PositionLog" ALTER COLUMN exit_score  TYPE NUMERIC(6,2) USING exit_score;',
        'ALTER TABLE "PositionLog" ALTER COLUMN trade_score TYPE NUMERIC(10,4) USING trade_score;',
                
        'CREATE INDEX IF NOT EXISTS idx_acd_tkr ON "AssetChannelsDaily"(ticker);',
        'CREATE INDEX IF NOT EXISTS idx_acd_tkr_day ON "AssetChannelsDaily"(ticker, d);',

        # 8) 常用索引
        'CREATE INDEX IF NOT EXISTS idx_rawtradelog_ticker_time ON "RawTradeLog"(ticker, transaction_date);',
        'CREATE INDEX IF NOT EXISTS idx_rawtradelog_imported_at ON "RawTradeLog"(imported_at DESC);',
        'CREATE INDEX IF NOT EXISTS idx_rawtradelog_position_id ON "RawTradeLog"(position_id);',
        'CREATE INDEX IF NOT EXISTS idx_assetchannels_tkr ON "AssetChannels"(ticker);',
        'CREATE INDEX IF NOT EXISTS idx_positionlog_status_tkr ON "PositionLog"(status, ticker);',
        'CREATE INDEX IF NOT EXISTS idx_positionlog_entry_time ON "PositionLog"(entry_time DESC);',
        'CREATE INDEX IF NOT EXISTS idx_mdo_tkr_time_desc ON "MarketData_OHLCV"(ticker, "timestamp" DESC);'
    ]

    try:
        with conn.cursor() as cur:
            print("Checking and initializing database with the final schema...")
            for q in queries:
                cur.execute(q)
            conn.commit()
            print("Database schema confirmed. All tables/columns/indexes are up to date.")
    except psycopg2.Error as e:
        print(f"Database initialization failed: {e}")
        conn.rollback()
