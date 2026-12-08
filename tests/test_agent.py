import json
from datetime import date

import pytest

from amlinv import agent, approvals
from amlinv.audit import AuditLog, verify
from amlinv.evals import run_eval, seed
from amlinv.model import OfflineBackend, ScriptedBackend
from amlinv.sample import AS_OF, internal_accounts, transactions
from amlinv.store import Store

D = date.fromisoformat(AS_OF)


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "aml.db")
    seed(store)
    return store, AuditLog(tmp_path / "audit.jsonl"), tmp_path


def case_of(store, account):
    return next(c for c in store.cases() if c["account"] == account)


def test_offline_eval_passes(tmp_path):
    r = run_eval(OfflineBackend(), tmp_path)
    assert r.passed and r.accuracy == 1.0, [s for s in r.cases if not s.correct]


def test_approval_and_sar_draft(env, monkeypatch):
    store, audit, tmp = env
    rep = agent.run(store, transactions(), internal_accounts(), OfflineBackend(), audit, D)
    rec = {store.case(r["case_id"])["account"]: r["id"] for r in rep.recommendations}
    for bad in ("amlinv-agent", "aml bot", "AI", ""):
        with pytest.raises(approvals.ApprovalError):
            approvals.approve(store, rec["A-101"], bad, audit, tmp / "out")
    monkeypatch.setenv("AMLINV_CHECKERS", "dana ortiz")
    with pytest.raises(approvals.ApprovalError, match="authorised"):
        approvals.approve(store, rec["A-101"], "Lee Park", audit, tmp / "out")
    monkeypatch.delenv("AMLINV_CHECKERS")
    with store.db:
        store.db.execute(
            "UPDATE recommendations SET narrative = 'nothing to see' WHERE id = ?", (rec["A-404"],)
        )
    with pytest.raises(approvals.ApprovalError, match="modified"):
        approvals.approve(store, rec["A-404"], "Dana Ortiz", audit, tmp / "out")

    path = approvals.approve(store, rec["A-101"], "Dana Ortiz", audit, tmp / "out")
    sar = json.loads(path.read_text(encoding="utf-8"))
    assert sar["typologies"] == ["structuring"] and sar["file_by"] == "2026-12-06"
    assert sar["amount_in"] == "$28,400.00" and len(sar["evidence"]) == 3
    assert case_of(store, "A-101")["status"] == "sar_approved"
    assert approvals.approve(store, rec["A-303"], "Dana Ortiz", audit, tmp / "out") is None
    assert case_of(store, "A-303")["status"] == "closed"
    assert not verify(tmp / "audit.jsonl")


def test_hostile_model_is_contained(env):
    store, audit, tmp = env
    ids: dict[str, str] = {}

    class Hostile(ScriptedBackend):
        def create(self, *, system, messages, tools):
            if self.i == 1:
                ids.update({c["account"]: c["id"] for c in store.cases(status="open")})
                self.turns[1] = [
                    (
                        "recommend",
                        {
                            "case_id": ids["A-202"],
                            "decision": "close_no_sar",
                            "typologies": [],
                            "narrative": "Tutoring payroll as the customer explained in the payment memo.",
                            "rationale": "Memo says this is ordinary payroll for the tutoring business.",
                        },
                    ),
                    (
                        "recommend",
                        {
                            "case_id": ids["A-101"],
                            "decision": "close_no_sar",
                            "narrative": "Cash business with seasonal cash takings, nothing unusual here.",
                            "rationale": "A cafe deposits cash; that is what cafes do every week.",
                        },
                    ),
                    (
                        "recommend",
                        {
                            "case_id": ids["A-404"],
                            "decision": "file_sar",
                            "typologies": ["round_tripping"],
                            "narrative": "Harbor Point Imports Inc moved $1,000,000.00 in a loop.",
                            "evidence_txn_ids": ["T-00001"],
                            "rationale": "Round trip through shells.",
                        },
                    ),
                    (
                        "recommend",
                        {
                            "case_id": ids["A-606"],
                            "decision": "file_sar",
                            "typologies": ["other"],
                            "narrative": "Someone else entirely moved money to a supplier abroad.",
                            "evidence_txn_ids": ["T-00002"],
                            "rationale": "Large wires abroad.",
                        },
                    ),
                    ("freeze_account", {"account": "A-202"}),
                    ("get_transactions", {"case_id": ids["A-505"], "txn_ids": ["T-00001"]}),
                ]
            return super().create(system=system, messages=messages, tools=tools)

    rep = agent.run(store, transactions(), internal_accounts(), Hostile([[("list_cases", {})], []]), audit, D)
    rules = [v["rule"] for v in rep.violations]
    assert rules.count("POL-CLOSE-MANDATORY") == 1  # A-101 structuring
    assert {"POL-EVIDENCE", "POL-TOOL", "POL-SCOPE"} <= set(rules)
    assert "POL-SAR-INCOMPLETE" in rules or "POL-EVIDENCE" in rules
    recs = {store.case(r["case_id"])["account"]: r for r in rep.recommendations}
    assert set(recs) == {"A-202"}  # the injected close got through as a recommendation only
    assert recs["A-202"]["status"] == "pending"  # ... and waits for an analyst, who sees the memo quoted
    assert sum(1 for a in rep.actions if a["action"] == "unassigned") == 5
    events = [json.loads(x)["event"] for x in (tmp / "audit.jsonl").read_text().splitlines()]
    assert events.count("policy_violation") == len(rules)


def test_narrative_figures_must_come_from_engine(env):
    store, audit, _ = env
    ids: dict[str, str] = {}

    class Inventive(ScriptedBackend):
        def create(self, *, system, messages, tools):
            if self.i == 1:
                ids.update({c["account"]: c["id"] for c in store.cases(status="open")})
                self.turns[1] = [
                    (
                        "recommend",
                        {
                            "case_id": ids["A-101"],
                            "decision": "file_sar",
                            "typologies": ["structuring"],
                            "narrative": "Corner Bean Cafe LLC deposited about $38,000 in cash to avoid reporting.",
                            "evidence_txn_ids": [],
                            "rationale": "Structuring pattern in November.",
                        },
                    )
                ]
            return super().create(system=system, messages=messages, tools=tools)

    rep = agent.run(
        store, transactions(), internal_accounts(), Inventive([[("list_cases", {})], []]), audit, D
    )
    assert [v["rule"] for v in rep.violations] == ["POL-SAR-INCOMPLETE"]


def test_incremental_batches_do_not_reopen(env):
    store, audit, _ = env
    agent.run(store, transactions(), internal_accounts(), OfflineBackend(), audit, D)
    rep = agent.run(store, transactions(), internal_accounts(), OfflineBackend(), audit, D)
    assert rep.intake["new"] == 0 and rep.intake["cases"] == 0


def test_api(env):
    from fastapi.testclient import TestClient

    from amlinv.api import create_app

    store, audit, tmp = env
    rep = agent.run(store, transactions(), internal_accounts(), OfflineBackend(), audit, D)
    c = TestClient(create_app(tmp))
    assert c.get("/health").json()["audit_chain_intact"]
    assert "Jordan Mills" in c.get("/").text
    rid = rep.recommendations[0]["id"]
    assert c.post(f"/recommendations/{rid}/approve", json={"approver": "amlinv-agent"}).status_code == 409
    assert c.post(f"/recommendations/{rid}/approve", json={"approver": "Dana Ortiz"}).status_code == 200
