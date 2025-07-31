import psycopg2

def initialize_database(conn):
    """
    檢查並創建所需的數據庫表。
    此函數會先刪除舊的 DiaryEntries 和 PositionLog 表 (如果存在)，然後重新創建它們以確保 schema 是最新的。
    """
    create_raw_trade_log_query = """
    CREATE TABLE IF NOT EXISTS "RawTradeLog" (
        log_id SERIAL PRIMARY KEY,
        source VARCHAR(50),
        broker_account VARCHAR(50),
        transaction_date TIMESTAMP,
        ticker VARCHAR(20),
        action VARCHAR(20),
        quantity NUMERIC(18, 8),
        price NUMERIC(18, 8),
        commission NUMERIC(18, 8),
        fees NUMERIC(18, 8),
        imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """

    create_position_log_query = """
    CREATE TABLE IF NOT EXISTS "PositionLog" (
        position_id VARCHAR(100) PRIMARY KEY,
        ticker VARCHAR(20) NOT NULL,
        status VARCHAR(10) NOT NULL,
        strategy VARCHAR(100),
        entry_time TIMESTAMP NOT NULL,
        exit_time TIMESTAMP,
        holding_days INTEGER,
        avg_entry_price NUMERIC(18, 8),
        avg_exit_price NUMERIC(18, 8),
        total_commission NUMERIC(18, 8),
        total_fees NUMERIC(18, 8),
        gross_pnl NUMERIC(18, 8),
        net_pnl NUMERIC(18, 8),
        last_update_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """

    create_diary_entries_query = """
    CREATE TABLE IF NOT EXISTS "DiaryEntries" (
        entry_id SERIAL PRIMARY KEY,
        position_id VARCHAR(100) NOT NULL,
        entry_date TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        title VARCHAR(255),
        content TEXT,
        CONSTRAINT fk_position
            FOREIGN KEY(position_id)
            REFERENCES "PositionLog"(position_id)
            ON DELETE CASCADE
    );
    """

    try:
        with conn.cursor() as cur:
            print("正在初始化數據庫...")
            # 為了確保一個乾淨的狀態，我們刪除舊表再重建。
            # 使用 CASCADE 會自動刪除依賴於 PositionLog 的對象 (如 DiaryEntries 的外鍵)
            cur.execute("DROP TABLE IF EXISTS \"DiaryEntries\";")
            cur.execute("DROP TABLE IF EXISTS \"PositionLog\" CASCADE;")
            
            # 創建表
            cur.execute(create_raw_trade_log_query)
            cur.execute(create_position_log_query)
            cur.execute(create_diary_entries_query)
            
            conn.commit()
            print("數據庫表 'RawTradeLog', 'PositionLog', 和 'DiaryEntries' 已成功創建。")
    except psycopg2.Error as e:
        print(f"數據庫初始化失敗: {e}")
        conn.rollback()
