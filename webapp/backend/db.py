"""SQLite store for orders, policy, chat history, and refund approvals.

Seed source, on first startup when `orders` is empty:
1. `data/orders.json` + `data/policy.json` when both exist
2. otherwise `tests/my_conversations.json`

Sample orders from the conversation file are added when their ids are not already
in the store, so the desk prompts (BL-10001, BL-10002, BL-10003) resolve.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = Path(__file__).resolve().parent / "basket_lane.db"

_lock = threading.Lock()
_ready = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    customer_email TEXT NOT NULL,
    items TEXT NOT NULL,
    amount_paid REAL NOT NULL,
    status TEXT,
    delivered_date TEXT,
    eta TEXT,
    courier TEXT,
    note TEXT,
    record_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS policy (
    id INTEGER PRIMARY KEY,
    today TEXT NOT NULL,
    refund_days REAL NOT NULL,
    manager_limit REAL,
    store TEXT,
    currency TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    customer_email TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    tools_called TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS refund_approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    customer_email TEXT NOT NULL,
    amount REAL NOT NULL,
    reason TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
    refund_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
CREATE INDEX IF NOT EXISTS idx_orders_email ON orders(customer_email);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON refund_approvals(status, id);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def maybe_number(value):
    """Keep whole numbers as ints so amounts display cleanly."""
    if value is None:
        return None
    number = float(value)
    if abs(number - round(number)) < 1e-9:
        return int(round(number))
    return number


def amounts_close(left, right) -> bool:
    try:
        return abs(float(left) - float(right)) < 0.01
    except (TypeError, ValueError):
        return False


def project_root() -> Path:
    return ROOT


def load_seed() -> tuple[list[dict], dict, str]:
    conv_path = ROOT / "tests" / "my_conversations.json"
    orders_path = ROOT / "data" / "orders.json"
    policy_path = ROOT / "data" / "policy.json"
    conversation = None
    if conv_path.is_file():
        conversation = json.loads(conv_path.read_text(encoding="utf-8"))
    sample_orders = list((conversation or {}).get("orders") or [])

    if orders_path.is_file() and policy_path.is_file():
        orders = json.loads(orders_path.read_text(encoding="utf-8"))
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        if not isinstance(orders, list) or not isinstance(policy, dict):
            raise RuntimeError("data/orders.json must be a list and data/policy.json must be an object")
        source = "data/orders.json + data/policy.json"
        known = {str(order.get("order_id", "")).strip().upper() for order in orders}
        added = 0
        for sample in sample_orders:
            order_id = str(sample.get("order_id", "")).strip().upper()
            if order_id and order_id not in known:
                orders.append(sample)
                known.add(order_id)
                added += 1
        if added:
            source += f"; plus {added} sample orders from tests/my_conversations.json"
        return orders, policy, source

    if conversation is None:
        raise FileNotFoundError(
            "No seed data found. Add tests/my_conversations.json or data/orders.json and data/policy.json."
        )
    orders = conversation.get("orders") or []
    policy = conversation.get("policy") or {}
    if not isinstance(orders, list) or not isinstance(policy, dict):
        raise RuntimeError("tests/my_conversations.json must contain orders and policy")
    return orders, policy, "tests/my_conversations.json"


def normalize_order(raw: dict) -> dict:
    order = dict(raw)
    order["order_id"] = str(order.get("order_id", "")).strip().upper()
    order["customer_email"] = str(order.get("customer_email", "")).strip().lower()
    if order.get("note") is None:
        order["note"] = ""
    order.setdefault("items", [])
    order.setdefault("amount_paid", 0)
    order.setdefault("status", "")
    order.setdefault("delivered_date", None)
    order.setdefault("eta", None)
    order.setdefault("courier", None)
    order.setdefault("tracking", [])
    return order


def _insert_seed(conn: sqlite3.Connection, orders: list[dict], policy: dict, source: str) -> None:
    rows = []
    for raw in orders:
        order = normalize_order(raw)
        if not order["order_id"]:
            continue
        rows.append(
            (
                order["order_id"],
                order["customer_email"],
                json.dumps(order.get("items") or [], ensure_ascii=False),
                float(order.get("amount_paid") or 0),
                order.get("status"),
                order.get("delivered_date"),
                order.get("eta"),
                order.get("courier"),
                order.get("note") or "",
                json.dumps(order, ensure_ascii=False),
            )
        )
    conn.executemany(
        """
        INSERT INTO orders (
            order_id, customer_email, items, amount_paid, status,
            delivered_date, eta, courier, note, record_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.execute(
        """
        INSERT INTO policy (id, today, refund_days, manager_limit, store, currency)
        VALUES (1, ?, ?, ?, ?, ?)
        """,
        (
            str(policy.get("today") or ""),
            float(policy.get("refund_days") or 0),
            None if policy.get("manager_limit") is None else float(policy.get("manager_limit")),
            policy.get("store") or "Basket Lane",
            policy.get("currency") or "INR",
        ),
    )
    conn.execute(
        "INSERT INTO app_meta (key, value) VALUES ('seed_source', ?)",
        (source,),
    )


def init_db() -> None:
    global _ready
    if _ready:
        return
    with _lock:
        if _ready:
            return
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=15)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            if count == 0:
                orders, policy, source = load_seed()
                _insert_seed(conn, orders, policy, source)
            conn.commit()
        finally:
            conn.close()
        _ready = True


@contextmanager
def connect(write: bool = False) -> Iterator[sqlite3.Connection]:
    init_db()
    conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    try:
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write:
            conn.execute("COMMIT")
    except Exception:
        if write:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def _loads(value, default):
    if value in (None, ""):
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def order_from_row(row: sqlite3.Row) -> dict:
    order = dict(_loads(row["record_json"], {}))
    order["order_id"] = row["order_id"]
    order["customer_email"] = row["customer_email"]
    order["items"] = _loads(row["items"], [])
    order["amount_paid"] = maybe_number(row["amount_paid"])
    order["status"] = row["status"]
    order["delivered_date"] = row["delivered_date"]
    order["eta"] = row["eta"]
    order["courier"] = row["courier"]
    order["note"] = row["note"] or ""
    order.setdefault("tracking", [])
    return order


def policy_from_row(row: sqlite3.Row) -> dict:
    return {
        "store": row["store"] or "Basket Lane",
        "today": row["today"],
        "currency": row["currency"] or "INR",
        "refund_days": maybe_number(row["refund_days"]),
        "manager_limit": maybe_number(row["manager_limit"]),
    }


def seed_source(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'seed_source'").fetchone()
    return row["value"] if row else ""


def list_customers(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT customer_email FROM orders WHERE customer_email != '' ORDER BY customer_email"
    ).fetchall()
    return [row["customer_email"] for row in rows]


def list_orders(conn: sqlite3.Connection, customer_email: str | None = None) -> list[dict]:
    if customer_email:
        rows = conn.execute(
            "SELECT * FROM orders WHERE customer_email = ? ORDER BY order_id",
            (customer_email.strip().lower(),),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM orders ORDER BY order_id").fetchall()
    return [order_from_row(row) for row in rows]


def toolbox_orders(conn: sqlite3.Connection) -> list[dict]:
    return list_orders(conn)


def toolbox_policy(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT * FROM policy ORDER BY id LIMIT 1").fetchone()
    if row is None:
        raise RuntimeError("Store policy is missing from the database")
    return policy_from_row(row)


def message_from_row(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "customer_email": row["customer_email"],
        "role": row["role"],
        "content": row["content"],
        "tools_called": _loads(row["tools_called"], []),
        "created_at": row["created_at"],
    }


def list_messages(conn: sqlite3.Connection, session_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM messages WHERE session_id = ? ORDER BY id",
        (session_id,),
    ).fetchall()
    return [message_from_row(row) for row in rows]


def insert_message(
    conn: sqlite3.Connection,
    session_id: str,
    customer_email: str,
    role: str,
    content: str,
    tools_called: list,
) -> dict:
    created_at = utc_now()
    cursor = conn.execute(
        """
        INSERT INTO messages (session_id, customer_email, role, content, tools_called, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            session_id,
            customer_email,
            role,
            content,
            json.dumps(tools_called, ensure_ascii=False),
            created_at,
        ),
    )
    row = conn.execute("SELECT * FROM messages WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return message_from_row(row)


def approval_from_row(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "order_id": row["order_id"],
        "customer_email": row["customer_email"],
        "amount": maybe_number(row["amount"]),
        "reason": row["reason"] or "",
        "status": row["status"],
        "refund_id": row["refund_id"],
        "created_at": row["created_at"],
    }


def insert_approval(
    conn: sqlite3.Connection,
    session_id: str,
    order_id: str,
    customer_email: str,
    amount: float,
    reason: str,
) -> dict:
    created_at = utc_now()
    cursor = conn.execute(
        """
        INSERT INTO refund_approvals (
            session_id, order_id, customer_email, amount, reason, status, refund_id, created_at
        ) VALUES (?, ?, ?, ?, ?, 'pending', NULL, ?)
        """,
        (session_id, order_id, customer_email, float(amount), reason, created_at),
    )
    return get_approval(conn, int(cursor.lastrowid))


def get_approval(conn: sqlite3.Connection, approval_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM refund_approvals WHERE id = ?", (approval_id,)).fetchone()
    return approval_from_row(row) if row else None


def list_approvals(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """
        SELECT * FROM refund_approvals
        ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, id DESC
        """
    ).fetchall()
    return [approval_from_row(row) for row in rows]


def matching_approvals(conn: sqlite3.Connection, session_id: str, order_id: str, amount) -> list[dict]:
    rows = conn.execute(
        """
        SELECT * FROM refund_approvals
        WHERE session_id = ? AND order_id = ?
        ORDER BY id DESC
        """,
        (session_id, order_id),
    ).fetchall()
    return [approval_from_row(row) for row in rows if amounts_close(row["amount"], amount)]


def set_approval_status(
    conn: sqlite3.Connection,
    approval_id: int,
    status: str,
    refund_id: str | None = None,
) -> dict | None:
    if refund_id is None:
        conn.execute(
            "UPDATE refund_approvals SET status = ? WHERE id = ?",
            (status, approval_id),
        )
    else:
        conn.execute(
            "UPDATE refund_approvals SET status = ?, refund_id = ? WHERE id = ?",
            (status, refund_id, approval_id),
        )
    return get_approval(conn, approval_id)
