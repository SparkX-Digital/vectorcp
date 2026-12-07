# Verify a saved website backup

**0.4.9 draft candidate, updated 7 December 2026. Native acceptance passed on
the marked AlmaLinux 9.9 guest; this is not a deployed or published release.**

In **Backups → Saved copies**, choose **Verify** on a full website copy, review
the confirmation and start the check. Follow **Recent backup checks** for its
queued, running, completed or failed result. Owners and delegated resellers can
check their customers' copies; customers can check their own. Static exports
are outside this workflow.

The existing serialized job system performs the check. It does not stop PHP,
read or replace live website files, connect to a database, import SQL, extract
archive entries, use the network or create a second archive. It writes only job
and activity metadata; normal authenticated session timestamps can also update.
Account locks, maintenance and conflicting jobs can refuse
the request. Interrupted checks fail on agent restart and are not replayed.

## What is checked

- The saved copy belongs to the current website allocation. The source is a
  private, owner-controlled regular file with no symlink or extra hard links;
  compressed size agrees with its recorded inventory.
- The entire gzip stream, CRC/length trailer, tar headers, termination/padding
  and supported regular-file/directory layout are read. Hidden files and empty
  directories are supported. A bounded per-entry PAX path supports long/Unicode
  names; other extended attributes, sparse maps and global headers are refused.
- The manifest's version, identity and exact file inventory match. Every file
  and the allocated SQL dump match their SHA-256 values. Missing, duplicate,
  unknown, linked, special and unsafe entries fail the check.
- File identity, size and timestamps remain unchanged during the read. A
  successful job records the archive ID, file/SQL byte counts and compressed
  SHA-256 in its result. Failure preserves the saved copy for review.

These are **internal integrity checks**, not proof of origin or authenticity:
the manifest and data share the same archive. A successful result does not
execute or validate SQL, prove application recovery, confirm offsite availability
or prove that the archive remains unchanged after that attempt. Keep independent
copies and perform a separate recovery rehearsal on an isolated server.

## Bounds and failure handling

Limits are 280 MiB compressed, 320 MiB decoded including framing, 12,000 public
file/directory entries, 200 MiB public files, 16 MiB per file, 64 MiB SQL and a
2 MiB manifest. Names are bounded to 4,096 UTF-8 bytes and 64 relative components;
the accumulated path/ancestor metadata budget is 4 MiB. A PAX path header is at
most 8 KiB. Streaming reads use 64 KiB blocks and a 120-second cooperative time
limit. No unbounded archive extraction or decompressed staging file is created.
Unusual archives beyond these limits are refused, even if another tool can read
them; verification does not repair or rewrite them.

Recent checks are drawn from the latest 30 scoped background jobs. They are a
dated history, not a persistent health badge. Generic errors contain no archived
filenames, application values or parser output. Retry deliberately after reviewing
a failure; retain another recovery copy before deleting anything.

The local fixtures exercise real archive writing/parsing and job/HTTP boundaries.
The group in `tests/acceptance_data_linux.py` passed on 7 December 2026,
verifying a real Linux files/SQL backup while preserving service PIDs and data.
See [VERIFICATION.md](VERIFICATION.md) for the isolated fixture and its limits.
