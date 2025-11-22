import psycopg2
import psycopg2.extras
import pandas as pd
from datetime import datetime, time
import pytz

# DB Connection
def get_db_connection():
    import os
    from dotenv import load_dotenv
    load_dotenv()
    return psycopg2.connect(
        host=os.getenv("DB_HOST"),
        database=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD")
    )

def is_market_hours(dt_utc):
    """
    Check if a UTC datetime is within US market hours (09:30 - 16:00 ET).
    """
    # Convert to US/Eastern
    eastern = pytz.timezone('US/Eastern')
    dt_et = dt_utc.astimezone(eastern)
    
    # Extended Market hours (04:00 - 20:00 ET)
    market_start = time(4, 0)
    market_end = time(20, 0)
    
    # Check time
    t = dt_et.time()
    return market_start <= t <= market_end, dt_et

def analyze_duplicates():
    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # Fetch all trades
            cur.execute("""
                SELECT log_id, transaction_date, ticker, action, quantity, price
                FROM "RawTradeLog"
                ORDER BY ticker, transaction_date;
            """)
            trades = cur.fetchall()
            
            from collections import defaultdict
            grouped = defaultdict(list)
            
            for t in trades:
                # Group by ticker, action, quantity, price
                key = (t['ticker'], t['action'], float(t['quantity'] or 0), float(t['price'] or 0))
                grouped[key].append(t)
            
            print(f"Found {len(grouped)} unique trade groups.")
            
            duplicates = []
            for key, group in grouped.items():
                if len(group) < 2:
                    continue
                
                # Check pairs for ~8h diff
                for i in range(len(group)):
                    for j in range(i + 1, len(group)):
                        t1 = group[i]
                        t2 = group[j]
                        dt1 = t1['transaction_date']
                        dt2 = t2['transaction_date']
                        
                        diff_seconds = abs((dt1 - dt2).total_seconds())
                        
                        # 8 hours = 28800 seconds
                        if abs(diff_seconds - 28800) < 600: # Allow 10 min buffer
                            duplicates.append((t1, t2))

            print(f"Found {len(duplicates)} duplicate pairs (approx 8h apart).")
            
            # Analyze a few samples
            print("\n--- Sample Analysis ---")
            for i, (t1, t2) in enumerate(duplicates[:10]):
                print(f"\nPair {i+1}: {t1['ticker']} {t1['action']} {t1['quantity']} @ {t1['price']}")
                
                # Ensure we have timezone aware datetimes
                dt1 = t1['transaction_date']
                if dt1.tzinfo is None: dt1 = pytz.utc.localize(dt1)
                
                dt2 = t2['transaction_date']
                if dt2.tzinfo is None: dt2 = pytz.utc.localize(dt2)
                
                in_market_1, et1 = is_market_hours(dt1)
                in_market_2, et2 = is_market_hours(dt2)
                
                print(f"  Trade {t1['log_id']}: {dt1} (UTC) -> {et1} (ET) | In Market: {in_market_1}")
                print(f"  Trade {t2['log_id']}: {dt2} (UTC) -> {et2} (ET) | In Market: {in_market_2}")
                
                if in_market_1 and not in_market_2:
                    print(f"  => KEEP {t1['log_id']}, DELETE {t2['log_id']}")
                elif in_market_2 and not in_market_1:
                    print(f"  => KEEP {t2['log_id']}, DELETE {t1['log_id']}")
                else:
                    print(f"  => AMBIGUOUS")

    finally:
        conn.close()

if __name__ == "__main__":
    analyze_duplicates()
