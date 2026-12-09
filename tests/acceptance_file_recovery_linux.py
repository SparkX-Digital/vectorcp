"""Opt-in file recovery against marked, disposable native hosting fixtures.

Creates a separate synthetic customer and bounded files/SQL. Existing customer
websites and archives are preserved. Never run on a production server.
"""
import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vectorcp.core import Engine, Fault


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--allow-disposable-host', action='store_true', required=True)
    parser.add_argument('--resume-fixture', action='store_true')
    args = parser.parse_args()
    state = Path('/var/lib/vectorcp')
    assert sys.platform.startswith('linux') and os.geteuid() == 0
    assert Path('/root/vectorcp-file-recovery-disposable-20261207').is_file(), 'Marked disposable guest required'
    os.umask(0o077)  # Match the installed privileged agent's private-file policy.
    private = state / 'file-recovery-acceptance-private.json'
    assert args.resume_fixture or not private.exists(), 'Use --resume-fixture to inspect and reuse this marked synthetic fixture'
    assert not (state / 'file-recovery-acceptance.json').exists(), 'A completed fixture must be preserved'
    context = json.loads((state / 'acceptance-context.json').read_text())
    checks = []
    def run(argv, **kwargs):
        return subprocess.run(argv, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs).stdout
    def passed(message):
        checks.append(message)
        print('PASS:', message, flush=True)
    run(['systemctl', 'stop', 'vectorcp-agent'])
    try:
        engine = Engine(state, '/srv/vectorcp/sites', '/etc/nginx/conf.d')
        owner = engine.login(context['owner_login'])
        def call(method, data=None, session=None):
            who = session or owner
            return engine.dispatch({'method': method, 'data': data or {}, 'token': who['token'], 'csrf': who['csrf']})
        def wait(job, expected='complete'):
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                with engine.db() as db:
                    row = dict(db.execute('SELECT * FROM jobs WHERE id=?', (job['job_id'],)).fetchone())
                if row['status'] not in ('queued', 'running'):
                    assert row['status'] == expected, row['message']
                    return row
                time.sleep(.25)
            raise AssertionError('Recovery job exceeded its deadline')
        if private.exists():
            saved = json.loads(private.read_text())
            username, password, uid = saved['username'], saved['password'], saved['user_id']
            assert username.startswith('recover')
            with engine.db() as db:
                fixture = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
            assert fixture['username'] == username and fixture['name'] == 'File recovery acceptance'
        else:
            username, password = 'recover' + secrets.token_hex(3), secrets.token_urlsafe(28)
            uid = call('accounts.create', {'username': username, 'name': 'File recovery acceptance',
                                         'password': password, 'storage_mb': 512, 'site_limit': 2})['id']
            private.write_text(json.dumps({'username': username, 'password': password, 'user_id': uid}))
            private.chmod(0o600)
        with engine.db() as db:
            slot = db.execute('SELECT hosting_slot FROM users WHERE id=?', (uid,)).fetchone()[0]
        if slot is None:
            wait(call('hosting.enable', {'id': uid, 'storage_mb': 512}))
        customer = engine.login({'username': username, 'password': password, 'entry': 'customer'})
        domain = username + '.acceptance.test'
        with engine.db() as db:
            existing = db.execute('SELECT * FROM sites WHERE user_id=?', (uid,)).fetchall()
        assert len(existing) <= 1
        if existing:
            assert existing[0]['domain'] == domain
            sid = existing[0]['id']
        else:
            sid = call('sites.create', {'domain': domain}, customer)['id']
        with engine.db() as db:
            allocation = db.execute('SELECT * FROM sites WHERE id=?', (sid,)).fetchone()
        if allocation['runtime'] == 'static':
            wait(call('hosting.php', {'site_id': sid}, customer))
        if not allocation['database_name']:
            wait(call('databases.create', {'site_id': sid}, customer))
        with engine.db() as db:
            site = dict(db.execute('SELECT * FROM sites WHERE id=?', (sid,)).fetchone())
            account = dict(db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone())
        root, slot = engine.site_root(site), engine.hosting.slot(account)
        name = site['database_name']
        def sql(statement):
            return engine.hosting.sql(slot, 'USE `%s`; %s' % (name, statement))
        def write(path, content):
            revision = (call('files.read', {'site_id': sid, 'path': path}, customer)['revision']
                        if (root / path).exists() else 'new')
            call('files.write', {'site_id': sid, 'path': path, 'content': content, 'revision': revision}, customer)
        def php():
            result = run(['curl', '--fail', '--silent', '--show-error', '--max-time', '10',
                          '--resolve', domain + ':80:127.0.0.1', 'http://' + domain + '/probe.php'])
            assert result == b'RECOVERY-PHP-OK', result
        if not (root / 'assets').exists():
            call('files.mkdir', {'site_id': sid, 'path': 'assets'}, customer)
        write('assets/note.txt', 'archive-one')
        write('probe.php', '<?php echo "RECOVERY-PHP-OK";')
        if (root / 'assets/new.txt').exists():
            assert args.resume_fixture and (root / 'assets/new.txt').read_text() == 'added-after-backup'
            revision = next(item['revision'] for item in call('files.list', {'site_id': sid, 'path': 'assets'}, customer)['files']
                            if item['name'] == 'new.txt')
            call('files.trash', {'site_id': sid, 'path': 'assets/new.txt', 'revision': revision}, customer)
        sql('CREATE TABLE IF NOT EXISTS recovery_probe(id INT PRIMARY KEY, value INT); INSERT INTO recovery_probe VALUES(1,11) ON DUPLICATE KEY UPDATE value=11;')
        wait(call('backups.full', {'site_id': sid}, customer))
        bid = call('backups.list', session=customer)['backups'][0]['id']
        php()
        passed('Real isolated PHP, private SQL and a saved full recovery point work')
        write('assets/note.txt', 'live-two')
        write('assets/new.txt', 'added-after-backup')
        sql('UPDATE recovery_probe SET value=22 WHERE id=1;')
        before_settings = tuple(site[k] for k in ('runtime', 'tls', 'wordpress_version', 'database_name'))
        previous_comparisons = set(root.glob('recovered-*'))
        row = wait(call('backups.files.restore', {'id': bid, 'path': 'assets', 'mode': 'new-folder'}, customer))
        comparison, = set(root.glob('recovered-*')) - previous_comparisons
        assert (comparison / 'assets/note.txt').read_text() == 'archive-one'
        assert not (comparison / 'probe.php').exists()
        assert (root / 'assets/note.txt').read_text() == 'live-two'
        assert (root / 'assets/new.txt').read_text() == 'added-after-backup'
        assert str(comparison.name) in row['message']
        assert (comparison / 'assets/note.txt').stat().st_uid == engine.hosting.identity(slot).pw_uid
        php()
        passed('New-folder recovery preserves current files and reports the comparison path with customer ownership')
        wait(call('backups.files.restore', {'id': bid, 'path': 'assets', 'mode': 'in-place'}, customer))
        assert (root / 'assets/note.txt').read_text() == 'archive-one'
        assert (root / 'assets/new.txt').read_text() == 'added-after-backup'
        assert sql('SELECT value FROM recovery_probe WHERE id=1;').strip() == b'22'
        with engine.db() as db:
            current = db.execute('SELECT * FROM sites WHERE id=?', (sid,)).fetchone()
        assert tuple(current[k] for k in ('runtime', 'tls', 'wordpress_version', 'database_name')) == before_settings
        assert not list(root.parent.glob('.vectorcp-recovery-*'))
        php()
        passed('In-place merge keeps newer files, SQL value and website settings; PHP resumes under enforcing SELinux')
        missing = wait(call('backups.files.restore', {'id': bid, 'path': 'absent', 'mode': 'in-place'}, customer), 'failed')
        assert 'absent' in missing['message']
        assert (root / 'assets/new.txt').read_text() == 'added-after-backup'
        php()
        passed('Missing selection fails without changing the website or stopping PHP')
        other_name, other_password = 'outside' + secrets.token_hex(3), secrets.token_urlsafe(28)
        call('accounts.create', {'username': other_name, 'name': 'Recovery scope acceptance',
                                'password': other_password, 'storage_mb': 10})
        other = engine.login({'username': other_name, 'password': other_password, 'entry': 'customer'})
        try:
            call('backups.files.restore', {'id': bid, 'path': '', 'mode': 'in-place'}, other)
        except Fault as error:
            assert error.status == 404
        else:
            raise AssertionError('Cross-customer recovery accepted')
        passed('Another customer cannot recover this account archive')
        run(['systemctl', 'stop', 'vectorcp-php@' + slot])
        wait(call('backups.files.restore', {'id': bid, 'path': 'assets/note.txt', 'mode': 'in-place'}, customer))
        inactive = subprocess.run(['systemctl', 'is-active', '--quiet', 'vectorcp-php@' + slot]).returncode
        assert inactive == 3
        engine.hosting.start_php(slot)
        php()
        passed('An intentionally inactive PHP service stays inactive during recovery')
        # Full restoration is separate: its archive replaces files AND primary SQL.
        wait(call('backups.restore', {'id': bid}, customer))
        assert sql('SELECT value FROM recovery_probe WHERE id=1;').strip() == b'11'
        assert not (root / 'assets/new.txt').exists()
        php()
        passed('Full website restore still replaces files and SQL and serves PHP afterwards')
        report = {'version': '0.4.10', 'date': time.strftime('%Y-%m-%d', time.gmtime()), 'checks': checks,
                  'selinux': run(['getenforce']).decode().strip(), 'synthetic_domain': domain,
                  'limits': ['No independent-server, offsite, whole-account or whole-server recovery tested',
                             'Interrupted file recovery needs manual administrator inspection']}
        target = state / 'file-recovery-acceptance.json'
        target.write_text(json.dumps(report, indent=2)); target.chmod(0o600)
        print('FILE_RECOVERY_ACCEPTANCE_PASSED', flush=True)
    finally:
        run(['systemctl', 'start', 'vectorcp-agent', 'vectorcp-web'])


if __name__ == '__main__':
    main()
