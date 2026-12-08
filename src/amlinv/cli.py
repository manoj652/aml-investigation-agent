"""`amlinv` command line: stream transactions through detection, investigate cases, approve SAR drafts, evaluate."""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import date
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__, approvals
from .agent import RunReport, run
from .audit import AuditLog, verify
from .intake import JsonlSource
from .model import ClaudeBackend, ModelBackend, OfflineBackend
from .store import Store

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="AI AML investigation agent: detection rules, case investigation, SAR drafts with approval.",
)
console = Console()
HOME = typer.Option(
    Path(os.environ.get("AMLINV_HOME", ".amlinv")), "--home", help="aml.db, audit.jsonl, outbox/"
)
OFFLINE = typer.Option(
    False, "--offline", help="Use the deterministic offline investigator instead of Claude."
)
REF = typer.Option(None, "--reference", help="Folder with customers.json and counterparties.json")


def _backend(offline: bool) -> ModelBackend:
    return OfflineBackend() if offline else ClaudeBackend()


def _open(home: Path, ref: Path | None = None) -> tuple[Store, AuditLog, set[str]]:
    home.mkdir(parents=True, exist_ok=True)
    store = Store(home / "aml.db")
    if ref:
        store.load_reference(
            json.loads((ref / "customers.json").read_text(encoding="utf-8")),
            json.loads((ref / "counterparties.json").read_text(encoding="utf-8")),
        )
    elif not store.db.execute("SELECT 1 FROM customers").fetchone():
        from .sample import CUSTOMERS, NAMES

        store.load_reference(CUSTOMERS, NAMES)
    internal = {
        a for r in store.db.execute("SELECT data FROM customers") for a in json.loads(r["data"])["accounts"]
    }
    return store, AuditLog(home / "audit.jsonl"), internal


def _report(rep: RunReport) -> None:
    i = rep.intake
    console.print(
        f"\n[bold]{rep.run_id}[/]  transactions {i['new']} · alerts {i['alerts']} · cases {i['cases']} · "
        f"model {rep.model} · turns {rep.turns} · cost ${rep.cost_usd:.4f}"
    )
    t = Table(header_style="bold")
    for col in ("case", "account", "recommendation", "typologies", "id"):
        t.add_column(col)
    for a in rep.actions:
        t.add_row(
            a["case_id"],
            a["account"],
            a["action"] + (" (harness)" if a.get("by") == "harness" else ""),
            ", ".join(a.get("typologies", [])),
            a.get("recommendation", ""),
        )
    console.print(t)
    if rep.violations:
        console.print(f"[yellow]{len(rep.violations)} action(s) refused by policy[/]")
    pend = [r for r in rep.recommendations if r["status"] == "pending"]
    if pend:
        console.print(
            f"[bold]{len(pend)} recommendation(s) await an analyst:[/] " + ", ".join(r["id"] for r in pend)
        )
        console.print(
            "  read with [bold]amlinv show REC-…[/], approve with [bold]amlinv approve REC-… --approver <name>[/]"
        )
    if rep.final_text:
        console.print(f"\n[dim]{rep.final_text}[/]")


@app.callback()
def main(version: bool = typer.Option(False, "--version", is_eager=True)) -> None:
    if version:
        console.print(__version__)
        raise typer.Exit()


@app.command()
def examples(out: Path = typer.Option(Path("examples"), "--out")) -> None:
    """Write the synthetic customers, counterparties and nine months of transactions (JSONL)."""
    from .sample import write_examples

    for p in write_examples(out):
        console.print(f"wrote {p}")


@app.command()
def demo(
    home: Path = typer.Option(Path(".amlinv-demo"), "--home"),
    offline: bool = typer.Option(True, "--offline/--claude"),
) -> None:
    """Stream the synthetic transactions and investigate the cases (offline by default) in a fresh folder."""
    from .sample import AS_OF, transactions

    shutil.rmtree(home, ignore_errors=True)
    store, audit, internal = _open(home)
    _report(run(store, transactions(), internal, _backend(offline), audit, date.fromisoformat(AS_OF)))
    console.print(f"\nAudit chain: {'intact' if not verify(home / 'audit.jsonl') else 'BROKEN'}")


@app.command("run")
def run_cmd(
    stream: Path = typer.Argument(..., help="transactions.jsonl (one JSON transaction per line)"),
    reference: Path = REF,
    as_of: str = typer.Option(None, "--as-of"),
    home: Path = HOME,
    offline: bool = OFFLINE,
) -> None:
    """Stream a JSONL file of transactions through detection and investigate the new cases."""
    store, audit, internal = _open(home, reference)
    d = date.fromisoformat(as_of) if as_of else date.today()
    _report(run(store, JsonlSource(stream), internal, _backend(offline), audit, d))


@app.command()
def watch(
    folder: Path = typer.Argument(..., help="Drop folder for *.jsonl transaction batches"),
    reference: Path = REF,
    home: Path = HOME,
    offline: bool = OFFLINE,
    interval: float = typer.Option(30.0, "--interval"),
    once: bool = typer.Option(False, "--once"),
) -> None:
    """Automation: process every transaction batch dropped into a folder, then move it to processed/."""
    store, audit, internal = _open(home, reference)
    done = folder / "processed"
    done.mkdir(parents=True, exist_ok=True)
    while True:
        for f in sorted(folder.glob("*.jsonl")):
            _report(run(store, JsonlSource(f), internal, _backend(offline), audit, date.today()))
            f.replace(done / f.name)
        if once:
            return
        time.sleep(interval)


@app.command()
def cases(home: Path = HOME, status: str = typer.Option("all", "--status")) -> None:
    """List cases."""
    store, _, _ = _open(home)
    t = Table(header_style="bold")
    for col in ("case", "account", "subject", "rules", "status", "note"):
        t.add_column(col)
    for c in store.cases(status=None if status == "all" else status):
        t.add_row(
            c["id"],
            c["account"],
            store.name(c["account"]),
            ", ".join(a["rule"] for a in c["alerts"]),
            c["status"],
            c["note"],
        )
    console.print(t)


@app.command()
def show(rec_id: str, home: Path = HOME) -> None:
    """Show a recommendation: decision, typologies, narrative, evidence."""
    store, _, _ = _open(home)
    r = approvals.get(store, rec_id)
    if r is None:
        raise typer.BadParameter(f"unknown recommendation {rec_id}")
    console.print(
        f"[bold]{rec_id}[/] {r['decision']} on {r['case_id']} ({r['status']}) · {', '.join(r['typologies'])}"
    )
    console.print(
        f"\n{r['narrative']}\n\nrationale: {r['rationale']}\nevidence: {', '.join(r['evidence'])}",
        markup=False,
        highlight=False,
    )


@app.command()
def approve(
    rec_id: str, approver: str = typer.Option(..., "--approver"), note: str = "", home: Path = HOME
) -> None:
    """Analyst approval: files the SAR draft to outbox/, closes the case, or sends the request for information."""
    store, audit, _ = _open(home)
    try:
        path = approvals.approve(store, rec_id, approver, audit, home / "outbox", note)
    except approvals.ApprovalError as e:
        console.print(f"[red]refused:[/] {e}")
        raise typer.Exit(1) from e
    console.print(f"approved {rec_id}" + (f"; SAR draft at {path}" if path else ""))


@app.command()
def reject(
    rec_id: str,
    approver: str = typer.Option(..., "--approver"),
    note: str = typer.Option(..., "--note"),
    home: Path = HOME,
) -> None:
    """Analyst rejection (reopens the case)."""
    store, audit, _ = _open(home)
    try:
        approvals.reject(store, rec_id, approver, audit, note)
    except approvals.ApprovalError as e:
        console.print(f"[red]refused:[/] {e}")
        raise typer.Exit(1) from e
    console.print(f"rejected {rec_id}")


@app.command("verify-audit")
def verify_audit(home: Path = HOME) -> None:
    """Check the audit log's hash chain."""
    problems = verify(home / "audit.jsonl")
    if problems:
        for p in problems:
            console.print(f"[red]{p}[/]")
        raise typer.Exit(1)
    console.print("audit chain intact")


@app.command("eval")
def eval_cmd(
    out: Path = typer.Option(Path("reports/eval"), "--out"), live: bool = typer.Option(False, "--live")
) -> None:
    """Score detection and the agent on the six planted cases (offline; --live adds Claude)."""
    from .evals import markdown, run_eval, save

    results = [run_eval(OfflineBackend())]
    if live:
        results.append(run_eval(ClaudeBackend()))
    save(results, out)
    console.print(markdown(results), markup=False, highlight=False)
    if not all(r.passed for r in results):
        raise typer.Exit(1)


@app.command()
def serve(home: Path = HOME, host: str = "127.0.0.1", port: int = 8000) -> None:
    """Analyst queue and REST API."""
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(home), host=host, port=port)
