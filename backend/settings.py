import json
import os
from typing import List, Dict

# Simple JSON-based settings for now. Can be migrated to DB later.
SETTINGS_FILE = "system_settings.json"

DEFAULT_SETTINGS = {
    "info_sources": [
        "System",
        "Manual",
        "News",
        "Twitter",
        "Reddit",
        "Analyst",
        "Other"
    ],
    "portfolios": ["Trading Portfolio", "Investment Portfolio", "Others"],
    "cash": {
        "total_cash": 0.0,
        "investing_cash": 0.0,
        "updated_at": None
    }
}

def load_settings() -> Dict:
    if not os.path.exists(SETTINGS_FILE):
        save_settings(DEFAULT_SETTINGS)
        return DEFAULT_SETTINGS
    
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return DEFAULT_SETTINGS

def save_settings(settings: Dict):
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)

def get_info_sources() -> List[str]:
    settings = load_settings()
    return settings.get("info_sources", [])

def set_info_sources(sources: List[str]):
    settings = load_settings()
    settings["info_sources"] = sources
    save_settings(settings)

def get_portfolios():
    settings = load_settings()
    return settings.get("portfolios", ["Trading Portfolio", "Investment Portfolio", "Others"])

def set_portfolios(portfolios):
    settings = load_settings()
    settings["portfolios"] = portfolios
    save_settings(settings)

import psycopg2
from backend.database import DB_CONNECT_STRING

def get_cash_settings():
    settings = load_settings()
    return settings.get("cash", {"total_cash": 0.0, "investing_cash": 0.0, "updated_at": None})

def set_cash_settings(cash_data):
    # 1. Save to JSON (existing logic)
    settings = load_settings()
    settings["cash"] = cash_data
    save_settings(settings)
    
    # 2. Log to DB (New)
    try:
        conn = psycopg2.connect(DB_CONNECT_STRING)
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO "CashBalanceLog" (total_cash, investing_cash, updated_at)
                VALUES (%s, %s, %s)
            """, (
                cash_data.get("total_cash", 0),
                cash_data.get("investing_cash", 0),
                cash_data.get("updated_at")
            ))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Failed to log cash balance to DB: {e}")
