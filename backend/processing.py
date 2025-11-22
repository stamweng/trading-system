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
    if value is None:
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


# --- 核心計算函數（沿用，僅微調註解） ---
def calculate_position_metrics(trades, is_open=False, cur=None):
    """
    傳入「已簽好正負號」的 trades（時間序），回傳要寫入 PositionLog 的彙總欄位。
    注意：此函數不處理「到期強制結算」，那在下方流程已統一處理。
    """
    if not trades or not cur:
        return None
    first_trade = trades[0]
    last_trade = trades[-1]

    position_direction = "Unknown"
    opening_action = first_trade["action"]
    first_trade_qty = to_float(first_trade["quantity"])
    option_type = first_trade.get("option_type")

    if option_type:
        if opening_action == "Buy To Open" or (opening_action == "Buy" and first_trade_qty > 0):
            position_direction = f"Buy {option_type}"
        elif opening_action == "Sell To Open" or (opening_action in ("Sell", "Sell To Close") and first_trade_qty < 0):
            position_direction = f"Sell {option_type}"
    else:
        if first_trade_qty > 0:
            position_direction = "Long"
        elif first_trade_qty < 0:
            position_direction = "Short"

    running_qty, max_position_size = 0, 0
    for t in trades:
        running_qty += to_float(t["quantity"])  # 已簽正負號
        if abs(running_qty) > max_position_size:
            max_position_size = abs(running_qty)
    final_quantity = running_qty

    # classify trades into opening vs closing legs.
    initial_sign = None
    if first_trade_qty > 0:
        initial_sign = 1
    elif first_trade_qty < 0:
        initial_sign = -1

    opening_trades, closing_trades = [], []
    for t in trades:
        qty = to_float(t["quantity"]) or 0.0
        action = (t.get("action") or "").strip()

        if initial_sign is None or qty == 0:
            # fall back to action-based classification if quantity sign is unavailable
            if action in ("Buy", "Buy To Open", "Sell To Open"):
                opening_trades.append(t)
            else:
                closing_trades.append(t)
            continue

        if qty * initial_sign > 0:
            opening_trades.append(t)
        else:
            closing_trades.append(t)

    # 平均價（使用絕對數量做加權）
    total_entry_cost = sum(abs(to_float(t["quantity"])) * to_float(t["price"]) for t in opening_trades)
    total_entry_qty = sum(abs(to_float(t["quantity"])) for t in opening_trades)
    avg_entry_price = total_entry_cost / total_entry_qty if total_entry_qty else 0

    total_exit_value = sum(abs(to_float(t["quantity"])) * to_float(t["price"]) for t in closing_trades)
    total_exit_qty = sum(abs(to_float(t["quantity"])) for t in closing_trades)
    avg_exit_price = total_exit_value / total_exit_qty if total_exit_qty else 0

    entry_commission = sum(to_float(t.get("commission", 0)) for t in opening_trades)
    exit_commission = sum(to_float(t.get("commission", 0)) for t in closing_trades)
    entry_fees = sum(to_float(t.get("fees", 0)) for t in opening_trades)
    exit_fees = sum(to_float(t.get("fees", 0)) for t in closing_trades)
    total_commission = entry_commission + exit_commission
    total_fees = entry_fees + exit_fees

    gross_pnl = 0
    if not is_open:
        if position_direction in ("Long", "Buy Call", "Buy Put"):
            gross_pnl = (avg_exit_price - avg_entry_price) * total_exit_qty
        else:
            gross_pnl = (avg_entry_price - avg_exit_price) * total_exit_qty
        if first_trade["ticker"].startswith("."):  # option 乘數
            gross_pnl *= 100
    net_pnl = gross_pnl - total_commission - total_fees

    entry_score, exit_score = None, None
    if not first_trade["ticker"].startswith("."):  # Only calculate for stocks
        entry_date = first_trade["transaction_date"].date()
        cur.execute(
            'SELECT high, low FROM "MarketData_OHLCV" WHERE ticker = %s AND DATE("timestamp") = %s',
            (first_trade["ticker"], entry_date),
        )
        entry_ohlc = cur.fetchone()
        if (
            entry_ohlc
            and entry_ohlc["high"] is not None
            and entry_ohlc["low"] is not None
            and to_float(entry_ohlc["high"]) != to_float(entry_ohlc["low"])
        ):
            high, low = to_float(entry_ohlc["high"]), to_float(entry_ohlc["low"])
            if position_direction == "Long":
                entry_score = (high - avg_entry_price) / (high - low) * 100.0
            else:
                entry_score = (avg_entry_price - low) / (high - low) * 100.0

        if not is_open:
            exit_date = last_trade["transaction_date"].date()
            cur.execute(
                'SELECT high, low FROM "MarketData_OHLCV" WHERE ticker = %s AND DATE("timestamp") = %s',
                (last_trade["ticker"], exit_date),
            )
            exit_ohlc = cur.fetchone()
            if (
                exit_ohlc
                and exit_ohlc["high"] is not None
                and exit_ohlc["low"] is not None
                and to_float(exit_ohlc["high"]) != to_float(exit_ohlc["low"])
            ):
                high, low = to_float(exit_ohlc["high"]), to_float(exit_ohlc["low"])
                if position_direction == "Long":
                    exit_score = (avg_exit_price - low) / (high - low) * 100.0
                else:
                    exit_score = (high - avg_exit_price) / (high - low) * 100.0

    position_id = f"{first_trade['ticker']}-{int(first_trade['transaction_date'].timestamp())}"
    holding_days = None
    if not is_open:
        holding_seconds = (to_utc(last_trade["transaction_date"]) - to_utc(first_trade["transaction_date"])).total_seconds()
        holding_days = max(1, round(holding_seconds / (24 * 3600)))

    position_data = {
        "position_id": position_id,
        "ticker": first_trade["ticker"],
        "status": "Open" if is_open else "Closed",
        "strategy": "未分類",
        "quantity": to_float(final_quantity),
        "entry_time": first_trade["transaction_date"],
        "exit_time": last_trade["transaction_date"] if not is_open else None,
        "holding_days": holding_days,
        "avg_entry_price": to_float(avg_entry_price),
        "avg_exit_price": to_float(avg_exit_price) if not is_open else None,
        "total_commission": to_float(total_commission),
        "total_fees": to_float(total_fees),
        "gross_pnl": to_float(gross_pnl) if not is_open else None,
        "net_pnl": to_float(net_pnl) if not is_open else None,
        "position_direction": position_direction,
        "max_position_size": to_float(max_position_size),
        "entry_commission": to_float(entry_commission),
        "exit_commission": to_float(exit_commission),
        "entry_fees": to_float(entry_fees),
        "exit_fees": to_float(exit_fees),
        "info_source": None,
        "entry_score": to_float(entry_score),
        "exit_score": to_float(exit_score),
        "position_score": None,
        "trade_score": None,
        "log_ids": [t["log_id"] for t in trades],
        "expiration_date": first_trade.get("expiration_date"),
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
    if action in ("Buy", "Buy To Open"):
        return +qty
    if action in ("Sell", "Sell To Close"):
        return -qty
    if action == "Sell To Open":
        return -qty
    if action == "Buy To Close":
        return +qty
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

            all_positions = []  # 要寫入 PositionLog 的資料
            log_to_pos_map = defaultdict(list)  # RawTradeLog.log_id -> position_id

            def _delta_qty(action: str, qty: float) -> float:
                a = (action or "").strip().upper()
                if a in ("BUY", "BTO", "BUY TO OPEN", "BTC", "BUY TO CLOSE"):
                    return +abs(qty)
                if a in ("SELL", "STO", "SELL TO OPEN", "STC", "SELL TO CLOSE"):
                    return -abs(qty)
                return 0.0

            def _pos_direction(first_delta: float) -> str:
                return "Long" if first_delta > 0 else "Short"

            def _insert_open_position(first_trade, first_delta):
                pid = f"{first_trade['ticker']}-{int(first_trade['transaction_date'].timestamp())}"
                entry_comm = float(first_trade.get("commission") or 0.0)
                entry_fee = float(first_trade.get("fees") or 0.0)
                cur.execute(
                    """
                    INSERT INTO "PositionLog"
                      (position_id, ticker, status, strategy, entry_time,
                       quantity, avg_entry_price, total_commission, total_fees,
                       position_direction, max_position_size, info_source,
                       entry_commission, entry_fees, exit_commission, exit_fees)
                    VALUES
                      (%s,%s,'Open','未分類',%s,
                       %s,%s,%s,%s,
                       %s,%s,'N/A',
                       %s,%s,0.0,0.0)
                """,
                    (
                        pid,
                        first_trade["ticker"],
                        first_trade["transaction_date"],
                        abs(first_delta),
                        float(first_trade.get("price") or 0.0),
                        entry_comm,
                        entry_fee,
                        _pos_direction(first_delta),
                        abs(first_delta),
                        entry_comm,
                        entry_fee,
                    ),
                )
                return pid

            def _attach_trade_to_pos(log_id, pid):
                cur.execute('UPDATE "RawTradeLog" SET position_id=%s WHERE log_id=%s;', (pid, log_id))

            def _update_open_snapshot(pid, new_running, max_candidate):
                cur.execute(
                    """
                    UPDATE "PositionLog"
                    SET quantity=%s,
                        max_position_size = GREATEST(COALESCE(max_position_size,0), %s),
                        last_update_time = CURRENT_TIMESTAMP
                    WHERE position_id=%s;
                """,
                    (abs(new_running), abs(max_candidate), pid),
                )

            def _apply_costs(
                pid,
                entry_comm_delta=0.0,
                entry_fee_delta=0.0,
                exit_comm_delta=0.0,
                exit_fee_delta=0.0,
            ):
                if not any([entry_comm_delta, entry_fee_delta, exit_comm_delta, exit_fee_delta]):
                    return
                cur.execute(
                    """
                    UPDATE "PositionLog"
                    SET entry_commission = COALESCE(entry_commission,0) + %s,
                        entry_fees       = COALESCE(entry_fees,0)       + %s,
                        exit_commission  = COALESCE(exit_commission,0)  + %s,
                        exit_fees        = COALESCE(exit_fees,0)        + %s,
                        total_commission = COALESCE(total_commission,0) + %s,
                        total_fees       = COALESCE(total_fees,0)       + %s,
                        last_update_time = CURRENT_TIMESTAMP
                    WHERE position_id=%s;
                """,
                    (
                        entry_comm_delta,
                        entry_fee_delta,
                        exit_comm_delta,
                        exit_fee_delta,
                        entry_comm_delta + exit_comm_delta,
                        entry_fee_delta + exit_fee_delta,
                        pid,
                    ),
                )

            def _close_segment(pid, seg_trs):
                if not seg_trs:
                    return

                r = 0.0
                side = 1.0 if _pos_direction(_delta_qty(seg_trs[0]["action"], seg_trs[0]["quantity"])) == "Long" else -1.0
                open_parts, close_parts = [], []
                for tr in seg_trs:
                    dq = _delta_qty(tr["action"], tr["quantity"])
                    if dq == 0:
                        continue
                    if r == 0 or (r > 0 and dq > 0) or (r < 0 and dq < 0):
                        open_parts.append(tr)
                    else:
                        close_parts.append(tr)
                    r += dq

                def _wavg_price(parts):
                    if not parts:
                        return 0.0, 0.0
                    tot_qty = sum(abs(float(p["quantity"])) for p in parts)
                    tot_val = sum(abs(float(p["quantity"])) * float(p["price"] or 0.0) for p in parts)
                    return (tot_val / tot_qty if tot_qty else 0.0, tot_qty)

                avg_in, qty_in = _wavg_price(open_parts)
                avg_out, qty_out = _wavg_price(close_parts)

                gross = (avg_out - avg_in) * qty_out if side > 0 else (avg_in - avg_out) * qty_out
                entry_comm = sum(float(tr.get("commission") or 0.0) for tr in open_parts)
                exit_comm = sum(float(tr.get("commission") or 0.0) for tr in close_parts)
                entry_fee = sum(float(tr.get("fees") or 0.0) for tr in open_parts)
                exit_fee = sum(float(tr.get("fees") or 0.0) for tr in close_parts)
                total_comm = entry_comm + exit_comm
                total_fee = entry_fee + exit_fee
                net = gross - total_comm - total_fee

                entry_time = seg_trs[0]["transaction_date"]
                exit_time = seg_trs[-1]["transaction_date"]
                hold_days = max(1, int((exit_time - entry_time).total_seconds() // 86400))

                cur.execute(
                    """
                    UPDATE "PositionLog"
                    SET status='Closed',
                        exit_time=%s,
                        holding_days=%s,
                        avg_entry_price=%s,
                        avg_exit_price=%s,
                        total_commission=%s,
                        total_fees=%s,
                        gross_pnl=%s,
                        net_pnl=%s,
                        entry_commission=%s,
                        entry_fees=%s,
                        exit_commission=%s,
                        exit_fees=%s,
                        last_update_time=CURRENT_TIMESTAMP
                    WHERE position_id=%s;
                """,
                    (
                        exit_time,
                        hold_days,
                        avg_in,
                        avg_out,
                        total_comm,
                        total_fee,
                        gross,
                        net,
                        entry_comm,
                        entry_fee,
                        exit_comm,
                        exit_fee,
                        pid,
                    ),
                )

            for ticker in affected_tickers:
                cur.execute(
                    """
                    SELECT log_id, transaction_date, ticker, action, quantity, price,
                           commission, fees, option_type, expiration_date
                    FROM "RawTradeLog"
                    WHERE ticker = %s
                    ORDER BY transaction_date ASC, log_id ASC;
                    """,
                    (ticker,),
                )
                rows = cur.fetchall()
                if not rows:
                    continue

                trades = []
                seen_trades = []  # Track processed trades for deduplication

                for r in rows:
                    # Deduplication check: skip if we've seen a trade with same action, quantity, price
                    # but exactly 8 hours apart (timezone artifact)
                    is_duplicate = False
                    current_date = r["transaction_date"]
                    
                    for seen in seen_trades:
                        if (seen["action"] == r["action"] and 
                            seen["quantity"] == r["quantity"] and 
                            seen["price"] == r["price"]):
                            
                            # Check time difference (8 hours = 28800 seconds)
                            time_diff = abs((current_date - seen["transaction_date"]).total_seconds())
                            if abs(time_diff - 28800) < 5:
                                is_duplicate = True
                                break
                    
                    if is_duplicate:
                        continue

                    seen_trades.append(r)

                    q_raw = to_float(r["quantity"]) or 0.0
                    q_abs = abs(q_raw)
                    q_signed = signed_quantity(r["action"], q_abs)

                    trade = dict(r)
                    trade["quantity"] = q_signed
                    trades.append(trade)

                segments = []
                buf = []
                running = 0.0
                seg_pid = None
                for t in trades:
                    buf.append(t)
                    running += to_float(t["quantity"]) or 0.0
                    if abs(running) < 1e-12:
                        segments.append((buf[:], False))
                        buf.clear()
                        running = 0.0
                if buf:
                    segments.append((buf[:], True))

                for seg_trades, is_open in segments:
                    if not seg_trades:
                        continue
                    pdata = calculate_position_metrics(seg_trades, is_open=is_open, cur=cur)
                    if pdata is None:
                        continue

                    first = seg_trades[0]
                    exp_date = first.get("expiration_date")
                    if is_open and exp_date and isinstance(exp_date, (date, datetime)) and exp_date < today:
                        gross_pnl = -(to_float(pdata["avg_entry_price"]) or 0.0) * (to_float(pdata["max_position_size"]) or 0.0)
                        if first["ticker"].startswith("."):
                            gross_pnl *= 100
                        net_pnl = (
                            gross_pnl
                            - (to_float(pdata["total_commission"]) or 0.0)
                            - (to_float(pdata["total_fees"]) or 0.0)
                        )

                        exit_dt = datetime.combine(exp_date, datetime.min.time())
                        if pdata["entry_time"] and getattr(pdata["entry_time"], "tzinfo", None) is not None and exit_dt.tzinfo is None:
                            exit_dt = exit_dt.replace(tzinfo=pdata["entry_time"].tzinfo)

                        pdata["status"] = "Closed (Expired)"
                        pdata["exit_time"] = exit_dt
                        pdata["avg_exit_price"] = 0.0
                        pdata["gross_pnl"] = to_float(gross_pnl)
                        pdata["net_pnl"] = to_float(net_pnl)
                        holding_seconds = (to_utc(exit_dt) - to_utc(pdata["entry_time"])).total_seconds()
                        pdata["holding_days"] = max(1, round(holding_seconds / (24 * 3600)))

                    all_positions.append(pdata)
                    for lid in pdata["log_ids"]:
                        log_to_pos_map[lid].append(pdata["position_id"])

                    # Re-scan this segment to populate position_id and costs
                    running = 0.0
                    seg_pid = None
                    seg_buffer = []
                    for tr in seg_trades:
                        dq = _delta_qty(tr["action"], tr["quantity"])
                        if abs(dq) < 1e-12:
                            if seg_pid:
                                _attach_trade_to_pos(tr["log_id"], seg_pid)
                                _apply_costs(
                                    seg_pid,
                                    entry_comm_delta=float(tr.get("commission") or 0.0),
                                    entry_fee_delta=float(tr.get("fees") or 0.0),
                                )
                            continue

                        if abs(running) < 1e-12:
                            seg_pid = _insert_open_position(tr, dq)
                            seg_buffer = [tr]
                            _attach_trade_to_pos(tr["log_id"], seg_pid)
                            running = dq
                            _update_open_snapshot(seg_pid, running, abs(running))
                        else:
                            prev_running = running
                            seg_buffer.append(tr)
                            _attach_trade_to_pos(tr["log_id"], seg_pid)

                            comm = float(tr.get("commission") or 0.0)
                            fees = float(tr.get("fees") or 0.0)
                            if comm or fees:
                                same_direction = (prev_running * dq) > 0 or abs(prev_running) < 1e-12
                                if same_direction:
                                    _apply_costs(seg_pid, entry_comm_delta=comm, entry_fee_delta=fees)
                                else:
                                    _apply_costs(seg_pid, exit_comm_delta=comm, exit_fee_delta=fees)

                            running += dq
                            _update_open_snapshot(seg_pid, running, abs(running))

                            if abs(running) < 1e-12:
                                _close_segment(seg_pid, seg_buffer)
                                seg_pid = None
                                seg_buffer = []

            # 寫入 PositionLog（UPSERT）
            if all_positions:
                insert_cols = (
                    "position_id",
                    "ticker",
                    "status",
                    "strategy",
                    "entry_time",
                    "exit_time",
                    "holding_days",
                    "quantity",
                    "avg_entry_price",
                    "avg_exit_price",
                    "total_commission",
                    "total_fees",
                    "gross_pnl",
                    "net_pnl",
                    "last_update_time",
                    "position_direction",
                    "entry_commission",
                    "exit_commission",
                    "entry_fees",
                    "exit_fees",
                    "info_source",
                    "entry_score",
                    "exit_score",
                    "position_score",
                    "trade_score",
                    "max_position_size",
                    "expiration_date",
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
                    values.append(
                        (
                            p["position_id"],
                            p["ticker"],
                            p["status"],
                            p["strategy"],
                            p["entry_time"],
                            p["exit_time"],
                            p["holding_days"],
                            p["quantity"],
                            p["avg_entry_price"],
                            p.get("avg_exit_price"),
                            p["total_commission"],
                            p["total_fees"],
                            p.get("gross_pnl"),
                            p.get("net_pnl"),
                            now_ts,
                            p["position_direction"],
                            p["entry_commission"],
                            p["exit_commission"],
                            p["entry_fees"],
                            p["exit_fees"],
                            p.get("info_source"),
                            p.get("entry_score"),
                            p.get("exit_score"),
                            p.get("position_score"),
                            p.get("trade_score"),
                            p.get("max_position_size"),
                            p.get("expiration_date"),
                        )
                    )
                psycopg2.extras.execute_values(cur, insert_sql, values, page_size=1000)

            # 回寫 RawTradeLog.position_id
            if log_to_pos_map:
                update_pairs = [(pos_ids[0], log_id) for log_id, pos_ids in log_to_pos_map.items()]
                psycopg2.extras.execute_values(
                    cur,
                    'UPDATE "RawTradeLog" AS r '
                    "SET position_id = v.position_id "
                    "FROM (VALUES %s) AS v(position_id, log_id) "
                    "WHERE r.log_id = v.log_id;",
                    update_pairs,
                    page_size=1000,
                )

        conn.commit()
        print(f"倉位彙總完成，共更新 {len(all_positions)} 筆 PositionLog。")

    except Exception as e:
        conn.rollback()
        print("--- AN ERROR OCCURRED DURING POSITION REBUILD ---")
        traceback.print_exc()
        print("-------------------------------------------------")
        raise


# --- 其餘輔助函數（未變動） ---

def get_day_ohlc(cur, ticker, target_date):
    cur.execute(
        """
        SELECT DATE("timestamp") AS d, high::float AS high, low::float AS low
        FROM "MarketData_OHLCV"
        WHERE ticker=%s
          AND DATE("timestamp") BETWEEN %s::date - INTERVAL '3 day' AND %s::date + INTERVAL '3 day'
          AND high IS NOT NULL AND low IS NOT NULL
        ORDER BY ABS(DATE("timestamp") - %s::date) ASC, "timestamp" DESC
        LIMIT 1;
    """,
        (ticker, target_date, target_date, target_date),
    )
    r = cur.fetchone()
    if r and r["high"] is not None and r["low"] is not None and float(r["high"]) > float(r["low"]):
        return float(r["high"]), float(r["low"])
    return None, None


def _get_hlc_near(cur, ticker: str, target_date):
    cur.execute(
        """
        SELECT DATE("timestamp") AS d,
               high::float  AS high,
               low::float   AS low,
               "close"::float AS close
        FROM "MarketData_OHLCV"
        WHERE ticker=%s
          AND DATE("timestamp") BETWEEN %s::date - INTERVAL '3 day' AND %s::date + INTERVAL '3 day'
          AND high IS NOT NULL AND low IS NOT NULL AND "close" IS NOT NULL
        ORDER BY ABS(DATE("timestamp") - %s::date) ASC, "timestamp" DESC
        LIMIT 1;
    """,
        (ticker, target_date, target_date, target_date),
    )
    r = cur.fetchone()
    if r:
        return (float(r["high"]), float(r["low"]), float(r["close"]))
    return (None, None, None)


def _latest_close(cur, ticker: str):
    cur.execute(
        """
        SELECT "close"::float AS close
        FROM "MarketData_OHLCV"
        WHERE ticker=%s AND "close" IS NOT NULL
        ORDER BY "timestamp" DESC
        LIMIT 1;
    """,
        (ticker,),
    )
    r = cur.fetchone()
    return float(r["close"]) if r and r["close"] is not None else None


def _rel_pos(price, day_high, day_low):
    if price is None or day_high is None or day_low is None:
        return None
    rng = day_high - day_low
    if rng is None or rng <= 0:
        return None
    v = (float(price) - float(day_low)) / float(rng)
    return max(0.0, min(1.0, v))


def get_channel_width_on(cur, ticker, day, window_size=21):
    cur.execute(
        """
        SELECT upper, lower, mid, pct
        FROM "AssetChannelsDaily"
        WHERE ticker=%s AND method='elder_range' AND window_size=%s AND d=%s
        LIMIT 1;
    """,
        (ticker, window_size, day),
    )
    r = cur.fetchone()
    if r:
        if r.get("upper") is not None and r.get("lower") is not None:
            return float(r["upper"]) - float(r["lower"])
        if r.get("pct") is not None and r.get("mid") is not None:
            return 2.0 * float(r["pct"]) * float(r["mid"])

    cur.execute(
        """
        SELECT upper, lower, mid, pct
        FROM "AssetChannels"
        WHERE ticker=%s AND method='elder_range' AND window_size=%s
        LIMIT 1;
    """,
        (ticker, window_size),
    )
    r2 = cur.fetchone()
    if r2:
        if r2.get("upper") is not None and r2.get("lower") is not None:
            return float(r2["upper"]) - float(r2["lower"])
        if r2.get("pct") is not None and r2.get("mid") is not None:
            return 2.0 * float(r2["pct"]) * float(r2["mid"])
    return None


def recompute_metrics_for_positions(conn, window_size: int = 21):
    updated = 0
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            SELECT position_id, ticker, status, entry_time, exit_time,
                   avg_entry_price::float AS avg_entry_price,
                   avg_exit_price::float  AS avg_exit_price,
                   position_direction, max_position_size::float AS max_position_size,
                   COALESCE(entry_commission,0)::float AS entry_commission,
                   COALESCE(exit_commission,0)::float  AS exit_commission,
                   COALESCE(entry_fees,0)::float       AS entry_fees,
                   COALESCE(exit_fees,0)::float        AS exit_fees
            FROM "PositionLog"
            ORDER BY entry_time ASC;
        """
        )
        rows = cur.fetchall()
        if not rows:
            return {"updated": 0}

        upd_tuples = []
        for p in rows:
            tkr = p["ticker"]
            is_option = tkr.startswith(".")
            pid = p["position_id"]
            entry_dt = p["entry_time"]
            exit_dt = p["exit_time"]
            aep = p["avg_entry_price"]
            axp = p["avg_exit_price"]
            max_qty = p.get("max_position_size") or 0.0

            entry_h = entry_l = entry_c = None
            exit_h = exit_l = exit_c = None
            entry_rel = exit_rel = None
            ch_e = ch_x = ch_avg = None
            numer = denom = tscore = None
            uret = None
            grade = None
            max_invested = None
            entry_score = None
            exit_score = None

            if not is_option:
                dir_s = (p.get("position_direction") or "").lower()
                is_long = ("long" in dir_s) or ("buy" in dir_s)

                if entry_dt:
                    eh, el, ec = _get_hlc_near(cur, tkr, entry_dt.date())
                    entry_h, entry_l, entry_c = eh, el, ec
                    entry_rel = _rel_pos(aep, eh, el)
                    ch_e = get_channel_width_on(cur, tkr, entry_dt.date(), window_size=window_size)
                    
                    if eh is not None and el is not None and eh != el and aep is not None:
                        if is_long:
                            entry_score = (eh - float(aep)) / (eh - el) * 100.0
                        else:
                            entry_score = (float(aep) - el) / (eh - el) * 100.0

                if exit_dt:
                    xh, xl, xc = _get_hlc_near(cur, tkr, exit_dt.date())
                    exit_h, exit_l, exit_c = xh, xl, xc
                    exit_rel = _rel_pos(axp, xh, xl)
                    ch_x = get_channel_width_on(cur, tkr, exit_dt.date(), window_size=window_size)

                    if xh is not None and xl is not None and xh != xl and axp is not None:
                        if is_long:
                            exit_score = (float(axp) - xl) / (xh - xl) * 100.0
                        else:
                            exit_score = (xh - float(axp)) / (xh - xl) * 100.0

                if ch_e and ch_x:
                    ch_avg = (float(ch_e) + float(ch_x)) / 2.0
                elif ch_e:
                    ch_avg = float(ch_e)
                elif ch_x:
                    ch_avg = float(ch_x)

                if p["status"] == "Open":
                    last = _latest_close(cur, tkr)
                    if last is not None and aep is not None:
                        diff = float(last) - float(aep)
                        numer = diff if is_long else -diff
                        uret = numer
                    # Open positions do not get trade_score or grade
                    tscore = None
                    grade = None
                else:
                    if aep is not None and axp is not None:
                        diff = float(axp) - float(aep)
                        numer = diff if is_long else -diff
                        uret = numer
                    
                    denom = float(ch_avg) if ch_avg else None
                    if denom and abs(denom) > 1e-12 and numer is not None:
                        tscore = float(numer) / float(denom) * 100.0
                        if tscore > 30:
                            grade = "A"
                        elif tscore >= 20:
                            grade = "B"
                        elif tscore >= 10:
                            grade = "C"
                        else:
                            grade = "D"

                entry_costs = float(p.get("entry_commission", 0) or 0) + float(p.get("entry_fees", 0) or 0)
                exit_costs = (
                    float(p.get("exit_commission", 0) or 0) + float(p.get("exit_fees", 0) or 0)
                    if p["status"] != "Open"
                    else 0.0
                )
                if aep is not None and max_qty is not None:
                    max_invested = float(max_qty) * float(aep) + entry_costs + exit_costs

            upd_tuples.append(
                (
                    entry_h,
                    entry_l,
                    entry_c,
                    entry_rel,
                    exit_h,
                    exit_l,
                    exit_c,
                    exit_rel,
                    ch_avg,
                    uret,
                    numer,
                    denom,
                    (round(tscore, 2) if tscore is not None else None),
                    grade,
                    max_invested,
                    (round(entry_score, 2) if entry_score is not None else None),
                    (round(exit_score, 2) if exit_score is not None else None),
                    pid,
                )
            )

        psycopg2.extras.execute_batch(
            cur,
            """
            UPDATE "PositionLog"
            SET
              entry_day_high = %s,
              entry_day_low  = %s,
              entry_day_close= %s,
              entry_rel_pos  = %s,
              exit_day_high  = %s,
              exit_day_low   = %s,
              exit_day_close = %s,
              exit_rel_pos   = %s,
              channel_height_avg = %s,
              unrealized_return  = %s,
              trade_score_numer  = %s,
              trade_score_denom  = %s,
              trade_score        = %s,
              trade_grade        = %s,
              max_invested_with_costs = %s,
              entry_score        = %s,
              exit_score         = %s,
              last_update_time = CURRENT_TIMESTAMP
            WHERE position_id = %s;
        """,
            upd_tuples,
            page_size=500,
        )
        updated = len(upd_tuples)

    conn.commit()
    return {"updated": updated}
