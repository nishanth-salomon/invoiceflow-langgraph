"""HTTP service for the LangGraph build: upload, review queue, reviewer decisions.

  POST /invoices            upload one PDF/PNG/JPG -> the decision, the path it took through the graph, and `thread_id`.
                            `awaiting_review: true` means a person must decide before anything is exported or paid.
  GET  /reviews             everything waiting for a person, with what they may do about it (approve / correct / reject)
  POST /reviews/{thread}    a reviewer's decision. Refused (422) if the policy forbids it; the item then stays in the queue.
  POST /vendors/approve     record a vendor a human has checked
  GET  /health

Waiting reviews live in a SQLite checkpoint file inside INVOICEFLOW_DATA_DIR, next to the ledger, vendor memory and audit log,
so they survive a restart. Run:  uvicorn invoiceflow.graph_api:app   (same env vars as invoiceflow.api)."""
import os
import tempfile
import uuid
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from typing import Literal, Optional

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from .api import VendorIn, build_extractor, make_auth, read_upload
from .audit import AuditLog
from .config import load_config
from .graph import GraphInvoiceFlow, durable_checkpointer
from .ledger import Ledger
from .review import ReviewPolicyError
from .validate import VendorMemory


class ReviewIn(BaseModel):
    action: Literal["approve", "correct", "reject"]
    reviewer: str = Field(min_length=1, max_length=80)
    reason: str = Field(min_length=1, max_length=500)
    corrections: Optional[dict[str, str]] = None
    callback_verified: Optional[bool] = None


def _json(obj):
    return jsonable_encoder(obj, custom_encoder={Decimal: str})  # money stays an exact string, never a float


def create_graph_app(extractor, reader_name: str, data_dir, cfg=None, token: Optional[str] = None, today=None) -> FastAPI:
    app = FastAPI(title="InvoiceFlow (LangGraph)", version="2.0")
    data = Path(data_dir)
    data.mkdir(parents=True, exist_ok=True)
    flow = GraphInvoiceFlow(extractor, cfg or load_config(None), Ledger(data / "ledger.jsonl"), VendorMemory(data / "vendors.json"),
                            AuditLog(data / "audit.jsonl"), today, human_review=True, checkpointer=durable_checkpointer(data / "reviews.sqlite"))
    auth = make_auth(token)  # the flow serialises whole runs itself (one lock from ledger check to commit)

    @app.get("/health")
    def health():
        return {"status": "ok", "reader": reader_name, "waiting_reviews": len(flow.pending_reviews())}

    @app.post("/invoices", dependencies=[Depends(auth)])
    def upload(file: UploadFile = File(...)):
        body, suffix = read_upload(file)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"{uuid.uuid4().hex}{suffix}"
            path.write_bytes(body)
            r = flow.run(path)
        out = _json(asdict(r.decision))
        out.update(file=Path(file.filename).name, thread_id=r.thread_id, awaiting_review=r.awaiting_review, history=r.history)
        return out

    @app.get("/reviews", dependencies=[Depends(auth)])
    def reviews():
        return _json(flow.pending_reviews())

    @app.post("/reviews/{thread_id}", dependencies=[Depends(auth)])
    def decide(thread_id: str, body: ReviewIn):
        try:
            d = flow.review(thread_id, body.model_dump(exclude_none=True))
        except KeyError:
            raise HTTPException(404, "no review is waiting for that id (already decided, or never existed)")
        except ReviewPolicyError as exc:
            raise HTTPException(422, str(exc))
        out = _json(asdict(d))
        out["awaiting_review"] = flow.pending(thread_id) is not None  # a correction that still fails a gate returns to the queue
        out["thread_id"] = thread_id
        return out

    @app.post("/vendors/approve", dependencies=[Depends(auth)])
    def approve_vendor(v: VendorIn):
        flow.approve_vendor(v.name, v.bank.replace(" ", "").upper() if v.bank else None)
        return {"vendor": v.name, "remembered": True}

    return app


def __getattr__(name):  # `uvicorn invoiceflow.graph_api:app` builds the real app on first access only
    if name == "app":
        ext, name_ = build_extractor()
        return create_graph_app(ext, name_, os.environ.get("INVOICEFLOW_DATA_DIR", "out"), token=os.environ.get("INVOICEFLOW_API_TOKEN"))
    raise AttributeError(name)
