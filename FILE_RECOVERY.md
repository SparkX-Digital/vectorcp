# Recover website files

The 0.4.10 development snapshot adds file and folder recovery from saved full website
backups. It requires isolated hosting and an active account with access to that
website. Existing installations need the ordinary application upgrade to 0.4.10
before this workflow is available.

## Choose a recovery point

Open **Backups**, find a full saved copy and choose **Recover files**. Review the
website and backup date. Enter a path relative to the website root, such as
`wp-content/uploads` or `.htaccess`. Leave it empty to recover all website files.
The path must exist in that backup; partial-name matches are not selections.

**New folder** is the default. VectorCP keeps the current website and places the
selection inside a unique `recovered-<UTC time>-<random suffix>` folder, preserving
its original relative path. Compare the files before moving them into place.

**Original location** replaces matching regular files and adds missing files and
folders. Files added after the backup are kept. File/folder type conflicts are
refused; use a new folder instead. Hidden files in the selection are included.
Recovered files use customer ownership and standard website permissions; unrelated
live files retain their contents and permissions.

Review **Recent file recoveries** for the result and new folder name. The panel
shows recoveries within the latest 30 background jobs. Refresh to read progress.
A queued operation blocks other mutations for that customer while it runs.

## What recovery changes

Only website files are recovered. SQL is verified as archive data but never
executed. Database allocation, runtime, certificate and website settings stay
unchanged. A file-only recovery can use an older snapshot from before the current
website database was allocated. A full website restore remains a separate action
that replaces files and primary SQL together.

Take a current backup first. Recovering an application's older configuration files
can change how that application uses its database even though VectorCP does not
import SQL during this operation. A new comparison folder is inside the public
website root: recovered files have the website's normal access rules. Remove the
comparison folder when finished; do not use it as private long-term storage.

## Checks and storage bounds

The complete archive must pass private ownership/mode/size checks, bounded
streaming gzip/tar framing checks, website identity, complete inventory and
file/SQL SHA-256 verification before customer PHP pauses. Selection never skips
integrity checks on unselected archive contents. Links, special entries and
private `.vectorcp-` working paths cannot be recovered.

The current live tree must contain only regular files and directories. Symlinks,
hard links, devices and FIFOs cause refusal without following them. Stop any
external writers before recovery. VectorCP pauses the entire customer PHP service;
its file APIs are blocked by the background job. PHP already inactive stays
inactive; unknown service states cause refusal.

Limits are 200 MB per live/recovered website tree, 32 MB per live file, 16 MB per
archived file, 12,000 file/folder entries including trash, and 64 path levels.
The selected path is at most 512 characters. Account storage limits still apply.
Staging needs space for selected archived files, a temporary complete live copy
and at least 16 MB headroom. No staging allowance bypasses the customer filesystem
limit. Another website's files or archives cannot be selected.

## Failure and interruption

Private staging stays outside the public root inside a root-owned mode-0700
working directory. Publication atomically exchanges two complete directories;
there is no intermediate missing website root. Old files remain private until
PHP resumes. A cleanup failure cannot roll back the current website to a partially
deleted old copy. The job reports cleanup that needs administrator attention.

If PHP restart or finalization fails after publication, the recovered files stay
published and the prior tree remains private. The job explicitly reports that
files were recovered and administrator attention is needed. Do not repeat the
operation blindly. A retained working directory blocks another recovery for that
website until an administrator inspects it.

After a process/server interruption, the job is marked failed on agent startup.
Automatic recovery replay is not implemented. An administrator must stop customer
writers, inspect the live root and private working directory, check its operation
record and old/new inode identities, choose the complete tree to retain, verify
PHP, and only then remove the working copy. Do not infer publication solely from
the record's phase: interruption can occur between the atomic exchange and its
record update. If full restoration cannot roll back safely, customer PHP stays stopped and the
job requires administrator attention. Full restoration also keeps a private pre-import SQL snapshot
while database/file publication and PHP restart finish. This does not establish
whole-account or whole-server disaster recovery.
