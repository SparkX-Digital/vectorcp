"""Opt-in real age/SFTP/IMAPS checks on the marked disposable mail guest.

Requires the stopped, restricted loopback SFTP fixture from acceptance_data_linux.
Retains all new synthetic snapshots and encrypted files. No Internet mail or
independent offsite server is used. Never run on a customer installation.
"""
import argparse
import fcntl
import hashlib
import imaplib
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import ssl
import subprocess
import time

from vectorcp.agent import rpc
from vectorcp.mail_offsite import MailOffsite
from vectorcp.mail_recovery import Recovery, MAX_BYTES


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--apply', action='store_true')
    p.add_argument('--scheduled', action='store_true', help='Also exercise the draft required-copy policy through its hardened service')
    args = p.parse_args()
    state = Path('/var/lib/vectorcp')
    if not args.apply or os.geteuid() != 0 or not (state / 'acceptance-context.json').is_file():
        raise SystemExit('Requires --apply as root on the marked disposable acceptance guest.')
    os.umask(0o077)
    assert json.loads(Path('/etc/vectorcp/mail/installed.json').read_text())['listen'] == ['127.0.0.1']
    assert subprocess.check_output(['getenforce'], text=True).strip() == 'Enforcing'
    config = state / 'mail-offsite.json'
    destinations = state / 'offsite/destinations.json'
    assert not config.exists() and not destinations.exists(), 'Preserve existing configuration; use an unconfigured fixture.'
    fixture = Path('/var/lib/vectorcp-offsite-acceptance')
    sshd_config = (fixture / 'sshd_config').read_text()
    assert all(v in sshd_config for v in ('ListenAddress 127.0.0.1', 'Port 22222', 'AllowUsers vectorcp-offsite-test', 'ForceCommand internal-sftp'))
    assert not subprocess.check_output(['ss', '-ltnH', 'sport = :22222'])
    evidence = state / 'mail-acceptance' / ('offsite-' + secrets.token_hex(6))
    evidence.mkdir(mode=0o700)
    checks = []
    def passed(value):
        checks.append(value); print('PASS ' + value, flush=True)
    def cli(action, *arguments, success=True):
        result = subprocess.run(['python3', '-m', 'vectorcp.mail_offsite', action, *arguments], capture_output=True, text=True, timeout=180)
        assert (result.returncode == 0) == success, result.stderr[-1000:]
        return json.loads(result.stdout) if success else result
    key = evidence / 'recovery.agekey'
    subprocess.run(['age-keygen', '-o', str(key)], check=True, stderr=subprocess.DEVNULL)
    key.chmod(0o600)
    recipient = subprocess.check_output(['age-keygen', '-y', str(key)], text=True).strip()
    d = dict(id='mail-test', label='Loopback mail test', host='127.0.0.1', port=22222, user='vectorcp-offsite-test',
             path=str(fixture / 'backups'), key=str(fixture / 'client'), known_hosts=str(fixture / 'known_hosts'))
    def write(path, value):
        path.write_text(json.dumps(value)); path.chmod(0o600)
    log = (evidence / 'sshd.log').open('wb')
    sshd = subprocess.Popen(['/usr/sbin/sshd', '-D', '-e', '-f', str(fixture / 'sshd_config')], stdout=subprocess.DEVNULL, stderr=log)
    try:
        deadline = time.monotonic() + 10
        while not subprocess.check_output(['ss', '-ltnH', 'sport = :22222']):
            assert sshd.poll() is None and time.monotonic() < deadline, 'Fixture sshd did not become ready.'
            time.sleep(.1)
        write(destinations, [d])
        write(config, dict(version=1, destination=d['id'], identity=str(key), recipient=recipient))
        login = json.loads((state / 'acceptance-context.json').read_text())['owner_login']
        session = rpc('/run/vectorcp/agent.sock', {'method': 'login', 'data': login})
        def call(method, data=None):
            return rpc('/run/vectorcp/agent.sock', {'method': method, 'data': data or {}, 'token': session['token'], 'csrf': session['csrf']})
        mf = json.loads((state / 'mail-acceptance/fixture.json').read_text())
        name, password = 'offsite-' + secrets.token_hex(5), secrets.token_urlsafe(24)
        site_id = mf['sites'][0][0]
        call('mail.create', {'site_id': site_id, 'local': name, 'quota_mb': 16, 'password': password})
        domain = next(v for v in call('mail.list')['domains'] if v['site_id'] == site_id)
        box = next(v for v in domain['mailboxes'] if v['local'] == name)
        address = box['address']
        context = ssl.create_default_context(cafile='/root/vectorcp-mail-test-tls/cert.pem')
        class IMAP(imaplib.IMAP4_SSL):
            def _create_socket(self, timeout):
                return context.wrap_socket(socket.create_connection(('127.0.0.1', 993), timeout), server_hostname='mail.example.test')
        def mailbox():
            client = IMAP('mail.example.test', 993, timeout=20); client.login(address, password); return client
        original = ('Subject: ' + name + '\r\n\r\nPrivate offsite fixture.\r\n').encode()
        client = mailbox(); assert client.append('INBOX', '(\\Seen)', imaplib.Time2Internaldate(1700000000), original)[0] == 'OK'; client.logout()
        r = Recovery(); o = MailOffsite(r)
        ident = r.backup(address, apply=True)['id']
        snapshot = r.read_snapshot(ident)
        def records():
            with sqlite3.connect(state / 'control.sqlite3') as db:
                return {t: db.execute('SELECT * FROM ' + t + ' ORDER BY 1').fetchall() for t in ('mail_domains', 'mailboxes', 'mail_aliases')}
        def pids():
            return {u: subprocess.check_output(['systemctl', 'show', '-p', 'MainPID', '--value', u], text=True).strip() for u in ('postfix', 'dovecot', 'vectorcp-agent', 'vectorcp-web')}
        before_db = (state / 'control.sqlite3').read_bytes(); before_pids = pids(); before_records = records()
        assert cli('send', '--snapshot', ident)['check_only']
        with (state / 'profile-maintenance.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            cli('send', '--snapshot', ident, '--apply', success=False)
        assert not o.load() or all(v['snapshot'] != ident for v in o.load())
        copy = cli('send', '--snapshot', ident, '--apply')['copy']
        receipt = next(v for v in o.load() if v['id'] == copy)
        remote = Path(o.remote(d, receipt)); encrypted = remote.read_bytes()
        assert encrypted.startswith(b'age-encryption.org/v1') and original not in encrypted and address.encode() not in encrypted
        assert remote.stat().st_mode & 0o777 == 0o600
        assert cli('fetch', '--copy', copy)['check_only']
        assert cli('fetch', '--copy', copy, '--apply')['verified']
        assert before_db == (state / 'control.sqlite3').read_bytes() and before_pids == pids()
        passed('real age encryption, pinned restricted SFTP round trip and check-only commands preserve database bytes and all native service PIDs')

        wrong = evidence / 'wrong-known-hosts'; wrong.write_text(''); wrong.chmod(0o600)
        write(destinations, [dict(d, known_hosts=str(wrong))])
        cli('fetch', '--copy', copy, '--apply', success=False)
        write(destinations, [d])
        altered = bytearray(encrypted); altered[-1] ^= 1
        remote.write_bytes(altered)
        cli('fetch', '--copy', copy, '--apply', success=False)
        remote.write_bytes(encrypted)
        assert r.read_snapshot(ident) == snapshot and before_pids == pids() and records() == before_records
        passed('wrong pinned host key and tampered remote ciphertext fail closed without replacing a local snapshot or restarting mail')

        (r.root / ident).rename(evidence / ('local-original-' + ident))
        client = mailbox(); newer = ('Subject: ' + name + '-newer\r\n\r\nRetain newer mail.\r\n').encode()
        assert client.append('INBOX', None, None, newer)[0] == 'OK'; client.logout()
        assert cli('fetch', '--copy', copy, '--apply')['verified']
        assert r.read_snapshot(ident) == snapshot and before_pids == pids()
        r.restore(ident, address, apply=True)
        client = mailbox(); client.select('INBOX')
        assert client.search(None, 'HEADER', 'Subject', name + '-newer')[1][0]
        assert client.select('Recovered-' + ident)[0] == 'OK'
        assert client.search(None, 'HEADER', 'Subject', name)[1][0]; client.logout()
        assert records() == before_records
        passed('missing local copy is fetched without touching live mail, then explicit additive recovery is readable through IMAPS while newer inbox mail survives')

        if args.scheduled:
            from acceptance_mail_scheduled_offsite_linux import verify_schedules
            verify_schedules(r, o, address, d, destinations, evidence, passed, session)

        # Maximum-size transport fixture, never written into a live Maildir.
        large_id = secrets.token_hex(12); large = r.root / large_id
        r.snapshot_room(MAX_BYTES + 4 * 1048576)
        large.mkdir(mode=0o700); (large / 'messages').mkdir(mode=0o700)
        data = large / 'messages/00000'
        with data.open('xb') as output:
            output.truncate(MAX_BYTES); output.flush(); os.fsync(output.fileno())
        data.chmod(0o600)
        sha = hashlib.sha256()
        with data.open('rb') as stream:
            for block in iter(lambda: stream.read(1048576), b''): sha.update(block)
        large_snapshot = dict(snapshot, id=large_id, bytes=MAX_BYTES, virtual_bytes=MAX_BYTES, folders={'': ''},
                              messages=[dict(snapshot['messages'][0], folder='', bytes=MAX_BYTES, virtual_bytes=MAX_BYTES, sha256=sha.hexdigest())])
        r.write(large / 'manifest.json', json.dumps(large_snapshot))
        r.read_snapshot(large_id)
        large_copy = cli('send', '--snapshot', large_id, '--apply')['copy']
        assert cli('fetch', '--copy', large_copy, '--apply')['verified']
        assert records() == before_records
        passed('maximum 256 MB snapshot sends and verifies through real age/SFTP under the acceptance unit memory cap without restoring large content into live mail')
        assert subprocess.check_output(['getenforce'], text=True).strip() == 'Enforcing'
        assert not r.mail.pending.exists() and not r.maintenance.exists()
        (evidence / 'result.json').write_text(json.dumps({'passed': len(checks), 'checks': checks, 'selinux': 'Enforcing',
            'independent_remote_server': False, 'internet_mail': False, 'snapshots_retained': [ident, large_id]}, indent=2))
    finally:
        # Retain fixture credentials/config privately, but leave no active remote
        # destination, encryption policy or extra listening service behind.
        for path in (config, destinations):
            if path.exists(): path.rename(evidence / path.name)
        sshd.terminate(); sshd.wait(timeout=10); log.close()
    print('Native encrypted mail acceptance: ' + str(len(checks)) + ' groups passed', flush=True)


if __name__ == '__main__':
    main()
