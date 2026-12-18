# InvoiceFlow on LangGraph

Invoice extraction that does not trust itself, rebuilt as a LangGraph state machine with a human-review queue.
The original build ([`invoice-extractor`](https://github.com/nishanth-salomon/invoice-extractor)) is unchanged; this copy adds the graph, a review policy and an HTTP review queue.
The gates, ledger, extractors and export are reused, and the plain `Pipeline` stays here as the reference the graph is tested against.

**Open `demo/out/invoiceflow_langgraph_demo.html` in a browser** (no server, no network): nine replayable scenarios with the path through
the graph highlighted, the real gate messages, policy refusals and audit rows, plus a 14-invoice scorecard.

```
ingest -> extract -> assess --(exact duplicate)---------------------------> commit_duplicate
              |         |  \--(no blocking issue)-------------------------> commit_approved
              |         |   \--(data gate failed, repair left)--> repair --> assess   (at most max_repairs times)
              |         \--(blocking issue)--> commit_review --> [human_review] --approve--> commit_human_approved
              |                                                      |  \--reject-----> commit_rejected
              |                                                      \--correct--> apply_correction --> assess
              \--(reader raised)--> commit_failed --> [human_review] --reject--> commit_rejected
```

## What is in the box
| File | Role |
|---|---|
| `src/invoiceflow/graph.py` | the orchestrator; `GraphInvoiceFlow.run / review / pending_reviews`; `durable_checkpointer` |
| `src/invoiceflow/review.py` | pure review policy: who may decide what (risk flags vs data failures, bank-change callback) |
| `src/invoiceflow/graph_api.py` | HTTP: `POST /invoices`, `GET /reviews`, `POST /reviews/{thread_id}` (422 on policy refusal) |
| `src/invoiceflow/extractors.py` | + `re_extract` (one targeted re-read: names failing fields, never target values) |
| `demo/run_demo.py`, `demo/template.html` | generate the showcase page from real runs |
| `ARCHITECTURE-REVIEW.md` | findings, fixes, defects found in my own tests, decisions, limits |

## Run
```
pip install -r requirements.txt          # now includes langgraph + langgraph-checkpoint-sqlite
python -m pytest -q                      # 175 tests, no network, no cost
python eval.py                           # original scorecard on the copy: 14/14, 5 auto-approved, 0 wrong
python demo/run_demo.py                  # regenerate the showcase page
uvicorn invoiceflow.graph_api:app        # review-queue API (same env vars as invoiceflow.api)
```

## What was verified
- **Tests:** 175 pass (130 original + 37 graph + 8 API). The graph suite covers parity with the plain pipeline on all 14 files (decisions, audit rows,
  ledger, vendor memory), routing paths, bounded repair, a repair that tries to launder invented numbers, human review rules, unreadable files
  waiting in the queue (reject only), one ledger row per document with its current status, restart in
  two real processes under LangGraph's strict deserialization, and 4 concurrent uploads of one invoice.
- **Mutation-checked:** six deliberate bugs in the graph/policy (no lock, unbounded repair, humans may approve a total mismatch, own ledger
  row not ignored, parked item not recorded, bank-change callback not required) and removal of the checkpoint allowlist were each caught.
- **Batch result:** 14/14 routed as expected, 5 auto-approved, 0 with wrong data (same as the original build).

## What was NOT verified
- No LLM was called. The repair re-read for the Claude and GPT readers is tested against a fake client only, never live.
- The "model mistakes" in the demo are scripted around the rule-based reader and labelled as simulated.
- Synthetic corpus written by the same person as the rules; no real scans, no real vendors.
- Reviewer identity is self-declared in the request; production needs real authentication. See `ARCHITECTURE-REVIEW.md` section 5.
