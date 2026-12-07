"""Root-only encrypted SFTP copies of existing verified mail snapshots.

No Engine, live Maildir writes, schedule changes or remote discovery. A private
local receipt pins the ciphertext and mailbox identity before fetch is allowed.
Encryption uses the optional age executable, never a home-grown file format.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tarfile
import tempfile
import time
from types import SimpleNamespace

from .core import Fault
from .distribution import available
from .mail_recovery import Recovery, IDENT, MAX_MESSAGES, present, regular, safe_directory
from .offsite import Offsite, MAX_COPY, checksum, quoted
from . import mail_profile as profile

RECIPIENT = re.compile(r'age1[023456789acdefghjklmnpqrstuvwxyz]{58}\Z')
SECRET = re.compile(r'AGE-SECRET-KEY-1[023456789ACDEFGHJKLMNPQRSTUVWXYZ]{58}\Z')
SHA = re.compile(r'[a-f0-9]{64}\Z')
MAX_RECEIPTS = 128


class MailOffsite:
    def __init__(self, recovery):
        self.r = recovery
        self.transport = Offsite(SimpleNamespace(state=recovery.state))
        self.receipts = recovery.state / 'mail-offsite-receipts'

    def command(self, args, output=None):
        try:
            result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=output or subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=180, env={'PATH': '/usr/bin:/bin'})
        except (OSError, subprocess.TimeoutExpired):
            raise Fault('The optional age tools are missing or timed out. Local mail was preserved.')
        if result.returncode:
            raise Fault('Mail encryption or authenticated decryption failed. Inspect the private key and copy; local mail was preserved.')
        return result.stdout

    def config(self):
        safe_directory(self.r.state, private=True)
        with regular(self.r.state / 'mail-offsite.json', private=True, maximum=16384) as (stream, _):
            d = json.load(stream)
        if (not isinstance(d, dict) or set(d) != {'version', 'destination', 'recipient', 'identity'}
                or type(d['version']) is not int or d['version'] != 1
                or not isinstance(d['recipient'], str) or not RECIPIENT.fullmatch(d['recipient'])
                or not isinstance(d['identity'], str) or not Path(d['identity']).is_absolute()):
            raise Fault('Review the private mail offsite configuration. Only a native X25519 age identity is supported.')
        # Refuse plugins, passphrases, SSH identities and executable key formats.
        with regular(Path(d['identity']), private=True, maximum=4096) as (stream, _):
            lines = [v.strip() for v in stream.read().decode('ascii').splitlines() if v.strip() and not v.startswith('#')]
        if len(lines) != 1 or not SECRET.fullmatch(lines[0]):
            raise Fault('Use one private, unencrypted native X25519 age identity; retain an independent private recovery copy.')
        recipient = self.command(['/usr/bin/age-keygen', '-y', d['identity']]).decode('ascii').strip()
        if recipient != d['recipient']:
            raise Fault('The mail encryption recipient does not match the private recovery identity.')
        destination = self.transport.destination(d['destination'])
        binding = {k: destination[k] for k in ('id', 'host', 'port', 'user', 'path')}
        d['binding'] = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
        return d, destination

    def ready(self, address):
        if present(self.r.state / 'mail-retention-pending.json'):
            raise Fault('Inspect and recover interrupted mail retention before offsite work.')
        with self.r.db() as db:
            self.r.healthy(db)
            box = self.r.mailbox(db, address)
            owner = db.execute('SELECT * FROM users WHERE id=?', (box['user_id'],)).fetchone()
            if not available(db, owner):
                raise Fault('The mailbox account or its reseller is unavailable for offsite work.')
        return box

    def load(self):
        if not present(self.receipts):
            return []
        safe_directory(self.receipts, private=True)
        paths = list(self.receipts.iterdir())
        if len(paths) > MAX_RECEIPTS:
            raise Fault('Inspect the private offsite receipt allowance before continuing.')
        rows = []
        for path in sorted(paths):
            if not re.fullmatch(r'[a-f0-9]{24}\.json', path.name):
                raise Fault('An unknown entry in private offsite receipts needs review.')
            with regular(path, private=True, maximum=16384) as (stream, _):
                d = json.load(stream)
            if (not isinstance(d, dict) or type(d.get('version')) is not int or d['version'] != 1 or d.get('id') != path.stem
                    or not isinstance(d.get('snapshot'), str) or not IDENT.fullmatch(d['snapshot'])
                    or not all(isinstance(d.get(k), str) and SHA.fullmatch(d[k]) for k in ('sha256', 'manifest_sha256', 'binding'))
                    or type(d.get('bytes')) is not int or not 1 <= d['bytes'] <= MAX_COPY
                    or type(d.get('created')) is not int or not 0 <= d['created'] < 2**53
                    or not isinstance(d.get('recipient'), str) or not RECIPIENT.fullmatch(d['recipient'])
                    or not isinstance(d.get('destination'), str)
                    or not isinstance(d.get('address'), str) or len(d['address']) > 320
                    or not re.fullmatch(r'[a-f0-9]{32}', str(d.get('mailbox_id', '')))
                    or any(type(d.get(k)) is not int or d[k] < 1 for k in ('user_id', 'site_id'))):
                raise Fault('A private mail offsite receipt is invalid; it was preserved.')
            rows.append(d)
        return rows

    def snapshot(self, ident):
        d = self.r.read_snapshot(ident)
        if set(p.name for p in (self.r.root / ident).iterdir()) != {'manifest.json', 'messages'}:
            raise Fault('Unknown snapshot entries must be inspected before offsite transport.')
        self.r.identity(d, self.ready(d['address']))
        return d

    def manifest_sha(self, root, ident):
        with regular(root / ident / 'manifest.json', private=True, maximum=4 * 1048576) as (stream, _):
            return hashlib.sha256(stream.read()).hexdigest()

    def space(self, size):
        # Plain archive, encrypted upload/download, decrypted archive and verified
        # tree coexist. Interrupted staging counts against the local allowance.
        self.r.snapshot_room(5 * size + 16 * 1048576, adding=True)

    def pack(self, ident, target):
        source = self.r.root / ident
        with target.open('xb') as output:
            os.chmod(target, 0o600)
            with tarfile.open(fileobj=output, mode='w|', format=tarfile.USTAR_FORMAT) as archive:
                for name in ['manifest.json'] + ['messages/' + p.name for p in sorted((source / 'messages').iterdir())]:
                    with regular(source / name, private=True) as (stream, info):
                        item = tarfile.TarInfo(name)
                        item.size, item.mode = info.st_size, 0o600
                        archive.addfile(item, stream)
            output.flush(); os.fsync(output.fileno())
        if target.stat().st_size > MAX_COPY:
            raise Fault('The packed mail snapshot exceeds the offsite transfer limit.')

    def crypt(self, source, target, config, decrypt=False):
        # Filesize bound also contains partial output from a failed decryption.
        with target.open('xb') as output:
            os.chmod(target, 0o600)
            args = ['/usr/bin/prlimit', '--fsize=' + str(MAX_COPY), '--', '/usr/bin/age']
            args += ['--decrypt', '--identity', config['identity']] if decrypt else ['--encrypt', '--recipient', config['recipient']]
            self.command(args + [str(source)], output=output)
            output.flush(); os.fsync(output.fileno())

    def unpack(self, archive, folder, receipt):
        # Never extract an archive member by its supplied path. Only bounded
        # regular manifest/numeric message entries may become private files.
        root = folder / 'verified'
        root.mkdir(mode=0o700)
        target = root / receipt['snapshot']
        target.mkdir(mode=0o700); (target / 'messages').mkdir(mode=0o700)
        seen, total = set(), 0
        with tarfile.open(archive, 'r|') as stream:
            for item in stream:
                if (not item.isreg() or item.pax_headers or item.name in seen or len(seen) > MAX_MESSAGES
                        or not (item.name == 'manifest.json' or re.fullmatch(r'messages/[0-9]{5}', item.name))
                        or item.size < 0 or item.size > (4 * 1048576 if item.name == 'manifest.json' else MAX_COPY)):
                    raise Fault('The decrypted mail archive has an unsupported entry; no snapshot was published.')
                total += item.size
                if total > MAX_COPY:
                    raise Fault('The decrypted mail archive exceeds the transport bound.')
                seen.add(item.name)
                with stream.extractfile(item) as source, (target / item.name).open('xb') as output:
                    os.chmod(target / item.name, 0o600)
                    remaining = item.size
                    while remaining:
                        block = source.read(min(262144, remaining))
                        if not block:
                            raise Fault('The decrypted mail archive is truncated.')
                        output.write(block); remaining -= len(block)
                    output.flush(); os.fsync(output.fileno())
        r = SimpleNamespace(root=root)
        d = Recovery.read_snapshot(r, receipt['snapshot'])
        self.r.identity(d, receipt)
        if self.manifest_sha(root, receipt['snapshot']) != receipt['manifest_sha256']:
            raise Fault('The fetched mail manifest does not match its private receipt.')
        self.r.mail.fsync(target / 'messages'); self.r.mail.fsync(target); self.r.mail.fsync(root)
        return target

    def remote(self, destination, receipt):
        return destination['path'].rstrip('/') + '/mail-' + receipt['snapshot'] + '-' + receipt['sha256'] + '.tar.age'

    def download(self, d, receipt, folder, config):
        encrypted, plain = folder / 'received.age', folder / 'decrypted.tar'
        self.transport.transfer(d, ['get ' + quoted(self.remote(d, receipt)) + ' ' + quoted(encrypted)], folder)
        with regular(encrypted, private=True, maximum=MAX_COPY) as (_, info):
            if info.st_size != receipt['bytes'] or checksum(encrypted) != receipt['sha256']:
                raise Fault('The remote encrypted mail copy differs from its private receipt. Local copies were preserved.')
        self.crypt(encrypted, plain, config, decrypt=True)
        return self.unpack(plain, folder, receipt)

    def send(self, ident, apply=False, expected=None):
        snapshot = self.snapshot(ident)
        config, destination = self.config()
        if expected is not None and any(expected.get(key) != config[key] for key in ('destination', 'binding', 'recipient')):
            raise Fault('The scheduled mail destination or encryption recipient changed; no encrypted copy was sent. Local snapshots were preserved.')
        rows = self.load()
        manifest_sha = self.manifest_sha(self.r.root, ident)
        if any(d['snapshot'] == ident and d['binding'] == config['binding'] and d['recipient'] == config['recipient'] for d in rows):
            raise Fault('This mail snapshot already has a receipt for this destination and key. Use fetch to verify or recover it.')
        if len(rows) >= MAX_RECEIPTS:
            raise Fault('The 128-receipt mail allowance was reached. Preserve receipts and review storage as root.')
        self.space(snapshot['bytes'] + 4 * 1048576 + (len(snapshot['messages']) + 1) * 1024)
        if not apply:
            return {'check_only': True, 'snapshot': ident, 'address': snapshot['address'], 'destination': destination['id']}
        receipt = {k: snapshot[k] for k in ('mailbox_id', 'site_id', 'user_id', 'address')}
        receipt.update(version=1, id=secrets.token_hex(12), snapshot=ident, manifest_sha256=manifest_sha,
                       destination=destination['id'], binding=config['binding'], recipient=config['recipient'], created=int(time.time()))
        with tempfile.TemporaryDirectory(prefix='.partial-offsite-', dir=self.r.root) as temporary:
            folder = Path(temporary)
            plain, encrypted = folder / 'snapshot.tar', folder / 'snapshot.tar.age'
            self.pack(ident, plain)
            self.crypt(plain, encrypted, config)
            receipt.update(bytes=encrypted.stat().st_size, sha256=checksum(encrypted))
            if receipt['bytes'] > MAX_COPY:
                raise Fault('The encrypted mail copy exceeds the transport bound.')
            remote = self.remote(destination, receipt)
            staging = remote + '.upload-' + secrets.token_hex(8)
            self.transport.transfer(destination, ['put ' + quoted(encrypted) + ' ' + quoted(staging),
                'chmod 600 ' + quoted(staging), 'rename ' + quoted(staging) + ' ' + quoted(remote)], folder)
            self.download(destination, receipt, folder, config)
            self.snapshot(ident)
            if self.manifest_sha(self.r.root, ident) != manifest_sha:
                raise Fault('The source snapshot changed during offsite verification; no receipt was published.')
            self.receipts.mkdir(mode=0o700, exist_ok=True); safe_directory(self.receipts, private=True)
            self.r.mail.fsync(self.r.state)
            target = self.receipts / (receipt['id'] + '.json')
            if present(target):
                raise Fault('A private receipt identifier is already occupied; it was preserved.')
            self.r.write(target, json.dumps(receipt, sort_keys=True) + '\n')
        return {'copy': receipt['id'], 'snapshot': ident, 'destination': destination['id'], 'verified': True}

    def fetch(self, copy, apply=False):
        receipt = next((d for d in self.load() if d['id'] == copy), None)
        if not receipt:
            raise Fault('Choose an existing private mail offsite receipt.')
        config, destination = self.config()
        if any(receipt[k] != config[k] for k in ('binding', 'recipient')) or receipt['destination'] != destination['id']:
            raise Fault('The mail destination or encryption key changed. Preserve the original configuration and receipt for recovery.')
        self.r.identity(receipt, self.ready(receipt['address']))
        self.space(receipt['bytes'])
        existing = self.r.root / receipt['snapshot']
        if present(existing):
            self.snapshot(receipt['snapshot'])
            if self.manifest_sha(self.r.root, receipt['snapshot']) != receipt['manifest_sha256']:
                raise Fault('A different local snapshot occupies this identifier; it was preserved.')
        if not apply:
            return {'check_only': True, 'copy': copy, 'snapshot': receipt['snapshot'], 'local_exists': present(existing)}
        self.r.root.mkdir(mode=0o700, exist_ok=True); safe_directory(self.r.root, private=True)
        self.r.mail.fsync(self.r.state)
        with tempfile.TemporaryDirectory(prefix='.partial-offsite-', dir=self.r.root) as temporary:
            verified = self.download(destination, receipt, Path(temporary), config)
            self.r.identity(receipt, self.ready(receipt['address']))
            if present(existing):
                self.snapshot(receipt['snapshot'])
                if self.manifest_sha(self.r.root, receipt['snapshot']) != receipt['manifest_sha256']:
                    raise Fault('A local snapshot changed during fetch; it was preserved.')
            else:
                os.rename(verified, existing); self.r.mail.fsync(self.r.root)
        return {'copy': copy, 'snapshot': receipt['snapshot'], 'verified': True, 'restored_mail': False}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=('send', 'fetch', 'list'))
    p.add_argument('--snapshot', help='Existing private local snapshot identifier for send')
    p.add_argument('--copy', help='Existing private receipt identifier for fetch')
    p.add_argument('--apply', action='store_true', help='Transfer and verify; otherwise check locally only')
    args = p.parse_args()
    if os.geteuid() != 0 or not Path('/etc/almalinux-release').is_file() or 'release 9.' not in Path('/etc/almalinux-release').read_text():
        raise SystemExit('Run as root on the supported AlmaLinux 9 VectorCP installation.')
    if ((args.action == 'send' and (not args.snapshot or args.copy))
            or (args.action == 'fetch' and (not args.copy or args.snapshot))
            or (args.action == 'list' and (args.snapshot or args.copy or args.apply))):
        p.error('send requires only --snapshot; fetch requires only --copy; list is read-only')
    try:
        offsite = MailOffsite(Recovery())
        def run():
            if args.action == 'send':
                return offsite.send(args.snapshot, args.apply)
            if args.action == 'fetch':
                return offsite.fetch(args.copy, args.apply)
            return {'copies': [{k: d[k] for k in ('id', 'snapshot', 'address', 'destination', 'created', 'bytes')} for d in offsite.load()]}
        if args.apply:
            with (profile.STATE / 'profile-maintenance.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = run()
        else:
            result = run()
        print(json.dumps(result, sort_keys=True))
    except Fault as error:
        raise SystemExit(str(error))
    except (OSError, ValueError, TypeError, KeyError, tarfile.TarError):
        # Config paths, key material, remote output and message data stay private.
        raise SystemExit('Mail offsite operation refused or failed. Inspect private configuration, keys, capacity and retained copies; live mail was preserved.')


if __name__ == '__main__':
    main()
