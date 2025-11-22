from fastapi import APIRouter, HTTPException, Query
from typing import List, Optional, Dict
from datetime import datetime, date, timedelta
import psycopg2
import psycopg2.extras
import yfinance as yf
import pandas as pd
import numpy as np

from backend.settings import get_cash_settings
from backend.database import DB_CONNECT_STRING

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

def get_db_connection():
    try:
        return psycopg2.connect(DB_CONNECT_STRING)
    except Exception as e:
        print(f"Database connection failed: {e}")
        return None

@router.get("/summary")
def get_dashboard_summary(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None
):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database connection failed")
    
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # 1. Get Cash Settings (Latest from DB)
            cur.execute("""
                SELECT total_cash, investing_cash, updated_at
                FROM "CashBalanceLog"
                ORDER BY updated_at DESC
                LIMIT 1
            """)
            latest_cash_log = cur.fetchone()
            
            if latest_cash_log:
                total_cash = float(latest_cash_log['total_cash'])
                cash_settings = {
                    "total_cash": total_cash,
                    "investing_cash": float(latest_cash_log['investing_cash']),
                    "updated_at": str(latest_cash_log['updated_at'])
                }
            else:
                # Fallback to settings.json if no DB log
                cash_settings = get_cash_settings()
                total_cash = cash_settings.get("total_cash", 0.0)
            
            # 2. Get Open Positions Market Value
            # Added avg_entry_price to selection
            cur.execute("""
                SELECT p.ticker, p.quantity, p.avg_entry_price, p.portfolio, m.close as latest_price
                FROM "PositionLog" p
                LEFT JOIN (
                    SELECT DISTINCT ON (ticker) ticker, close
                    FROM "MarketData_OHLCV"
                    ORDER BY ticker, timestamp DESC
                ) m ON p.ticker = m.ticker
                WHERE p.status = 'Open'
            """)
            open_positions = cur.fetchall()
            
            open_positions_list = []
            market_value = 0.0
            
            for p in open_positions:
                qty = float(p['quantity'] or 0)
                price = float(p['latest_price'] or 0)
                avg_entry = float(p['avg_entry_price'] or 0)
                
                mv = qty * price
                market_value += mv
                
                unrealized = (price - avg_entry) * qty
                
                open_positions_list.append({
                    "ticker": p['ticker'],
                    "quantity": qty,
                    "avg_entry_price": avg_entry,
                    "current_price": price,
                    "market_value": mv,
                    "unrealized_pnl": unrealized,
                    "portfolio": p.get('portfolio')
                })
                
            nav = total_cash + market_value
            
            # 3. Calculate PnL Metrics (Realized)
            # WTD, MTD, YTD
            today = date.today()
            
            # WTD (Start of week - Monday)
            wtd_start = today - timedelta(days=today.weekday())
            # MTD (Start of month)
            mtd_start = today.replace(day=1)
            # YTD (Start of year)
            ytd_start = today.replace(month=1, day=1)
            
            def get_pnl_since(since_date):
                cur.execute("""
                    SELECT SUM(net_pnl) as pnl
                    FROM "PositionLog"
                    WHERE status LIKE 'Closed%%' 
                    AND exit_time >= %s
                """, (since_date,))
                res = cur.fetchone()
                return float(res['pnl'] or 0)

            wtd_pnl = get_pnl_since(wtd_start)
            mtd_pnl = get_pnl_since(mtd_start)
            ytd_pnl = get_pnl_since(ytd_start)
            
            # Unrealized PnL (Open Positions)
            # Recalculate using the same logic as above loop for consistency
            unrealized_pnl = sum(p['unrealized_pnl'] for p in open_positions_list)

            return {
                "nav": nav,
                "cash": cash_settings,
                "market_value": market_value,
                "open_positions": open_positions_list,
                "pnl_metrics": {
                    "wtd": wtd_pnl,
                    "mtd": mtd_pnl,
                    "ytd": ytd_pnl,
                    "unrealized": unrealized_pnl
                }
            }
    finally:
        conn.close()

@router.get("/closed-positions")
def get_closed_positions_with_benchmark():
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database connection failed")
    
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # Fetch closed positions
            cur.execute("""
                SELECT * FROM "PositionLog"
                WHERE status LIKE 'Closed%%'
                ORDER BY exit_time DESC
            """)
            positions = cur.fetchall()
            
            # Fetch SPY data from AssetPool (MarketData_OHLCV)
            # We'll fetch all SPY data once to minimize queries
            cur.execute("""
                SELECT timestamp::date as date, close
                FROM "MarketData_OHLCV"
                WHERE ticker = 'SPY'
                ORDER BY timestamp ASC
            """)
            spy_rows = cur.fetchall()
            spy_map = {row['date']: float(row['close']) for row in spy_rows}
            
            enriched_positions = []
            for p in positions:
                # Calculate SPY Return
                entry_date = p['entry_time'].date() if p['entry_time'] else None
                exit_date = p['exit_time'].date() if p['exit_time'] else None
                
                spy_return = None
                if entry_date and exit_date and entry_date in spy_map and exit_date in spy_map:
                    start_price = spy_map[entry_date]
                    end_price = spy_map[exit_date]
                    if start_price > 0:
                        spy_return = (end_price - start_price) / start_price

                # Fallback: if exact date missing, try nearest? 
                # For now, keep it simple. If missing, None.
                
                # Calculate Holding Days
                holding_days = 0
                if entry_date and exit_date:
                    holding_days = (exit_date - entry_date).days
                
                p['spy_return'] = spy_return
                p['holding_days'] = holding_days
                
                # Calculate ROI
                # Cost basis estimate: max_position_size * avg_entry_price + fees
                max_qty = float(p.get('max_position_size') or p.get('quantity') or 0)
                entry_price = float(p.get('avg_entry_price') or 0)
                entry_costs = float(p.get('entry_commission') or 0) + float(p.get('entry_fees') or 0)
                exit_costs = float(p.get('exit_commission') or 0) + float(p.get('exit_fees') or 0)
                
                cost_basis = (max_qty * entry_price) + entry_costs + exit_costs
                net_pnl = float(p.get('net_pnl') or 0)
                
                return_roi = 0.0
                if cost_basis > 0:
                    return_roi = net_pnl / cost_basis
                
                p['net_pnl'] = net_pnl
                p['return_roi'] = return_roi
                
                enriched_positions.append(p)
                
            return enriched_positions
    finally:
        conn.close()

@router.get("/monthly-stats")
def get_monthly_stats():
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Database connection failed")
    
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT 
                    TO_CHAR(exit_time, 'YYYY-MM') as month,
                    COUNT(*) as trade_count,
                    SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END) as win_count,
                    AVG(net_pnl) as avg_pnl,
                    SUM(net_pnl) as total_pnl,
                    AVG(EXTRACT(DAY FROM (exit_time - entry_time))) as avg_holding_days,
                    AVG(CASE WHEN net_pnl > 0 THEN net_pnl END) as avg_win,
                    AVG(CASE WHEN net_pnl <= 0 THEN net_pnl END) as avg_loss,
                    MIN(CASE WHEN net_pnl < 0 THEN net_pnl ELSE NULL END) as max_loss
                FROM "PositionLog"
                WHERE status LIKE 'Closed%%' AND exit_time IS NOT NULL
                GROUP BY month
                ORDER BY month DESC
            """)
            stats = cur.fetchall()
            
            # Post-process for win rate
            for row in stats:
                total = row['trade_count']
                wins = row['win_count']
                row['win_rate'] = (wins / total) if total > 0 else 0
                
            return stats
    finally:
        conn.close()
