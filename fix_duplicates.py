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
    Check if a UTC datetime is within Extended US market hours (04:00 - 20:00 ET).
    """
    # Convert to US/Eastern
    eastern = pytz.timezone('US/Eastern')
    dt_et = dt_utc.astimezone(eastern)
    
    # Extended Market hours (04:00 - 20:00 ET)
    market_start = time(4, 0)
    market_end = time(20, 0)
    
    # Check time
    t = dt_et.time()
    return market_start <= t <= market_end

def fix_duplicates():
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
                key = (t['ticker'], t['action'], float(t['quantity'] or 0), float(t['price'] or 0))
                grouped[key].append(t)
            
            to_delete = []
            
            for key, group in grouped.items():
                if len(group) < 2:
                    continue
                
                # Check pairs for ~8h diff
                # We iterate and find pairs. If we find a pair, we decide which to kill.
                # To avoid double counting, we can mark processed ids.
                
                # Simple approach: Compare every pair. If match, pick winner.
                # If we have 3 duplicates, this might be complex, but usually it's pairs.
                
                for i in range(len(group)):
                    for j in range(i + 1, len(group)):
                        t1 = group[i]
                        t2 = group[j]
                        
                        if t1['log_id'] in to_delete or t2['log_id'] in to_delete:
                            continue

                        dt1 = t1['transaction_date']
                        dt2 = t2['transaction_date']
                        
                        diff_seconds = abs((dt1 - dt2).total_seconds())
                        
                        # 8 hours = 28800 seconds
                        if abs(diff_seconds - 28800) < 600: # Allow 10 min buffer
                            # Found duplicate pair
                            
                            # Ensure timezone aware
                            if dt1.tzinfo is None: dt1 = pytz.utc.localize(dt1)
                            if dt2.tzinfo is None: dt2 = pytz.utc.localize(dt2)
                            
                            in_market_1 = is_market_hours(dt1)
                            in_market_2 = is_market_hours(dt2)
                            
                            if in_market_1 and not in_market_2:
                                to_delete.append(t2['log_id'])
                                print(f"Marking {t2['log_id']} for deletion (Keep {t1['log_id']})")
                            elif in_market_2 and not in_market_1:
                                to_delete.append(t1['log_id'])
                                print(f"Marking {t1['log_id']} for deletion (Keep {t2['log_id']})")
                            else:
                                print(f"Skipping ambiguous pair: {t1['log_id']} vs {t2['log_id']}")

            print(f"Found {len(to_delete)} trades to delete.")
            
            if to_delete:
                # Delete
                cur.execute("DELETE FROM \"RawTradeLog\" WHERE log_id = ANY(%s)", (to_delete,))
                conn.commit()
                print(f"Deleted {len(to_delete)} trades.")
                
                # Trigger recalculation (optional here, but good practice)
                # We can just call the API or let the user do it.
                # But since we are "fixing", we should probably trigger it.
                # For now, just DB clean.
            else:
                print("No trades to delete.")

    finally:
        conn.close()

if __name__ == "__main__":
    fix_duplicates()
