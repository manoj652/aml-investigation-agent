"""Stream intake: feed transactions through the rule engine one at a time, store them, and open one case per
account with alerts. `EventSource` is the seam for a real stream (Kafka consumer, CDC feed); the demo reads JSONL."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Protocol

from .audit import AuditLog
from .rules import RuleEngine, Tx
from .store import Store


class EventSource(Protocol):
    def __iter__(self) -> Iterator[dict]: ...


class JsonlSource:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def __iter__(self) -> Iterator[dict]:
        with self.path.open(encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    yield json.loads(line)


def ingest(store: Store, run_id: str, events: Iterable[dict], internal: set[str], audit: AuditLog) -> dict:
    engine = RuleEngine(internal)
    # warm the engine's windows with history already stored, so a new batch is judged in context
    for r in store.db.execute("SELECT * FROM tx ORDER BY ts"):
        engine.on_event(
            Tx(
                r["id"],
                datetime.fromisoformat(r["ts"]),
                r["src"],
                r["dst"],
                r["amount_minor"],
                r["channel"],
                r["country"],
                r["memo"],
            )
        )
    engine.quiet.clear()  # alerts already raised on history belong to earlier runs
    by_account: dict[str, list[dict]] = {}
    stats = {"events": 0, "new": 0, "alerts": 0, "cases": 0}
    for ev in events:
        stats["events"] += 1
        tx = Tx.from_dict(ev)
        if not store.add_tx(tx):
            continue
        stats["new"] += 1
        for al in engine.on_event(tx):
            stats["alerts"] += 1
            by_account.setdefault(al.account, []).append(al.to_dict())
            audit.write("alert", run_id, rule=al.rule, account=al.account, txns=al.txns)
    for acct, alerts in by_account.items():
        cust = store.customer_for(acct)
        cid = store.open_case(run_id, acct, cust["id"] if cust else "", alerts[0]["ts"], alerts)
        stats["cases"] += 1
        audit.write("case_opened", run_id, case=cid, account=acct, rules=[a["rule"] for a in alerts])
    return stats
