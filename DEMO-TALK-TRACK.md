# Showing this in 3 minutes (plain words)

**Open the HTML page. Say:**
1. "A model reads an invoice. It can be wrong or even make things up, so in my system it can only *propose*. Plain code checks the arithmetic, checks every value really appears on the page, and checks for duplicates and changed bank details."
2. Click **scenario 2** (misread digit): "One digit is wrong. The checks catch it. The model gets exactly one re-read, and I tell it *which field* failed, never what the answer should be, otherwise it will bend a number to make the sum work. Then the same checks judge the new answer."
3. Click **scenario 3**: "If that re-read invents a total that adds up, the page-grounding check still catches it. So the retry can help but it cannot launder a wrong value."
4. Click **scenario 5** (bank change): "A person has to decide. A click is not enough: they must confirm by calling the vendor. The system refuses the approval without it, and records who and why."
5. Click **scenario 8** (restart): "I restart the app while a review is waiting. It resumes exactly where it stopped. LangGraph makes that pause and resume easy; I also pinned it with a test."

**If asked "why LangGraph, you could write this as a function?"**
"For the plain batch path, honestly, a function is shorter. I kept it as a reference and tested that the graph gives identical decisions. The graph earns its place for three things: a pause that survives a restart, a bounded retry loop with a recorded history, and a per-document path in the audit log."

**If asked "how do you know the tests are real?"**
"I broke the code on purpose, six ways, and checked a test failed each time. Twice my own test passed when it should have failed, so I rewrote it."

**If asked "what is not done?"**
"No live model run on this version, synthetic invoices that I wrote, reviewer identity is just a name in the request (needs real login), single process with a lock. All listed in ARCHITECTURE-REVIEW.md."
