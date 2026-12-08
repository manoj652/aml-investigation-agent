"""SQLite store: transactions, customers, counterparty names, cases (alerts grouped by account), recommendations."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tx (id TEXT PRIMARY KEY, ts TEXT, src TEXT, dst TEXT, amount_minor INTEGER, channel TEXT,
  country TEXT, memo TEXT);
CREATE INDEX IF NOT EXISTS tx_src ON tx(src, ts);
CREATE INDEX IF NOT EXISTS tx_dst ON tx(dst, ts);
CREATE TABLE IF NOT EXISTS customers (id TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS names (account TEXT PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS cases (id TEXT PRIMARY KEY, run_id TEXT, account TEXT, customer_id TEXT, opened TEXT,
  alerts TEXT, status TEXT NOT NULL DEFAULT 'open', note TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS recommendations (
  id TEXT PRIMARY KEY, run_id TEXT, case_id TEXT, decision TEXT, typologies TEXT, narrative TEXT, evidence TEXT,
  rationale TEXT, maker TEXT, content_hash TEXT, status TEXT NOT NULL DEFAULT 'pending', checker TEXT,
  decided_at TEXT, decision_note TEXT, filing TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_rec ON recommendations(case_id) WHERE status IN ('pending','approved');
"""


class Store:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def load_reference(self, customers: list[dict], names: dict[str, str]) -> None:
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO customers VALUES (?,?)", [(c["id"], json.dumps(c)) for c in customers]
            )
            self.db.executemany("INSERT OR REPLACE INTO names VALUES (?,?)", list(names.items()))
            for c in customers:
                for a in c["accounts"]:
                    self.db.execute("INSERT OR REPLACE INTO names VALUES (?,?)", (a, c["name"]))

    def add_tx(self, t) -> bool:
        with self.db:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO tx VALUES (?,?,?,?,?,?,?,?)",
                (t.id, t.ts.isoformat(), t.src, t.dst, t.amount_minor, t.channel, t.country, t.memo),
            )
        return cur.rowcount == 1

    def txs(self, account: str, since: str, until: str) -> list[dict]:
        return [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM tx WHERE (src = ? OR dst = ?) AND ts >= ? AND ts < ? ORDER BY ts",
                (account, account, since, until),
            )
        ]

    def tx_by_ids(self, ids: list[str]) -> list[dict]:
        q = ",".join("?" * len(ids))
        return (
            [dict(r) for r in self.db.execute(f"SELECT * FROM tx WHERE id IN ({q}) ORDER BY ts", ids)]
            if ids
            else []
        )

    def edges_from(self, accounts: set[str], since: str, until: str) -> list[dict]:
        if not accounts:
            return []
        q = ",".join("?" * len(accounts))
        return [
            dict(r)
            for r in self.db.execute(
                f"SELECT * FROM tx WHERE (src IN ({q}) OR dst IN ({q})) AND ts >= ? AND ts < ? ORDER BY ts",
                [*accounts, *accounts, since, until],
            )
        ]

    def name(self, account: str) -> str:
        r = self.db.execute("SELECT name FROM names WHERE account = ?", (account,)).fetchone()
        return r["name"] if r else account

    def customer_for(self, account: str) -> dict | None:
        for r in self.db.execute("SELECT data FROM customers"):
            c = json.loads(r["data"])
            if account in c["accounts"]:
                return c
        return None

    # cases
    def open_case(self, run_id: str, account: str, customer_id: str, opened: str, alerts: list[dict]) -> str:
        n = self.db.execute("SELECT COUNT(*) FROM cases").fetchone()[0] + 1
        cid = f"CASE-{n:05d}"
        with self.db:
            self.db.execute(
                "INSERT INTO cases (id, run_id, account, customer_id, opened, alerts) VALUES (?,?,?,?,?,?)",
                (cid, run_id, account, customer_id, opened, json.dumps(alerts)),
            )
        return cid

    def case(self, cid: str) -> dict | None:
        r = self.db.execute("SELECT * FROM cases WHERE id = ?", (cid,)).fetchone()
        return dict(r) | {"alerts": json.loads(r["alerts"])} if r else None

    def cases(self, run_id: str | None = None, status: str | None = None) -> list[dict]:
        sql, args = "SELECT id FROM cases WHERE 1=1", []
        for col, v in (("run_id", run_id), ("status", status)):
            if v:
                sql += f" AND {col} = ?"
                args.append(v)
        return [self.case(r["id"]) for r in self.db.execute(sql + " ORDER BY id", args)]

    def set_case(self, cid: str, status: str, note: str = "") -> None:
        with self.db:
            self.db.execute("UPDATE cases SET status = ?, note = ? WHERE id = ?", (status, note, cid))
