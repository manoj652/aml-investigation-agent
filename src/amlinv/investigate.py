"""Deterministic investigation: account activity against the KYC profile, the transaction graph around a subject,
and the set of figures a narrative may quote."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from .rules import RULES
from .store import Store


def money(minor: int) -> str:
    return f"${minor // 100:,}.{minor % 100:02d}"


def _window(as_of: date, days: int) -> tuple[str, str]:
    return (as_of - timedelta(days=days)).isoformat(), (as_of + timedelta(days=1)).isoformat()


def activity(store: Store, account: str, as_of: date, days: int = 90) -> dict:
    since, until = _window(as_of, days)
    txs = store.txs(account, since, until)
    cust = store.customer_for(account) or {}
    expected = int(float(cust.get("expected_monthly", "0")) * 100)
    inflow = [t for t in txs if t["dst"] == account]
    outflow = [t for t in txs if t["src"] == account]
    last30 = (as_of - timedelta(days=30)).isoformat()
    in30 = sum(t["amount_minor"] for t in inflow if t["ts"] >= last30)
    out30 = sum(t["amount_minor"] for t in outflow if t["ts"] >= last30)
    by_cp: dict[str, dict] = defaultdict(
        lambda: {"in_minor": 0, "out_minor": 0, "count": 0, "countries": set()}
    )
    by_channel: dict[str, int] = defaultdict(int)
    for t in txs:
        cp = t["src"] if t["dst"] == account else t["dst"]
        d = by_cp[cp]
        d["in_minor" if t["dst"] == account else "out_minor"] += t["amount_minor"]
        d["count"] += 1
        if t["country"]:
            d["countries"].add(t["country"])
        by_channel[t["channel"]] += t["amount_minor"]
    top = sorted(by_cp.items(), key=lambda kv: -(kv[1]["in_minor"] + kv[1]["out_minor"]))[:12]
    return {
        "account": account,
        "window": {"from": since, "to": as_of.isoformat(), "days": days},
        "transactions": len(txs),
        "inflow_minor": sum(t["amount_minor"] for t in inflow),
        "outflow_minor": sum(t["amount_minor"] for t in outflow),
        "last_30d_inflow_minor": in30,
        "last_30d_outflow_minor": out30,
        "expected_monthly_minor": expected,
        "ratio_to_expected": round(max(in30, out30) / expected, 2) if expected else None,
        "by_channel_minor": dict(by_channel),
        "counterparties": [
            {
                "account": cp,
                "name": store.name(cp),
                "in_minor": d["in_minor"],
                "out_minor": d["out_minor"],
                "count": d["count"],
                "countries": sorted(d["countries"]),
            }
            for cp, d in top
        ],
    }


def graph(store: Store, account: str, as_of: date, days: int = 30, hops: int = 2) -> dict:
    since, until = _window(as_of, days)
    frontier, seen = {account}, {account}
    edges: dict[tuple[str, str], dict] = {}
    for _ in range(hops):
        nxt: set[str] = set()
        for t in store.edges_from(frontier, since, until):
            k = (t["src"], t["dst"])
            e = edges.setdefault(
                k,
                {
                    "from": t["src"],
                    "to": t["dst"],
                    "total_minor": 0,
                    "count": 0,
                    "first": t["ts"],
                    "last": t["ts"],
                    "countries": set(),
                },
            )
            e["total_minor"] += t["amount_minor"]
            e["count"] += 1
            e["last"] = max(e["last"], t["ts"])
            if t["country"]:
                e["countries"].add(t["country"])
            for n in (t["src"], t["dst"]):
                if n not in seen:
                    nxt.add(n)
        seen |= nxt
        frontier = nxt
    nodes = sorted(seen)
    return {
        "subject": account,
        "window_days": days,
        "nodes": [{"account": n, "name": store.name(n), "internal": not n.startswith("EXT-")} for n in nodes],
        "edges": [
            e | {"countries": sorted(e["countries"])}
            for e in sorted(edges.values(), key=lambda e: e["first"])
        ],
    }


def figures(store: Store, case: dict, as_of: date) -> set[str]:
    """Every dollar amount a narrative may quote for this case: alert facts, account activity, counterparty totals,
    graph edges, and the amounts of the transactions in scope."""
    out: set[int] = set()
    acc = case["account"]
    for d in (30, 90, 180):
        a = activity(store, acc, as_of, d)
        out |= {v for k, v in a.items() if k.endswith("_minor") and isinstance(v, int)}
        out |= set(a["by_channel_minor"].values())
        for c in a["counterparties"]:
            out |= {c["in_minor"], c["out_minor"]}
    for e in graph(store, acc, as_of, 90, 2)["edges"]:
        out.add(e["total_minor"])
    for al in case["alerts"]:
        out |= {v for k, v in al["facts"].items() if k.endswith("_minor")}
    for t in scope(store, case, as_of):
        out.add(t["amount_minor"])
    return {money(v) for v in out} | {money(v)[:-3] for v in out if v % 100 == 0}


def scope(store: Store, case: dict, as_of: date) -> list[dict]:
    """Transactions an investigator may cite: the subject's last 180 days plus every transaction in its alerts."""
    since, until = _window(as_of, 180)
    own = store.txs(case["account"], since, until)
    ids = {t["id"] for t in own}
    extra = [i for al in case["alerts"] for i in al["txns"] if i not in ids]
    return own + store.tx_by_ids(extra)


def describe_alert(al: dict) -> dict:
    typ, mandatory = RULES[al["rule"]]
    facts = {
        k: (
            money(v)
            if k.endswith("_minor")
            else " -> ".join(v)
            if k == "path"
            else ", ".join(v)
            if isinstance(v, list)
            else v
        )
        for k, v in al["facts"].items()
    }
    return {
        "rule": al["rule"],
        "typology": typ,
        "mandatory": mandatory,
        "detected": al["ts"],
        "facts": facts,
        "txns": al["txns"],
    }
