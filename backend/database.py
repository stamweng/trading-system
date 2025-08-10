# backend/database.py
import psycopg2

def initialize_database(conn):
    """
    建立/校驗資料庫最終版結構（可重入）。
    - 新增 RawTradeLog.option_type / expiration_date 欄位
    - 建立常用索引以加速查詢與重算
    """
    queries = [
        # 1) 原始交易表（新增 option 欄位）
        """
        CREATE TABLE IF NOT EXISTS "RawTradeLog" (
            log_id SERIAL PRIMARY KEY,
            source VARCHAR(50),
            broker_account VARCHAR(50),
            transaction_date TIMESTAMPTZ,
            ticker VARCHAR(100),
            action VARCHAR(30),
            quantity NUMERIC(18, 8),
            price NUMERIC(18, 8),
            commission NUMERIC(18, 8),
            fees NUMERIC(18, 8),
            imported_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
            position_id VARCHAR(100),
            CONSTRAINT unique_trade UNIQUE (transaction_date, ticker, quantity, price, action)
        );
        """,
        # 1.1) 補欄位（若已存在不重複新增）
        'ALTER TABLE "RawTradeLog" ADD COLUMN IF NOT EXISTS option_type VARCHAR(10);',
        'ALTER TABLE "RawTradeLog" ADD COLUMN IF NOT EXISTS expiration_date DATE;',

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
            expiration_date DATE
        );
        """,

        # 3) 交易日誌（筆記）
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

        # 4) 資產池
        """
        CREATE TABLE IF NOT EXISTS "AssetPool" (
            ticker VARCHAR(100) PRIMARY KEY,
            description TEXT,
            asset_class VARCHAR(50),
            added_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
        );
        """,

        # 5) 行情資料（日/分都可，這裡用日為主）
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

        # 6) 常用索引（存在就略過）
        # 原始交易：依 ticker/time 查、重算/去重用
        'CREATE INDEX IF NOT EXISTS idx_rawtradelog_ticker_time ON "RawTradeLog"(ticker, transaction_date);',
        'CREATE INDEX IF NOT EXISTS idx_rawtradelog_imported_at ON "RawTradeLog"(imported_at DESC);',
        'CREATE INDEX IF NOT EXISTS idx_rawtradelog_position_id ON "RawTradeLog"(position_id);',

        # 倉位表：常見查詢（狀態＋ticker）
        'CREATE INDEX IF NOT EXISTS idx_positionlog_status_tkr ON "PositionLog"(status, ticker);',
        'CREATE INDEX IF NOT EXISTS idx_positionlog_entry_time ON "PositionLog"(entry_time DESC);',

        # 行情：加速最新價查詢（配合 DISTINCT ON (ticker) ORDER BY ticker, timestamp DESC）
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
