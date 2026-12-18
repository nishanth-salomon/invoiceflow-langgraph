"""InvoiceFlow as a LangGraph state machine.

    ingest -> extract -> assess --(exact duplicate)------------------------> commit_duplicate
                 |          |  \\--(no blocking issue)--------------------> commit_approved
                 |          |   \\--(data gate failed, repairs left)--> repair --+
                 |          |                                            ^       |
                 |          |                                            +-------+  (back to assess; bounded by max_repairs)
                 |          \\--(blocking issue)--> commit_review --> [human_review] --approve--> commit_human_approved
                 |                                                         |  \\--reject-----> commit_rejected
                 |                                                         \\--correct--> apply_correction --> assess
                 \\--(extractor raised)--> commit_failed --> [human_review] --reject--> commit_rejected

Design rules (each one is enforced by a test):
 1. The model only proposes. `assess` (normalise + validate + ledger check) is the only place a verdict comes from, and it is
    the SAME code the plain Pipeline uses, so with the repair loop off the two produce identical decisions (parity test).
 2. Pure nodes read; only `commit_*` nodes write (ledger, vendor memory, audit). The ledger holds one row per document: a
    later commit (a correction, a reviewer's decision) updates that row. The audit log keeps every step.
 3. Loops are bounded. A repair is one re-read that is told which fields failed, never what they should be. After a human
    correction there are no more model repairs: the human's reading wins, and the gates still judge it.
 4. A human cannot approve data that failed a data gate; they correct it (back through the gates) or reject it. See review.py.
 5. State is plain and serialisable and the checkpointer uses an explicit allowlist, so a paused review survives a restart.
 6. One lock covers a whole run (ledger check through commit), so two uploads of the same invoice cannot both be approved."""
from __future__ import annotations

import operator
import threading
import uuid
from datetime import date
from pathlib import Path
from typing import Annotated, Any, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph
from langgraph.types import Command, interrupt

from .audit import AuditLog
from .config import Config
from .ledger import Ledger
from .models import Decision, Invoice, Issue, LineItem, Status
from .pipeline import sha256_of
from .review import REPAIRABLE, ReviewPolicyError, check_decision, options_for
from .validate import VendorMemory, normalise, validate

ALLOWED_TYPES = [("invoiceflow.models", n) for n in ("Invoice", "LineItem", "Issue", "Decision", "Status")]
SCALARS = ("vendor", "invoice_number", "invoice_date", "due_date", "currency", "subtotal", "tax", "discount", "total", "bank_account")


def durable_checkpointer(path):
    """SQLite checkpointer for paused reviews. The serializer allowlist names exactly the types that may be rebuilt from the
    file, so a tampered or stale checkpoint cannot instantiate arbitrary classes (and a future LangGraph that blocks unknown
    types will not break us)."""
    import sqlite3

    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from langgraph.checkpoint.sqlite import SqliteSaver

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    return SqliteSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=ALLOWED_TYPES))


class GraphState(TypedDict, total=False):
    path: str
    name: str
    sha: str
    raw: dict | None
    invoice: Invoice
    issues: list
    exact_dup: bool
    attempts: int          # model repairs used
    history: list          # one entry per assessment: blocking codes, plus what a repair changed
    error: str
    parked: bool           # this document already has a row in the ledger (it is waiting for / came back from a human)
    review: dict           # the validated human decision
    review_error: str
    corrected_by: str
    decision: Decision
    trail: Annotated[list, operator.add]


class RunResult:
    def __init__(self, decision: Decision, thread_id: str, awaiting_review: bool, history: list):
        self.decision, self.thread_id, self.awaiting_review, self.history = decision, thread_id, awaiting_review, history

    def __repr__(self):
        return f"RunResult({self.decision.file}: {self.decision.status.value}, awaiting_review={self.awaiting_review})"


class GraphInvoiceFlow:
    def __init__(self, extractor, cfg: Config | None = None, ledger: Ledger | None = None, memory: VendorMemory | None = None,
                 audit: AuditLog | None = None, today: date | None = None, human_review: bool = False, checkpointer=None):
        self.extractor, self.cfg = extractor, cfg or Config()
        self.ledger, self.memory, self.audit = ledger or Ledger(), memory or VendorMemory(), audit
        self.today = today or date.today()
        self.human_review = human_review
        self.checkpointer = checkpointer if checkpointer is not None else (MemorySaver() if human_review else None)
        self._lock = threading.RLock()
        self.graph = self._build().compile(checkpointer=self.checkpointer)

    # ---- helpers ---------------------------------------------------------------------------------------------------------
    @property
    def _can_repair(self) -> bool:
        return self.cfg.max_repairs > 0 and bool(getattr(self.extractor, "can_repair", False))

    def _decision(self, state, status, node, **kw) -> Decision:
        inv = state.get("invoice") or Invoice()
        raw = state.get("raw") or {}
        return Decision(state["name"], status, inv, state.get("issues", []), kw.pop("method", raw.get("method", "")), state["sha"],
                        trail=list(state.get("trail", [])) + [node], **kw)

    def _audit(self, d: Decision):
        if self.audit:
            self.audit.record(d)

    # ---- nodes -----------------------------------------------------------------------------------------------------------
    def _ingest(self, state):
        p = Path(state["path"])
        return {"name": p.name, "sha": sha256_of(p), "attempts": 0, "history": [], "parked": False, "trail": ["ingest"]}

    def _extract(self, state):
        try:
            return {"raw": self.extractor.extract(Path(state["path"])), "trail": ["extract"]}
        except Exception as exc:  # an unreadable file is a review item, never a crash or a silent skip
            return {"raw": None, "error": f"{type(exc).__name__}: {exc}", "trail": ["extract(failed)"]}

    def _assess(self, state):
        raw = state["raw"]
        inv = normalise(raw)
        issues = validate(inv, raw, self.cfg, self.memory, self.today)
        exact, dup_issues = self.ledger.check(inv, state["sha"], self.cfg, ignore_sha=state["sha"] if state.get("parked") else None)
        issues = issues + dup_issues
        blocking = sorted({i.code for i in issues if i.severity == "block"})
        entry = {"attempt": len(state.get("history", [])), "blocking": blocking}
        return {"invoice": inv, "issues": issues, "exact_dup": exact, "history": state.get("history", []) + [entry], "trail": ["assess"]}

    def _repair(self, state):
        failures = [{"code": i.code, "field": i.field} for i in state["issues"] if i.severity == "block" and i.code in REPAIRABLE]
        hist = list(state["history"])
        try:
            new = self.extractor.re_extract(Path(state["path"]), failures)
        except Exception as exc:  # a failed re-read keeps the first reading; the gates will route it to a human
            hist.append({"repair": "failed", "error": f"{type(exc).__name__}: {exc}"})
            return {"attempts": state["attempts"] + 1, "history": hist, "trail": ["repair(failed)"]}
        old = state["raw"] or {}
        changed = sorted(f for f in SCALARS if (old.get(f) or None) != (new.get(f) or None))
        if len(old.get("lines") or []) != len(new.get("lines") or []) or old.get("lines") != new.get("lines"):
            changed.append("lines")
        hist.append({"repair": "ok", "changed": changed})
        return {"raw": new, "attempts": state["attempts"] + 1, "history": hist, "trail": ["repair"]}

    def _settle(self, state, status):
        """A document already in the ledger (it was parked for a person) gets its new status on that same row."""
        if state.get("parked"):
            self.ledger.record(state["invoice"], state["sha"], state["name"], status.value)

    def _commit_failed(self, state):
        issue = Issue("EXTRACTION_FAILED", "document", "block", state["error"])
        d = Decision(state["name"], Status.REVIEW, Invoice(), [issue], "failed", state["sha"], trail=list(state.get("trail", [])) + ["commit_failed"])
        self._audit(d)
        return {"decision": d, "invoice": d.invoice, "issues": [issue], "trail": ["commit_failed"]}

    def _commit_duplicate(self, state):
        d = self._decision(state, Status.DUPLICATE, "commit_duplicate")
        self._settle(state, d.status)
        self._audit(d)
        return {"decision": d, "trail": ["commit_duplicate"]}

    def _commit_approved(self, state):
        who = state.get("corrected_by", "")
        d = self._decision(state, Status.APPROVED, "commit_approved", reviewed_by=who,
                           review_note=(state.get("review") or {}).get("reason", "") if who else "")
        self.ledger.record(state["invoice"], state["sha"], state["name"], d.status.value)
        self.memory.remember(d.invoice.vendor, d.invoice.bank_account)
        self._audit(d)
        return {"decision": d, "trail": ["commit_approved"]}

    def _commit_review(self, state):
        d = self._decision(state, Status.REVIEW, "commit_review")
        self.ledger.record(state["invoice"], state["sha"], state["name"], d.status.value)  # so a resend is caught while it waits
        self._audit(d)
        return {"decision": d, "parked": True, "trail": ["commit_review"]}

    def _human_review(self, state):
        inv = state["invoice"]
        payload = {"file": state["name"], "vendor": inv.vendor, "invoice_number": inv.invoice_number, "total": str(inv.total) if inv.total is not None else None,
                   "issues": [{"code": i.code, "field": i.field, "severity": i.severity, "message": i.message} for i in state["issues"]],
                   "history": state["history"], "options": options_for(state["issues"]), "error": state.get("review_error", "")}
        answer = interrupt(payload)
        try:  # defence in depth: the API validates before resuming, but a direct caller must not be able to skip the policy
            return {"review": check_decision(answer, state["issues"]), "review_error": "", "trail": ["human_review"]}
        except ReviewPolicyError as exc:
            return {"review": {}, "review_error": str(exc), "trail": ["human_review(rejected-by-policy)"]}

    def _apply_correction(self, state):
        raw = dict(state["raw"])
        raw.update(state["review"]["corrections"])  # verbatim strings: they are normalised and grounded like any model value
        raw.pop("alt", None)                        # the human reading replaces the second model reading
        raw["method"] = (raw.get("method") or "") + "+human-correction"
        return {"raw": raw, "attempts": self.cfg.max_repairs, "corrected_by": state["review"]["reviewer"], "trail": ["apply_correction"]}

    def _commit_human_approved(self, state):
        r = state["review"]
        d = self._decision(state, Status.APPROVED, "commit_human_approved", reviewed_by=r["reviewer"], review_note=r["reason"])
        self._settle(state, d.status)
        self.memory.remember(d.invoice.vendor, d.invoice.bank_account)  # a person confirmed this vendor and account
        self._audit(d)
        return {"decision": d, "trail": ["commit_human_approved"]}

    def _commit_rejected(self, state):
        r = state["review"]
        d = self._decision(state, Status.REJECTED, "commit_rejected", reviewed_by=r["reviewer"], review_note=r["reason"])
        self._settle(state, d.status)
        self._audit(d)
        return {"decision": d, "trail": ["commit_rejected"]}

    # ---- routing (pure) --------------------------------------------------------------------------------------------------
    @staticmethod
    def _after_extract(state):
        return "commit_failed" if state.get("error") and state.get("raw") is None else "assess"

    def _after_assess(self, state):
        if state["exact_dup"]:
            return "commit_duplicate"
        blocking = [i for i in state["issues"] if i.severity == "block"]
        if not blocking:
            return "commit_approved"
        if self._can_repair and state["attempts"] < self.cfg.max_repairs and any(i.code in REPAIRABLE for i in blocking):
            return "repair"
        return "commit_review"

    def _to_reviewer(self, state):
        return "human_review" if self.human_review else END

    @staticmethod
    def _after_review(state):
        if state.get("review_error"):
            return "human_review"
        return {"approve": "commit_human_approved", "reject": "commit_rejected", "correct": "apply_correction"}[state["review"]["action"]]

    def _build(self) -> StateGraph:
        g = StateGraph(GraphState)
        nodes = {"ingest": self._ingest, "extract": self._extract, "assess": self._assess, "repair": self._repair,
                 "commit_failed": self._commit_failed, "commit_duplicate": self._commit_duplicate, "commit_approved": self._commit_approved,
                 "commit_review": self._commit_review}
        for k, fn in nodes.items():
            g.add_node(k, fn)
        g.set_entry_point("ingest")
        g.add_edge("ingest", "extract")
        g.add_conditional_edges("extract", self._after_extract, {"commit_failed": "commit_failed", "assess": "assess"})
        g.add_conditional_edges("assess", self._after_assess, {"commit_duplicate": "commit_duplicate", "commit_approved": "commit_approved",
                                                              "repair": "repair", "commit_review": "commit_review"})
        g.add_edge("repair", "assess")
        for end in ("commit_duplicate", "commit_approved"):
            g.add_edge(end, END)
        if self.human_review:
            for k, fn in {"human_review": self._human_review, "apply_correction": self._apply_correction,
                          "commit_human_approved": self._commit_human_approved, "commit_rejected": self._commit_rejected}.items():
                g.add_node(k, fn)
            for parked in ("commit_failed", "commit_review"):
                g.add_conditional_edges(parked, self._to_reviewer, {"human_review": "human_review", END: END})
            g.add_conditional_edges("human_review", self._after_review, {"human_review": "human_review", "commit_human_approved": "commit_human_approved",
                                                                         "commit_rejected": "commit_rejected", "apply_correction": "apply_correction"})
            g.add_edge("apply_correction", "assess")
            g.add_edge("commit_human_approved", END)
            g.add_edge("commit_rejected", END)
        else:
            g.add_edge("commit_failed", END)
            g.add_edge("commit_review", END)
        return g

    # ---- public API ------------------------------------------------------------------------------------------------------
    @staticmethod
    def _cfg(thread_id):
        return {"configurable": {"thread_id": thread_id}}

    def run(self, path) -> RunResult:
        """Process one document. In human-review mode a document that needs a person is parked and `awaiting_review` is True."""
        tid = uuid.uuid4().hex  # unique per run: a reused id would overwrite a pending review
        with self._lock:
            out = self.graph.invoke({"path": str(path), "trail": []}, self._cfg(tid) if self.checkpointer else None)
            decision = out["decision"]
            waiting = bool(self.checkpointer) and self.pending(tid) is not None
        return RunResult(decision, tid, waiting, out.get("history", []))

    def process(self, path) -> Decision:
        return self.run(path).decision

    def process_folder(self, folder):
        files = sorted(p for p in Path(folder).iterdir() if p.suffix.lower() in (".pdf", ".png", ".jpg", ".jpeg"))
        return [self.process(p) for p in files]

    def pending(self, thread_id: str):
        """The item a reviewer would see for this run, or None."""
        snap = self.graph.get_state(self._cfg(thread_id))
        for t in snap.tasks:
            if t.interrupts:
                return t.interrupts[0].value
        return None

    def pending_reviews(self) -> list[dict]:
        if not self.checkpointer:
            return []
        seen, out = set(), []
        # materialise first: the SQLite saver holds a non-reentrant lock while its cursor is open, and `pending` needs that lock too
        for tup in list(self.checkpointer.list(None)):
            tid = tup.config["configurable"]["thread_id"]
            if tid in seen:
                continue
            seen.add(tid)
            item = self.pending(tid)
            if item is not None:
                out.append({"thread_id": tid, **item})
        return out

    def review(self, thread_id: str, decision: dict) -> Decision:
        """Apply a human decision. The policy is checked FIRST against the waiting item; a refused decision changes nothing and
        the item stays in the queue. A `correct` that still fails a gate comes back to the queue (see `pending`)."""
        with self._lock:
            item = self.pending(thread_id)
            if item is None:
                raise KeyError(f"no review is waiting for thread {thread_id}")
            snap = self.graph.get_state(self._cfg(thread_id))
            clean = check_decision(decision, snap.values["issues"])
            out = self.graph.invoke(Command(resume=clean), self._cfg(thread_id))
            return out["decision"]

    def approve_vendor(self, name: str, bank: str | None = None):
        """Record a vendor a person has checked. Under the same lock as a run, so it cannot interleave with a ledger check."""
        with self._lock:
            self.memory.remember(name, bank)

    def mermaid(self) -> str:
        return self.graph.get_graph().draw_mermaid()
