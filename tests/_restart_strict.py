"""Helper run in a FRESH process by test_graph.py: `pause <dir>` parks a review, `resume <dir> <thread>` resumes it in a new process.
Run under LANGGRAPH_STRICT_MSGPACK=true, where LangGraph refuses to rebuild any type that is not on the serializer allowlist."""
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "src")]
from invoiceflow.audit import AuditLog  # noqa: E402
from invoiceflow.config import Config  # noqa: E402
from invoiceflow.extractors import TextLayerExtractor  # noqa: E402
from invoiceflow.graph import GraphInvoiceFlow, durable_checkpointer  # noqa: E402
from invoiceflow.ledger import Ledger  # noqa: E402
from invoiceflow.validate import VendorMemory  # noqa: E402

phase, d = sys.argv[1], Path(sys.argv[2])
g = GraphInvoiceFlow(TextLayerExtractor(), Config(), Ledger(d / "l.jsonl"), VendorMemory(d / "v.json"), AuditLog(d / "a.jsonl"),
                     date(2026, 11, 6), human_review=True, checkpointer=durable_checkpointer(d / "cp.sqlite"))
if phase == "pause":
    g.memory.remember("BluePeak Industrial Supply Inc", "US64SVBKUS6S3300958879")
    print(g.run(HERE.parent / "samples" / "corpus" / "11_bluepeak_bank_change.pdf").thread_id)
else:
    pend = g.pending_reviews()
    assert [p["thread_id"] for p in pend] == [sys.argv[3]], pend
    print(g.review(sys.argv[3], {"action": "approve", "reviewer": "asha", "reason": "phoned vendor", "callback_verified": True}).status.value)
