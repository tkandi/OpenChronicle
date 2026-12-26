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
