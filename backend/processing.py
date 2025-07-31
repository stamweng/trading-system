import psycopg2
import psycopg2.extras
from collections import defaultdict

def calculate_position_metrics(trades, is_open=False):
    """根據一組交易流水計算單個倉位的各項指標"""
    if not trades:
        return None

    first_trade = trades[0]
    last_trade = trades[-1]

    opening_trades = [t for t in trades if t['action'] in ('Buy', 'Sell Short', 'Buy To Open', 'Sell To Open')]
    closing_trades = [t for t in trades if t['action'] in ('Sell', 'Buy to Cover', 'Sell To Close', 'Buy To Close')]

    total_entry_cost = sum(t['quantity'] * t['price'] for t in opening_trades)
    total_entry_qty = sum(t['quantity'] for t in opening_trades)
    avg_entry_price = total_entry_cost / total_entry_qty if total_entry_qty else 0

    total_exit_value = sum(t['quantity'] * t['price'] for t in closing_trades)
    total_exit_qty = sum(t['quantity'] for t in closing_trades)
    avg_exit_price = total_exit_value / total_exit_qty if total_exit_qty else 0
    
    total_commission = sum(t.get('commission', 0) for t in trades)
    total_fees = sum(t.get('fees', 0) for t in trades)

    # 根據交易方向計算毛利
    if first_trade['action'] in ('Buy', 'Buy To Open'): # 做多
        gross_pnl = (avg_exit_price - avg_entry_price) * total_exit_qty
    else: # 做空
        gross_pnl = (avg_entry_price - avg_exit_price) * total_exit_qty

    net_pnl = gross_pnl - total_commission - total_fees
    
    position_id = f"{first_trade['ticker']}-{int(first_trade['transaction_date'].timestamp())}"

    position_data = {
        "position_id": position_id,
        "ticker": first_trade['ticker'],
        "status": "Open" if is_open else "Closed",
        "strategy": "未分類", # 預設值
        "entry_time": first_trade['transaction_date'],
        "exit_time": None if is_open else last_trade['transaction_date'],
        "holding_days": None,
        "avg_entry_price": avg_entry_price,
        "avg_exit_price": None if is_open else avg_exit_price,
        "total_commission": total_commission,
        "total_fees": total_fees,
        "gross_pnl": None if is_open else gross_pnl,
        "net_pnl": None if is_open else net_pnl,
    }

    if not is_open:
        holding_days = (last_trade['transaction_date'] - first_trade['transaction_date']).days
        position_data["holding_days"] = holding_days

    return position_data


def process_and_update_positions(conn):
    """
    從 RawTradeLog 讀取所有交易，彙總為倉位，並更新 PositionLog 表。
    """
    print("開始處理倉位彙總...")
    all_positions = []
    
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        # 獲取所有交易，按 ticker 和日期排序
        cur.execute("SELECT * FROM \"RawTradeLog\" ORDER BY ticker, transaction_date ASC;")
        all_trades = cur.fetchall()

    # 按 ticker 分組
    trades_by_ticker = defaultdict(list)
    for trade in all_trades:
        trades_by_ticker[trade['ticker']].append(trade)

    for ticker, trades in trades_by_ticker.items():
        current_position_trades = []
        open_quantity = 0

        for trade in trades:
            # 根據交易方向決定數量的正負
            is_opening_action = trade['action'] in ('Buy', 'Sell Short', 'Buy To Open', 'Sell To Open')
            is_closing_action = trade['action'] in ('Sell', 'Buy to Cover', 'Sell To Close', 'Buy To Close')
            
            trade_effect_qty = trade['quantity']
            # 做空是開倉，但持倉數量應為負；賣出平倉多頭，持倉數量減少
            if trade['action'] in ('Sell', 'Sell Short', 'Sell To Close'):
                trade_effect_qty = -trade['quantity']

            # 如果沒有持倉，且這是一筆開倉交易
            if open_quantity == 0 and is_opening_action:
                current_position_trades.append(trade)
                open_quantity += trade_effect_qty
            # 如果有持倉
            elif open_quantity != 0:
                current_position_trades.append(trade)
                open_quantity += trade_effect_qty
                
                # 如果平倉 (數量歸零)
                if abs(open_quantity) < 1e-9:
                    position = calculate_position_metrics(current_position_trades, is_open=False)
                    if position:
                        all_positions.append(position)
                    # 重置以開始下一個新倉位
                    current_position_trades = []
                    open_quantity = 0
        
        # 處理循環結束後仍未平倉的倉位
        if current_position_trades:
            position = calculate_position_metrics(current_position_trades, is_open=True)
            if position:
                all_positions.append(position)

    # 將計算出的倉位批量寫入 PositionLog
    if all_positions:
        with conn.cursor() as cur:
            # 使用 ON CONFLICT 實現 UPSERT (如果存在則更新，否則插入)
            upsert_query = """
                INSERT INTO "PositionLog" (position_id, ticker, status, strategy, entry_time, exit_time, holding_days, avg_entry_price, avg_exit_price, total_commission, total_fees, gross_pnl, net_pnl)
                VALUES %s
                ON CONFLICT (position_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    exit_time = EXCLUDED.exit_time,
                    holding_days = EXCLUDED.holding_days,
                    avg_exit_price = EXCLUDED.avg_exit_price,
                    total_commission = EXCLUDED.total_commission,
                    total_fees = EXCLUDED.total_fees,
                    gross_pnl = EXCLUDED.gross_pnl,
                    net_pnl = EXCLUDED.net_pnl;
            """
            values = [(p['position_id'], p['ticker'], p['status'], p['strategy'], p['entry_time'], p['exit_time'], p['holding_days'], p['avg_entry_price'], p['avg_exit_price'], p['total_commission'], p['total_fees'], p['gross_pnl'], p['net_pnl']) for p in all_positions]
            
            psycopg2.extras.execute_values(cur, upsert_query, values)
        conn.commit()
        print(f"倉位彙總完成，共處理了 {len(all_positions)} 個倉位。")