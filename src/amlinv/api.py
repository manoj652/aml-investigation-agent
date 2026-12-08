"""REST API and a minimal analyst queue. Analysts approve or reject recommendations; the API cannot make them."""

from __future__ import annotations

from html import escape
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import approvals
from .audit import AuditLog, verify
from .store import Store


class Decision(BaseModel):
    approver: str = Field(min_length=2, max_length=80)
    note: str = Field("", max_length=500)


def create_app(home: str | Path) -> FastAPI:
    h = Path(home)
    store, audit = Store(h / "aml.db"), AuditLog(h / "audit.jsonl")
    app = FastAPI(title="aml-investigation-agent", version="0.1.0")

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "audit_chain_intact": not verify(h / "audit.jsonl")}

    @app.get("/cases")
    def cases(status: str | None = None) -> list[dict]:
        return store.cases(status=status)

    @app.get("/recommendations")
    def recommendations(status: str | None = "pending") -> list[dict]:
        return approvals.list_(store, status)

    @app.post("/recommendations/{rid}/approve")
    def approve(rid: str, d: Decision) -> dict:
        try:
            path = approvals.approve(store, rid, d.approver, audit, h / "outbox", d.note)
        except approvals.ApprovalError as e:
            raise HTTPException(409, str(e)) from e
        return {"filing": path.name if path else None}

    @app.post("/recommendations/{rid}/reject")
    def reject(rid: str, d: Decision) -> dict:
        try:
            approvals.reject(store, rid, d.approver, audit, d.note)
        except approvals.ApprovalError as e:
            raise HTTPException(409, str(e)) from e
        return {"status": "rejected"}

    @app.get("/audit")
    def audit_log(run_id: str | None = None) -> list[dict]:
        return audit.records(run_id)

    @app.get("/", response_class=HTMLResponse)
    def queue() -> str:
        rows = ""
        for r in approvals.list_(store, "pending"):
            c = store.case(r["case_id"])
            rows += (
                f"<tr><td>{escape(r['id'])}</td><td>{escape(c['account'])}<br>{escape(store.name(c['account']))}</td>"
                f"<td>{escape(r['decision'])}</td><td>{escape(', '.join(r['typologies']))}</td>"
                f"<td>{escape(r['narrative'])}</td></tr>"
            )
        return _PAGE.replace("{rows}", rows or "<tr><td colspan=5>Nothing waiting.</td></tr>")

    return app


_PAGE = """<!doctype html><html><head><meta charset=utf-8><title>AML case queue</title>
<style>body{font:14px system-ui;margin:32px;color:#14171c}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #e3e6eb;padding:8px;text-align:left;vertical-align:top}</style>
</head><body><h1>Recommendations awaiting an analyst</h1>
<p>Nothing is filed, closed or sent until an analyst approves (<code>POST /recommendations/{id}/approve</code>).</p>
<table><tr><th>Id</th><th>Subject</th><th>Recommendation</th><th>Typologies</th><th>Narrative</th></tr>{rows}</table>
</body></html>"""
