# Scheduled mail snapshots

Development source **0.4.9 is a draft candidate**, with native hardened-service/SFTP
checks passed on the marked AlmaLinux 9.9 guest on 7 December 2026. It adds optional
required encrypted SFTP copies to root-only daily,
weekly and monthly UTC schedules for the optional managed native mail profile.
Local-only schedules and count retention remain supported. It uses the existing verified
[local message snapshot and additive restore](MAIL_HOSTING.md#local-message-snapshots-and-additive-recovery)
process. Local-only snapshots remain on the same server. Required copies use the
existing bounded encrypted transport; they do not reconstruct a clean host or a
whole account. Website schedules and their retention are separate.

## Configure and check

Run from the reviewed canonical application tree on AlmaLinux 9. All commands
default to read-only checks; changing a policy requires `--apply`.

```sh
cd /opt/vectorcp
sudo python3 -m vectorcp.mail_backup_policy configure \
  --mailbox user@example.net --frequency daily --hour 2
# Review the exact mailbox, UTC hour and next due time before applying:
sudo python3 -m vectorcp.mail_backup_policy configure \
  --mailbox user@example.net --frequency daily --hour 2 --apply
sudo python3 -m vectorcp.mail_backup_policy status
sudo python3 -m vectorcp.mail_backup_policy run
```

`--frequency weekly --weekday 0` selects Monday (Sunday is 6). For monthly
backups, use `--frequency monthly --monthday 31`; a shorter month runs on its last
day and retains the requested day for the next month. The UTC hour is 0–23.
The status output records Unix timestamps in UTC. A configuration change resets
the next due time to the next matching boundary; it retains attempt history and
all saved snapshots. Configure with `--paused` to pause an existing policy.

Up to **eight policies** select exact existing mailbox identities, including their
website and account. Recreating an email address does not rebind the old policy
to a new mailbox. Inspect and remove that policy, then configure a new one.
The private file `/var/lib/vectorcp/mail-backup-policies.json` must remain
root-owned mode 0600 in the root-owned mode-0700 state directory. It contains
identity/schedule/attempt metadata, not passwords or message bodies. Never publish
this file or edit it through a customer website.

## Explicitly activate the timer

The source includes service templates. An ordinary application upgrade does not
install, enable or start this timer. After reviewing and deploying the matching
source, change to the extracted source tree (the example assumes
`/root/VectorCP-0.4.9`) and install its templates as root. The active runtime at
`/opt/vectorcp` does not contain the source archive's `deploy` directory.

```sh
cd /root/VectorCP-0.4.9
sudo install -m 0644 deploy/vectorcp-mail-backup.service /etc/systemd/system/
sudo install -m 0644 deploy/vectorcp-mail-backup.timer /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/vectorcp-mail-backup.service \
  /etc/systemd/system/vectorcp-mail-backup.timer
sudo systemctl daemon-reload
sudo systemctl enable --now vectorcp-mail-backup.timer
sudo systemctl list-timers vectorcp-mail-backup.timer
```

The timer checks every 15 minutes in UTC with up to 30 seconds of added delay.
It runs **at most one due mailbox** per tick, ordered by oldest due time then
address. Eight due policies can therefore take about two hours to complete.
Downtime coalesces into one attempt per mailbox instead of replaying every missed
interval. A busy hosting job, existing recovery/maintenance, unmounted mail
volume or unavailable/changed managed mail service defers work without advancing
the due time. Inspect the journal if repeated deferrals prevent protection.

An applied snapshot briefly pauses panel access, the agent, Postfix and Dovecot.
Existing SMTP/IMAP sessions disconnect. Websites and databases continue running.
The snapshot repeats the managed-profile, mailbox identity and resource checks.
Locked customers or resellers fail their due attempt without copying messages.
The next due time and running-attempt record are persisted **before** mail
maintenance starts. No application Engine is constructed to inspect or configure
schedules, so checks do not recover or change hosting jobs.

The candidate service has a **20-minute overall timeout** and no automatic restart.
Snapshot maintenance completes and services restart before encryption or network
transfer. The maintenance lock stays held during transfer; other applied mail
commands refuse overlap. A tick cannot overlap the same running service. If a
slow transfer spans timer boundaries, later mailboxes wait for a subsequent tick. Native mail stays
optional. Installing these files does not activate mail, alter external routing,
change DNS or open any port. Use the service only on a supported canonical
installation; do not apply a fresh installer to an occupied hosting server.

## Owner status in the panel (draft candidate)

The 0.4.9 candidate adds a **Mail backup schedules** section to the server owner's
**Email accounts** workspace. It displays current schedule settings, UTC next/last
attempt times, due/paused state, the last saved result, snapshot ID and whether the
last attempt recorded an encrypted-copy receipt. **Refresh status** reads the
latest metadata. Customers and resellers do not see or access these records.

This is a read-only monitor. Configuration, execution and acknowledgement still
use the root commands in this guide. Enabled metadata does not prove that the
system timer is active. A receipt record does not check the remote file, recovery
key, current destination availability or local snapshot content. Results describe
the last recorded attempt; protection settings describe the current policy.
A `running` record can mean active work or an interrupted process. Inspect the
service journal, checkpoints and retained copies before acknowledging it.

If private backup metadata is unreadable or unsafe, only the backup section
shows unavailable; mailbox controls remain available subject to their normal
permissions and mail-service health. Private errors and destination/key details
never appear in the response. A pending retention checkpoint is shown as needing
owner review without reading or clearing its contents.

The authenticated `mail.backups.status` endpoint takes no input and returns an
explicit subset of at most eight saved policies. It does not construct a new
application Engine or Recovery instance, need an installed native-mail UID or
invoke tools/services. Normal authenticated session activity can still be
updated. A status read does not activate mail, run a backup, change a policy,
contact a destination or replay recovery. The native scheduling fixture also
checks this metadata-only owner view.

## Status and interrupted attempts

```sh
sudo python3 -m vectorcp.mail_backup_policy status
sudo journalctl -u vectorcp-mail-backup.service
```

A successful attempt records a verified snapshot ID. Restore that ID through the
existing root-only message-recovery command; the schedule never restores mail
automatically. Known failures are recorded and are not retried until the next
scheduled interval. Capacity failures keep existing snapshots. Monitor the journal
and private status: no email alert or panel schedule interface is delivered yet.

An attempt left `running` after process loss blocks further scheduled runs and
policy edits. Inspect retained snapshots and any mail checkpoint first. If a
message-recovery checkpoint exists, follow its check-first recovery procedure:

```sh
sudo python3 -m vectorcp.mail_recovery recover
# Only after inspecting the recovery result:
sudo python3 -m vectorcp.mail_recovery recover --apply
sudo python3 -m vectorcp.mail_backup_policy acknowledge --mailbox user@example.net
# Once services and retained data have been inspected:
sudo python3 -m vectorcp.mail_backup_policy acknowledge \
  --mailbox user@example.net --apply
```

If no message checkpoint exists, skip the message-recovery command and inspect
the existing mailbox, services and saved copies before acknowledgement.
Acknowledgement requires healthy mail and the original mailbox identity. It
cannot clear a mail/profile checkpoint or replay an interrupted attempt. The
next due time remains the boundary recorded before the interruption. Never
delete checkpoints or edit `last_status` to bypass recovery.

Pause or remove policies without deleting saved copies:

```sh
sudo python3 -m vectorcp.mail_backup_policy configure \
  --mailbox user@example.net --frequency daily --hour 2 --paused --apply
sudo python3 -m vectorcp.mail_backup_policy remove --mailbox user@example.net
sudo python3 -m vectorcp.mail_backup_policy remove --mailbox user@example.net --apply
sudo systemctl disable --now vectorcp-mail-backup.timer
```

Stopping the timer prevents future triggers; it does not abort an already running
snapshot. Wait for the service to finish before upgrades or other maintenance.
All applied commands share the native profile-maintenance lock. Concurrent
recovery, profile changes and schedule commands refuse overlapping mutations.

## Required encrypted copies (draft candidate)

This section describes the **0.4.9 candidate**. Its native hardened-service/SFTP
gate passed on 7 December 2026; it remains unpublished. Keep the existing runtime
until a reviewed release and upgrade are available. Ordinary upgrades do not
activate the timer, install optional tools or configure storage.

First prepare the optional age tools, root-private recovery identity, pinned SFTP
destination and independent key/receipt custody from [the encrypted mail guide](MAIL_OFFSITE.md).
Use keys under the private state directory: the hardened service hides `/root`
and home directories. Manually send and fetch a small snapshot before scheduling.
The remote folder must already exist; read-only checks never contact it.

```sh
sudo python3 -m vectorcp.mail_backup_policy configure \
  --mailbox user@example.net --frequency daily --hour 2 --keep 0 --offsite required
# Review the pinned destination, recipient and keep-all setting first:
sudo python3 -m vectorcp.mail_backup_policy configure \
  --mailbox user@example.net --frequency daily --hour 2 --keep 0 --offsite required --apply
sudo python3 -m vectorcp.mail_backup_policy run
```

`--offsite required` pins the destination ID, host/user/port/folder binding and
public age recipient. A required attempt succeeds only after its new snapshot is
uploaded, downloaded, authenticated and verified, and a private receipt is saved.
Status records `last_snapshot` before transfer and `last_offsite_copy` after the
receipt succeeds. Both old and new local snapshots remain retained on transfer,
verification, receipt or capacity failure. There is no deletion in this mode.

Required mode enforces **`--keep 0`**. Enabling it on a count-retaining policy
without explicitly choosing zero is refused; count retention is not silently
reset. Omit `--offsite` to preserve the current mode and pin when changing or
pausing a schedule. A changed destination or recipient stops a due run before
consuming its attempt or pausing services. Inspect the change and explicitly
configure `--offsite required` again only when that rebind is intended. Sending
rechecks the pin after snapshot completion; drift then leaves a failed attempt
with its new local snapshot preserved. Rotating an SSH authentication key without
changing the destination or recipient does not change this binding.
An invalid oldest-due policy stays due and can block later policies; inspect the
journal and repair or pause it rather than waiting for another timer tick.

A failed transfer is not automatically retried for the same snapshot. The next
scheduled interval may create a new one. Inspect private status and receipts and
use the separate manual send/fetch commands for retained snapshots. Process loss
can leave a valid receipt even when status remains `running` with an empty
`last_offsite_copy`; inspect receipts before acknowledgement. No interrupted
upload is replayed and no remote orphan is adopted or removed automatically.

The shared **64-directory/2 GB snapshot allowance** and **128-receipt limit** still
apply. The new local snapshot must fit first; temporary encryption/verification
space is checked afterwards. A local snapshot can therefore be saved even when
transport staging cannot fit. No space is reclaimed to make a replacement or
transfer succeed. Monitor growth and keep independent recovery material; without
owner maintenance a keep-all schedule eventually reaches its capacity limit.

`--offsite off` explicitly stops future automatic sends and retains existing
snapshots and receipts. It permits local-only count retention again. Enabling a
keep count on that same policy can reclaim its earlier scheduled snapshots after
a later verified replacement, including copies created in required mode. To keep
those outside future rotation, remove the policy and create a new one instead;
removal preserves copies and a new policy has a separate lineage.

Encrypted policies use private metadata **version 2**, so older runtimes refuse
them instead of reporting a local-only attempt as remotely protected. Legacy
version-1 policies remain local-only and need no age tools. Before any downgrade,
stop the timer and review the policy format; do not edit its version to bypass a
refusal. Configuration, acknowledgement and status do not clear recovery markers.

## Optional retention

Policies keep all copies by default. To retain only the newest **1–16 copies from
this policy**, explicitly configure `--keep N`. Omit `--keep` when changing a
schedule to preserve its current setting; use `--keep 0` to stop automatic
reclamation. Configuration, pause and removal never delete a copy by themselves.

```sh
sudo python3 -m vectorcp.mail_backup_policy configure \
  --mailbox user@example.net --frequency daily --hour 2 --keep 7
# After reviewing the proposed identity, next due time and keep value:
sudo python3 -m vectorcp.mail_backup_policy configure \
  --mailbox user@example.net --frequency daily --hour 2 --keep 7 --apply
```

Reclamation happens only after a new scheduled snapshot completes and passes
content verification. The policy has a private lineage ID and increasing attempt
sequence. Rotation uses this sequence, so a clock correction cannot make a newer
copy appear older. Manual copies, copies made before lineage tracking, other
mailboxes, and removed/recreated policies' copies are never adopted or deleted.
A legacy policy gains tracking on its next applied configuration or attempt;
retention remains disabled unless the owner explicitly chooses a keep count.

The replacement must fit **before** any old copy is removed. At the shared
storage ceiling, or if the new backup fails, retention does not delete first to
make room. Reserve space for one replacement and monitor untracked/manual copies.
If a tracked copy is corrupt, linked or contains unknown entries, rotation refuses
rather than silently discarding evidence. A verified new copy may still have been
saved; inspect status and retained copies after an error.

### Interrupted reclamation

Before deletion, the root-only mode-0600 file
`/var/lib/vectorcp/mail-retention-pending.json` records exact manifest hashes and
which copies to preserve or reclaim. Snapshot files are removed individually;
unknown files and live mailbox directories are never recursively deleted.
A process loss or filesystem failure can leave a partially reclaimed old copy.
Scheduling, policy edits/removal and ordinary attempt acknowledgement then stop.
Use this separate check-first procedure; it does not pause mail or replay a backup:

```sh
sudo python3 -m vectorcp.mail_backup_policy status
sudo python3 -m vectorcp.mail_backup_policy retention-recover
# Review the preserved and reclaimable IDs before continuing:
sudo python3 -m vectorcp.mail_backup_policy retention-recover --apply
```

Recovery requires healthy managed mail, the original available mailbox/account,
unchanged policy identity, verified protected copies and a matching inventory of
every remaining file. It removes only the recorded older files and clears the
checkpoint after completion. If verification fails, preserve the checkpoint and
remaining data for root inspection; do not delete it or edit the policy to bypass
recovery. Ordinary message/profile recovery cannot clear this checkpoint. After
retention recovery completes, the next due time remains the one consumed before
the backup; the attempt is not replayed. If deletion completed but the process
stopped before saving final status, inspect remaining copies before using normal
attempt acknowledgement.

## Capacity and remaining work

Manual and scheduled mail snapshots share the **64 snapshot/partial-directory,
2 GB local storage** ceiling, the 256 MB per-mailbox recovery limit and the
existing free-space headroom checks. Automatic reclamation requires the explicit
policy keep setting above; the default retains every copy. Plan capacity, monitor
growth and preserve needed copies privately as root before reclaiming storage.
Removing/pausing a policy retains every snapshot, including
manual copies and other mailboxes' copies.

Snapshots contain private delivered message content and are unencrypted. They
exclude queued/temporary mail, credentials, accounts/aliases, configuration,
subscriptions and UID/index state. Manual [encrypted SFTP snapshot copies](MAIL_OFFSITE.md)
can also be required by the draft schedule mode above. Local-only retention does
not wait for manual uploads. Remote-aware retention, clean-host reconstruction,
cross-server restore, customer/reseller
schedule controls and delivery alerts remain open. Loss of this server can lose
both the mailbox and its local snapshots.

## Verification

The 0.4.9 candidate adds seven `tests/test_mail_backup_status.py` checks plus an
HTTP boundary case for owner privacy, strict public fields, read-only operation,
unsafe metadata, pending recovery and legacy policy defaults. Seven JavaScript
monitor checks cover request scoping, failures, session expiry, escaping and
status wording. `tests/test_mail_scheduled_offsite.py`: actual age with a
private filesystem transport stand-in covers read-only checks, pinned binding
drift, receipt-gated success, transfer/verification/capacity failures, interrupted
receipt publication and preserve-only pause/opt-out/removal. Policy checks also
cover legacy no-tool compatibility, strict metadata and the count-retention guard.
These local tests do not establish actual hardened-service networking.
The extension `tests/acceptance_mail_offsite_linux.py --apply --scheduled`
passed eight groups on the marked AlmaLinux 9.9 guest on 7 December 2026.
It exercises the actual hardened service, metadata-only owner monitor, real
pinned-key refusal, pre-maintenance drift and explicit acknowledgement after
injected post-receipt process loss. Real age/SFTP also verifies a maximum 256 MB
snapshot under a 256 MB scope. SFTP is a restricted user on the same guest;
independent storage, Internet delivery and clean-host recovery remain unverified.
Run acceptance fixtures only on the marked disposable guest.


`tests/test_mail_backup_policy.py` covers no-write checks, monthly clamping,
downtime coalescing, one-mailbox dispatch, paused/removed policies, identity and
locked-account refusals, private-file validation, capacity preservation and
interrupted-attempt acknowledgement. `tests/test_mail_retention.py` covers policy
lineage, clock rollback, opt-out, legacy preservation, failed replacements, corrupt
copies, partial deletion, protected-copy validation and recovery barriers.
Existing backup-policy tests cover daily, weekly and leap-year UTC boundaries.

The opt-in `tests/acceptance_mail_backup_policy_linux.py --apply` requires the
marked loopback-only disposable AlmaLinux guest. It exercises the actual hardened
systemd service and timer, CLI lock contention, private policy storage, verified
snapshots, real IMAPS restore with newer-message preservation, interrupted native
maintenance and explicit recovery. It retains synthetic mail and snapshots and
sends no Internet mail. Never run acceptance fixtures on customer servers.

`tests/acceptance_mail_retention_linux.py --apply` extends those native checks
with actual hardened-service rotation, private evidence copies of synthetic
messages, interrupted unlink/recovery and real IMAPS restore after rotation. Only
new synthetic copies from the test's own policy lineage are reclaimed; original
snapshots and live mail remain preserved. Never run this on a customer server.
