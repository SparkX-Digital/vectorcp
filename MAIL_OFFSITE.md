# Encrypted mail snapshot copies

Development source **0.4.8** adds owner-only encrypted SFTP transport for an
existing verified mail snapshot. Sending uploads an encrypted archive, downloads
it again, checks its ciphertext hash, authenticates decryption and verifies every
message and the exact mailbox/account identity before saving a private receipt.
Fetching verifies the same checks before publishing a missing local snapshot.
It never restores messages into a live mailbox by itself.

Manual sends remain separate from local retention: local-only schedules do **not**
wait for a manual upload. The **0.4.9 draft candidate** adds opt-in
[required scheduled encrypted copies](MAIL_BACKUPS.md#required-encrypted-copies-draft-candidate),
with `--keep 0` enforced. Native hardened-service/SFTP checks passed on the marked
AlmaLinux 9.9 guest on 7 December 2026; this candidate is not published as a
website download or deployed. Remote discovery/deletion, remote-aware
retention and clean-host reconstruction remain open. An ordinary upgrade does not install encryption tools,
configure a destination, enable native mail or change routing.

## Owner preparation

Use a supported canonical AlmaLinux 9 installation with the optional managed
[mail profile](MAIL_HOSTING.md), healthy services and an existing snapshot.
Configure the root-private, key-only SFTP destination described in
[backup scheduling](BACKUP_SCHEDULING.md#owner-configured-sftp-destinations). Its remote folder
must already exist and allow upload, rename and download. Verify the server's
host key independently; never disable strict checking. Use storage on a separate
machine for actual protection from server loss.

The optional `age` and `age-keygen` executables must be available at `/usr/bin/`.
An owner choosing the Fedora EPEL repository can review and install its packages:

```sh
sudo dnf install epel-release
sudo dnf install age
```

See the [age documentation](https://github.com/FiloSottile/age) and
[EPEL package information](https://packages.fedoraproject.org/pkgs/age/age/epel-9.html).
This workflow supports one native X25519 identity, not SSH identities, passphrases
or plugins. Generate a dedicated recovery identity as root in a private directory:

```sh
sudo install -d -m 0700 /var/lib/vectorcp/offsite
sudo sh -c 'umask 077; age-keygen -o /var/lib/vectorcp/offsite/mail.agekey'
sudo chmod 0600 /var/lib/vectorcp/offsite/mail.agekey
sudo age-keygen -y /var/lib/vectorcp/offsite/mail.agekey
```

The last command prints the public recipient. Create root-owned mode-0600
`/var/lib/vectorcp/mail-offsite.json`, substituting that exact recipient and an
existing destination ID from `/var/lib/vectorcp/offsite/destinations.json`:

```json
{
  "version": 1,
  "destination": "remote",
  "recipient": "REPLACE_WITH_THE_PUBLIC_age1_RECIPIENT",
  "identity": "/var/lib/vectorcp/offsite/mail.agekey"
}
```

The private identity is required locally to prove each round trip can be decrypted.
Keep an independent, private recovery copy of it, the configuration, pinned host
key and **all private receipts**. Never place them in a website, source repository
or the remote public folder. Losing the identity makes the encrypted content
unrecoverable. Losing receipts prevents this CLI from accepting remote files.
An origin root compromise can also expose its locally retained decryption key.

## Check, send and fetch

Run from `/opt/vectorcp`. Replace `SNAPSHOT_ID` and `COPY_ID` with IDs printed by
the commands; placeholders are not literal identifiers.

```sh
sudo python3 -m vectorcp.mail_recovery list
sudo python3 -m vectorcp.mail_offsite send --snapshot SNAPSHOT_ID
# Review the exact mailbox and destination before transfer:
sudo python3 -m vectorcp.mail_offsite send --snapshot SNAPSHOT_ID --apply
sudo python3 -m vectorcp.mail_offsite list
sudo python3 -m vectorcp.mail_offsite fetch --copy COPY_ID
sudo python3 -m vectorcp.mail_offsite fetch --copy COPY_ID --apply
```

Without `--apply`, checks inspect local configuration, keys, identity, capacity
and receipts. They do **not** contact the remote server or establish remote
availability. Applied commands share the native profile-maintenance lock with
snapshots, retention and profile changes. They do not pause services or construct
an application Engine. Busy hosting jobs, unavailable accounts and pending native
mail/retention maintenance block the operation.

Each send saves a root-only receipt under
`/var/lib/vectorcp/mail-offsite-receipts/` only after round-trip verification.
It pins the encrypted file's SHA-256/size, original manifest, mailbox/account,
recipient and destination host/user/port/folder. Remote filenames contain opaque
snapshot IDs and hashes, not email addresses; file sizes and transfer timing
remain visible. Receipts contain private address/identity metadata but no keys
or message bodies. This version supports up to **128 receipts**, with no automatic
receipt deletion or adoption of unrecorded remote files.

A repeat send of the same snapshot to the same destination/key is refused;
use fetch to verify its recorded copy again. Fetch always authenticates and
validates the download even when the original local snapshot still exists. It
preserves that existing copy, refuses identifier conflicts and publishes a
missing copy only after full verification and a repeated current identity check.
Changing the destination or encryption recipient does not silently rebind old
receipts: retain the original private configuration and key for their recovery.

Restore a fetched snapshot through the separate
[check-first additive recovery procedure](MAIL_HOSTING.md#local-message-snapshots-and-additive-recovery).
Current quota, mailbox identity and healthy-profile checks still apply. It creates
a new recovered folder tree and preserves the existing inbox and newer mail.
Cross-account, cross-server and clean-host import remain unsupported.

## Storage and failure handling

The transport carries only the existing bounded snapshot: at most **256 MB of
messages, 10,000 messages and 256 folders**. It excludes credentials, mail
configuration/accounts/aliases, queued or temporary mail and UID/index state.
Plain archives and verified local snapshots remain unencrypted, root-private
files; only the transferred/stored remote archive is encrypted.

Sending or fetching reserves space for **five temporary copies plus overhead**
and the existing free-space headroom, within the shared 64-directory/2 GB local
snapshot allowance. It never deletes first to make room. Streaming age encryption
and bounded regular-file archive parsing avoid loading a complete mailbox into
memory. Archive links, special files, unexpected paths, duplicate entries, unsafe
permissions, wrong identities, altered content and failed authentication stop
publication. A private receipt's hash also prevents accepting a different file
encrypted by somebody who knows only the public recipient.

Normal failures remove only the command's temporary directory, preserving local
snapshots and live mail. Process loss can leave private `.partial-offsite-...`
staging under the snapshot store and remote `.upload-...` or completed orphan
files. These remain untrusted without a receipt; no automatic retry, discovery,
cleanup or success record occurs. Retain and inspect them as root, including any
needed private evidence, before reclaiming storage. Do not manually edit snapshots
or configuration concurrently with an applied command. A fetch interrupted after
the final atomic rename may already have published a fully verified local copy;
repeat fetch to verify it without overwriting it.

## Verification scope

`tests/test_mail_offsite.py` exercises no-network checks, encrypted round trips,
missing/existing local copies, ciphertext corruption, authentication failure,
wrong identities/keys/destinations, private permissions, capacity barriers,
interruption before receipt publication and archive path/link/duplicate refusal.
It requires the optional age tools. CI installs them for both Python versions.

`tests/acceptance_mail_offsite_linux.py --apply` uses the marked disposable
AlmaLinux guest and the stopped restricted SFTP fixture from the native data
acceptance test. It verifies real age/SFTP transfers, strict host-key refusal,
corruption refusal, additive recovery through IMAPS and a 256 MB snapshot under
a 256 MB acceptance-unit memory cap, with SELinux enforcing. It retains synthetic
copies and stops the fixture listener. The SFTP endpoint is another restricted
user **on the same guest**, not an independent offsite server. It establishes the
transport/recovery workflow, not Internet delivery, clean-host disaster recovery,
production load acceptance or an independent security audit. Never run it on a
customer server.
