"""Root-only, opt-in UTC scheduling of verified local mail snapshots.

No application Engine, automatic recovery or offsite transport. Optional count
retention reclaims only this policy's copies after a verified new snapshot. A
durable attempt is consumed before mail is paused; interrupted work needs an
explicit acknowledgement after the existing message-recovery procedure.
"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

from .backup_policy import next_run
from .core import Fault
from .distribution import available
from .mail_recovery import Recovery, present, regular, safe_directory
from .mail_retention import MailRetention
from . import mail_profile as profile

MAX_POLICIES = 8
IDENTITY = ('mailbox_id', 'site_id', 'user_id', 'address')
STATUSES = ('never', 'running', 'succeeded', 'failed', 'interrupted')


class MailBackupPolicy:
    def __init__(self, recovery):
        self.r = recovery
        self.path = recovery.state / 'mail-backup-policies.json'
        self.retention = MailRetention(recovery)

    def load(self):
        safe_directory(self.r.state, private=True)
        if not present(self.path):
            return {'version': 1, 'policies': []}
        with regular(self.path, private=True, maximum=65536) as (stream, _):
            value = json.load(stream)
        if (not isinstance(value, dict) or value.get('version') != 1
                or not isinstance(value.get('policies'), list) or len(value['policies']) > MAX_POLICIES):
            raise Fault('The private mail backup policy file is invalid; it was preserved.')
        seen = set()
        for row in value['policies']:
            if (not isinstance(row, dict) or not isinstance(row.get('address'), str)
                    or not 3 <= len(row['address']) <= 254 or row['address'] in seen
                    or not isinstance(row.get('mailbox_id'), str) or len(row['mailbox_id']) != 32
                    or any(c not in '0123456789abcdef' for c in row['mailbox_id'])
                    or any(type(row.get(k)) is not int or row[k] < 1 for k in ('site_id', 'user_id'))
                    or type(row.get('enabled')) is not bool or row.get('frequency') not in ('daily', 'weekly', 'monthly')
                    or any(type(row.get(k)) is not int or not low <= row[k] <= high
                           for k, low, high in (('hour', 0, 23), ('weekday', 0, 6), ('monthday', 1, 31)))
                    or any(type(row.get(k)) is not int or not 0 <= row[k] <= 253402214400
                           for k in ('next_run', 'last_started'))
                    or row.get('last_status') not in STATUSES
                    or not isinstance(row.get('last_error'), str) or len(row['last_error']) > 1000
                    or not isinstance(row.get('last_snapshot'), str)
                    or (row['last_snapshot'] and (len(row['last_snapshot']) != 24
                        or any(c not in '0123456789abcdef' for c in row['last_snapshot'])))):
                raise Fault('A mail backup policy is invalid; no attempt was started.')
            seen.add(row['address'])
            fields = {'policy_id', 'sequence', 'keep'}
            if fields & set(row) and (not fields <= set(row)
                    or not isinstance(row['policy_id'], str) or len(row['policy_id']) != 24
                    or any(c not in '0123456789abcdef' for c in row['policy_id'])
                    or type(row['sequence']) is not int or not 0 <= row['sequence'] <= 2**53
                    or type(row['keep']) is not int or not 0 <= row['keep'] <= 16):
                raise Fault('The mail retention policy is invalid; no attempt was started.')
        identities = [row['policy_id'] for row in value['policies'] if 'policy_id' in row]
        if len(identities) != len(set(identities)):
            raise Fault('Duplicate mail schedule identity; retention was refused.')
        return value

    def save(self, value):
        self.r.write(self.path, json.dumps(value, sort_keys=True) + '\n')

    def bound_mailbox(self, db, row):
        box = self.r.mailbox(db, row['address'])
        self.r.identity(row, box)
        owner = db.execute('SELECT * FROM users WHERE id=?', (box['user_id'],)).fetchone()
        if not owner or not available(db, owner):
            raise Fault('This mailbox customer or its reseller is locked; no scheduled snapshot was made.')
        return box

    def barrier(self):
        if present(self.retention.path):
            raise Fault('An interrupted retention operation requires check-first retention-recover. No attempt or policy change was replayed.')

    def lineage(self, row):
        if 'policy_id' not in row:
            row.update(policy_id=secrets.token_hex(12), sequence=0, keep=0)

    def configure(self, address, frequency, hour, weekday=0, monthday=1, paused=False, apply=False, now=None, keep=None):
        self.barrier()
        if (frequency not in ('daily', 'weekly', 'monthly')
                or type(hour) is not int or not 0 <= hour <= 23
                or type(weekday) is not int or not 0 <= weekday <= 6
                or type(monthday) is not int or not 1 <= monthday <= 31 or type(paused) is not bool
                or (keep is not None and (type(keep) is not int or not 0 <= keep <= 16))):
            raise Fault('Choose a valid UTC frequency, hour, weekday and month day.')
        value = self.load()
        if any(row['last_status'] == 'running' for row in value['policies']):
            raise Fault('Inspect and acknowledge the interrupted mail backup before editing policies.')
        now = int(time.time()) if now is None else now
        with self.r.db() as db:
            self.r.healthy(db)
            box = self.r.mailbox(db, address)
            current = next((row for row in value['policies'] if row['address'] == address), None)
            if current:
                self.r.identity(current, box)
            else:
                if len(value['policies']) >= MAX_POLICIES:
                    raise Fault('The eight-policy limit was reached. Remove an unused policy; its snapshots remain retained.')
                current = {key: box[key] for key in IDENTITY}
                current.update(last_started=0, last_status='never', last_snapshot='', last_error='')
                value['policies'].append(current)
        self.lineage(current)
        if keep is not None:
            current['keep'] = keep
        current.update(frequency=frequency, hour=hour, weekday=weekday, monthday=monthday,
                       enabled=not paused, next_run=next_run(now, frequency, hour, weekday, monthday))
        if apply:
            self.save(value)
        return {'check_only': not apply, 'policy': dict(current), 'timer_activation_required': True}

    def remove(self, address, apply=False):
        self.barrier()
        value = self.load()
        if any(row['last_status'] == 'running' for row in value['policies']):
            raise Fault('Inspect and acknowledge the interrupted attempt before removing policies.')
        row = next((row for row in value['policies'] if row['address'] == address), None)
        if not row:
            raise Fault('Choose an existing mail backup policy.')
        if apply:
            value['policies'].remove(row)
            self.save(value)
        return {'check_only': not apply, 'address': address, 'snapshots_retained': True}

    def acknowledge(self, address, apply=False):
        self.barrier()
        value = self.load()
        row = next((row for row in value['policies'] if row['address'] == address), None)
        if not row or row['last_status'] != 'running':
            raise Fault('Choose a mailbox with an interrupted running attempt.')
        with self.r.db() as db:
            self.r.healthy(db)
            self.r.identity(row, self.r.mailbox(db, address))
        # This does not clear any mail/profile marker or replay the attempt.
        if apply:
            row.update(last_status='interrupted', last_error='Owner acknowledged the interrupted attempt after inspecting message recovery and retained snapshots. It was not replayed.')
            self.save(value)
        return {'check_only': not apply, 'policy': dict(row)}

    def recover_retention(self, apply=False):
        value = self.load()
        data = self.retention.load()
        row = next((row for row in value['policies'] if row.get('policy_id') == data.get('policy_id')), None)
        if not row:
            raise Fault('The interrupted retention policy is missing; inspect its private checkpoint.')
        with self.r.db() as db:
            self.r.healthy(db)
            self.bound_mailbox(db, row)
        result = self.retention.recover(row, apply)
        if apply:
            row.update(last_status='succeeded', last_error='')
            self.save(value)
        return dict(result, policy=dict(row))

    def run(self, apply=False, now=None):
        self.barrier()
        value = self.load()
        if any(row['last_status'] == 'running' for row in value['policies']):
            raise Fault('An interrupted mail backup requires message-recovery inspection and explicit acknowledgement. No attempt was replayed.')
        now = int(time.time()) if now is None else now
        due = sorted((row for row in value['policies'] if row['enabled'] and row['next_run'] <= now),
                     key=lambda row: (row['next_run'], row['address']))
        if not due:
            return {'check_only': not apply, 'result': 'No mail backup is due.'}
        row = due[0]  # At most one mailbox/brief service pause per timer tick.
        with self.r.db() as db:
            # A busy host defers without consuming the due attempt. No Engine or
            # checkpoint is constructed by this read-only preflight.
            self.r.healthy(db)
        if not apply:
            with self.r.db() as db:
                self.bound_mailbox(db, row)
            return dict(self.r.backup(row['address']), next_run=row['next_run'])
        self.lineage(row)
        if row['sequence'] >= 2**53:
            raise Fault('The schedule sequence limit was reached; retain its copies and create a new policy.')
        row['sequence'] += 1
        row.update(last_status='running', last_started=now, last_error='',
                   next_run=next_run(now, row['frequency'], row['hour'], row['weekday'], row['monthday']))
        self.save(value)  # Advance and persist before the first backup mutation.
        try:
            with self.r.db() as db:
                self.bound_mailbox(db, row)
            result = self.r.backup(row['address'], apply=True, schedule={'id': row['policy_id'], 'sequence': row['sequence']})
            snapshot = self.r.read_snapshot(result['id'])
            self.r.identity(snapshot, row)
            row['last_snapshot'] = result['id']
            self.save(value)  # Retention recovery must identify the verified survivor.
            retention = self.retention.rotate(row, result['id'])
            row.update(last_status='succeeded', last_snapshot=result['id'], last_error='')
            self.save(value)
            return {'result': 'Verified local mail snapshot saved.', 'policy': dict(row), 'snapshot': result, 'retention': retention}
        except Exception as error:
            # A killed process leaves "running". Known failures are recorded but
            # never clear the existing fail-closed mail checkpoint. A later tick
            # cannot pass healthy() until explicit recovery has completed.
            row.update(last_status='failed', last_error=str(error)[:1000])
            self.save(value)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('status', 'configure', 'remove', 'run', 'acknowledge', 'retention-recover'))
    parser.add_argument('--mailbox')
    parser.add_argument('--frequency', choices=('daily', 'weekly', 'monthly'))
    parser.add_argument('--hour', type=int)
    parser.add_argument('--weekday', type=int, default=0, help='Monday=0 through Sunday=6')
    parser.add_argument('--monthday', type=int, default=1)
    parser.add_argument('--paused', action='store_true')
    parser.add_argument('--keep', type=int, help='Opt-in schedule-owned snapshot count, 1–16; 0 keeps all. Omit to preserve the current setting.')
    parser.add_argument('--apply', action='store_true', help='Apply policy changes or run one due snapshot; otherwise check only')
    args = parser.parse_args()
    if os.geteuid() != 0 or not Path('/etc/almalinux-release').is_file() or 'release 9.' not in Path('/etc/almalinux-release').read_text():
        raise SystemExit('Run as root on the supported AlmaLinux 9 VectorCP installation.')
    if args.action in ('configure', 'remove', 'acknowledge') and not args.mailbox:
        parser.error('--mailbox is required')
    if args.action == 'configure' and (args.frequency is None or args.hour is None):
        parser.error('configure requires --frequency and --hour')
    if args.action == 'status' and args.apply:
        parser.error('status is read-only')
    if args.keep is not None and args.action != 'configure':
        parser.error('--keep is only valid with configure')
    try:
        policy = MailBackupPolicy(Recovery())
        def execute():
            if args.action == 'status':
                return dict(policy.load(), retention_pending=present(policy.retention.path))
            if args.action == 'configure':
                return policy.configure(args.mailbox, args.frequency, args.hour, args.weekday, args.monthday, args.paused, args.apply, keep=args.keep)
            if args.action == 'retention-recover':
                return policy.recover_retention(args.apply)
            if args.action == 'acknowledge':
                return policy.acknowledge(args.mailbox, args.apply)
            if args.action == 'remove':
                return policy.remove(args.mailbox, args.apply)
            return policy.run(args.apply)
        if args.apply:
            with (profile.STATE / 'profile-maintenance.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = execute()
        else:
            result = execute()
        print(json.dumps(result, indent=2))
    except (Fault, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        raise SystemExit(str(error))


if __name__ == '__main__':
    main()
