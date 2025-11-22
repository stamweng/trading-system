import psycopg2
import psycopg2.extras
from datetime import timedelta

def get_database_stats(conn):
    """
    Returns row counts for key tables.
    """
    stats = {}
    try:
        with conn.cursor() as cur:
            tables = ["RawTradeLog", "PositionLog", "AssetPool", "MarketData_OHLCV", "AssetChannelsDaily"]
            for table in tables:
                cur.execute(f'SELECT COUNT(*) FROM "{table}";')
                stats[table] = cur.fetchone()[0]
    except Exception as e:
        print(f"Error getting DB stats: {e}")
        stats["error"] = str(e)
    return stats

def check_duplicate_trades(conn):
    """
    Scans RawTradeLog for potential duplicate trades (same action, quantity, price)
    that are time-shifted (e.g., +/- 8 hours).
    """
    issues = []
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # Fetch all trades sorted by ticker and time
            cur.execute("""
                SELECT log_id, transaction_date, ticker, action, quantity, price
                FROM "RawTradeLog"
                ORDER BY ticker, transaction_date;
            """)
            trades = cur.fetchall()

            # Simple O(N^2) within ticker groups check or windowed check
            # Since we want to find "fuzzy" duplicates, we can group by (ticker, action, quantity, price)
            # and then check time differences within those groups.
            
            from collections import defaultdict
            grouped = defaultdict(list)
            
            for t in trades:
                key = (t['ticker'], t['action'], float(t['quantity'] or 0), float(t['price'] or 0))
                grouped[key].append(t)
            
            for key, group in grouped.items():
                if len(group) < 2:
                    continue
                
                # Check pairs
                for i in range(len(group)):
                    for j in range(i + 1, len(group)):
                        t1 = group[i]
                        t2 = group[j]
                        dt = abs((t1['transaction_date'] - t2['transaction_date']).total_seconds())
                        
                        # Check for exactly 8 hours (+/- small buffer)
                        if abs(dt - 28800) < 10:
                            issues.append({
                                "type": "Duplicate Trade (Time Shift)",
                                "ticker": t1['ticker'],
                                "details": f"Trade {t1['log_id']} and {t2['log_id']} are ~8 hours apart.",
                                "ids": [t1['log_id'], t2['log_id']]
                            })
    except Exception as e:
        issues.append({"type": "Error", "details": str(e)})
    
    return issues

def check_zero_quantity_open_positions(conn):
    """
    Scans PositionLog for 'Open' positions that have near-zero quantity.
    """
    issues = []
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT position_id, ticker, quantity
                FROM "PositionLog"
                WHERE status = 'Open';
            """)
            rows = cur.fetchall()
            
            for r in rows:
                qty = float(r['quantity'] or 0)
                if abs(qty) < 1e-6:
                    issues.append({
                        "type": "Zero Quantity Open Position",
                        "ticker": r['ticker'],
                        "details": f"Position {r['position_id']} is Open but has quantity {qty}.",
                        "ids": [r['position_id']]
                    })
    except Exception as e:
        issues.append({"type": "Error", "details": str(e)})
    
    return issues

def run_integrity_check(conn):
    results = {
        "duplicate_trades": check_duplicate_trades(conn),
        "zero_qty_positions": check_zero_quantity_open_positions(conn)
    }
    
    # Summary
    passed = True
    if results["duplicate_trades"] or results["zero_qty_positions"]:
        passed = False
        
    results["passed"] = passed
    return results
