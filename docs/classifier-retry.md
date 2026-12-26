# Unconfirmed classifier writes

A reducer can finish while a classifier write is still unconfirmed. The last
classification boundary stays where it was. A model saying "commit", writing
a different fact, or reading a file does not count as evidence of the write.

Inspect `openchronicle status --json --no-model-checks`. The
`classification_writes` totals count operations and sessions separately.
`needs_review` counts terminal sessions excluded from automatic inference.
`untracked` is the subset with outstanding operations but no reliable attempt
history, including ledgers inherited from older releases. These figures do not
describe the content-privacy pending queue or a remote delivery relay.

Each newly failed terminal session with outstanding writes gets three automatic
retries. An attempt is reserved in SQLite under the session lock before model
execution, including an attempt interrupted by a crash. The existing due time
still controls eligibility. Only a strict reduction below the best outstanding
count renews the budget. The selector skips sessions requiring review even when
their original due time is in the past. Other sessions, reducer retries and
classification without outstanding writes retain their original scheduling.

For review, preserve the original ledger, database and Markdown. Inspect only
authorized evidence offline. A fingerprint does not contain enough information
to recreate a missing operation. If an intended write is independently known,
first test that exact correction through the existing classifier tool flow on
an isolated copy. Match target, exact body and any superseded entry. Check both
the Markdown and the index and require a fresh successful commit. The normal
confirmation path remains available during a supervised correction. Do not
clear fingerprints, move the boundary or replay old requests to bypass review.
If the original intent cannot be established, keep the review open.
