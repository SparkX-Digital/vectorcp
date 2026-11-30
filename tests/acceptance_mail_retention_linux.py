"""Opt-in real mail retention checks on the marked native guest.

Only new synthetic schedule copies are rotated; private evidence copies are retained. No Internet mail is sent. Never
run on a customer server: this pauses the disposable panel and native mail.
"""
import argparse
import fcntl
import hashlib
import imaplib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import ssl
import subprocess
import time
from unittest.mock import patch

from vectorcp.agent import rpc
from vectorcp.mail_backup_policy import MailBackupPolicy
from vectorcp.mail_recovery import Recovery


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    state = Path('/var/lib/vectorcp')
    if not args.apply or os.geteuid() != 0 or not (state / 'acceptance-context.json').is_file():
        raise SystemExit('Requires --apply as root on the marked disposable acceptance guest.')
    os.umask(0o077)
    assert json.loads(Path('/etc/vectorcp/mail/installed.json').read_text())['listen'] == ['127.0.0.1']
    assert subprocess.check_output(['getenforce'], text=True).strip() == 'Enforcing'
    r = Recovery()
    policy = MailBackupPolicy(r)
    assert not any(row['enabled'] for row in policy.load()['policies']), 'Use a guest without active backup policies.'
    before_policies = policy.load()['policies']
    login = json.loads((state / 'acceptance-context.json').read_text())['owner_login']
    session = rpc('/run/vectorcp/agent.sock', {'method': 'login', 'data': login})
    def call(method, data=None):
        return rpc('/run/vectorcp/agent.sock', {'method': method, 'data': data or {}, 'token': session['token'], 'csrf': session['csrf']})
    fixture = json.loads((state / 'mail-acceptance/fixture.json').read_text())
    name, password = 'retention-' + secrets.token_hex(5), secrets.token_urlsafe(24)
    site_id = fixture['sites'][0][0]
    call('mail.create', {'site_id': site_id, 'local': name, 'quota_mb': 16, 'password': password})
    domain = next(d for d in call('mail.list')['domains'] if d['site_id'] == site_id)
    box = next(b for b in domain['mailboxes'] if b['local'] == name)
    address = box['address']
    context = ssl.create_default_context(cafile='/root/vectorcp-mail-test-tls/cert.pem')
    class IMAP(imaplib.IMAP4_SSL):
        def _create_socket(self, timeout):
            return context.wrap_socket(socket.create_connection(('127.0.0.1', 993), timeout), server_hostname='mail.example.test')
    def mailbox():
        client = IMAP('mail.example.test', 993, timeout=20)
        client.login(address, password)
        return client
    def cli(module, *arguments, success=True):
        result = subprocess.run(['python3', '-m', module, *arguments], capture_output=True, text=True, timeout=180, cwd='/opt/vectorcp')
        assert (result.returncode == 0) == success, result.stderr[-2000:]
        return json.loads(result.stdout) if success else result
    def set_due():
        value = policy.load()
        next(row for row in value['policies'] if row['address'] == address)['next_run'] = int(time.time()) - 86400
        policy.save(value)
    def row():
        return next(row for row in policy.load()['policies'] if row['address'] == address)
    def records():
        with sqlite3.connect(state / 'control.sqlite3') as db:
            return {table: db.execute('SELECT * FROM ' + table + ' ORDER BY 1').fetchall() for table in ('mail_domains', 'mailboxes', 'mail_aliases')}
    checks = []
    def passed(message):
        checks.append(message); print('PASS ' + message, flush=True)
    data = ('From: fixture@example.test\r\nTo: ' + address + '\r\nSubject: ' + name + '\r\n\r\nRetained scheduling fixture.\r\n').encode()
    client = mailbox()
    assert client.append('INBOX', '(\\Seen)', imaplib.Time2Internaldate(1700000000), data)[0] == 'OK'
    client.logout()
    before_records = records()
    database = hashlib.sha256((state / 'control.sqlite3').read_bytes()).hexdigest()
    pids = {u: subprocess.check_output(['systemctl', 'show', '-p', 'MainPID', '--value', u], text=True).strip() for u in ('postfix', 'dovecot', 'vectorcp-agent')}
    module = 'vectorcp.mail_backup_policy'
    proposed = cli(module, 'configure', '--mailbox', address, '--frequency', 'monthly', '--hour', '2', '--monthday', '31')
    assert proposed['check_only'] and proposed['policy']['monthday'] == 31
    assert before_policies == policy.load()['policies']
    assert database == hashlib.sha256((state / 'control.sqlite3').read_bytes()).hexdigest()
    assert pids == {u: subprocess.check_output(['systemctl', 'show', '-p', 'MainPID', '--value', u], text=True).strip() for u in pids}
    passed('check-only policy configuration preserves database bytes, policy inventory and native service PIDs')
    cli(module, 'configure', '--mailbox', address, '--frequency', 'daily', '--hour', '2', '--apply')
    assert policy.path.stat().st_mode & 0o777 == 0o600
    set_due()
    original = policy.path.read_bytes()
    with (state / 'profile-maintenance.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cli(module, 'run', '--apply', success=False)
    assert original == policy.path.read_bytes()
    assert cli(module, 'run')['check_only']
    assert original == policy.path.read_bytes()
    passed('real CLI lock contention and due-run check-only preserve the due policy without starting mail maintenance')
    for suffix in ('service', 'timer'):
        subprocess.run(['install', '-m', '0644', '/opt/vectorcp/deploy/vectorcp-mail-backup.' + suffix, '/etc/systemd/system/vectorcp-mail-backup.' + suffix], check=True)
    subprocess.run(['systemd-analyze', 'verify', '/etc/systemd/system/vectorcp-mail-backup.service', '/etc/systemd/system/vectorcp-mail-backup.timer'], check=True)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    assert subprocess.run(['systemctl', 'is-enabled', '--quiet', 'vectorcp-mail-backup.timer']).returncode != 0
    subprocess.run(['systemctl', 'start', 'vectorcp-mail-backup.service'], check=True, timeout=180)
    assert row()['last_status'] == 'succeeded' and row()['next_run'] > int(time.time())
    ident = row()['last_snapshot']
    snapshot = r.read_snapshot(ident)
    assert snapshot['messages'] and snapshot['address'] == address
    saved = policy.path.read_bytes()
    subprocess.run(['systemctl', 'start', 'vectorcp-mail-backup.service'], check=True, timeout=180)
    assert saved == policy.path.read_bytes()
    assert records() == before_records
    # Exercise timer activation while the policy is not due, then turn it off.
    try:
        subprocess.run(['systemctl', 'start', 'vectorcp-mail-backup.timer'], check=True)
        # Persistent timers can briefly trigger their initial no-op service before
        # systemd publishes the next calendar deadline. Wait for actual readiness.
        deadline = time.monotonic() + 10
        while not subprocess.check_output(['systemctl', 'show', '-p', 'NextElapseUSecRealtime', '--value', 'vectorcp-mail-backup.timer'], text=True).strip():
            if time.monotonic() >= deadline:
                raise AssertionError('Timer did not publish its next calendar deadline')
            time.sleep(0.1)
    finally:
        subprocess.run(['systemctl', 'stop', 'vectorcp-mail-backup.timer'], check=True)
    passed('real hardened systemd service saves and verifies one snapshot, coalesces downtime and does not rerun; opt-in timer parses and remains disabled')
    client = mailbox()
    assert client.append('INBOX', '()', imaplib.Time2Internaldate(1700000001), data.replace(name.encode(), (name + '-newer').encode()))[0] == 'OK'
    client.logout()
    cli('vectorcp.mail_recovery', 'restore', '--snapshot', ident, '--mailbox', address, '--apply')
    client = mailbox(); client.select('INBOX')
    assert client.search(None, 'HEADER', 'Subject', name + '-newer')[1][0]
    assert client.select('Recovered-' + ident)[0] == 'OK'
    assert client.search(None, 'HEADER', 'Subject', name)[1][0]
    client.logout()
    assert records() == before_records
    passed('scheduled snapshot restores through real IMAPS into a separate folder while newer inbox messages and access records remain intact')
    set_due()
    with (state / 'profile-maintenance.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch.object(r, 'finish', side_effect=KeyboardInterrupt):
            try: policy.run(apply=True)
            except KeyboardInterrupt: pass
            else: raise AssertionError('Interruption was not injected')
    assert row()['last_status'] == 'running' and r.mail.pending.exists()
    pending = r.mail.pending.read_bytes()
    cli(module, 'run', '--apply', success=False)
    cli(module, 'acknowledge', '--mailbox', address, '--apply', success=False)
    assert pending == r.mail.pending.read_bytes()
    cli('vectorcp.mail_recovery', 'recover', '--apply')
    due_after = row()['next_run']
    cli(module, 'acknowledge', '--mailbox', address, '--apply')
    assert row()['last_status'] == 'interrupted' and row()['next_run'] == due_after
    assert not r.mail.pending.exists()
    assert r.read_snapshot(ident) == snapshot
    cli(module, 'remove', '--mailbox', address, '--apply')
    assert policy.load()['policies'] == before_policies
    assert r.read_snapshot(ident) == snapshot and records() == before_records
    passed('interrupted native attempt is never replayed; acknowledgement cannot bypass mail recovery; removing a policy preserves snapshots and mailbox data')
    # Old/manual copies and previous policy lineages must never be adopted.
    baseline = {p.name: hashlib.sha256((p / 'manifest.json').read_bytes()).hexdigest()
                for p in r.root.iterdir() if len(p.name) == 24}
    manual = cli('vectorcp.mail_recovery', 'backup', '--mailbox', address, '--apply')['id']
    baseline[manual] = hashlib.sha256((r.root / manual / 'manifest.json').read_bytes()).hexdigest()
    cli(module, 'configure', '--mailbox', address, '--frequency', 'daily', '--hour', '2', '--keep', '2', '--apply')
    evidence = state / 'mail-acceptance' / (name + '-retained-evidence')
    evidence.mkdir(mode=0o700)
    owned = []
    for _ in range(4):
        set_due()
        subprocess.run(['systemctl', 'start', 'vectorcp-mail-backup.service'], check=True, timeout=180)
        saved_id = row()['last_snapshot']; owned.append(saved_id)
        shutil.copytree(r.root / saved_id, evidence / saved_id)
        r.read_snapshot(saved_id)
    assert all(not (r.root / i).exists() for i in owned[:2])
    assert all((r.root / i).is_dir() for i in owned[-2:])
    for saved_id, digest in baseline.items():
        r.read_snapshot(saved_id)
        assert hashlib.sha256((r.root / saved_id / 'manifest.json').read_bytes()).hexdigest() == digest
    assert records() == before_records and not policy.retention.path.exists()
    passed('real hardened service rotates only its own newest lineage after verification; manual, older lineage and unrelated snapshots remain intact with private synthetic evidence')

    set_due(); unlink_original = Path.unlink; unlinks = [0]
    def interrupted_unlink(path, *a, **kw):
        if path.parent.name == 'messages':
            unlinks[0] += 1
            if unlinks[0] == 2: raise KeyboardInterrupt
        return unlink_original(path, *a, **kw)
    with (state / 'profile-maintenance.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch.object(Path, 'unlink', interrupted_unlink):
            try: policy.run(apply=True)
            except KeyboardInterrupt: pass
            else: raise AssertionError('Partial deletion was not interrupted')
    assert policy.retention.path.exists() and row()['last_status'] == 'running'
    pending_retention = policy.retention.path.read_bytes()
    cli(module, 'run', '--apply', success=False)
    cli(module, 'acknowledge', '--mailbox', address, '--apply', success=False)
    assert cli(module, 'status')['retention_pending']
    pids = {u: subprocess.check_output(['systemctl', 'show', '-p', 'MainPID', '--value', u], text=True).strip() for u in pids}
    original_policy = policy.path.read_bytes()
    assert cli(module, 'retention-recover')['check_only']
    assert policy.path.read_bytes() == original_policy and policy.retention.path.read_bytes() == pending_retention
    assert pids == {u: subprocess.check_output(['systemctl', 'show', '-p', 'MainPID', '--value', u], text=True).strip() for u in pids}
    cleanup = cli(module, 'retention-recover', '--apply')
    assert row()['last_status'] == 'succeeded' and not policy.retention.path.exists()
    latest = row()['last_snapshot']; r.read_snapshot(latest)
    shutil.copytree(r.root / latest, evidence / latest)
    assert all(not (r.root / i).exists() for i in cleanup['reclaimed'])
    assert all((r.root / i).is_dir() for i in cleanup['preserved'])
    for saved_id, digest in baseline.items():
        assert hashlib.sha256((r.root / saved_id / 'manifest.json').read_bytes()).hexdigest() == digest
    assert records() == before_records
    passed('partial unlink leaves a durable checkpoint and blocks timer replay and acknowledgement; read-only recovery preserves native PIDs and explicit recovery completes only the recorded deletion')

    client = mailbox()
    assert client.append('INBOX', '()', imaplib.Time2Internaldate(1700000002), data.replace(name.encode(), (name + '-after-rotation').encode()))[0] == 'OK'
    client.logout()
    cli('vectorcp.mail_recovery', 'restore', '--snapshot', latest, '--mailbox', address, '--apply')
    client = mailbox(); client.select('INBOX')
    assert client.search(None, 'HEADER', 'Subject', name + '-after-rotation')[1][0]
    assert client.select('Recovered-' + latest)[0] == 'OK'
    assert client.search(None, 'HEADER', 'Subject', name)[1][0]
    client.logout()
    cli(module, 'remove', '--mailbox', address, '--apply')
    assert policy.load()['policies'] == before_policies and records() == before_records
    r.read_snapshot(latest)
    passed('retained latest copy restores through real IMAPS while newer inbox mail survives; policy removal retains remaining copies and original access records')
    assert subprocess.check_output(['getenforce'], text=True).strip() == 'Enforcing'
    for unit in ('postfix', 'dovecot', 'vectorcp-agent', 'vectorcp-web'):
        subprocess.run(['systemctl', 'is-active', '--quiet', unit], check=True)
    call('logout')
    (state / 'mail-acceptance' / (name + '-result.json')).write_text(json.dumps({'checks': checks, 'selinux': 'Enforcing', 'snapshot': ident}, indent=2) + '\n')
    print('Completed ' + str(len(checks)) + ' native mail retention/scheduling groups.', flush=True)


if __name__ == '__main__':
    main()
