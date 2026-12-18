"""Showcase demo: runs real scenarios through the InvoiceFlow LangGraph and writes ONE self-contained HTML report.

    python demo/run_demo.py            ->  demo/out/invoiceflow_langgraph_demo.html   (open it in a browser; no server, no network)

What is real: the documents (14 synthetic invoices with real PDF text layers), the rule-based reader, every gate, the ledger,
vendor memory, the audit log, the SQLite checkpoint, the review policy and the graph. What is SCRIPTED and labelled as such in the
report: the "model" mistakes in the repair scenarios, which wrap the free reader so no LLM is called and no money is spent."""
import json
import shutil
import sys
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from invoiceflow.audit import AuditLog  # noqa: E402
from invoiceflow.config import Config  # noqa: E402
from invoiceflow.extractors import TextLayerExtractor  # noqa: E402
from invoiceflow.graph import GraphInvoiceFlow, durable_checkpointer  # noqa: E402
from invoiceflow.ledger import Ledger  # noqa: E402
from invoiceflow.normalize import norm_number, normalize_vendor  # noqa: E402
from invoiceflow.review import ReviewPolicyError  # noqa: E402
from invoiceflow.validate import VendorMemory  # noqa: E402

CORPUS = ROOT / "samples" / "corpus"
OUT = ROOT / "demo" / "out"
TODAY = date(2026, 11, 6)
SEED = [("Acme Web Services Ltd", "GB29NWBK60161331926819"), ("Nordlicht Software GmbH", "DE89370400440532013000"),
        ("BluePeak Industrial Supply Inc", "US64SVBKUS6S3300958879"), ("Harbor Logistics Pvt Ltd", "IN2200123456789"),
        ("Cedar & Pine Design Ltd", "GB82WEST12345698765432")]


class ScriptedModel:
    """SIMULATED model misbehaviour wrapped around the free text-layer reader. No LLM call is made."""
    can_repair = True

    def __init__(self, first=None, second=None):
        self.base, self.first, self.second, self.repairs = TextLayerExtractor(), first, second, []

    def extract(self, path):
        raw = self.base.extract(path)
        return self.first(raw) if self.first else raw

    def re_extract(self, path, failures):
        self.repairs.append(failures)
        raw = self.base.extract(path)
        return self.second(raw) if self.second else raw


def misread_last_digit(raw):
    t = raw["total"]
    i = max(k for k, c in enumerate(t) if c.isdigit())
    raw["total"] = t[:i] + str((int(t[i]) + 3) % 10) + t[i + 1:]
    return raw


def invent_consistent_numbers(raw):
    raw["total"], raw["subtotal"] = "$2,000.00", "$1,918.48"
    return raw


def blocking(d):
    return [f"{i.code}: {i.message}" for i in d.issues if i.severity == "block"]


class Scenario:
    def __init__(self, sid, title, file, story, simulated=False):
        self.d = {"id": sid, "title": title, "file": file, "story": story, "simulated": simulated, "events": [], "trail": [], "final": ""}

    def ev(self, kind, text, **extra):
        self.d["events"].append({"kind": kind, "text": text, **extra})

    def done(self, decision):
        self.d["trail"] = list(decision.trail)
        self.d["final"] = decision.status.value
        self.d["reviewed_by"] = decision.reviewed_by
        return self.d


def boot(data: Path):
    """A 'process': everything rebuilt from files, exactly what happens after a restart."""
    mem = VendorMemory(data / "vendors.json")
    return GraphInvoiceFlow(TextLayerExtractor(), Config(), Ledger(data / "ledger.jsonl"), mem, AuditLog(data / "audit.jsonl"), TODAY,
                            human_review=True, checkpointer=durable_checkpointer(data / "reviews.sqlite"))


def main():
    work = Path(tempfile.mkdtemp(prefix="invoiceflow_demo_"))
    data = work / "data"
    data.mkdir()
    flow = boot(data)
    for v, b in SEED:
        flow.approve_vendor(v, b)
    scen = []
    ok = lambda **kw: {"action": "approve", "reviewer": "asha.k", "reason": "checked against the purchase order", **kw}

    # 1 clean ------------------------------------------------------------------------------------------------------------------
    s = Scenario("clean", "A clean invoice goes straight through", "01_acme_clean.pdf",
                 "Known vendor, arithmetic adds up, every value appears in the document text. No model re-read, no human.")
    r = flow.run(CORPUS / s.d["file"])
    s.ev("system", f"Every gate passed: {r.decision.invoice.vendor}, invoice {r.decision.invoice.invoice_number}, total {r.decision.invoice.total}.")
    s.ev("system", "Committed once: ledger row, vendor memory, audit row.")
    scen.append(s.done(r.decision))

    # 2 misread digit -> one repair ---------------------------------------------------------------------------------------------
    s = Scenario("repair", "The model misreads a digit: one targeted re-read fixes it", "05_cedar_vat.pdf",
                 "SIMULATED: the first reading has one wrong digit in the total. The gates notice; the model is told WHICH field failed "
                 "(never what it should be) and re-reads once. The same gates judge the new reading.", simulated=True)
    flow.extractor = ScriptedModel(first=misread_last_digit)
    r = flow.run(CORPUS / s.d["file"])
    first_block = r.history[0]["blocking"]
    s.ev("model", "First reading: the total has a wrong last digit.")
    s.ev("gate", "Gates blocked it: " + ", ".join(first_block))
    s.ev("system", f"Repair told the model only the failing fields: {sorted({f['field'] for f in flow.extractor.repairs[0]})}. Re-read once.")
    s.ev("gate", f"Re-assessed by the same gates: blocking now = {r.history[-1]['blocking'] or 'none'}. Fields the re-read changed: {r.history[1].get('changed')}.")
    scen.append(s.done(r.decision))

    # 3 liar repair ------------------------------------------------------------------------------------------------------------
    s = Scenario("liar", "A repair that invents numbers cannot launder them", "04_harbor_discount.pdf",
                 "SIMULATED: first reading is wrong, and the re-read answers with a made-up total and a matching subtotal so the arithmetic "
                 "works. The grounding gate checks the numbers exist in the document. They do not.", simulated=True)
    flow.extractor = ScriptedModel(first=misread_last_digit, second=invent_consistent_numbers)
    r = flow.run(CORPUS / s.d["file"])
    s.ev("model", "First reading wrong; the single allowed re-read returns $2,000.00 / $1,918.48 (arithmetically consistent, but invented).")
    s.ev("gate", "Gates after the re-read: " + "; ".join(blocking(r.decision)))
    s.ev("system", "No second repair (bounded at one). Parked in the review queue; resend would be caught as a duplicate.")
    tid = r.thread_id
    try:
        flow.review(tid, ok())
    except ReviewPolicyError as e:
        s.ev("policy", f"A reviewer clicks Approve. Refused: {e}")
    d = flow.review(tid, {"action": "reject", "reviewer": "asha.k", "reason": "numbers not on the document; ask vendor to resend"})
    s.ev("human", "Reviewer rejects with a reason. Recorded in the audit log.")
    scen.append(s.done(d))
    flow.extractor = TextLayerExtractor()

    # 4 duplicate ---------------------------------------------------------------------------------------------------------------
    s = Scenario("duplicate", "A byte-identical resend is stopped without any model call", "09_acme_exact_duplicate.pdf",
                 "Same file as invoice 1, sent again. Detected by the document hash before anything is paid twice.")
    r = flow.run(CORPUS / s.d["file"])
    s.ev("gate", "; ".join(blocking(r.decision)))
    scen.append(s.done(r.decision))

    # 5 bank change -------------------------------------------------------------------------------------------------------------
    s = Scenario("bank", "Changed bank details: a click is not enough", "11_bluepeak_bank_change.pdf",
                 "The classic payment-fraud pattern. A reviewer may acknowledge the risk, but only with a recorded callback to the vendor.")
    r = flow.run(CORPUS / s.d["file"])
    s.ev("gate", "; ".join(blocking(r.decision)))
    s.ev("system", "Waiting in the queue. Options shown to the reviewer: " + json.dumps(flow.pending(r.thread_id)["options"]["needs_callback"]) + " needs callback_verified.")
    try:
        flow.review(r.thread_id, ok())
    except ReviewPolicyError as e:
        s.ev("policy", f"Approve without a callback. Refused: {e}")
    d = flow.review(r.thread_id, ok(reason="phoned vendor on the number held in the vendor master", callback_verified=True))
    s.ev("human", "Approve with callback_verified=true. Vendor memory now holds the confirmed account.")
    scen.append(s.done(d))

    # 6 math error --------------------------------------------------------------------------------------------------------------
    s = Scenario("math", "Wrong arithmetic on the document: approval is not an option", "06_acme_math_error.pdf",
                 "The printed total is 90.00 too high. Approving would export wrong data, so the only ways forward are a correction that passes the gates or a rejection.")
    r = flow.run(CORPUS / s.d["file"])
    s.ev("gate", "; ".join(blocking(r.decision)))
    opts = flow.pending(r.thread_id)["options"]
    s.ev("system", f"Reviewer sees: can_approve={opts['can_approve']}, must correct or reject: {opts['must_correct_or_reject']}.")
    try:
        flow.review(r.thread_id, ok())
    except ReviewPolicyError as e:
        s.ev("policy", f"Approve. Refused: {e}")
    d = flow.review(r.thread_id, {"action": "reject", "reviewer": "asha.k", "reason": "vendor to issue a corrected invoice"})
    s.ev("human", "Rejected with a reason.")
    scen.append(s.done(d))

    # 7 human correction, re-gated -----------------------------------------------------------------------------------------------
    s = Scenario("correct", "A human correction goes back through the gates", "02_nordlicht_eu.pdf",
                 "SIMULATED misread with the repair loop switched off, so a person fixes it. A made-up correction is refused by the grounding "
                 "gate; the value actually printed on the page passes.", simulated=True)
    flow.extractor, flow.cfg = ScriptedModel(first=misread_last_digit), Config(max_repairs=0)
    r = flow.run(CORPUS / s.d["file"])
    s.ev("gate", "; ".join(blocking(r.decision)))
    printed = TextLayerExtractor().extract(CORPUS / s.d["file"])["total"]
    d = flow.review(r.thread_id, {"action": "correct", "reviewer": "asha.k", "reason": "typed from the page", "corrections": {"total": "EUR 777,77"}})
    s.ev("human", "Reviewer types a total of EUR 777,77 (not on the document).")
    s.ev("gate", "Re-assessed by the same gates: " + "; ".join(blocking(d)) + ". Back in the queue, nothing approved.")
    d = flow.review(r.thread_id, {"action": "correct", "reviewer": "asha.k", "reason": "re-read the PDF carefully", "corrections": {"total": printed}})
    s.ev("human", f"Reviewer corrects to the printed value: {printed}.")
    s.ev("gate", "Re-assessed: all gates pass. Approved, attributed to the reviewer. Its own earlier ledger row is not mistaken for a duplicate.")
    scen.append(s.done(d))
    flow.extractor, flow.cfg = TextLayerExtractor(), Config()

    # 8 restart --------------------------------------------------------------------------------------------------------------------
    s = Scenario("restart", "A review waits through a process restart", "12_zenith_round_new_vendor.pdf",
                 "New vendor and a round amount: the system is right to ask a person. The app is then 'restarted' (all objects rebuilt from "
                 "the SQLite checkpoint and the JSONL files) before the reviewer answers.")
    r = flow.run(CORPUS / s.d["file"])
    s.ev("gate", "; ".join(blocking(r.decision)))
    s.ev("system", f"Paused. thread_id={r.thread_id[:8]}... saved to reviews.sqlite.")
    del flow
    flow = boot(data)
    s.ev("system", f"PROCESS RESTARTED. New app sees {len(flow.pending_reviews())} waiting review(s): {[p['file'] for p in flow.pending_reviews()]}.")
    d = flow.review(r.thread_id, ok(reason="new supplier onboarded by procurement, PO 4471"))
    s.ev("human", "Reviewer approves the risk flags; resumed exactly where it stopped.")
    scen.append(s.done(d))

    # 9 corrupt file ----------------------------------------------------------------------------------------------------------------
    s = Scenario("corrupt", "A corrupt upload is a review item, never a crash", "(corrupt bytes named broken.pdf)",
                 "The reader raises. The graph records a plain reason and puts the file in the review queue. There is no data to "
                 "approve or correct, so the reviewer rejects it and asks for a readable copy.")
    bad = work / "broken.pdf"
    bad.write_bytes(b"this is not a pdf")
    r = flow.run(bad)
    s.ev("gate", "; ".join(blocking(r.decision)))
    s.ev("system", "Waiting in the review queue. Allowed: reject only.")
    d = flow.review(r.thread_id, {"action": "reject", "reviewer": "asha.k", "reason": "file is damaged, ask the vendor to resend"})
    s.ev("human", "Reviewer rejects it; a readable copy can be uploaded as a new document.")
    scen.append(s.done(d))

    audit_rows = [json.loads(x) for x in (data / "audit.jsonl").read_text().splitlines()]

    # batch scorecard on a fresh in-memory system -----------------------------------------------------------------------------------
    truth = json.loads((ROOT / "samples" / "truth.json").read_text(encoding="utf-8"))
    mem = VendorMemory()
    for v, b in SEED:
        mem.remember(v, b)
    batch = GraphInvoiceFlow(TextLayerExtractor(), Config(), Ledger(), mem, None, TODAY)
    rows, wrong_approved = [], 0
    for d in batch.process_folder(CORPUS):
        exp = truth[d.file]["expected_status"]
        t = truth[d.file]
        if d.status.value == "approved" and (normalize_vendor(d.invoice.vendor) != normalize_vendor(t["vendor"])
                                             or norm_number(d.invoice.invoice_number) != norm_number(t["invoice_number"])
                                             or d.invoice.total != Decimal(t["total"])):
            wrong_approved += 1  # same definition as eval.py: wrong vendor, number or total that reached "approved"
        rows.append({"file": d.file, "expected": exp, "got": d.status.value, "match": exp == d.status.value, "why": truth[d.file]["why"],
                     "codes": sorted({i.code for i in d.issues if i.severity == "block"})})
    data_out = {"scenarios": scen, "batch": rows, "wrong_approved": wrong_approved, "audit": audit_rows[-8:], "generated": str(date.today())}
    OUT.mkdir(parents=True, exist_ok=True)
    html = (Path(__file__).with_name("template.html").read_text(encoding="utf-8")
            .replace("__DATA__", json.dumps(data_out).replace("</", "<\\/")))
    target = OUT / "invoiceflow_langgraph_demo.html"
    target.write_text(html, encoding="utf-8")

    # terminal summary --------------------------------------------------------------------------------------------------------------
    print(f"\nScenarios ({len(scen)}):")
    for d in scen:
        print(f"  {d['id']:<10} {d['final']:<13} {' > '.join(d['trail'][-6:])}")
    print(f"\nBatch: {sum(r['match'] for r in rows)}/{len(rows)} routed as expected; wrong-data approvals: {wrong_approved}")
    print(f"Report: {target}")
    shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
