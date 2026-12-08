"""Streaming AML detection rules.

`RuleEngine.on_event(tx)` takes one transaction at a time (in time order, as from a Kafka topic or a JSONL file)
and returns any alerts it completes. State is a set of per-account sliding windows plus a short-lived edge list
for cycle detection, so the engine runs in bounded memory over an unbounded stream.

| Rule | Typology | Fires when |
|---|---|---|
| R1 | structuring | 3+ cash deposits of $8,000-$9,999.99 into one account within 10 days |
| R2 | rapid movement | an account sends out 80%+ of $25,000+ received in the previous 48 hours |
| R3 | funnel account | 5+ distinct senders pay one account $20,000+ in 7 days |
| R4 | high-risk jurisdiction | $10,000+ of wires to or from high-risk countries in 30 days |
| R5 | round-tripping | money returns to its originator through 2-4 hops within 14 days |
| R6 | dormant reactivation | $50,000+ moves through an account idle for 180+ days |
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

HIGH_RISK = {"IR", "KP", "MM", "SY", "YE", "AF", "VE"}  # illustrative list for the demo
RULES = {
    "R1": ("structuring", True),
    "R2": ("rapid_movement", False),
    "R3": ("funnel_account", False),
    "R4": ("high_risk_jurisdiction", False),
    "R5": ("round_tripping", True),
    "R6": ("unexplained_dormant_activity", False),
}  # rule -> (typology, mandatory: a case with this alert cannot be closed without a SAR or escalation


@dataclass
class Tx:
    id: str
    ts: datetime
    src: str
    dst: str
    amount_minor: int
    channel: str  # cash_deposit | cash_withdrawal | wire | ach | card | internal
    country: str | None = None  # counterparty country for wires
    memo: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> Tx:
        amt = d["amount"].replace(",", "")
        whole, _, frac = amt.partition(".")
        return cls(
            d["id"],
            datetime.fromisoformat(d["ts"]),
            d["from"],
            d["to"],
            int(whole) * 100 + int((frac + "00")[:2]),
            d["channel"],
            d.get("country"),
            d.get("memo", ""),
        )


@dataclass
class Alert:
    rule: str
    account: str
    ts: datetime
    txns: list[str]
    facts: dict = field(default_factory=dict)

    @property
    def typology(self) -> str:
        return RULES[self.rule][0]

    def to_dict(self) -> dict:
        return asdict(self) | {"ts": self.ts.isoformat(), "typology": self.typology}


class RuleEngine:
    def __init__(self, internal: set[str]):
        self.internal = internal  # our customers' accounts; alerts are raised only on these
        self.cash: dict[str, deque[Tx]] = defaultdict(deque)
        self.inflow: dict[str, deque[Tx]] = defaultdict(deque)
        self.outflow: dict[str, deque[Tx]] = defaultdict(deque)
        self.hr: dict[str, deque[Tx]] = defaultdict(deque)
        self.last_seen: dict[str, datetime] = {}
        self.edges: deque[Tx] = deque()
        self.quiet: dict[tuple, datetime] = {}

    @staticmethod
    def _trim(q: deque[Tx], now: datetime, window: timedelta) -> None:
        while q and now - q[0].ts > window:
            q.popleft()

    COOLDOWN = {
        "R1": timedelta(days=10),
        "R2": timedelta(hours=48),
        "R3": timedelta(days=7),
        "R4": timedelta(days=30),
    }

    def _fire(
        self, out: list[Alert], rule: str, acct: str, now: datetime, txns: list[Tx], key: str, **facts
    ) -> None:
        """One alert per pattern: windowed rules are quiet for one window after firing; R5/R6 dedupe on their key."""
        k = (rule, acct, key if rule not in self.COOLDOWN else "")
        until = self.quiet.get(k)
        if (rule in self.COOLDOWN and until and now < until) or (
            rule not in self.COOLDOWN and k in self.quiet
        ):
            return
        self.quiet[k] = now + self.COOLDOWN.get(rule, timedelta(0))
        out.append(Alert(rule, acct, now, [t.id for t in txns], facts))

    def on_event(self, tx: Tx) -> list[Alert]:
        out: list[Alert] = []
        now = tx.ts
        for acct in (tx.src, tx.dst):
            if acct in self.internal:
                prev = self.last_seen.get(acct)
                if prev and now - prev >= timedelta(days=180) and tx.amount_minor >= 5_000_000:
                    self._fire(
                        out,
                        "R6",
                        acct,
                        now,
                        [tx],
                        tx.id,
                        idle_days=(now - prev).days,
                        amount_minor=tx.amount_minor,
                    )
                self.last_seen[acct] = now

        if tx.dst in self.internal:
            q = self.inflow[tx.dst]
            q.append(tx)
            self._trim(q, now, timedelta(days=7))
            senders = {t.src for t in q}
            total = sum(t.amount_minor for t in q)
            if len(senders) >= 5 and total >= 2_000_000:
                self._fire(out, "R3", tx.dst, now, list(q), q[0].id, senders=len(senders), total_minor=total)
            if tx.channel == "cash_deposit" and 800_000 <= tx.amount_minor < 1_000_000:
                c = self.cash[tx.dst]
                c.append(tx)
                self._trim(c, now, timedelta(days=10))
                if len(c) >= 3:
                    self._fire(
                        out,
                        "R1",
                        tx.dst,
                        now,
                        list(c),
                        c[0].id,
                        deposits=len(c),
                        total_minor=sum(t.amount_minor for t in c),
                    )

        if tx.src in self.internal and tx.channel != "cash_deposit":
            o = self.outflow[tx.src]
            o.append(tx)
            self._trim(o, now, timedelta(hours=48))
            i = [t for t in self.inflow[tx.src] if now - t.ts <= timedelta(hours=48)]
            tin, tout = sum(t.amount_minor for t in i), sum(t.amount_minor for t in o)
            if tin >= 2_500_000 and tout >= tin * 0.8:
                self._fire(out, "R2", tx.src, now, i + list(o), i[0].id, in_minor=tin, out_minor=tout)

        if tx.channel == "wire" and tx.country in HIGH_RISK:
            acct = tx.src if tx.src in self.internal else tx.dst
            if acct in self.internal:
                h = self.hr[acct]
                h.append(tx)
                self._trim(h, now, timedelta(days=30))
                total = sum(t.amount_minor for t in h)
                if total >= 1_000_000:
                    self._fire(
                        out,
                        "R4",
                        acct,
                        now,
                        list(h),
                        h[0].id,
                        total_minor=total,
                        countries=sorted({t.country for t in h}),
                    )

        self._trim(self.edges, now, timedelta(days=14))
        path = self._path(tx.dst, tx.src, now)
        if path and len(path) >= 2:  # 3+ hops; a refund straight back is not round-tripping
            cycle = path + [tx]
            origin = min(cycle, key=lambda t: t.ts).src
            if origin in self.internal:
                self._fire(
                    out,
                    "R5",
                    origin,
                    now,
                    cycle,
                    "-".join(sorted(t.id for t in cycle)),
                    hops=len(cycle),
                    path=[t.src for t in cycle] + [cycle[-1].dst],
                    out_minor=max(t.amount_minor for t in cycle),
                    back_minor=tx.amount_minor,
                )
        self.edges.append(tx)
        return out

    def _path(self, start: str, goal: str, now: datetime, max_hops: int = 3) -> list[Tx] | None:
        """Earlier edges forming start -> ... -> goal, each later than the last, amounts within 50% of the first."""

        def walk(
            node: str, after: datetime | None, hops: int, seen: set[str], acc: list[Tx]
        ) -> list[Tx] | None:
            if hops > max_hops:
                return None
            for e in self.edges:
                if e.src != node or (after and e.ts < after) or e.dst in seen:
                    continue
                if acc and e.amount_minor < acc[0].amount_minor * 0.5:
                    continue
                if e.dst == goal:
                    return [*acc, e]
                found = walk(e.dst, e.ts, hops + 1, seen | {e.dst}, [*acc, e])
                if found:
                    return found
            return None

        return walk(start, None, 1, {start}, []) if start != goal else None
