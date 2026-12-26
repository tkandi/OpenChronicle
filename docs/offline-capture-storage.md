# Offline capture storage and recovery

OpenChronicle keeps local search in the original FTS database. A capture retains its
exact ID, including any collision suffix. A missing original does not authorize
removal of its index or substitution of another screenshot.

## New writes

A new multi-display capture with a repeated primary image can store the first
screen once in the ordered `screenshots` array. A final `screenshot` object
with the reserved `_openchronicle_primary_v1` digest refers to the first element.
`capture.wire.decode` resolves this reference and checks the stored prefix.
`capture.wire.legacy(raw)` returns the previous writer's complete JSON bytes,
including the primary field. Existing JSON, single-display and unrecognized
layouts retain their original bytes. Clients parsing files directly must use the
decoder or a legacy export. The regular MCP interfaces do this automatically.
The daemon never rewrites older JSON to obtain this saving.

## Separate offline jobs

Work from a private, stopped, independently verified copy with checkpointed
databases and its own local root. Use the existing offline-copy acknowledgement
on that copy only. Bind OPENCHRONICLE_ROOT to that directory. Retain an independent
backup including the index, privacy state, memory, programs and cursors. The
encrypted capture volumes contain the selected capture bytes and identities only.

* Call `capture.offline.schedule(root, manifest, stop_event)` with a trusted
  mapping of every selected stem to its SHA-256. A pass may pause on load, low
  space or cancellation. Resume with the same inventory. Confirm zero remaining,
  match the inventory to `capture.library.directory()` and rerun idempotently.
* `capture.offline.rehearse(root, batch)` can park redundant hot files on this
  copy only. It requires a blocked retention guard and stable checkpoint. Check
  reads and use `undo=True` to return them. Neither operation deletes the index.
  A parked file still occupies space. Retain all unproved historical intervals.
* `capture.offline.export_set(root, new_medium, key)` uses a fresh 32-byte
  random key from a secure random source, supplied as bytes. Keep a recoverable
  private copy of the key separately, with mode 0600. Store the returned manifest
  digest separately. Test each medium independently before relying on it.
  A missing final manifest denotes an incomplete set. Preserve interrupted output
  and retry in a fresh directory.

## Independent verification

With the validated package and its dependencies installed offline, use absolute
local paths. Use a private scratch directory for verification. Restores require a
new path under a private parent. Supply the key file path, never its contents.

```sh
python -m openchronicle.capture.recover_set verify "$MEDIUM" "$KEY_FILE" "$DIGEST" "$SCRATCH"
python -m openchronicle.capture.recover_set restore "$MEDIUM" "$KEY_FILE" "$DIGEST" "$FRESH"
python -m openchronicle.capture.recover_set legacy "$MEDIUM" "$KEY_FILE" "$DIGEST" "$LEGACY"
```

Verification removes only its own temporary projections. A restore publishes
`capture-buffer` after checking the complete set. Retain the hot delta beyond
the manifest and compare IDs, content hashes and all index-only evidence before
cutover. A same-disk clone cannot protect against disk loss.

## Runtime limits

Capacity sampling stores totals only. It checks free space every five minutes,
refreshes file sizes at most once per six hours under normal conditions and
skips the directory walk during high load or below 100 GiB. Age and free-space
warnings never authorize eviction. Archive jobs are explicit, offline, limited
to 100 files and 256 MiB per batch, with a 64 GiB recovery reserve. Keep the
queue hold, recovery floor, review archive and retention guard intact. A damaged
directory or unavailable volume requires recovery from a verified copy.

## Reusing sealed sets with a seven-day hot window

These APIs are for an isolated rehearsal. No daemon loads a key or enables a
volume view. Use a private offline copy, pinned manifest hashes obtained from a
separate recovery record, and the key in memory. Keep independent copies of the
key and authenticated receipts under their existing access controls. Never log
the key, names, captures or lookup output. The index below contains commitments,
not a copy of the payloads.

```python
from openchronicle.capture import library, volume_index, volumes

# media is an ordered sequence of (absolute private folder, manifest SHA-256).
verified = volumes.Volumes(media, key)
revision = volume_index.publish(root, verified)
# Record the revision independently. On restart supply that reviewed revision.
reader = volume_index.reopen(root, media, key, revision)
with library.volume_view(root, reader):
    raw = library.original(stem)
```

Full initialization reads and verifies every volume. Fast reopen authenticates
the directory headers against the pinned revision. Every cold read checks frame
authentication, length, ID binding and digest. Inspect all IDs before relying on
a new set. A size inventory alone cannot certify payload integrity. Rebuild a
lost directory with full initialization and compare the regenerated revision.
Keep a conflicting directory as evidence. Distinct increments need distinct IDs.
Rebuild a new generation from the ordered union, never append to an existing set.
Loose archive objects and encrypted sets require separate roots.

1. Take an immutable checkpoint of the physical originals, index, gaps and all
   control databases. Use `observations.sample` and `changes` to track logical
   arrivals and changes in individually private blocks. Unknown private size stays
   unknown. Use the high daily growth estimate and other workloads in `headroom`.
2. Supply `hot_window.partition` with a verified map of `Original` values,
   the entire indexed ID set, known gaps, protected IDs and an aware UTC cutoff.
   New, unsealed and protected files remain hot. Both file and capture clocks must
   clear seven elapsed days. Recompute after increments. A projection with no
   holds is useful only for capacity modelling.
3. Compare against the complete copy with `shadow.run`. Its digest-bound cursor
   resumes interrupted checks. Pass a busy callback for I/O and service backlog.
   The cursor cannot authorize a switch. Before an isolated pilot, use
   `hot_window.pilot` for at most 20 eligible records older than 28 days and
   at most 32 MiB. Treat absent evidence as a stop.
4. Publish the verified revision and pin `volume_pilot.baseline` before observing.
   Use a separately pinned digest of the frozen queue. Require continuous,
   fresh five-minute windows via `rollout_review.review` for 72 hours. Synthetic
   time is valid only for rehearsal. `volume_pilot.activate` compares the original
   and encrypted bytes again under the capture lock, rechecks guards and atomically
   writes a selection receipt. Only an explicit `volume_pilot.selected` context
   consults that receipt. It prefers verified volume bytes for the pilot while
   retaining all hot files. No production setting or persistent reader changes.
5. On a mismatch, leave the context. Use `volume_pilot.withdraw(root, receipt)`
   without the key to reset the pilot pointer. A corrupted pointer cannot force
   any reader to use a volume. Retain the receipt and directory for inspection.
   Never remove a privacy floor, pending operation, queue hold or gap marker.
6. For a mixed layout use `layout_restore.restore` inside the volume context.
   Give each bounded batch an approved ID-to-digest map, a separate private
   destination, high daily growth and a margin for other users. The optional
   macOS `retained` root enables clone-only publication after independent reads.
   Resume against the same checkpoint. Stop on any conflict, retain both versions,
   and reconcile manually before activation. Keep the latest database, memory,
   new hot writes and cursors. Never replace these with a previous checkpoint.

The exit review always denies removal. Two distinct recovery drills, an independent
medium, a 14-day rollback period, verified positive net savings, protection of unique
history and separate approval are required for any future exit decision.
