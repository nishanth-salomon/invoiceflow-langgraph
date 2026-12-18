# Architecture review: the two LangGraph builds

Scope: `projects/ask-my-shop-langgraph` (RAG pipeline as a graph) and `freelance/invoice-extractor-langgraph` (invoice extraction as a graph).
Method: read both as a reviewer would, then try to break them. Every finding below has the test that now guards it, and the
guard was checked by **mutation**: I reintroduced the bug on purpose and confirmed the test fails.

## 1. Findings in the first build (Ask-My-Shop graph) and what changed

| # | Finding | Severity | Fix | Guard |
|---|---|---|---|---|
| A1 | Checkpoints held my dataclasses (`Route`, `Hit`, `Answer`, `Verdict`, `Result`) with no serializer allowlist. LangGraph already warns these "will be blocked in a future version"; an upgrade would strand every waiting review. | High | `durable_checkpointer()` with an explicit `allowed_msgpack_modules` list | Restart test in two real processes under `LANGGRAPH_STRICT_MSGPACK=true`; fails without the allowlist |
| A2 | `ask(thread_id="default")`: a second question on the same thread **silently overwrote the first question's pending review**. | High | Unique thread per run (returned on `Result.thread_id`); a thread that is still waiting is refused | `test_each_human_review_run_gets_its_own_thread...` |
| A3 | Human review used an in-memory checkpointer only: pause lost on restart. | Medium | SQLite helper (above); memory stays the default for tests only | same restart test |
| A4 | State carries domain objects instead of plain data. Works with the allowlist, but couples the checkpoint format to class definitions. | Low, open | Not changed. A leaner state (ids and scalars) is the cleaner long-term shape | n/a |
| A5 | No per-node timeout or retry policy; relies on the LLM client's internal retries. | Low, open | Not changed | n/a |

## 2. What the second build (InvoiceFlow graph) does differently, and why

Design rules, each enforced by a test (`tests/test_graph.py`, `test_graph_api.py`):

1. **The model proposes; one function decides.** `assess` is the only source of a verdict and reuses the original `normalise`/`validate`/`Ledger.check`. A parity test runs all 14 corpus files through the plain `Pipeline` and the graph and compares every field, issue, audit row, ledger row and vendor-memory entry. The plain pipeline stays in the repo as the reference oracle.
2. **Pure nodes read, commit nodes write.** Ledger, vendor memory and audit change only in `commit_*`, once per run. A resume or retry cannot double-record.
3. **Bounded, honest self-correction.** After a *data* gate fails (arithmetic, grounding, consensus, missing field) the extractor gets **one** re-read. It is told which fields failed, never what they should be (a model handed the arithmetic target will bend a number until the sum works). The same gates judge the new reading, so a repair that invents consistent numbers is still caught by grounding (tested). Risk flags (bank change, new vendor, duplicates) never trigger a model re-read.
4. **A person can acknowledge risk but cannot approve bad data.** `review.py` is a pure policy: risk flags are overridable; data-gate failures need a *correction that passes the gates again* or a rejection. A changed bank account additionally needs `callback_verified`. A refused decision is rejected before anything is resumed, so the item stays queued.
5. **Durable state.** SQLite checkpoint with a type allowlist; a paused review survives a process restart (tested under strict deserialization).
6. **One lock from ledger check to commit.** Otherwise two uploads of one invoice can both be approved.

Also: unique thread id per run; a document waiting for review is already in the ledger, so a resend is flagged as a duplicate while it waits; an unreadable file waits in the review queue (it can only be rejected) instead of crashing.

Fixed on 2026-12-16, after a later probe of this build: unreadable files were marked `needs_review` but never entered the queue; the ledger kept `needs_review` after a reviewer decided; a failed correction added a second ledger row. Each now has a test that failed before the fix.

## 3. Defects found in my own work while building (the useful part)

| Defect | How it was found | Lesson |
|---|---|---|
| `pending_reviews()` **deadlocked** on the SQLite saver: it iterated the saver's cursor and called `get_state` inside the loop; the saver's lock is not re-entrant. | The durable restart test hung. The in-memory saver had hidden it. | Test against the *production* store, not only the convenient one. |
| After a human correction the document was flagged **a duplicate of itself** (its own parked ledger row matched its own hash). | Designed for up front (`ignore_sha`), then pinned by a test. | A re-assessment must exclude the run's own earlier writes. |
| My first **concurrency test passed with the lock removed.** The delay sat before the ledger check, so the race window never opened. | Mutation check M1 survived. | A test that cannot fail is worse than no test. Widened the window (`SlowLedger`); now fails without the lock. |
| My first **restart "no warnings" test passed without the allowlist**, twice: first because the warning goes through `logging` not `warnings`, then because LangGraph de-duplicates it once per process. | Mutation check survived, twice. | Test the outcome in a fresh process under the strict mode a future version will enforce, and assert on the "Blocked deserialization" message (strict mode degrades with a log line rather than crashing). |
| One weak test "corrected" a wrong total by re-submitting the same wrong value. | Re-read my own test. | Deleted; replaced by scenarios where the correction is checkable against the page. |

Mutation results, final: Ask-My-Shop graph, 3 injected routing bugs caught + allowlist removal caught; InvoiceFlow graph, 6 injected bugs caught (no lock, unbounded repair, humans may approve a total mismatch, own ledger row not ignored, parked item not recorded, callback not required) + allowlist removal caught.

## 4. Decisions and trade-offs

- **Why a graph for InvoiceFlow, when it was a four-step function?** For the plain batch path the graph is *not* worth it (parity test proves identical decisions; the plain pipeline is shorter). It earns its place through three things the function could not do without hand-built machinery: a pause that survives a restart, a bounded repair loop with a recorded history, and a per-document trail of nodes in the audit log.
- **Human correction scope.** Header fields only, and a correction must match text printed on the page (grounding applies). This is deliberate: it stops a reviewer typo or a rubber-stamp from exporting wrong data, at the cost of not being able to key in values the page does not show.
- **Rejected invoices stay in the ledger**, so a vendor's resend with the same number is a duplicate until someone clears it. Safe, but needs a "release" action.

## 5. Known limits (not hidden)

- **Reviewer identity is self-declared** in the request body and the API token is shared. In production the reviewer must come from authentication, and approver and uploader should differ.
- **Single process and a process lock.** Scale-out needs a shared ledger with a unique constraint on the document hash (idempotency key) and a Postgres checkpointer; the graph shape does not change.
- **No SLA handling** for reviews that wait too long, no notification when something is queued.
- **Ambiguous dates and amounts** cannot be resolved in the queue yet (needs a reviewer-chosen locale rather than a verbatim correction).
- **The model path is unchanged and unverified on this build.** The repair re-read for the Claude and GPT readers is tested with a fake client only; no live run was made, and no cost was incurred. The synthetic corpus was written by the same person who wrote the rules.
- Ask-My-Shop graph: parity is proven on scripted fakes, not on the live 77-question evaluation.

## 6. What I would do next

1. Put reviewer identity behind real auth and separate uploader from approver.
2. Postgres ledger and checkpointer; make `sha256` a unique key so the lock becomes a constraint.
3. One live run of the repair path on a handful of real scans, with cost stated first, to measure how often a re-read helps and how often it is blocked.
4. Add reviewer-chosen locale for ambiguous dates; add a "release from ledger" action for rejected invoices.
