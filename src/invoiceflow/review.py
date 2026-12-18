"""Review policy: who may decide what. Pure functions, no I/O, so every rule is unit-testable.

The principle behind it: approving an invoice approves THE DATA THAT WILL BE EXPORTED. So a human may
  - acknowledge a RISK flag (new vendor, round amount, ...): the data is right, the question is whether to pay it;
  - NOT approve data that failed a DATA gate (arithmetic, grounding, consensus, dates, missing fields). The only way
    forward is a correction, and a correction goes back through the same gates, so a typo or an invented value is
    caught the same way a model's would be;
  - reject anything, always.
A file that could not be read has no data to approve or correct: it can only be rejected (then upload a readable copy).
A changed bank account is the classic payment-fraud pattern, so acknowledging it needs an out-of-band confirmation
(callback to the vendor on a known number) recorded as `callback_verified`."""
from __future__ import annotations

# Failures that a second model read could plausibly fix: the model may simply have misread. Ambiguity (dd/mm vs mm/dd) and
# risk flags are NOT here: reading the page again does not change what the page says.
REPAIRABLE = frozenset({"MISSING_FIELD", "LINE_MATH", "SUBTOTAL_MISMATCH", "TOTAL_MISMATCH", "UNGROUNDED_FIELD",
                       "CONSENSUS_MISMATCH", "LOW_CONFIDENCE"})

# Risk and policy flags a human may acknowledge with `approve`. Everything else that blocks is about the data itself.
OVERRIDABLE = frozenset({"NEW_VENDOR", "BANK_CHANGED", "ROUND_AMOUNT", "SCAN_POLICY", "NO_VERIFICATION", "NEAR_DUPLICATE", "LOW_CONFIDENCE"})

CALLBACK_REQUIRED = frozenset({"BANK_CHANGED"})

CORRECTABLE_FIELDS = ("vendor", "invoice_number", "invoice_date", "due_date", "currency", "subtotal", "tax", "discount", "total", "bank_account")

ACTIONS = ("approve", "correct", "reject")


class ReviewPolicyError(ValueError):
    """The decision is not allowed. Raised BEFORE anything is resumed or written, so the item stays in the queue."""


def blocking_codes(issues) -> list[str]:
    return sorted({i.code for i in issues if i.severity == "block"})


def options_for(issues) -> dict:
    """What a reviewer may do with this item. Shown to them, and re-checked on submit."""
    codes = blocking_codes(issues)
    data_codes = [c for c in codes if c not in OVERRIDABLE]
    return {"blocking": codes, "can_approve": not data_codes, "can_correct": "EXTRACTION_FAILED" not in codes,
            "must_correct_or_reject": data_codes,
            "needs_callback": sorted(set(codes) & CALLBACK_REQUIRED), "correctable_fields": list(CORRECTABLE_FIELDS)}


def check_decision(decision: dict, issues) -> dict:
    """Validate a reviewer's decision against the item's blocking issues; return it normalised or raise ReviewPolicyError."""
    if not isinstance(decision, dict):
        raise ReviewPolicyError("decision must be an object")
    action = decision.get("action")
    if action not in ACTIONS:
        raise ReviewPolicyError(f"action must be one of {list(ACTIONS)}")
    reviewer = str(decision.get("reviewer") or "").strip()
    reason = str(decision.get("reason") or "").strip()
    if not reviewer:
        raise ReviewPolicyError("a named reviewer is required")
    if len(reason) < 5:
        raise ReviewPolicyError("a reason of at least 5 characters is required")
    out = {"action": action, "reviewer": reviewer, "reason": reason}
    opts = options_for(issues)
    if action == "approve":
        if not opts["can_approve"]:
            way = "submit a correction or reject" if opts["can_correct"] else "reject it and upload a readable copy"
            raise ReviewPolicyError(f"cannot approve data that failed {opts['must_correct_or_reject']}: {way}")
        if opts["needs_callback"] and decision.get("callback_verified") is not True:
            raise ReviewPolicyError(f"{opts['needs_callback']} needs callback_verified=true (confirmed with the vendor on a known number)")
        out["callback_verified"] = decision.get("callback_verified") is True
    elif action == "correct":
        if not opts["can_correct"]:
            raise ReviewPolicyError("an unreadable file cannot be corrected: reject it and upload a readable copy")
        fixes = decision.get("corrections")
        if not isinstance(fixes, dict) or not fixes:
            raise ReviewPolicyError("corrections must be a non-empty object")
        bad = sorted(set(fixes) - set(CORRECTABLE_FIELDS))
        if bad:
            raise ReviewPolicyError(f"fields that cannot be corrected here: {bad}")
        clean = {}
        for k, v in fixes.items():
            if not isinstance(v, str) or not v.strip():
                raise ReviewPolicyError(f"correction for {k} must be the value exactly as printed on the document (a non-empty string)")
            clean[k] = v.strip()
        out["corrections"] = clean
    return out
