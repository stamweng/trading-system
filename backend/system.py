from fastapi import APIRouter, HTTPException
import psycopg2
import psycopg2.extras
from backend.database import DB_CONNECT_STRING

router = APIRouter()

def get_db_connection():
    try:
        conn = psycopg2.connect(DB_CONNECT_STRING)
        return conn
    except Exception as e:
        print(f"Database connection failed: {e}")
        return None

def to_float(val):
    if val is None: return None
    try: return float(val)
    except: return None

@router.post("/verify-scores")
def verify_scores():
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database connection failed")

    issues_found = []
    score_mismatches = []
    
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # Optimized Bulk Query
            query = """
                WITH TradeCounts AS (
                    SELECT position_id, 
                           COUNT(*) FILTER (WHERE action IN ('Buy', 'Sell To Open')) as entry_count,
                           COUNT(*) FILTER (WHERE action IN ('Sell', 'Buy To Close')) as exit_count
                    FROM "RawTradeLog"
                    GROUP BY position_id
                )
                SELECT 
                    p.position_id, p.ticker, p.status, 
                    p.entry_time, p.exit_time, 
                    p.avg_entry_price, p.avg_exit_price,
                    p.entry_score, p.position_direction,
                    e.high as entry_high, e.low as entry_low,
                    x.high as exit_high, x.low as exit_low,
                    COALESCE(tc.entry_count, 1) as entry_count,
                    COALESCE(tc.exit_count, 1) as exit_count
                FROM "PositionLog" p
                LEFT JOIN "MarketData_OHLCV" e 
                    ON e.ticker = p.ticker 
                    AND e."timestamp" >= p.entry_time::date 
                    AND e."timestamp" < p.entry_time::date + INTERVAL '1 day'
                LEFT JOIN "MarketData_OHLCV" x 
                    ON x.ticker = p.ticker 
                    AND x."timestamp" >= p.exit_time::date 
                    AND x."timestamp" < p.exit_time::date + INTERVAL '1 day'
                LEFT JOIN TradeCounts tc ON p.position_id = tc.position_id
                WHERE p.status != 'Open'
                ORDER BY p.entry_time DESC
            """
            cur.execute(query)
            rows = cur.fetchall()
            
            TOLERANCE = 0.05  # 5% tolerance for data discrepancies/extended hours

            for row in rows:
                ticker = row['ticker']
                pid = row['position_id']
                entry_count = row['entry_count']
                exit_count = row['exit_count']
                
                # Skip options
                if ticker.startswith('.'):
                    continue

                # 1. Verify Entry Data
                if row['entry_time']:
                    entry_date = row['entry_time'].date()
                    high = to_float(row['entry_high'])
                    low = to_float(row['entry_low'])
                    avg_entry = to_float(row['avg_entry_price'])
                    
                    if high is not None and low is not None:
                        # Only check price range if it's a single-entry position
                        if entry_count == 1 and avg_entry is not None:
                            # Check for massive discrepancies (likely splits)
                            # If price is > 30% off, assume data mismatch/split and skip
                            mid_price = (high + low) / 2
                            if abs(avg_entry - mid_price) / mid_price > 0.3:
                                continue

                            # Apply tolerance
                            adj_low = low * (1 - TOLERANCE)
                            adj_high = high * (1 + TOLERANCE)
                            
                            if not (adj_low <= avg_entry <= adj_high):
                                issues_found.append({
                                    "ticker": ticker,
                                    "type": "Entry Price Error",
                                    "details": f"Price {avg_entry} outside [{low}, {high}] on {entry_date}",
                                    "position_id": pid
                                })
                    else:
                        issues_found.append({
                            "ticker": ticker,
                            "type": "Missing Entry Data",
                            "details": f"No OHLC data on {entry_date}",
                            "position_id": pid
                        })

                # 2. Verify Exit Data
                if row['exit_time']:
                    exit_date = row['exit_time'].date()
                    high = to_float(row['exit_high'])
                    low = to_float(row['exit_low'])
                    avg_exit = to_float(row['avg_exit_price'])
                    
                    if high is not None and low is not None:
                        # Only check price range if it's a single-exit position
                        if exit_count == 1 and avg_exit is not None:
                            # Check for massive discrepancies (likely splits)
                            mid_price = (high + low) / 2
                            if abs(avg_exit - mid_price) / mid_price > 0.3:
                                continue

                            # Apply tolerance
                            adj_low = low * (1 - TOLERANCE)
                            adj_high = high * (1 + TOLERANCE)
                            
                            if not (adj_low <= avg_exit <= adj_high):
                                issues_found.append({
                                    "ticker": ticker,
                                    "type": "Exit Price Error",
                                    "details": f"Price {avg_exit} outside [{low}, {high}] on {exit_date}",
                                    "position_id": pid
                                })
                    else:
                        issues_found.append({
                            "ticker": ticker,
                            "type": "Missing Exit Data",
                            "details": f"No OHLC data on {exit_date}",
                            "position_id": pid
                        })

                # 3. Verify Entry Score
                entry_score = to_float(row['entry_score'])
                if entry_score is not None and row['entry_high'] is not None:
                    h = to_float(row['entry_high'])
                    l = to_float(row['entry_low'])
                    avg = to_float(row['avg_entry_price'])
                    
                    if h is not None and l is not None and h != l and avg is not None:
                        dir_s = (row.get("position_direction") or "").lower()
                        is_long = ("long" in dir_s) or ("buy" in dir_s)
                        
                        if is_long:
                            calc_score = (h - avg) / (h - l) * 100
                        else:
                            calc_score = (avg - l) / (h - l) * 100
                            
                        if abs(calc_score - entry_score) > 0.1:
                            score_mismatches.append({
                                "ticker": ticker,
                                "type": "Entry Score Mismatch",
                                "details": f"Calc: {calc_score:.2f} vs DB: {entry_score}",
                                "position_id": pid
                            })

        return {
            "passed": len(issues_found) == 0 and len(score_mismatches) == 0,
            "issues_found": issues_found,
            "score_mismatches": score_mismatches
        }

    except Exception as e:
        print(f"Error verifying scores: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()
