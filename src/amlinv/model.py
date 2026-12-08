"""Model backends behind one interface.

* ClaudeBackend   - Claude through the Anthropic SDK (Messages API tool use, server-side refusal fallbacks,
                    prompt caching).
* OfflineBackend  - a deterministic investigator speaking the same tool-use protocol, so the demo, tests and CI evals
                    run without an API key. It is also the baseline the live model is scored against.
* ScriptedBackend - replays fixed turns, to test guardrails against a misbehaving model.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol

PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
DEFAULT_MODEL = "claude-opus-5-5"


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ModelTurn:
    content: list[Any]
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str
    model: str
    usage: dict[str, int] = field(default_factory=dict)
    request_id: str | None = None


class ModelBackend(Protocol):
    name: str

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn: ...


class ClaudeBackend:
    name = "claude"

    def __init__(self, model: str | None = None, effort: str = "high"):
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - optional extra
            raise RuntimeError(
                'pip install "aml-investigation-agent[claude]" to use the Claude backend'
            ) from e
        self.client = anthropic.Anthropic()  # ANTHROPIC_API_KEY, or an `ant auth login` profile
        self.model = model or os.environ.get("AMLINV_MODEL", DEFAULT_MODEL)
        self.effort = effort

    def create(
        self, *, system: str, messages: list[dict], tools: list[dict]
    ) -> ModelTurn:  # pragma: no cover
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=messages,
            tools=tools,
            cache_control={"type": "ephemeral"},
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        text = "\n".join(b.text for b in resp.content if b.type == "text")
        u = resp.usage
        usage = {
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
        }
        return ModelTurn(
            list(resp.content),
            calls,
            text,
            resp.stop_reason or "end_turn",
            resp.model,
            usage,
            getattr(resp, "_request_id", None),
        )


# --------------------------------------------------------------------------- offline investigator
def _m(minor: int) -> str:
    return f"${minor // 100:,}.{minor % 100:02d}"


class OfflineBackend:
    """Deterministic investigator: pull the case, activity and graph, judge whether the KYC profile explains the
    alerts, and recommend with a narrative built only from engine figures."""

    name = "offline"
    model = "offline-investigator"

    def __init__(self) -> None:
        self.phase = 0
        self.cases: dict[str, dict] = {}
        self.pending: dict[str, tuple[str, str]] = {}
        self.done: dict[str, str] = {}

    def _turn(self, text: str, calls: list[tuple[str, str, dict]]) -> ModelTurn:
        tcs = [ToolCall(i, n, inp) for i, n, inp in calls]
        content: list[Any] = [{"type": "text", "text": text}] if text else []
        content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in tcs]
        return ModelTurn(content, tcs, text, "tool_use" if tcs else "end_turn", self.model)

    @staticmethod
    def _results(messages: list[dict]) -> dict[str, tuple[dict, bool]]:
        last = messages[-1]["content"] if messages else []
        out = {}
        if isinstance(last, list):
            for b in last:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    out[b["tool_use_id"]] = (json.loads(b["content"]), bool(b.get("is_error")))
        return out

    def _calls(self, prefix: str, items: list[tuple[str, str, dict]]) -> list[tuple[str, str, dict]]:
        out = []
        for i, (cid, name, inp) in enumerate(items):
            tid = f"{prefix}-{i:03d}"
            self.pending[tid] = (name, cid)
            out.append((tid, name, inp))
        return out

    @staticmethod
    def judge(case: dict, act: dict) -> tuple[str, list[str], str]:
        kyc = case["subject_kyc"]
        alerts = case["alerts"]
        typ = sorted({a["typology"] for a in alerts})
        if any(a["mandatory"] for a in alerts):
            return (
                "file_sar",
                typ,
                "Mandatory typology detected; no customer explanation can close it without a SAR.",
            )
        words = [w.lower() for w in kyc.get("expected_counterparties", [])]
        flows = [
            (c["in_minor"] + c["out_minor"], any(w in c["name"].lower() for w in words))
            for c in act["counterparties"]
        ]
        total = sum(v for v, _ in flows) or 1
        share = (
            sum(v for v, ok in flows if ok) / total
        )  # share of the money with counterparties the profile expects
        countries = {c for a in alerts for c in a["facts"].get("countries", "").split(", ") if c}
        explained_cp = share >= 0.5 and countries <= set(kyc.get("expected_countries", []))
        ratio = act.get("ratio_to_expected") or 0
        documented = any(a["detected"][:7] in kyc.get("kyc_notes", "") for a in alerts)
        if explained_cp and (ratio <= 3 or documented):
            why = (
                "activity matches the documented event in the KYC file"
                if documented and ratio > 3
                else "counterparties and volumes match the KYC profile"
            )
            return "close_no_sar", [], f"Alerts explained: {why}."
        if explained_cp:
            return (
                "escalate_rfi",
                typ,
                (
                    f"Counterparties fit the profile but last-30-day activity is {ratio}x the "
                    "expected monthly volume; request information from the relationship manager."
                ),
            )
        return "file_sar", typ, "Activity is not explained by the KYC profile."

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        res = self._results(messages)
        got = {tid: (self.pending.pop(tid, ("?", "?")), payload, err) for tid, (payload, err) in res.items()}
        self.phase += 1
        if self.phase == 1:
            return self._turn("Listing cases.", [("l-0", "list_cases", {})])
        if self.phase == 2:
            items = []
            for c in res["l-0"][0]["cases"]:
                cid = c["case_id"]
                self.cases[cid] = {}
                items += [
                    (cid, "get_case", {"case_id": cid}),
                    (cid, "account_activity", {"case_id": cid, "days": 30}),
                    (cid, "transaction_graph", {"case_id": cid, "days": 30, "hops": 2}),
                ]
            return self._turn(
                "Pulling each case, the subject's activity and the money-flow graph.", self._calls("r", items)
            )
        if self.phase == 3:
            for (name, cid), payload, err in got.values():
                if not err:
                    self.cases[cid][name] = payload
            items = []
            for cid, d in self.cases.items():
                case, act = d.get("get_case"), d.get("account_activity")
                if not case or not act:
                    continue
                decision, typ, why = self.judge(case, act)
                kyc = case["subject_kyc"]
                ev = sorted({t for a in case["alerts"] for t in a["txns"]})
                facts = "; ".join(
                    f"{a['typology'].replace('_', ' ')} ({a['rule']}, detected {a['detected'][:10]}: "
                    + ", ".join(
                        f"{k.replace('_minor', '')} {v}" for k, v in a["facts"].items() if k != "path"
                    )
                    + ")"
                    for a in case["alerts"]
                )
                narrative = (
                    f"{kyc['name']} ({kyc['occupation']}, account {case['account']}) was alerted for {facts}. "
                    f"In the last 30 days the account received {_m(act['last_30d_inflow_minor'])} and sent "
                    f"{_m(act['last_30d_outflow_minor'])} against expected monthly activity of "
                    f"{_m(act['expected_monthly_minor'])}. KYC: {kyc['kyc_notes']} {why}"
                )
                items.append(
                    (
                        cid,
                        "recommend",
                        {
                            "case_id": cid,
                            "decision": decision,
                            "typologies": typ,
                            "narrative": narrative[:5000],
                            "evidence_txn_ids": ev if decision == "file_sar" else [],
                            "rationale": why,
                        },
                    )
                )
            return self._turn("Recommending outcomes for analyst approval.", self._calls("d", items))
        for (_name, cid), _payload, err in got.values():
            self.done[cid] = "error" if err else "recommended"
        return self._turn("Done.\n" + "\n".join(f"- {c}: {self.done.get(c, 'n/a')}" for c in self.cases), [])


class ScriptedBackend:
    name = "scripted"
    model = "scripted"

    def __init__(self, turns: list[list[tuple[str, dict]]], final_text: str = "done"):
        self.turns, self.final_text, self.i = turns, final_text, 0

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        if self.i >= len(self.turns):
            return ModelTurn(
                [{"type": "text", "text": self.final_text}], [], self.final_text, "end_turn", self.model
            )
        calls = [ToolCall(f"s{self.i}-{k}", n, inp) for k, (n, inp) in enumerate(self.turns[self.i])]
        self.i += 1
        return ModelTurn(
            [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls],
            calls,
            "",
            "tool_use",
            self.model,
        )


def cost_usd(model: str, usage: dict[str, int]) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return round((usage.get("input_tokens", 0) * pin + usage.get("output_tokens", 0) * pout) / 1e6, 4)
