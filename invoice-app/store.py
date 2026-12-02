"""設定・パスワード・履歴の保存

- 設定(URL・ID など): data/settings.json
- パスワード: Windows 資格情報マネージャー (keyring)  ※ファイルには保存しない
- 履歴: data/history.db (SQLite)
"""
import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path

import keyring

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
SETTINGS_FILE = DATA_DIR / "settings.json"
DB_FILE = DATA_DIR / "history.db"
KEYRING_SERVICE = "invoice-app"

# 請求書を取得するサービス。title は申請タイトルに入る名前
SERVICES = [
    {"id": "azure", "name": "Microsoft Azure", "title": "MicrosoftAzure",
     "url": "https://portal.azure.com/", "supported": True},
    {"id": "claude", "name": "Claude Code (Anthropic)", "title": "Claude Code利用",
     "url": "https://claude.ai/settings/billing", "supported": False},
    {"id": "chatgpt", "name": "ChatGPT (OpenAI)", "title": "ChatGPT　利用",
     "url": "https://chatgpt.com/", "supported": False},
    {"id": "backlog", "name": "Backlog (Nulab)", "title": "Backlog（NULAB）",
     "url": "https://apps.nulab.com/", "supported": False},
    {"id": "adobe", "name": "Adobe", "title": "Adobe　利用",
     "url": "https://account.adobe.com/orders/billing-history", "supported": False},
]
SERVICE_IDS = [s["id"] for s in SERVICES]

DEFAULT_SETTINGS = {
    "services": {
        s["id"]: {"enabled": s["supported"], "url": s["url"], "login_id": "",
                  "title": s["title"], "tenant": ""}
        for s in SERVICES
    },
    "btob": {
        "url": "https://www.infomart.co.jp/",
        "login_id": "",
        "title_format": "経費精算（第四システム部）{name}　{year}年{month}月",
    },
}

_lock = threading.Lock()


# ---------- 設定 ----------
def load_settings() -> dict:
    settings = json.loads(json.dumps(DEFAULT_SETTINGS))
    if SETTINGS_FILE.exists():
        saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        for sid, conf in saved.get("services", {}).items():
            settings["services"].setdefault(sid, {}).update(conf)
        settings["btob"].update(saved.get("btob", {}))
    return settings


def save_settings(settings: dict):
    DATA_DIR.mkdir(exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- パスワード ----------
def get_password(key: str) -> str | None:
    try:
        return keyring.get_password(KEYRING_SERVICE, key)
    except Exception:  # noqa: BLE001
        return None


def set_password(key: str, password: str):
    keyring.set_password(KEYRING_SERVICE, key, password)


def delete_password(key: str):
    try:
        keyring.delete_password(KEYRING_SERVICE, key)
    except Exception:  # noqa: BLE001
        pass


# ---------- 履歴 ----------
def _db():
    DATA_DIR.mkdir(exist_ok=True)
    con = sqlite3.connect(DB_FILE)
    con.row_factory = sqlite3.Row
    con.execute("""
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            month TEXT NOT NULL,
            service TEXT NOT NULL,
            fetch_status TEXT NOT NULL,
            invoice_id TEXT,
            amount REAL,
            currency TEXT,
            file TEXT,
            btob_status TEXT NOT NULL DEFAULT '未申請',
            message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
    return con


def _now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def add_history(month, service, fetch_status, invoice_id=None, amount=None,
                currency=None, file=None, message=None) -> int:
    with _lock, _db() as con:
        cur = con.execute(
            """INSERT INTO history (month, service, fetch_status, invoice_id, amount, currency,
                                    file, message, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (month, service, fetch_status, invoice_id, amount, currency, file, message,
             _now(), _now()))
        return cur.lastrowid


def update_history(row_id: int, **fields):
    if not fields:
        return
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock, _db() as con:
        con.execute(f"UPDATE history SET {cols} WHERE id = ?", (*fields.values(), row_id))


def list_history(month: str | None = None) -> list[dict]:
    with _db() as con:
        if month:
            rows = con.execute("SELECT * FROM history WHERE month = ? ORDER BY id DESC", (month,))
        else:
            rows = con.execute("SELECT * FROM history ORDER BY id DESC LIMIT 500")
        return [dict(r) for r in rows]


def get_history(row_id: int) -> dict | None:
    with _db() as con:
        r = con.execute("SELECT * FROM history WHERE id = ?", (row_id,)).fetchone()
        return dict(r) if r else None


def delete_history(row_id: int):
    with _lock, _db() as con:
        con.execute("DELETE FROM history WHERE id = ?", (row_id,))
