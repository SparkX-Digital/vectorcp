"""Draft native scheduling extension; invoked only by the marked offsite fixture.

Run acceptance_mail_offsite_linux.py --apply --scheduled on the disposable guest.
Retains synthetic snapshots/receipts and leaves its timer stopped and disabled.
This fixture is prepared, not evidence that native acceptance has passed.
"""
import fcntl
import json
from pathlib import Path
import subprocess
import time
from unittest.mock import patch

from vectorcp.agent import rpc
from vectorcp.mail_backup_policy import MailBackupPolicy
from vectorcp.mail_offsite import MailOffsite


def verify_schedules(r, offsite, address, destination, destinations, evidence, passed, session):
    state = r.state
    assert state == Path('/var/lib/vectorcp') and (state / 'acceptance-context.json').is_file()
    policy = MailBackupPolicy(r)
    before = policy.load()
    assert not any(row['enabled'] for row in before['policies'])
    assert all(row['address'] != address for row in before['policies'])
    service = 'vectorcp-mail-backup.service'
    timer = 'vectorcp-mail-backup.timer'
    assert subprocess.run(['systemctl', 'is-active', '--quiet', service]).returncode != 0
    assert subprocess.run(['systemctl', 'is-active', '--quiet', timer]).returncode != 0
    assert subprocess.run(['systemctl', 'is-enabled', '--quiet', timer]).returncode != 0
    def cli(*arguments, success=True):
        result = subprocess.run(['python3', '-m', 'vectorcp.mail_backup_policy', *arguments],
                                cwd='/opt/vectorcp', capture_output=True, text=True, timeout=1200)
        assert (result.returncode == 0) == success, result.stderr[-1000:]
        return json.loads(result.stdout) if success else result
    def configure(*arguments, apply=True):
        return cli('configure', '--mailbox', address, '--frequency', 'daily', '--hour', '2',
                   *arguments, *(['--apply'] if apply else []))
    def due():
        value = policy.load()
        next(row for row in value['policies'] if row['address'] == address)['next_run'] = int(time.time()) - 1
        policy.save(value)
    def row():
        return next(v for v in policy.load()['policies'] if v['address'] == address)
    def snapshots():
        return {p.name: r.read_snapshot(p.name) for p in r.root.iterdir()}
    def pids():
        return {u: subprocess.check_output(['systemctl', 'show', '-p', 'MainPID', '--value', u], text=True).strip()
                for u in ('postfix', 'dovecot', 'vectorcp-agent', 'vectorcp-web')}
    def write_destination(value):
        destinations.write_text(json.dumps([value])); destinations.chmod(0o600)
    def start(success=True):
        result = subprocess.run(['systemctl', 'start', service], capture_output=True, text=True, timeout=1220)
        assert (result.returncode == 0) == success, result.stderr[-1000:]
    def monitor():
        return rpc('/run/vectorcp/agent.sock', {'method': 'mail.backups.status', 'data': {},
                   'token': session['token'], 'csrf': session['csrf']})
    try:
        assert monitor()['read_only'] and policy.load() == before
        original_pids = pids(); database = (state / 'control.sqlite3').read_bytes()
        assert configure('--keep', '0', '--offsite', 'required', apply=False)['check_only']
        assert policy.load() == before and pids() == original_pids
        configure('--keep', '0', '--offsite', 'required'); due()
        saved = policy.path.read_bytes()
        assert cli('run')['check_only'] and policy.path.read_bytes() == saved
        with (state / 'profile-maintenance.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            cli('run', '--apply', success=False)
        assert policy.path.read_bytes() == saved and pids() == original_pids
        assert (state / 'control.sqlite3').read_bytes() == database
        passed('scheduled encrypted configuration, read-only due checks and real CLI lock contention preserve database bytes, policy and native service PIDs')
        for suffix in ('service', 'timer'):
            subprocess.run(['install', '-m', '0644', '/opt/vectorcp/deploy/vectorcp-mail-backup.' + suffix,
                            '/etc/systemd/system/'], check=True)
        subprocess.run(['systemd-analyze', 'verify', '/etc/systemd/system/' + service, '/etc/systemd/system/' + timer], check=True)
        subprocess.run(['systemctl', 'daemon-reload'], check=True)
        old = snapshots(); start()
        assert row()['last_status'] == 'succeeded' and row()['last_offsite_copy']
        receipt = next(v for v in offsite.load() if v['id'] == row()['last_offsite_copy'])
        assert receipt['snapshot'] == row()['last_snapshot']
        assert offsite.fetch(receipt['id'], apply=True)['verified']
        assert all(snapshots()[key] == value for key, value in old.items())
        assert all(int(v) > 0 for v in pids().values())
        assert (state / 'control.sqlite3').read_bytes() == database
        status = monitor()
        shown = next(v for v in status['policies'] if v['address'] == address)
        assert shown['encrypted_copy_required'] and shown['receipt_recorded']
        assert shown['last_snapshot'] == row()['last_snapshot']
        assert not {'offsite', 'last_error', 'last_offsite_copy', 'mailbox_id', 'policy_id'} & set(shown)
        passed('actual hardened scheduling service creates a snapshot and verified age/SFTP receipt while retaining previous copies and leaving native services healthy')

        wrong = evidence / 'scheduled-wrong-known-hosts'; wrong.write_text(''); wrong.chmod(0o600)
        write_destination(dict(destination, known_hosts=str(wrong))); due(); old = snapshots(); start(success=False)
        assert row()['last_status'] == 'failed' and not row()['last_offsite_copy']
        assert len(snapshots()) == len(old) + 1 and all(snapshots()[key] == value for key, value in old.items())
        r.read_snapshot(row()['last_snapshot'])
        assert not r.mail.pending.exists() and not r.maintenance.exists()
        write_destination(dict(destination, path=destination['path'] + '/changed')); due()
        saved = policy.path.read_bytes(); original_pids = pids(); start(success=False)
        assert saved == policy.path.read_bytes() and original_pids == pids()
        write_destination(destination)
        passed('real pinned-host-key failure preserves the new local snapshot; destination drift fails before consuming a due attempt or pausing native services')

        due(); send = MailOffsite.send
        def interrupt(instance, *args, **kw):
            send(instance, *args, **kw)
            raise KeyboardInterrupt
        with (state / 'profile-maintenance.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with patch.object(MailOffsite, 'send', interrupt): policy.run(apply=True)
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('Expected injected process loss after receipt publication.')
        assert row()['last_status'] == 'running' and not row()['last_offsite_copy']
        assert any(v['snapshot'] == row()['last_snapshot'] for v in offsite.load())
        cli('run', '--apply', success=False)
        cli('acknowledge', '--mailbox', address, '--apply')
        assert row()['last_status'] == 'interrupted'
        retained, receipts = snapshots(), offsite.load()
        configure('--paused'); cli('remove', '--mailbox', address, '--apply')
        assert snapshots() == retained and offsite.load() == receipts and policy.load()['policies'] == before['policies']
        passed('injected process loss after a real remote receipt blocks replay until explicit acknowledgement; pause and policy removal preserve all snapshots and receipts')
    finally:
        subprocess.run(['systemctl', 'stop', timer], check=True)
        subprocess.run(['systemctl', 'disable', timer], check=True)
        write_destination(destination)
