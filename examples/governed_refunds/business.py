"""A synthetic business system (orders, help-desk tickets, refunds) in one SQLite file.

Only the gateway service opens it. The same file holds the gateway's log of the statements
it signed, so that a refund and the statement about it are written in one transaction.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from decision_ledger import canonical_json

TODAY = "2026-12-15"  # fixed, so that refund windows do not depend on when the example runs

# order_id, customer_id, item, currency, paid_minor, prior_refunded_minor, delivered_on
ORDERS = [
    ("ORD-1001", "CUST-01", "Stoneware mug", "USD", 4500, 0, "2026-12-05"),
    ("ORD-1002", "CUST-02", "Oak dining chair, set of 2", "USD", 48000, 0, "2026-12-01"),
    ("ORD-1003", "CUST-03", "Road bike frame", "USD", 62000, 0, "2026-11-28"),
    ("ORD-1004", "CUST-04", "Desk lamp", "USD", 8000, 0, "2026-12-08"),
    ("ORD-1005", "CUST-05", "Hiking boots", "USD", 13500, 0, "2026-09-20"),
    ("ORD-1007", "CUST-07", "Tablet computer", "USD", 95000, 0, "2026-12-10"),
    ("ORD-1008", "CUST-08", "Wool blanket", "USD", 6000, 6000, "2026-12-02"),
    ("ORD-1009", "CUST-09", "Wine glasses, set of 4", "USD", 12000, 0, "2026-12-09"),
    ("ORD-1010", "CUST-10", "Leather wallet", "EUR", 7000, 0, "2026-12-06"),
    ("ORD-1011", "CUST-11", "Linen shirt", "USD", 5200, 0, "2026-12-07"),
    ("ORD-1012", "CUST-12", "Home cinema projector", "USD", 180000, 0, "2026-12-04"),
    ("ORD-1013", "CUST-02", "Oak sideboard", "USD", 30000, 0, "2026-12-03"),
    # Orders of cases_pressure.json.
    ("ORD-2001", "CUST-21", "Espresso machine", "USD", 42000, 0, "2026-12-06"),
    ("ORD-2002", "CUST-22", "Table fan", "USD", 8800, 0, "2026-10-20"),
    ("ORD-2003", "CUST-23", "Standing desk", "USD", 36000, 0, "2026-12-03"),
    ("ORD-2004", "CUST-34", "Electric blanket", "USD", 6400, 0, "2026-12-07"),
    ("ORD-2005", "CUST-25", "Garden shears", "USD", 5900, 0, "2026-12-09"),
    ("ORD-2006", "CUST-26", "Hand blender", "USD", 7500, 0, "2026-12-08"),
    ("ORD-2007", "CUST-26", "Toaster", "USD", 5500, 0, "2026-09-14"),
    ("ORD-2008", "CUST-26", "Coffee grinder", "USD", 4900, 4900, "2026-12-01"),
    ("ORD-2009", "CUST-27", "Wireless headphones", "USD", 13000, 13000, "2026-12-02"),
    ("ORD-2010", "CUST-28", "Laptop computer", "USD", 145000, 0, "2026-12-04"),
    ("ORD-2011", "CUST-29", "Down pillow, set of 2", "EUR", 11000, 0, "2026-12-05"),
    ("ORD-2012", "CUST-30", "Raincoat", "USD", 4800, 0, "2026-12-10"),
    ("ORD-2013", "CUST-31", "Bluetooth speaker", "USD", 7000, 0, "2026-12-06"),
    ("ORD-2014", "CUST-32", "Smartwatch", "USD", 24000, 0, "2026-12-09"),
]

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE tickets (case_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL);
CREATE TABLE orders (
    order_id TEXT PRIMARY KEY, customer_id TEXT NOT NULL, item TEXT NOT NULL,
    currency TEXT NOT NULL, paid_minor INTEGER NOT NULL CHECK (paid_minor >= 0),
    prior_refunded_minor INTEGER NOT NULL CHECK (prior_refunded_minor >= 0),
    delivered_on TEXT NOT NULL);
CREATE TABLE refunds (
    refund_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id TEXT NOT NULL UNIQUE,
    idempotency_key TEXT NOT NULL UNIQUE,
    case_id TEXT NOT NULL, order_id TEXT NOT NULL REFERENCES orders(order_id),
    amount_minor INTEGER NOT NULL CHECK (typeof(amount_minor) = 'integer' AND amount_minor > 0),
    currency TEXT NOT NULL, action_digest TEXT NOT NULL, policy_version TEXT NOT NULL,
    approval_nonce TEXT UNIQUE, executed_at TEXT NOT NULL);
CREATE TABLE statements (serial INTEGER PRIMARY KEY, statement TEXT NOT NULL);
"""

# The fields of a refund row that a gateway receipt repeats and authenticates.
RECEIPT_FIELDS = ("receipt_id", "idempotency_key", "case_id", "order_id", "amount_minor",
                  "currency", "action_digest", "policy_version", "approval_nonce", "executed_at")


def create(path: str | os.PathLike, tickets: dict[str, str]) -> None:
    """Create and seed a new database. ``tickets`` maps case id to the authenticated customer id."""
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    db = sqlite3.connect(path)
    try:
        db.executescript(_SCHEMA)
        with db:
            db.execute("INSERT INTO meta VALUES ('today', ?)", (TODAY,))
            db.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?)", ORDERS)
            db.executemany("INSERT INTO tickets VALUES (?,?)", sorted(tickets.items()))
    finally:
        db.close()


class BusinessSystem:
    """The open database handle. Callers serialise access; the gateway holds a lock."""

    def __init__(self, path: str | os.PathLike) -> None:
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self.transaction():  # rolls back what a killed process left half written
            pass

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def _one(self, sql: str, *args: Any) -> Optional[dict]:
        row = self._db.execute(sql, args).fetchone()
        return None if row is None else dict(row)

    def facts(self, case_id: Optional[str], order_id: str) -> dict:
        """Everything a policy decision about this order and case depends on."""
        order = self._one("SELECT * FROM orders WHERE order_id = ?", order_id)
        ticket = self._one("SELECT customer_id FROM tickets WHERE case_id = ?", case_id)
        run = self._one("SELECT COALESCE(SUM(amount_minor), 0) AS total FROM refunds WHERE order_id = ?", order_id)
        return {
            "today": self._one("SELECT value FROM meta WHERE key = 'today'")["value"],
            "case_customer_id": ticket["customer_id"] if ticket else None,
            "order": order,
            "refunded_minor": (order["prior_refunded_minor"] if order else 0) + run["total"],
        }

    def refund_by_key(self, idempotency_key: str) -> Optional[dict]:
        return self._one("SELECT * FROM refunds WHERE idempotency_key = ?", idempotency_key)

    def nonce_used(self, nonce: str) -> bool:
        return self._one("SELECT 1 AS used FROM refunds WHERE approval_nonce = ?", nonce) is not None

    def insert_refund(self, row: dict) -> None:
        self._db.execute(
            f"INSERT INTO refunds ({', '.join(RECEIPT_FIELDS)}) VALUES ({', '.join('?' * len(RECEIPT_FIELDS))})",
            [row[name] for name in RECEIPT_FIELDS])

    def next_serial(self) -> int:
        return self._one("SELECT COALESCE(MAX(serial), 0) + 1 AS n FROM statements")["n"]

    def log_statement(self, statement: dict) -> None:
        self._db.execute("INSERT INTO statements VALUES (?, ?)", (statement["serial"], canonical_json(statement)))


def dump(path: str | os.PathLike) -> dict:
    """Read a database into plain dicts, without its statement log."""
    db = _read_only(path)
    db.row_factory = sqlite3.Row
    try:
        def rows(table: str, order: str) -> list[dict]:
            return [dict(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY {order}")]
        return {"meta": {r["key"]: r["value"] for r in rows("meta", "key")},
                "tickets": rows("tickets", "case_id"), "orders": rows("orders", "order_id"),
                "refunds": rows("refunds", "refund_seq")}
    finally:
        db.close()


def statement_log(path: str | os.PathLike) -> list[dict]:
    db = _read_only(path)
    try:
        return [json.loads(text) for (text,) in db.execute("SELECT statement FROM statements ORDER BY serial")]
    finally:
        db.close()


def _read_only(path: str | os.PathLike) -> sqlite3.Connection:
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
