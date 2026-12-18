"""Review-queue HTTP API: real rule-based reader on the synthetic corpus, temp data dir, no network."""
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from invoiceflow.extractors import TextLayerExtractor
from invoiceflow.graph_api import create_graph_app

CORPUS = Path(__file__).resolve().parents[1] / "samples" / "corpus"
TODAY = date(2026, 11, 6)
VENDORS = [("Acme Web Services Ltd", "GB29NWBK60161331926819"), ("BluePeak Industrial Supply Inc", "US64SVBKUS6S3300958879")]


def make(tmp_path, token=None):
    c = TestClient(create_graph_app(TextLayerExtractor(), "text-layer", tmp_path, token=token, today=TODAY))
    h = {"Authorization": f"Bearer {token}"} if token else {}
    for n, b in VENDORS:
        assert c.post("/vendors/approve", json={"name": n, "bank": b}, headers=h).status_code == 200
    return c, h


def send(c, name, h=None):
    return c.post("/invoices", files={"file": (name, (CORPUS / name).read_bytes(), "application/pdf")}, headers=h or {})


def test_clean_invoice_is_approved_and_shows_its_path(tmp_path):
    c, h = make(tmp_path)
    j = send(c, "01_acme_clean.pdf").json()
    assert j["status"] == "approved" and j["awaiting_review"] is False and j["trail"][-1] == "commit_approved"
    assert j["invoice"]["total"] == "1100.52" and isinstance(j["invoice"]["total"], str)  # exact string, never a float


def test_a_flagged_invoice_waits_in_the_queue_with_what_the_reviewer_may_do(tmp_path):
    c, h = make(tmp_path)
    j = send(c, "11_bluepeak_bank_change.pdf").json()
    assert j["status"] == "needs_review" and j["awaiting_review"] is True
    q = c.get("/reviews").json()
    assert [x["thread_id"] for x in q] == [j["thread_id"]]
    assert q[0]["options"]["can_approve"] is True and q[0]["options"]["needs_callback"] == ["BANK_CHANGED"]
    assert c.get("/health").json()["waiting_reviews"] == 1


def test_policy_refusals_are_422_and_leave_the_item_waiting(tmp_path):
    c, h = make(tmp_path)
    tid = send(c, "11_bluepeak_bank_change.pdf").json()["thread_id"]
    r = c.post(f"/reviews/{tid}", json={"action": "approve", "reviewer": "asha", "reason": "looks fine to me"})
    assert r.status_code == 422 and "callback_verified" in r.json()["detail"]
    assert len(c.get("/reviews").json()) == 1
    r = c.post(f"/reviews/{tid}", json={"action": "approve", "reviewer": "asha", "reason": "phoned vendor on known number", "callback_verified": True})
    assert r.status_code == 200 and r.json()["status"] == "approved" and r.json()["reviewed_by"] == "asha" and r.json()["awaiting_review"] is False
    assert c.get("/reviews").json() == []
    assert c.post(f"/reviews/{tid}", json={"action": "reject", "reviewer": "asha", "reason": "second thoughts"}).status_code == 404  # decided once


def test_a_data_failure_cannot_be_approved_through_the_api(tmp_path):
    c, h = make(tmp_path)
    tid = send(c, "06_acme_math_error.pdf").json()["thread_id"]
    r = c.post(f"/reviews/{tid}", json={"action": "approve", "reviewer": "asha", "reason": "it is fine, trust me"})
    assert r.status_code == 422 and "TOTAL_MISMATCH" in r.json()["detail"]
    r = c.post(f"/reviews/{tid}", json={"action": "reject", "reviewer": "asha", "reason": "ask vendor to reissue"})
    assert r.json()["status"] == "rejected"


def test_a_waiting_review_survives_an_app_restart(tmp_path):
    c1, _ = make(tmp_path)
    tid = send(c1, "11_bluepeak_bank_change.pdf").json()["thread_id"]
    c2, _ = make(tmp_path)  # a brand-new app over the same data directory
    assert [x["thread_id"] for x in c2.get("/reviews").json()] == [tid]
    r = c2.post(f"/reviews/{tid}", json={"action": "reject", "reviewer": "asha", "reason": "vendor to confirm in writing"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"


def test_a_resend_while_waiting_is_a_duplicate(tmp_path):
    c, _ = make(tmp_path)
    send(c, "11_bluepeak_bank_change.pdf")
    assert send(c, "11_bluepeak_bank_change.pdf").json()["status"] == "duplicate"


def test_validation_errors_and_auth(tmp_path):
    c, h = make(tmp_path, token="s3cret")
    assert c.get("/health").status_code == 200
    assert c.get("/reviews").status_code == 401 and send(c, "01_acme_clean.pdf").status_code == 401
    assert c.post("/reviews/x", json={"action": "approve"}, headers=h).status_code == 422                       # missing reviewer/reason
    assert c.post("/reviews/x", json={"action": "delete", "reviewer": "a", "reason": "long enough"}, headers=h).status_code == 422
    bad = c.post("/invoices", files={"file": ("x.exe", b"MZ", "application/octet-stream")}, headers=h)
    assert bad.status_code == 415
    assert c.post("/invoices", files={"file": ("x.pdf", b"", "application/pdf")}, headers=h).status_code == 400


def test_a_corrupt_file_is_a_review_item_not_a_500(tmp_path):
    c, h = make(tmp_path)
    r = c.post("/invoices", files={"file": ("bad.pdf", b"not a pdf", "application/pdf")})
    assert r.status_code == 200 and r.json()["status"] == "needs_review" and r.json()["awaiting_review"] is True
    assert r.json()["issues"][0]["code"] == "EXTRACTION_FAILED"
    assert [x["thread_id"] for x in c.get("/reviews").json()] == [r.json()["thread_id"]]
