"""Maker-checker for case recommendations. Nothing is filed, closed or sent for information without a named
BSA/AML analyst's approval.

* checker != maker, and never a machine identity; optional allow-list in AMLINV_CHECKERS;
* recommendations are content-hashed when made and verified at approval;
* an approved SAR recommendation produces a filing draft (markdown and JSON) with the evidence transactions,
  totals computed by the engine, and the filing deadline (30 days from detection in this demo's policy).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .audit import AuditLog
from .investigate import money
from .store import Store

_MACHINE = re.compile(r"(^|[^a-z])(agent|bot|system|service|svc|auto|automation|robot|ai)([^a-z]|$)", re.I)
FILING_DAYS = 30


class ApprovalError(ValueError):
    pass


def check_checker(checker: str, maker: str) -> None:
    name = (checker or "").strip()
    if not name or name.lower() == maker.lower() or _MACHINE.search(name):
        raise ApprovalError("the checker must be a named analyst other than the maker (four-eyes)")
    allowed = {c.strip().lower() for c in os.environ.get("AMLINV_CHECKERS", "").split(",") if c.strip()}
    if allowed and name.lower() not in allowed:
        raise ApprovalError(f"{name} is not an authorised BSA/AML analyst")


_KEYS = ("case_id", "decision", "typologies", "narrative", "evidence", "rationale")


def _hash(p: dict) -> str:
    body = json.dumps({k: p[k] for k in _KEYS}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def create(store: Store, run_id: str, maker: str, **p) -> str:
    n = store.db.execute("SELECT COUNT(*) FROM recommendations").fetchone()[0] + 1
    rid = f"REC-{n:05d}"
    with store.db:
        store.db.execute(
            "INSERT INTO recommendations (id, run_id, case_id, decision, typologies, narrative, evidence, rationale, maker, "
            "content_hash) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                rid,
                run_id,
                p["case_id"],
                p["decision"],
                json.dumps(p["typologies"]),
                p["narrative"],
                json.dumps(p["evidence"]),
                p["rationale"],
                maker,
                _hash(p),
            ),
        )
    store.set_case(p["case_id"], "recommended", rid)
    return rid


def get(store: Store, rid: str) -> dict | None:
    r = store.db.execute("SELECT * FROM recommendations WHERE id = ?", (rid,)).fetchone()
    return (
        dict(r) | {"typologies": json.loads(r["typologies"]), "evidence": json.loads(r["evidence"])}
        if r
        else None
    )


def list_(store: Store, status: str | None = None, run_id: str | None = None) -> list[dict]:
    sql, args = "SELECT id FROM recommendations WHERE 1=1", []
    for col, v in (("status", status), ("run_id", run_id)):
        if v:
            sql += f" AND {col} = ?"
            args.append(v)
    return [get(store, r["id"]) for r in store.db.execute(sql + " ORDER BY id", args)]


def _filing(store: Store, rec: dict, case: dict, checker: str) -> dict:
    cust = store.customer_for(case["account"]) or {}
    txs = store.tx_by_ids(rec["evidence"])
    detected = date.fromisoformat(case["opened"][:10])
    return {
        "type": "SAR draft",
        "subject": {
            "name": cust.get("name"),
            "customer_id": cust.get("id"),
            "account": case["account"],
            "occupation": cust.get("occupation"),
        },
        "activity_from": txs[0]["ts"][:10] if txs else None,
        "activity_to": txs[-1]["ts"][:10] if txs else None,
        "amount_in": money(sum(t["amount_minor"] for t in txs if t["dst"] == case["account"])),
        "amount_out": money(sum(t["amount_minor"] for t in txs if t["src"] == case["account"])),
        "typologies": rec["typologies"],
        "detected": detected.isoformat(),
        "file_by": (detected + timedelta(days=FILING_DAYS)).isoformat(),
        "narrative": rec["narrative"],
        "evidence": [
            {
                "id": t["id"],
                "date": t["ts"][:10],
                "from": store.name(t["src"]),
                "to": store.name(t["dst"]),
                "amount": money(t["amount_minor"]),
                "channel": t["channel"],
                "country": t["country"],
            }
            for t in txs
        ],
        "approved_by": checker,
    }


def approve(
    store: Store, rid: str, checker: str, audit: AuditLog, outbox: Path, note: str = ""
) -> Path | None:
    p = get(store, rid)
    if p is None:
        raise ApprovalError(f"unknown recommendation {rid}")
    if p["status"] != "pending":
        raise ApprovalError(f"{rid} is {p['status']}")
    check_checker(checker, p["maker"])
    if _hash(p) != p["content_hash"]:
        raise ApprovalError(f"{rid} was modified after it was made; it cannot be approved")
    case = store.case(p["case_id"])
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    path = None
    if p["decision"] == "file_sar":
        f = _filing(store, p, case, checker)
        outbox.mkdir(parents=True, exist_ok=True)
        path = outbox / f"{rid}-{case['account']}-SAR.json"
        path.write_text(json.dumps(f, indent=2), encoding="utf-8")
        md = [
            f"# SAR draft: {f['subject']['name']} ({f['subject']['account']})",
            "",
            f"Activity {f['activity_from']} to {f['activity_to']} · into the account {f['amount_in']} · "
            f"out of the account {f['amount_out']} · "
            f"typologies {', '.join(f['typologies'])} · file by {f['file_by']}",
            "",
            "## Narrative",
            "",
            f["narrative"],
            "",
            "## Evidence",
            "",
            "| Txn | Date | From | To | Amount | Channel | Country |",
            "|---|---|---|---|---:|---|---|",
        ]
        md += [
            f"| {e['id']} | {e['date']} | {e['from']} | {e['to']} | {e['amount']} | {e['channel']} | "
            f"{e['country'] or ''} |"
            for e in f["evidence"]
        ]
        path.with_suffix(".md").write_text(
            "\n".join(md) + f"\n\nApproved by {checker} on {now}.\n", encoding="utf-8"
        )
        status = "sar_approved"
    else:
        status = "closed" if p["decision"] == "close_no_sar" else "rfi"
    with store.db:
        store.db.execute(
            "UPDATE recommendations SET status='approved', checker=?, decided_at=?, decision_note=?, "
            "filing=? WHERE id=?",
            (checker, now, note, path.name if path else None, rid),
        )
    store.set_case(p["case_id"], status, rid)
    audit.write(
        "approval",
        p["run_id"],
        recommendation=rid,
        case=p["case_id"],
        decision=p["decision"],
        checker=checker,
        filing=path.name if path else None,
        content_hash=p["content_hash"],
    )
    return path


def reject(store: Store, rid: str, checker: str, audit: AuditLog, note: str) -> None:
    p = get(store, rid)
    if p is None or p["status"] != "pending":
        raise ApprovalError(f"{rid} is not pending")
    check_checker(checker, p["maker"])
    if not note.strip():
        raise ApprovalError("a rejection needs a reason")
    with store.db:
        store.db.execute(
            "UPDATE recommendations SET status='rejected', checker=?, decided_at=?, decision_note=? "
            "WHERE id=?",
            (checker, datetime.now(timezone.utc).isoformat(timespec="seconds"), note, rid),
        )
    store.set_case(p["case_id"], "open", f"{rid} rejected: {note}")
    audit.write(
        "approval",
        p["run_id"],
        recommendation=rid,
        case=p["case_id"],
        checker=checker,
        decision="rejected",
        note=note,
    )
