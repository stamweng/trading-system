# backend/processing.py

import psycopg2
import psycopg2.extras
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import traceback

def to_utc(dt: datetime) -> datetime:
    """確保回傳為 aware 的 UTC datetime。若為 naive 則假定為 UTC。"""
    if dt is None:
        return None
    if getattr(dt, "tzinfo", None) is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)

# --- 輔助函數 ---
def to_float(value):
    if value is None: return None
    try: return float(value)
    except (ValueError, TypeError): return None

# --- 核心計算函數（沿用，僅微調註解） ---
def calculate_position_metrics(trades, is_open=False, cur=None):
    """
    傳入「已簽好正負號」的 trades（時間序），回傳要寫入 PositionLog 的彙總欄位。
    注意：此函數不處理「到期強制結算」，那在下方流程已統一處理。
    """
    if not trades or not cur: return None
    first_trade = trades[0]
    last_trade = trades[-1]
    
    position_direction = "Unknown"
    opening_action = first_trade['action']
    first_trade_qty = to_float(first_trade['quantity'])
    option_type = first_trade.get('option_type')

    if option_type:
        if opening_action == 'Buy To Open' or (opening_action == 'Buy' and first_trade_qty > 0):
            position_direction = f"Buy {option_type}"
        elif opening_action == 'Sell To Open' or (opening_action in ('Sell','Sell To Close') and first_trade_qty < 0):
            position_direction = f"Sell {option_type}"
    else:
        if first_trade_qty > 0: position_direction = "Long"
        elif first_trade_qty < 0: position_direction = "Short"

    running_qty, max_position_size = 0, 0
    for t in trades:
        running_qty += to_float(t['quantity'])  # 已簽正負號
        if abs(running_qty) > max_position_size:
            max_position_size = abs(running_qty)
    final_quantity = running_qty
    
    opening_trades = [t for t in trades if t['action'] in ('Buy', 'Sell', 'Buy To Open', 'Sell To Open')]
    closing_trades = [t for t in trades if t['action'] in ('Sell', 'Buy To Close', 'Sell To Close')]

    # 平均價（使用絕對數量做加權）
    total_entry_cost = sum(abs(to_float(t['quantity'])) * to_float(t['price']) for t in opening_trades)
    total_entry_qty = sum(abs(to_float(t['quantity'])) for t in opening_trades)
    avg_entry_price = total_entry_cost / total_entry_qty if total_entry_qty else 0

    total_exit_value = sum(abs(to_float(t['quantity'])) * to_float(t['price']) for t in closing_trades)
    total_exit_qty = sum(abs(to_float(t['quantity'])) for t in closing_trades)
    avg_exit_price = total_exit_value / total_exit_qty if total_exit_qty else 0

    entry_commission = sum(to_float(t.get('commission', 0)) for t in opening_trades)
    exit_commission = sum(to_float(t.get('commission', 0)) for t in closing_trades)
    entry_fees = sum(to_float(t.get('fees', 0)) for t in opening_trades)
    exit_fees = sum(to_float(t.get('fees', 0)) for t in closing_trades)
    total_commission = entry_commission + exit_commission
    total_fees = entry_fees + exit_fees

    gross_pnl = 0
    if not is_open:
        if position_direction in ("Long", "Buy Call", "Buy Put"): 
            gross_pnl = (avg_exit_price - avg_entry_price) * total_exit_qty
        else:
            gross_pnl = (avg_entry_price - avg_exit_price) * total_exit_qty
        if first_trade['ticker'].startswith('.'):  # option 乘數
            gross_pnl *= 100
    net_pnl = gross_pnl - total_commission - total_fees
    
    entry_score, exit_score = None, None
    if not first_trade['ticker'].startswith('.'): # Only calculate for stocks
        entry_date = first_trade['transaction_date'].date()
        cur.execute(
            'SELECT high, low FROM "MarketData_OHLCV" WHERE ticker = %s AND DATE("timestamp") = %s',
            (first_trade['ticker'], entry_date)
        )
        entry_ohlc = cur.fetchone()
        if entry_ohlc and entry_ohlc['high'] is not None and entry_ohlc['low'] is not None and to_float(entry_ohlc['high']) != to_float(entry_ohlc['low']):
            high, low = to_float(entry_ohlc['high']), to_float(entry_ohlc['low'])
            if position_direction == "Long": entry_score = (high - avg_entry_price) / (high - low)
            else: entry_score = (avg_entry_price - low) / (high - low)

        if not is_open:
            exit_date = last_trade['transaction_date'].date()
            cur.execute(
                'SELECT high, low FROM "MarketData_OHLCV" WHERE ticker = %s AND DATE("timestamp") = %s',
                (last_trade['ticker'], exit_date)
            )
            exit_ohlc = cur.fetchone()
            if exit_ohlc and exit_ohlc['high'] is not None and exit_ohlc['low'] is not None and to_float(exit_ohlc['high']) != to_float(exit_ohlc['low']):
                high, low = to_float(exit_ohlc['high']), to_float(exit_ohlc['low'])
                if position_direction == "Long": exit_score = (avg_exit_price - low) / (high - low)
                else: exit_score = (high - avg_exit_price) / (high - low)

    position_id = f"{first_trade['ticker']}-{int(first_trade['transaction_date'].timestamp())}"
    holding_days = None
    if not is_open:
        holding_seconds = (to_utc(last_trade['transaction_date']) - to_utc(first_trade['transaction_date'])).total_seconds()
        holding_days = max(1, round(holding_seconds / (24 * 3600)))
    
    position_data = {
        "position_id": position_id, "ticker": first_trade['ticker'],
        "status": "Open" if is_open else "Closed", "strategy": "未分類",
        "quantity": to_float(final_quantity), "entry_time": first_trade['transaction_date'],
        "exit_time": last_trade['transaction_date'] if not is_open else None,
        "holding_days": holding_days, "avg_entry_price": to_float(avg_entry_price),
        "avg_exit_price": to_float(avg_exit_price) if not is_open else None,
        "total_commission": to_float(total_commission), "total_fees": to_float(total_fees),
        "gross_pnl": to_float(gross_pnl) if not is_open else None, "net_pnl": to_float(net_pnl) if not is_open else None,
        "position_direction": position_direction, "max_position_size": to_float(max_position_size),
        "entry_commission": to_float(entry_commission), "exit_commission": to_float(exit_commission),
        "entry_fees": to_float(entry_fees), "exit_fees": to_float(exit_fees),
        "info_source": None, "entry_score": to_float(entry_score), "exit_score": to_float(exit_score),
        "position_score": None, "trade_score": None,
        "log_ids": [t['log_id'] for t in trades],
        "expiration_date": first_trade.get('expiration_date')
    }
    return position_data

# --- 將交易動作轉為正負號（統一口徑） ---
def signed_quantity(action: str, qty: float) -> float:
    """
    規則：
      - 開多/加多：Buy, Buy To Open => +qty
      - 平多/賣出：Sell, Sell To Close => -qty
      - 開空/加空：Sell To Open => -qty
      - 平空/回補：Buy To Close => +qty
    其他 => 0
    """
    if action in ('Buy', 'Buy To Open'): return +qty
    if action in ('Sell', 'Sell To Close'): return -qty
    if action == 'Sell To Open': return -qty
    if action == 'Buy To Close': return +qty
    return 0.0

def process_and_update_positions(conn, affected_tickers: list):
    """
    依 ticker 全量重建 PositionLog 與 RawTradeLog.position_id：
      1) 讀取 RawTradeLog 該 ticker 的所有交易（時間序）
      2) 對每段「倉位從 0 -> 非0 -> 回到 0」切段；未回到 0 的為 Open
      3) 針對 Open/Closed 計算各項指標
      4) 對於「選擇權且已過期」的 Open，做永久結算 → 狀態改 'Closed (Expired)' 並計算 PnL
      5) 批量 upsert 到 PositionLog，並回寫 RawTradeLog.position_id
    """
    if not affected_tickers:
        print("沒有需要更新的股票。")
        return

    print(f"開始為 {len(affected_tickers)} 個受影響的股票重新計算倉位...")
    today = date.today()

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # 先清掉這些 ticker 的舊倉位（以免殘留）
            cur.execute('DELETE FROM "PositionLog" WHERE ticker = ANY(%s);', (affected_tickers,))
            conn.commit()
            print(f"已清除舊倉位紀錄：{affected_tickers}")

            all_positions = []              # 要寫入 PositionLog 的資料
            log_to_pos_map = defaultdict(list)  # RawTradeLog.log_id -> position_id

            for ticker in affected_tickers:
                # 取該 ticker 全部交易
                cur.execute(
                    """
                    SELECT log_id, transaction_date, ticker, action, quantity, price, commission, fees, option_type, expiration_date
                    FROM "RawTradeLog"
                    WHERE ticker = %s
                    ORDER BY transaction_date ASC, log_id ASC;
                    """,
                    (ticker,)
                )
                rows = cur.fetchall()
                if not rows:
                    continue

                # 逐筆簽正負號
                trades = []
                for r in rows:
                    # 原始數量 -> 轉成數字 -> 取絕對值（券商平倉常給負數）
                    q_raw = to_float(r['quantity']) or 0.0
                    q_abs = abs(q_raw)
                    q_signed = signed_quantity(r['action'], q_abs)

                    trade = dict(r)
                    trade['quantity'] = q_signed
                    trades.append(trade)

                # 切段：0 -> 非0 -> 回到 0
                segments = []
                buf = []
                running = 0.0
                for t in trades:
                    buf.append(t)
                    running += to_float(t['quantity']) or 0.0
                    # 若回到 0，形成一個已平倉段
                    if abs(running) < 1e-12:
                        segments.append((buf[:], False))  # False: closed
                        buf.clear()
                        running = 0.0
                # 剩餘未平倉
                if buf:
                    segments.append((buf[:], True))  # True: open

                # 逐段計算
                for seg_trades, is_open in segments:
                    if not seg_trades:
                        continue
                    pdata = calculate_position_metrics(seg_trades, is_open=is_open, cur=cur)
                    if pdata is None:
                        continue

                    # 若為選擇權且已過期 → 永久結算（狀態改 Closed (Expired)）
                    first = seg_trades[0]
                    exp_date = first.get('expiration_date')
                    if is_open and exp_date and isinstance(exp_date, (date, datetime)) and exp_date < today:
                        # 依規則：到期價為 0，損益 = -(avg_entry_price * 合約數) * 乘數
                        gross_pnl = -(to_float(pdata['avg_entry_price']) or 0.0) * (to_float(pdata['max_position_size']) or 0.0)
                        if first['ticker'].startswith('.'):
                            gross_pnl *= 100
                        net_pnl = gross_pnl - (to_float(pdata['total_commission']) or 0.0) - (to_float(pdata['total_fees']) or 0.0)
                        
                        # 產生有時區的 exit_time（用 entry_time 的 tz）
                        exit_dt = datetime.combine(exp_date, datetime.min.time())
                        if pdata['entry_time'] and getattr(pdata['entry_time'], "tzinfo", None) is not None and exit_dt.tzinfo is None:
                            exit_dt = exit_dt.replace(tzinfo=pdata['entry_time'].tzinfo)
                        
                        pdata['status'] = 'Closed (Expired)'
                        pdata['exit_time'] = datetime.combine(exp_date, datetime.min.time())
                        pdata['avg_exit_price'] = 0.0
                        pdata['gross_pnl'] = to_float(gross_pnl)
                        pdata['net_pnl'] = to_float(net_pnl)
                        # holding_days
                        holding_seconds = (to_utc(pdata['exit_time']) - to_utc(pdata['entry_time'])).total_seconds()
                        pdata['holding_days'] = max(1, round(holding_seconds / (24 * 3600)))

                    all_positions.append(pdata)
                    for lid in pdata['log_ids']:
                        log_to_pos_map[lid].append(pdata['position_id'])

            # 寫入 PositionLog（UPSERT）
            if all_positions:
                insert_cols = (
                    'position_id','ticker','status','strategy','entry_time','exit_time','holding_days',
                    'quantity','avg_entry_price','avg_exit_price',
                    'total_commission','total_fees','gross_pnl','net_pnl',
                    'last_update_time','position_direction','entry_commission','exit_commission',
                    'entry_fees','exit_fees','info_source','entry_score','exit_score',
                    'position_score','trade_score','max_position_size','expiration_date'
                )
                insert_sql = f"""
                    INSERT INTO "PositionLog"
                    ({','.join(insert_cols)})
                    VALUES %s
                    ON CONFLICT (position_id) DO UPDATE SET
                        status = EXCLUDED.status,
                        strategy = EXCLUDED.strategy,
                        entry_time = EXCLUDED.entry_time,
                        exit_time = EXCLUDED.exit_time,
                        holding_days = EXCLUDED.holding_days,
                        quantity = EXCLUDED.quantity,
                        avg_entry_price = EXCLUDED.avg_entry_price,
                        avg_exit_price = EXCLUDED.avg_exit_price,
                        total_commission = EXCLUDED.total_commission,
                        total_fees = EXCLUDED.total_fees,
                        gross_pnl = EXCLUDED.gross_pnl,
                        net_pnl = EXCLUDED.net_pnl,
                        last_update_time = CURRENT_TIMESTAMP,
                        position_direction = EXCLUDED.position_direction,
                        entry_commission = EXCLUDED.entry_commission,
                        exit_commission = EXCLUDED.exit_commission,
                        entry_fees = EXCLUDED.entry_fees,
                        exit_fees = EXCLUDED.exit_fees,
                        info_source = EXCLUDED.info_source,
                        entry_score = EXCLUDED.entry_score,
                        exit_score = EXCLUDED.exit_score,
                        position_score = EXCLUDED.position_score,
                        trade_score = EXCLUDED.trade_score,
                        max_position_size = EXCLUDED.max_position_size,
                        expiration_date = EXCLUDED.expiration_date
                """
                values = []
                now_ts = datetime.now()
                for p in all_positions:
                    values.append((
                        p['position_id'], p['ticker'], p['status'], p['strategy'], p['entry_time'], p['exit_time'],
                        p['holding_days'], p['quantity'], p['avg_entry_price'], p.get('avg_exit_price'),
                        p['total_commission'], p['total_fees'], p.get('gross_pnl'), p.get('net_pnl'),
                        now_ts, p['position_direction'], p['entry_commission'], p['exit_commission'],
                        p['entry_fees'], p['exit_fees'], p.get('info_source'), p.get('entry_score'),
                        p.get('exit_score'), p.get('position_score'), p.get('trade_score'),
                        p.get('max_position_size'), p.get('expiration_date')
                    ))
                psycopg2.extras.execute_values(cur, insert_sql, values, page_size=1000)

            # 回寫 RawTradeLog.position_id
            if log_to_pos_map:
                # 每個 log_id 只取一個 position_id（理論上 1:1）
                update_pairs = [(list(v)[0], k) for k, v in log_to_pos_map.items()]
                psycopg2.extras.execute_values(
                    cur,
                    'UPDATE "RawTradeLog" AS r SET position_id = v.position_id FROM (VALUES %s) AS v(position_id, log_id) WHERE r.log_id = v.log_id;',
                    update_pairs,
                    page_size=1000
                )

        conn.commit()
        print(f"倉位彙總完成，共更新 {len(all_positions)} 筆 PositionLog。")

    except Exception as e:
        conn.rollback()
        print("--- AN ERROR OCCURRED DURING POSITION REBUILD ---")
        traceback.print_exc()
        print("-------------------------------------------------")
        raise
