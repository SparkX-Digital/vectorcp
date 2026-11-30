import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tarfile
import unittest
from unittest.mock import patch

from test_mail_recovery import MailRecoveryTests as Fixture
from vectorcp.core import Fault
from vectorcp.mail_offsite import MailOffsite


@unittest.skipUnless(shutil.which('age') and shutil.which('age-keygen'), 'Optional age tools required; native acceptance must also pass')
class MailOffsiteTests(unittest.TestCase):
    setup_fixture = Fixture.setUp
    add_message = Fixture.add_message
    inventory = Fixture.inventory
    backup = Fixture.backup

    def setUp(self):
        self.setup_fixture()
        self.ident = self.backup()
        self.o = MailOffsite(self.r)
        self.private = self.r.state / 'offsite'
        self.private.mkdir(mode=0o700)
        self.key = self.private / 'mail.agekey'
        subprocess.run([shutil.which('age-keygen'), '-o', str(self.key)], check=True, stderr=subprocess.DEVNULL)
        self.key.chmod(0o600)
        self.recipient = subprocess.check_output([shutil.which('age-keygen'), '-y', str(self.key)], text=True).strip()
        for name in ('ssh-key', 'known_hosts'):
            (self.private / name).write_text('fixture'); (self.private / name).chmod(0o600)
        self.d = dict(id='archive', label='Mail archive', host='127.0.0.1', port=2222, user='archive', path='/archive',
                      key=str(self.private / 'ssh-key'), known_hosts=str(self.private / 'known_hosts'))
        self.save(self.private / 'destinations.json', [self.d])
        self.config = dict(version=1, destination='archive', recipient=self.recipient, identity=str(self.key))
        self.save(self.r.state / 'mail-offsite.json', self.config)
        self.remote = self.r.state / 'fake-remote'
        self.remote.mkdir(mode=0o700)
        original = self.o.command
        def command(args, output=None):
            args = list(args)
            if args[0] == '/usr/bin/prlimit' and not Path('/usr/bin/prlimit').exists():
                args = args[3:]
            args = [shutil.which(Path(v).name) if v in ('/usr/bin/age', '/usr/bin/age-keygen') else v for v in args]
            return original(args, output)
        self.patcher = patch.object(self.o, 'command', side_effect=command)
        self.patcher.start(); self.addCleanup(self.patcher.stop)
        self.transfer = patch.object(self.o.transport, 'transfer', side_effect=self.copy_files)
        self.transfer.start(); self.addCleanup(self.transfer.stop)

    def save(self, path, value):
        path.write_text(json.dumps(value)); path.chmod(0o600)

    def copy_files(self, destination, lines, folder):
        for line in lines:
            args = shlex.split(line)
            if args[0] == 'put':
                shutil.copyfile(args[1], self.remote / Path(args[2]).name)
            elif args[0] == 'rename':
                (self.remote / Path(args[1]).name).rename(self.remote / Path(args[2]).name)
            elif args[0] == 'get':
                shutil.copyfile(self.remote / Path(args[1]).name, args[2]); os.chmod(args[2], 0o600)
            elif args[0] == 'chmod':
                (self.remote / Path(args[2]).name).chmod(0o600)
            else:
                raise AssertionError(line)

    def send(self):
        return self.o.send(self.ident, apply=True)['copy']

    def test_check_only_has_no_network_database_mail_or_receipt_mutations(self):
        before = self.inventory(); database = self.fixture.e.db_path.read_bytes()
        with patch.object(self.o.transport, 'transfer', side_effect=AssertionError('network')):
            self.assertTrue(self.o.send(self.ident)['check_only'])
        self.assertEqual(before, self.inventory())
        self.assertEqual(database, self.fixture.e.db_path.read_bytes())
        self.assertFalse(self.o.receipts.exists())
        self.assertEqual(list(self.remote.iterdir()), [])

    def test_send_encrypts_private_content_and_fetch_is_additive_idempotent(self):
        before = self.inventory(); database = self.fixture.e.db_path.read_bytes()
        copy = self.send()
        receipt = self.o.load()[0]
        encrypted = next(self.remote.iterdir()).read_bytes()
        self.assertTrue(encrypted.startswith(b'age-encryption.org/v1'))
        for value in (b'Private fixture', self.address.encode(), b'Subject:', self.key.read_bytes()):
            self.assertNotIn(value, encrypted)
        self.assertTrue(self.o.fetch(copy)['check_only'])
        self.assertTrue(self.o.fetch(copy, apply=True)['verified'])
        original_manifest = (self.r.root / self.ident / 'manifest.json').read_bytes()
        retained = self.r.state / 'private-original-snapshot'
        (self.r.root / self.ident).rename(retained)
        self.add_message('', 'new', 'later-mail', b'Subject: later\r\n\r\nKeep me\r\n')
        current = self.inventory()
        self.assertFalse(self.o.fetch(copy)['local_exists'])
        result = self.o.fetch(copy, apply=True)
        self.assertTrue(result['verified']); self.assertFalse(result['restored_mail'])
        self.assertEqual(original_manifest, (self.r.root / self.ident / 'manifest.json').read_bytes())
        self.r.read_snapshot(self.ident)
        self.assertEqual(current, self.inventory()); self.assertEqual(database, self.fixture.e.db_path.read_bytes())
        self.assertTrue(all(current[k] == v for k, v in before.items()))
        self.assertEqual(hashlib.sha256(encrypted).hexdigest(), receipt['sha256'])
        self.assertEqual(self.o.receipts.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.o.receipts / (copy + '.json')).stat().st_mode & 0o777, 0o600)
        self.assertFalse(any(p.name.startswith('.partial-offsite-') for p in self.r.root.iterdir()))

    def test_remote_corruption_does_not_replace_existing_snapshot_or_publish_missing_one(self):
        copy = self.send(); manifest = (self.r.root / self.ident / 'manifest.json').read_bytes()
        next(self.remote.iterdir()).write_bytes(b'corrupt')
        with self.assertRaisesRegex(Fault, 'differs'):
            self.o.fetch(copy, apply=True)
        self.assertEqual(manifest, (self.r.root / self.ident / 'manifest.json').read_bytes())
        (self.r.root / self.ident).rename(self.r.state / 'retained')
        with self.assertRaises(Fault): self.o.fetch(copy, apply=True)
        self.assertFalse((self.r.root / self.ident).exists())

    def test_authentication_failure_even_with_matching_ciphertext_hash_never_publishes(self):
        copy = self.send(); receipt = self.o.load()[0]
        p = next(self.remote.iterdir()); data = bytearray(p.read_bytes()); data[-1] ^= 1
        p.write_bytes(data)
        receipt['sha256'] = hashlib.sha256(data).hexdigest()
        p.rename(self.remote / Path(self.o.remote(self.d, receipt)).name)
        self.save(self.o.receipts / (copy + '.json'), receipt)
        (self.r.root / self.ident).rename(self.r.state / 'retained')
        with self.assertRaisesRegex(Fault, 'authenticated decryption failed'):
            self.o.fetch(copy, apply=True)
        self.assertFalse((self.r.root / self.ident).exists())

    def test_failure_or_interruption_after_upload_never_records_success(self):
        before = self.inventory()
        with patch.object(self.o, 'download', side_effect=Fault('connection lost')):
            with self.assertRaises(Fault): self.send()
        self.assertEqual(self.o.load(), []); self.assertEqual(before, self.inventory())
        self.assertTrue(list(self.remote.iterdir()))
        with patch.object(self.r, 'write', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt): self.send()
        self.assertEqual(self.o.load(), []); self.r.read_snapshot(self.ident)

    def test_wrong_key_destination_identity_and_local_collision_are_refused(self):
        copy = self.send(); receipt = self.o.load()[0]
        self.config['recipient'] = 'age1' + 'q' * 58
        self.save(self.r.state / 'mail-offsite.json', self.config)
        with self.assertRaises(Fault): self.o.fetch(copy, apply=True)
        self.config['recipient'] = self.recipient; self.save(self.r.state / 'mail-offsite.json', self.config)
        self.d['path'] = '/other'; self.save(self.private / 'destinations.json', [self.d])
        with self.assertRaisesRegex(Fault, 'destination or encryption key changed'):
            self.o.fetch(copy, apply=True)
        self.d['path'] = '/archive'; self.save(self.private / 'destinations.json', [self.d])
        receipt['mailbox_id'] = 'f' * 32; self.save(self.o.receipts / (copy + '.json'), receipt)
        with self.assertRaisesRegex(Fault, 'different mailbox'): self.o.fetch(copy, apply=True)
        receipt['mailbox_id'] = self.r.read_snapshot(self.ident)['mailbox_id']
        receipt['manifest_sha256'] = '0' * 64; self.save(self.o.receipts / (copy + '.json'), receipt)
        with self.assertRaisesRegex(Fault, 'different local snapshot'): self.o.fetch(copy, apply=True)

    def test_unsafe_config_key_receipt_and_snapshot_are_preserved_and_refused(self):
        for path in (self.key, self.r.state / 'mail-offsite.json'):
            path.chmod(0o644)
            with self.assertRaises(Fault): self.o.send(self.ident)
            path.chmod(0o600)
        original = self.key.read_bytes()
        self.key.write_text('AGE-PLUGIN-EXEC-1example\n')
        with self.assertRaises(Fault): self.o.send(self.ident)
        self.key.write_bytes(original)
        copy = self.send(); receipt_path = self.o.receipts / (copy + '.json')
        receipt_path.chmod(0o644)
        with self.assertRaises(Fault): self.o.load()
        receipt_path.chmod(0o600)
        extra = self.r.root / self.ident / 'unknown'
        extra.write_text('preserve'); extra.chmod(0o600)
        with self.assertRaisesRegex(Fault, 'Unknown snapshot entries'): self.o.fetch(copy)
        self.assertTrue(extra.exists())

    def test_locked_account_pending_retention_and_capacity_block_before_network(self):
        with self.fixture.e.db() as db: db.execute('UPDATE users SET active=0 WHERE id=?', (self.fixture.uid,))
        with self.assertRaisesRegex(Fault, 'unavailable'): self.o.send(self.ident)
        with self.fixture.e.db() as db: db.execute('UPDATE users SET active=1 WHERE id=?', (self.fixture.uid,))
        pending = self.r.state / 'mail-retention-pending.json'; pending.write_text('retained')
        with self.assertRaisesRegex(Fault, 'retention'): self.o.send(self.ident)
        pending.unlink()
        with patch.object(self.r, 'snapshot_room', side_effect=Fault('capacity')):
            with self.assertRaisesRegex(Fault, 'capacity'): self.o.send(self.ident, apply=True)
        self.assertEqual(list(self.remote.iterdir()), []); self.assertFalse(self.o.receipts.exists())

    def test_duplicate_send_refused_without_replacing_receipt(self):
        self.send(); rows = self.o.load()
        with self.assertRaisesRegex(Fault, 'already has a receipt'): self.send()
        self.assertEqual(rows, self.o.load()); self.assertEqual(len(list(self.remote.iterdir())), 1)

    def test_private_links_and_receipt_allowance_refuse_without_network(self):
        with patch('vectorcp.mail_offsite.MAX_RECEIPTS', 0):
            with self.assertRaisesRegex(Fault, '128-receipt'): self.send()
        self.assertEqual(list(self.remote.iterdir()), [])
        copy = self.send(); path = self.o.receipts / (copy + '.json')
        retained = self.r.state / 'retained-receipt'; path.rename(retained); path.symlink_to(retained)
        with self.assertRaises(OSError): self.o.load()
        path.unlink(); os.link(retained, path)
        with self.assertRaises(Fault): self.o.load()
        self.assertEqual(retained.read_bytes(), path.read_bytes())

    def test_interruption_after_fetch_rename_leaves_verified_copy_for_safe_retry(self):
        copy = self.send()
        (self.r.root / self.ident).rename(self.r.state / 'retained')
        original = self.r.mail.fsync
        def interrupted(path):
            if Path(path) == self.r.root and (self.r.root / self.ident).exists():
                raise KeyboardInterrupt
            return original(path)
        with patch.object(self.r.mail, 'fsync', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt): self.o.fetch(copy, apply=True)
        self.r.read_snapshot(self.ident)
        before = (self.r.root / self.ident / 'manifest.json').stat().st_ino
        self.assertTrue(self.o.fetch(copy, apply=True)['verified'])
        self.assertEqual(before, (self.r.root / self.ident / 'manifest.json').stat().st_ino)

    def test_decrypted_archive_rejects_links_traversal_duplicates_and_extra_files(self):
        receipt = dict(self.r.read_snapshot(self.ident), snapshot=self.ident,
                       manifest_sha256=self.o.manifest_sha(self.r.root, self.ident))
        for name, kind in (('../escape', tarfile.REGTYPE), ('messages/00000', tarfile.SYMTYPE),
                           ('messages/00000', tarfile.LNKTYPE), ('unrecognized', tarfile.REGTYPE)):
            with tempfile_directory(self.r.state) as folder:
                archive = folder / 'bad.tar'
                with tarfile.open(archive, 'w') as stream:
                    info = tarfile.TarInfo(name); info.type = kind
                    stream.addfile(info, io.BytesIO(b''))
                with self.assertRaises(Fault): self.o.unpack(archive, folder, receipt)
        with tempfile_directory(self.r.state) as folder:
            archive = folder / 'duplicate.tar'
            with tarfile.open(archive, 'w') as stream:
                for _ in range(2): stream.addfile(tarfile.TarInfo('manifest.json'), io.BytesIO(b''))
            with self.assertRaisesRegex(Fault, 'unsupported entry'): self.o.unpack(archive, folder, receipt)
        self.assertFalse((self.r.state / 'escape').exists()); self.r.read_snapshot(self.ident)


def tempfile_directory(root):
    import contextlib
    import tempfile
    @contextlib.contextmanager
    def folder():
        with tempfile.TemporaryDirectory(dir=root) as value:
            yield Path(value)
    return folder()


del Fixture
