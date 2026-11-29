# Scheduled local mail snapshots

Development source **0.4.6** adds root-only daily, weekly and monthly UTC schedules
for the optional managed native mail profile. It uses the existing verified
[local message snapshot and additive restore](MAIL_HOSTING.md#local-message-snapshots-and-additive-recovery)
process. This is local protection on the same server, not offsite or whole-account
disaster recovery. Website schedules and their retention are separate.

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
`/root/VectorCP-0.4.6`) and install its templates as root. The active runtime at
`/opt/vectorcp` does not contain the source archive's `deploy` directory.

```sh
cd /root/VectorCP-0.4.6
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

The service has a five-minute timeout and no automatic restart. Native mail stays
optional. Installing these files does not activate mail, alter external routing,
change DNS or open any port. Use the service only on a supported canonical
installation; do not apply a fresh installer to an occupied hosting server.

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

## Capacity and remaining work

Manual and scheduled mail snapshots share the **64 snapshot/partial-directory,
2 GB local storage** ceiling, the 256 MB per-mailbox recovery limit and the
existing free-space headroom checks. **No snapshots are automatically deleted.**
Plan capacity, monitor growth and preserve needed copies privately as root before
reclaiming storage. Removing/pausing a policy retains every snapshot, including
manual copies and other mailboxes' copies.

Snapshots contain private delivered message content and are unencrypted. They
exclude queued/temporary mail, credentials, accounts/aliases, configuration,
subscriptions and UID/index state. Automatic retention, encrypted/offsite mail
backups, clean-host reconstruction, cross-server restore, customer/reseller
schedule controls and delivery alerts remain open. Loss of this server can lose
both the mailbox and its local snapshots.

## Verification

`tests/test_mail_backup_policy.py` covers no-write checks, monthly clamping,
downtime coalescing, one-mailbox dispatch, paused/removed policies, identity and
locked-account refusals, private-file validation, capacity preservation and
interrupted-attempt acknowledgement. Existing backup-policy tests cover daily,
weekly and leap-year UTC boundaries.

The opt-in `tests/acceptance_mail_backup_policy_linux.py --apply` requires the
marked loopback-only disposable AlmaLinux guest. It exercises the actual hardened
systemd service and timer, CLI lock contention, private policy storage, verified
snapshots, real IMAPS restore with newer-message preservation, interrupted native
maintenance and explicit recovery. It retains synthetic mail and snapshots and
sends no Internet mail. Never run acceptance fixtures on customer servers.
