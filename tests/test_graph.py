"""LangGraph orchestrator: parity with the plain Pipeline, bounded repair, gated human review, durability, concurrency.
No network and no cost: the 'model' is a scripted wrapper around the free text-layer reader."""
import json
import threading
import time
from datetime import date
from pathlib import Path

import pytest

from invoiceflow.audit import AuditLog
from invoiceflow.config import Config
from invoiceflow.extractors import ClaudeVisionExtractor, FallbackExtractor, TextLayerExtractor
from invoiceflow.graph import GraphInvoiceFlow, durable_checkpointer
from invoiceflow.ledger import Ledger
from invoiceflow.models import Issue, Status
from invoiceflow.normalize import norm_number
from invoiceflow.pipeline import Pipeline
from invoiceflow.review import ReviewPolicyError, check_decision, options_for
from invoiceflow.validate import VendorMemory

from test_pipeline import GOOD, FakeClient

CORPUS = Path(__file__).resolve().parents[1] / "samples" / "corpus"
TODAY = date(2026, 11, 6)
SEED = [("Acme Web Services Ltd", "GB29NWBK60161331926819"), ("Nordlicht Software GmbH", "DE89370400440532013000"),
        ("BluePeak Industrial Supply Inc", "US64SVBKUS6S3300958879"), ("Harbor Logistics Pvt Ltd", "IN2200123456789"),
        ("Cedar & Pine Design Ltd", "GB82WEST12345698765432")]


def memory():
    m = VendorMemory()
    for v, b in SEED:
        m.remember(v, b)
    return m


def flow(extractor=None, human=False, cfg=None, **kw):
    return GraphInvoiceFlow(extractor or TextLayerExtractor(), cfg or Config(), Ledger(), memory(), None, TODAY, human_review=human, **kw)


def codes(d):
    return {i.code for i in d.issues if i.severity == "block"}


class Scripted:
    """Stands in for a model: reads the real document, then misbehaves in a scripted way. Counts re-reads."""
    can_repair = True

    def __init__(self, first=None, second=None, boom=False, delay=0.0):
        self.base, self.first, self.second, self.boom, self.delay, self.repairs = TextLayerExtractor(), first, second, boom, delay, []

    def extract(self, path):
        time.sleep(self.delay)
        raw = self.base.extract(path)
        return self.first(raw) if self.first else raw

    def re_extract(self, path, failures):
        self.repairs.append(failures)
        if self.boom:
            raise RuntimeError("model down")
        raw = self.base.extract(path)
        return self.second(raw) if self.second else raw


def flip_total_digit(raw):
    t = raw["total"]
    i = max(k for k, c in enumerate(t) if c.isdigit())
    raw["total"] = t[:i] + str((int(t[i]) + 3) % 10) + t[i + 1:]
    return raw


def invent_consistent_total(raw):
    raw["total"], raw["subtotal"] = "$2,000.00", "$1,918.48"
    return raw


# ---- parity: the graph is the same system, not a different one ------------------------------------------------------------
def _norm_audit(rows):
    return [{k: v for k, v in r.items() if k not in ("ts", "trail", "reviewed_by", "review_note")} for r in rows]


def test_graph_matches_plain_pipeline_on_the_whole_corpus(tmp_path):
    pa, pb = tmp_path / "plain", tmp_path / "graph"
    plain = Pipeline(TextLayerExtractor(), Config(), Ledger(pa / "l.jsonl"), memory(), AuditLog(pa / "a.jsonl"), TODAY)
    graph = GraphInvoiceFlow(TextLayerExtractor(), Config(), Ledger(pb / "l.jsonl"), memory(), AuditLog(pb / "a.jsonl"), TODAY)
    da, db = plain.process_folder(CORPUS), graph.process_folder(CORPUS)
    assert len(da) == len(db) == 14
    for a, b in zip(da, db):
        assert (a.file, a.status, a.invoice, a.issues, a.method, a.sha256) == (b.file, b.status, b.invoice, b.issues, b.method, b.sha256)
    rows = lambda p: [json.loads(x) for x in p.read_text().splitlines()]
    assert _norm_audit(rows(pb / "a.jsonl")) == _norm_audit(rows(pa / "a.jsonl"))
    assert rows(pb / "l.jsonl") == rows(pa / "l.jsonl")
    assert graph.memory.data == plain.memory.data


def test_every_decision_records_the_path_it_took():
    g = flow()
    assert g.process(CORPUS / "01_acme_clean.pdf").trail == ["ingest", "extract", "assess", "commit_approved"]
    assert g.process(CORPUS / "09_acme_exact_duplicate.pdf").trail == ["ingest", "extract", "assess", "commit_duplicate"]
    assert g.process(CORPUS / "06_acme_math_error.pdf").trail[-1] == "commit_review"


def test_unreadable_file_is_a_review_item_not_a_crash(tmp_path):
    bad = tmp_path / "broken.pdf"
    bad.write_bytes(b"not a pdf at all")
    g = flow(human=True)
    r = g.run(bad)
    assert r.decision.status is Status.REVIEW and codes(r.decision) == {"EXTRACTION_FAILED"} and r.awaiting_review


# ---- bounded repair: help the model, never trust it -------------------------------------------------------------------------
def test_a_misread_digit_is_repaired_once_then_approved_by_the_gates():
    ex = Scripted(first=flip_total_digit)
    r = flow(ex).run(CORPUS / "01_acme_clean.pdf")
    assert r.decision.status is Status.APPROVED and len(ex.repairs) == 1
    assert "repair" in r.decision.trail and {"repair": "ok", "changed": ["total"]} in r.history
    assert r.history[0]["blocking"] and r.history[-1]["blocking"] == []


def test_repair_is_told_which_fields_failed_never_what_they_should_be():
    ex = Scripted(first=flip_total_digit)
    flow(ex).process(CORPUS / "01_acme_clean.pdf")
    failures = ex.repairs[0]
    assert {f["field"] for f in failures} >= {"total"} and all(set(f) == {"code", "field"} for f in failures)


def test_a_repair_that_invents_a_consistent_total_is_still_caught_by_grounding():
    ex = Scripted(first=flip_total_digit, second=invent_consistent_total)
    d = flow(ex).process(CORPUS / "01_acme_clean.pdf")
    assert d.status is Status.REVIEW and "UNGROUNDED_FIELD" in codes(d) and len(ex.repairs) == 1  # one re-read, not a loop


def test_a_failed_repair_keeps_the_first_reading_and_routes_to_review():
    ex = Scripted(first=flip_total_digit, boom=True)
    r = flow(ex).run(CORPUS / "01_acme_clean.pdf")
    assert r.decision.status is Status.REVIEW and any(h.get("repair") == "failed" for h in r.history)


def test_risk_flags_are_never_sent_for_a_second_model_read():
    ex = Scripted()
    d = flow(ex).process(CORPUS / "11_bluepeak_bank_change.pdf")
    assert d.status is Status.REVIEW and "BANK_CHANGED" in codes(d) and ex.repairs == []


def test_repair_can_be_switched_off_and_is_skipped_for_readers_that_cannot_repair():
    ex = Scripted(first=flip_total_digit)
    assert flow(ex, cfg=Config(max_repairs=0)).process(CORPUS / "01_acme_clean.pdf").status is Status.REVIEW and ex.repairs == []
    plain = TextLayerExtractor()  # no can_repair attribute
    assert not getattr(plain, "can_repair", False)


def test_claude_repair_prompt_names_fields_not_values_and_is_marked():
    client = FakeClient(dict(GOOD), dict(GOOD))
    raw = ClaudeVisionExtractor(client).re_extract(CORPUS / "01_acme_clean.pdf", [{"code": "TOTAL_MISMATCH", "field": "total"}])
    system = client.calls[0]["system"]
    assert "failed automatic checks on: total" in system and "Do NOT adjust" in system and "1,100.52" not in system
    assert raw["method"] == "claude-vision+repair" and len(client.calls) == 2  # both passes re-read


def test_fallback_extractor_exposes_repair_only_when_the_primary_can():
    assert FallbackExtractor(ClaudeVisionExtractor(FakeClient()), TextLayerExtractor()).can_repair is True
    assert FallbackExtractor(TextLayerExtractor(), TextLayerExtractor()).can_repair is False


# ---- gated human review ---------------------------------------------------------------------------------------------------
def ok(**kw):
    return {"action": "approve", "reviewer": "asha", "reason": "checked with accounts", **kw}


def test_a_risk_flag_can_be_acknowledged_and_is_attributed_in_the_audit(tmp_path):
    g = GraphInvoiceFlow(TextLayerExtractor(), Config(), Ledger(), memory(), AuditLog(tmp_path / "a.jsonl"), TODAY, human_review=True)
    r = g.run(CORPUS / "12_zenith_round_new_vendor.pdf")
    assert r.awaiting_review and r.decision.status is Status.REVIEW and not g.memory.known("Zenith Creative Studio")
    d = g.review(r.thread_id, ok())
    assert d.status is Status.APPROVED and d.reviewed_by == "asha" and g.pending(r.thread_id) is None
    rows = [json.loads(x) for x in (tmp_path / "a.jsonl").read_text().splitlines()]
    assert [x["status"] for x in rows] == ["needs_review", "approved"] and rows[-1]["reviewed_by"] == "asha"


def test_data_that_failed_a_data_gate_cannot_be_approved_by_a_click():
    g = flow(human=True)
    r = g.run(CORPUS / "06_acme_math_error.pdf")
    with pytest.raises(ReviewPolicyError, match="TOTAL_MISMATCH"):
        g.review(r.thread_id, ok())
    assert g.pending(r.thread_id) is not None  # refused, nothing changed, still in the queue


def test_a_changed_bank_account_needs_a_callback_confirmation():
    g = flow(human=True)
    r = g.run(CORPUS / "11_bluepeak_bank_change.pdf")
    with pytest.raises(ReviewPolicyError, match="callback_verified"):
        g.review(r.thread_id, ok())
    assert g.review(r.thread_id, ok(callback_verified=True)).status is Status.APPROVED


def test_a_fabricated_correction_is_blocked_by_grounding_and_never_approved():
    g = flow(human=True)
    r = g.run(CORPUS / "06_acme_math_error.pdf")
    d = g.review(r.thread_id, {"action": "correct", "reviewer": "asha", "reason": "I think it is this", "corrections": {"total": "$777.77"}})
    assert d.status is Status.REVIEW and "UNGROUNDED_FIELD" in codes(d)
    assert g.pending(r.thread_id) is not None


def test_a_correction_that_clears_the_data_gates_is_approved_and_not_flagged_as_its_own_duplicate():
    # the model misread a digit and the repair loop is off, so a person fixes it; the re-assessment must not collide with the
    # row this same document already has in the ledger
    g = flow(Scripted(first=flip_total_digit), human=True, cfg=Config(max_repairs=0))
    r = g.run(CORPUS / "01_acme_clean.pdf")
    assert r.awaiting_review and "UNGROUNDED_FIELD" in codes(r.decision)
    d = g.review(r.thread_id, {"action": "correct", "reviewer": "asha", "reason": "read from the page", "corrections": {"total": "$1,100.52"}})
    assert d.status is Status.APPROVED and d.reviewed_by == "asha" and "apply_correction" in d.trail
    assert g.pending(r.thread_id) is None


def test_reject_is_always_allowed_and_recorded():
    g = flow(human=True)
    r = g.run(CORPUS / "06_acme_math_error.pdf")
    d = g.review(r.thread_id, {"action": "reject", "reviewer": "asha", "reason": "vendor to reissue"})
    assert d.status is Status.REJECTED and d.review_note == "vendor to reissue" and g.pending(r.thread_id) is None


def test_a_waiting_invoice_resent_is_caught_as_a_duplicate():
    g = flow(human=True)
    g.run(CORPUS / "12_zenith_round_new_vendor.pdf")
    assert g.run(CORPUS / "12_zenith_round_new_vendor.pdf").decision.status is Status.DUPLICATE


def test_every_waiting_item_has_its_own_thread_and_is_listed():
    g = flow(human=True)
    a, b = g.run(CORPUS / "06_acme_math_error.pdf"), g.run(CORPUS / "12_zenith_round_new_vendor.pdf")
    assert a.thread_id != b.thread_id
    listed = {p["thread_id"]: p for p in g.pending_reviews()}
    assert set(listed) == {a.thread_id, b.thread_id} and listed[a.thread_id]["options"]["can_approve"] is False
    with pytest.raises(KeyError):
        g.review("no-such-thread", ok())


# ---- durability --------------------------------------------------------------------------------------------------------------
def test_a_paused_review_survives_a_real_restart_even_under_strict_deserialization(tmp_path):
    """Two separate processes, the second with LANGGRAPH_STRICT_MSGPACK=true (what a future LangGraph does by default: refuse to
    rebuild any type not on the allowlist). Without the allowlist in durable_checkpointer this fails."""
    import os
    import subprocess
    import sys
    helper = str(Path(__file__).with_name("_restart_strict.py"))
    env = {**os.environ, "LANGGRAPH_STRICT_MSGPACK": "true"}
    first = subprocess.run([sys.executable, helper, "pause", str(tmp_path)], capture_output=True, text=True, env=env, timeout=60)
    assert first.returncode == 0, first.stderr[-600:]
    tid = first.stdout.strip().splitlines()[-1]
    second = subprocess.run([sys.executable, helper, "resume", str(tmp_path), tid], capture_output=True, text=True, env=env, timeout=60)
    assert second.returncode == 0, second.stderr[-600:]
    for out in (first.stderr, second.stderr):  # strict mode logs, then degrades instead of crashing, so look for the message itself
        assert "Blocked deserialization" not in out and "unregistered type" not in out, out[-600:]
    assert second.stdout.strip().splitlines()[-1] == "approved"
    assert VendorMemory(tmp_path / "v.json").known("BluePeak Industrial Supply Inc")
    rows = [json.loads(x) for x in (tmp_path / "a.jsonl").read_text().splitlines()]
    assert [r["status"] for r in rows] == ["needs_review", "approved"] and rows[-1]["reviewed_by"] == "asha"


# ---- concurrency ---------------------------------------------------------------------------------------------------------------
class SlowLedger(Ledger):
    """Widens the check-then-commit window so a missing lock shows up every time instead of once in a thousand runs."""
    def check(self, *a, **k):
        out = super().check(*a, **k)
        time.sleep(0.05)
        return out


def test_the_same_invoice_uploaded_concurrently_is_approved_exactly_once():
    g = GraphInvoiceFlow(TextLayerExtractor(), Config(), SlowLedger(), memory(), None, TODAY)
    out = []
    ts = [threading.Thread(target=lambda: out.append(g.process(CORPUS / "01_acme_clean.pdf").status.value)) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(out) == ["approved", "duplicate", "duplicate", "duplicate"]


# ---- the policy itself (pure) -----------------------------------------------------------------------------------------------
def I(code, sev="block"):
    return Issue(code, "f", sev, "m")


@pytest.mark.parametrize("decision,issues,msg", [
    ({"action": "maybe", "reviewer": "a", "reason": "long enough"}, [], "action must be"),
    ({"action": "approve", "reviewer": " ", "reason": "long enough"}, [I("NEW_VENDOR")], "named reviewer"),
    ({"action": "approve", "reviewer": "a", "reason": "ok"}, [I("NEW_VENDOR")], "reason"),
    ({"action": "approve", "reviewer": "a", "reason": "long enough"}, [I("TOTAL_MISMATCH")], "cannot approve"),
    ({"action": "approve", "reviewer": "a", "reason": "long enough"}, [I("NEW_VENDOR"), I("UNGROUNDED_FIELD")], "cannot approve"),
    ({"action": "approve", "reviewer": "a", "reason": "long enough", "callback_verified": "yes"}, [I("BANK_CHANGED")], "callback_verified"),
    ({"action": "correct", "reviewer": "a", "reason": "long enough"}, [I("MISSING_FIELD")], "non-empty"),
    ({"action": "correct", "reviewer": "a", "reason": "long enough", "corrections": {"lines": "x"}}, [I("MISSING_FIELD")], "cannot be corrected"),
    ({"action": "correct", "reviewer": "a", "reason": "long enough", "corrections": {"total": 12}}, [I("TOTAL_MISMATCH")], "exactly as printed"),
])
def test_policy_refuses(decision, issues, msg):
    with pytest.raises(ReviewPolicyError, match=msg):
        check_decision(decision, issues)


def test_policy_allows_the_legitimate_paths():
    assert check_decision({"action": "approve", "reviewer": "a", "reason": "long enough"}, [I("NEW_VENDOR"), I("ROUND_AMOUNT")])["action"] == "approve"
    assert check_decision({"action": "approve", "reviewer": "a", "reason": "long enough", "callback_verified": True}, [I("BANK_CHANGED")])["callback_verified"]
    assert check_decision({"action": "reject", "reviewer": "a", "reason": "long enough"}, [I("TOTAL_MISMATCH")])["action"] == "reject"
    assert options_for([I("TOTAL_MISMATCH"), I("NEW_VENDOR")])["must_correct_or_reject"] == ["TOTAL_MISMATCH"]
    assert options_for([I("NEW_VENDOR"), I("X", "warn")])["can_approve"] is True


def test_the_graph_renders_and_has_the_expected_nodes():
    nodes = set(flow(human=True).graph.get_graph().nodes)
    assert {"ingest", "extract", "assess", "repair", "commit_review", "human_review", "apply_correction", "commit_human_approved",
            "commit_rejected", "commit_approved", "commit_duplicate", "commit_failed"} <= nodes
    assert "assess" in flow(human=True).mermaid()


# ---- unreadable files reach the queue; the ledger holds one row per document with its current status ----------------------
def no(**kw):
    return {"action": "reject", "reviewer": "asha", "reason": "vendor to reissue", **kw}


def statuses(g):
    return [r["status"] for r in g.ledger.rows]


def test_an_unreadable_file_waits_in_the_queue_and_can_only_be_rejected(tmp_path):
    bad = tmp_path / "broken.pdf"
    bad.write_bytes(b"not a pdf at all")
    g = flow(human=True)
    r = g.run(bad)
    assert r.awaiting_review and [p["thread_id"] for p in g.pending_reviews()] == [r.thread_id]
    opts = g.pending(r.thread_id)["options"]
    assert opts["can_approve"] is False and opts["can_correct"] is False
    with pytest.raises(ReviewPolicyError, match="cannot approve"):
        g.review(r.thread_id, ok())
    with pytest.raises(ReviewPolicyError, match="cannot be corrected"):
        g.review(r.thread_id, {"action": "correct", "reviewer": "asha", "reason": "typed it in", "corrections": {"total": "1"}})
    assert g.review(r.thread_id, no()).status is Status.REJECTED and g.pending_reviews() == [] and g.ledger.rows == []


@pytest.mark.parametrize("name,decision,final", [
    ("12_zenith_round_new_vendor.pdf", ok(), "approved"),
    ("06_acme_math_error.pdf", no(), "rejected"),
])
def test_the_ledger_shows_the_reviewers_decision(tmp_path, name, decision, final):
    g = GraphInvoiceFlow(TextLayerExtractor(), Config(), Ledger(tmp_path / "l.jsonl"), memory(), None, TODAY, human_review=True)
    r = g.run(CORPUS / name)
    assert statuses(g) == ["needs_review"]
    g.review(r.thread_id, decision)
    assert statuses(g) == [final]
    assert [x["status"] for x in Ledger(tmp_path / "l.jsonl").rows] == [final]  # and after a restart


def test_corrections_update_the_documents_row_instead_of_adding_rows():
    g = flow(Scripted(first=flip_total_digit), human=True, cfg=Config(max_repairs=0))
    r = g.run(CORPUS / "01_acme_clean.pdf")
    fix = lambda v: {"action": "correct", "reviewer": "asha", "reason": "read from the page", "corrections": {"total": v}}
    g.review(r.thread_id, fix("$777.77"))
    assert statuses(g) == ["needs_review"]
    g.review(r.thread_id, fix("$1,100.52"))
    assert statuses(g) == ["approved"] and g.ledger.rows[0]["total"] == "1100.52"


def test_a_correction_that_turns_out_to_be_a_duplicate_is_marked_so_in_the_ledger():
    g = flow(Scripted(first=lambda raw: {**raw, "invoice_number": None}), human=True, cfg=Config(max_repairs=0))
    r = g.run(CORPUS / "01_acme_clean.pdf")
    number = TextLayerExtractor().extract(CORPUS / "01_acme_clean.pdf")["invoice_number"]
    g.ledger.rows.append({**g.ledger.rows[0], "sha256": "other", "file": "earlier.pdf", "number": norm_number(number)})
    d = g.review(r.thread_id, {"action": "correct", "reviewer": "asha", "reason": "read from the page", "corrections": {"invoice_number": number}})
    assert d.status is Status.DUPLICATE and statuses(g) == ["duplicate", "needs_review"]
