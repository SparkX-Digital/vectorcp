import hashlib
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_mail_recovery
from vectorcp.core import Fault
from vectorcp.mail_backup_policy import MailBackupPolicy


class MailRetentionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_mail_recovery.MailRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.r = self.fixture.r
        self.p = MailBackupPolicy(self.r)
        self.address = self.fixture.address
        self.now = 1795996800
        self.p.configure(self.address, 'daily', 2, keep=2, now=self.now, apply=True)

    def row(self):
        return self.p.load()['policies'][0]

    def run_due(self):
        value = self.p.load()
        value['policies'][0]['next_run'] = self.now - 1
        self.p.save(value)
        return self.p.run(now=self.now, apply=True)

    def copies(self):
        return {p.name: hashlib.sha256((p / 'manifest.json').read_bytes()).hexdigest()
                for p in self.r.root.iterdir() if not p.name.startswith('.')}

    def interrupt(self):
        self.run_due(); self.run_due()
        original = Path.unlink
        count = [0]
        def unlink(path, *args, **kw):
            if path.parent.name == 'messages':
                count[0] += 1
                if count[0] == 2:
                    raise KeyboardInterrupt
            return original(path, *args, **kw)
        with patch.object(Path, 'unlink', unlink), self.assertRaises(KeyboardInterrupt):
            self.run_due()
        self.assertTrue(self.p.retention.path.exists())
        self.assertEqual(self.row()['last_status'], 'running')
        return self.p.retention.load()

    def test_only_current_lineage_rotates_after_new_verified_copy(self):
        manual = self.fixture.backup()
        other = self.r.backup('hello@bob.example.test', apply=True)['id']
        foreign = self.r.backup(self.address, apply=True, schedule={'id': 'f' * 24, 'sequence': 1})['id']
        original = self.copies()
        before = self.fixture.inventory()
        scheduled = [self.run_due()['snapshot']['id'] for _ in range(5)]
        self.assertEqual(set(self.copies()), {manual, other, foreign, *scheduled[-2:]})
        for ident, digest in original.items(): self.assertEqual(self.copies()[ident], digest)
        self.assertEqual(self.fixture.inventory(), before)
        self.assertEqual(self.row()['sequence'], 5)
        self.assertFalse(self.p.retention.path.exists())
        self.fixture.assert_clear()

    def test_clock_rollback_uses_sequence_instead_of_creation_time(self):
        with patch('vectorcp.mail_recovery.time.time', return_value=2000): first = self.run_due()['snapshot']['id']
        with patch('vectorcp.mail_recovery.time.time', return_value=1000): second = self.run_due()['snapshot']['id']
        with patch('vectorcp.mail_recovery.time.time', return_value=500): third = self.run_due()['snapshot']['id']
        self.assertEqual(set(self.copies()), {second, third})
        self.assertNotIn(first, self.copies())

    def test_legacy_policy_upgrade_never_adopts_existing_copies(self):
        old = self.run_due()['snapshot']['id']
        value = self.p.load()
        for key in ('policy_id', 'sequence', 'keep'): value['policies'][0].pop(key)
        self.p.save(value)
        before = self.p.path.read_bytes()
        proposed = self.p.configure(self.address, 'daily', 2, keep=1, now=self.now)
        self.assertEqual(proposed['policy']['keep'], 1)
        self.assertEqual(self.p.path.read_bytes(), before)
        self.p.configure(self.address, 'daily', 2, keep=1, now=self.now, apply=True)
        self.run_due(); latest = self.run_due()['snapshot']['id']
        self.assertEqual(set(self.copies()), {old, latest})

    def test_remove_recreate_does_not_adopt_predecessor_copies(self):
        saved = self.run_due()['snapshot']['id']; lineage = self.row()['policy_id']
        self.p.remove(self.address, apply=True)
        self.p.configure(self.address, 'daily', 2, keep=1, now=self.now, apply=True)
        self.assertNotEqual(lineage, self.row()['policy_id'])
        self.run_due(); latest = self.run_due()['snapshot']['id']
        self.assertEqual(set(self.copies()), {saved, latest})

    def test_omitted_keep_preserves_setting_zero_disables_without_deletion(self):
        self.p.configure(self.address, 'weekly', 3, now=self.now, apply=True)
        self.assertEqual(self.row()['keep'], 2)
        self.p.configure(self.address, 'daily', 2, keep=0, now=self.now, apply=True)
        for _ in range(4): self.run_due()
        self.assertEqual(len(self.copies()), 4)
        before = self.copies()
        self.p.configure(self.address, 'daily', 2, keep=1, now=self.now, apply=True)
        self.assertEqual(self.copies(), before)  # Configuration alone never prunes.
        latest = self.run_due()['snapshot']['id']
        self.assertEqual(set(self.copies()), {latest})

    def test_check_only_does_not_delete_journal_or_change_service_pids(self):
        self.run_due(); self.run_due()
        value = self.p.load(); value['policies'][0]['next_run'] = 1; self.p.save(value)
        before = self.p.path.read_bytes(), self.copies(), self.r.mail.e.db_path.read_bytes()
        with patch.object(self.r, 'service') as services:
            self.assertTrue(self.p.run(now=self.now)['check_only'])
            services.assert_not_called()
        self.assertEqual(before, (self.p.path.read_bytes(), self.copies(), self.r.mail.e.db_path.read_bytes()))
        self.assertFalse(self.p.retention.path.exists())

    def test_capacity_or_new_copy_verification_failure_never_removes_old(self):
        self.run_due(); self.run_due(); before = self.copies()
        with patch.object(self.r, 'snapshot_room', side_effect=Fault('capacity reached')), self.assertRaises(Fault):
            self.run_due()
        self.assertEqual(before, self.copies())
        real = self.r.read_snapshot
        def refuse_new(ident):
            if ident not in before: raise Fault('new copy failed verification')
            return real(ident)
        with patch.object(self.r, 'read_snapshot', side_effect=refuse_new), self.assertRaises(Fault):
            self.run_due()
        for ident in before: self.assertEqual(real(ident)['id'], ident)
        self.assertFalse(self.p.retention.path.exists())
        self.r.recover(apply=True)
        self.fixture.assert_clear()

    def test_corrupt_old_copy_aborts_entire_plan_before_any_deletion(self):
        first = self.run_due()['snapshot']['id']; self.run_due()
        (self.r.root / first / 'messages/00000').write_bytes(b'changed')
        before = self.copies()
        with self.assertRaisesRegex(Fault, 'verification failed'): self.run_due()
        for ident, digest in before.items(): self.assertEqual(self.copies()[ident], digest)
        self.assertFalse(self.p.retention.path.exists())
        self.fixture.assert_clear()

    def test_interrupted_partial_deletion_blocks_replay_and_recovers_check_first(self):
        journal = self.interrupt()
        checkpoint = self.p.retention.path.read_bytes(); policy = self.p.path.read_bytes()
        for operation in (lambda: self.p.run(apply=True, now=self.now + 1000000),
                          lambda: self.p.remove(self.address, apply=True),
                          lambda: self.p.configure(self.address, 'daily', 2, keep=0, apply=True),
                          lambda: self.p.acknowledge(self.address, apply=True)):
            with self.assertRaisesRegex(Fault, 'retention-recover'): operation()
        self.assertEqual(checkpoint, self.p.retention.path.read_bytes())
        with patch.object(self.r, 'service') as services:
            result = self.p.recover_retention()
            services.assert_not_called()
        self.assertTrue(result['check_only'])
        self.assertEqual(policy, self.p.path.read_bytes())
        result = self.p.recover_retention(apply=True)
        self.assertEqual(set(self.copies()), set(result['preserved']))
        self.assertEqual(set(result['reclaimed']), {c['id'] for c in journal['delete']})
        self.assertEqual(self.row()['last_status'], 'succeeded')
        self.assertFalse(self.p.retention.path.exists())
        self.fixture.assert_clear()

    def test_recovery_refuses_changed_survivor_unknown_files_and_links(self):
        journal = self.interrupt()
        target = self.r.root / journal['delete'][0]['id'] / 'messages'
        extra = target / 'unknown'; extra.write_bytes(b'never remove'); extra.chmod(0o600)
        with self.assertRaisesRegex(Fault, 'Unexpected message'): self.p.recover_retention(apply=True)
        self.assertEqual(extra.read_bytes(), b'never remove'); extra.unlink()
        survivor = self.r.root / journal['preserve'][0]['id'] / 'messages/00000'
        raw = survivor.read_bytes(); survivor.write_bytes(b'changed')
        with self.assertRaises(Fault): self.p.recover_retention(apply=True)
        survivor.write_bytes(raw)
        link = target / '00000'; link.symlink_to(survivor)
        with self.assertRaises(OSError): self.p.recover_retention(apply=True)
        self.assertTrue(link.is_symlink()); link.unlink()
        self.p.recover_retention(apply=True)

    def test_resume_when_delete_finished_but_journal_was_not_cleared(self):
        self.run_due(); self.run_due()
        original = Path.unlink
        def unlink(path, *args, **kw):
            if path == self.p.retention.path: raise KeyboardInterrupt
            return original(path, *args, **kw)
        with patch.object(Path, 'unlink', unlink), self.assertRaises(KeyboardInterrupt): self.run_due()
        self.assertEqual(len(self.copies()), 2)
        self.assertTrue(self.p.retention.path.exists())
        self.p.recover_retention(apply=True)
        self.assertFalse(self.p.retention.path.exists())

    def test_filesystem_failure_keeps_journal_and_cannot_be_acknowledged_away(self):
        self.run_due(); self.run_due()
        original = Path.unlink
        def unlink(path, *args, **kw):
            if path.parent.name == 'messages': raise OSError('injected filesystem failure')
            return original(path, *args, **kw)
        with patch.object(Path, 'unlink', unlink), self.assertRaises(OSError): self.run_due()
        self.assertEqual(self.row()['last_status'], 'failed')
        self.assertTrue(self.p.retention.path.exists())
        with self.assertRaisesRegex(Fault, 'retention-recover'): self.p.acknowledge(self.address, apply=True)
        self.p.recover_retention(apply=True)
        self.assertEqual(len(self.copies()), 2)

    def test_unknown_snapshot_entries_and_hardlinked_messages_are_never_deleted(self):
        ident = self.run_due()['snapshot']['id']; self.run_due()
        unknown = self.r.root / ident / 'keep-this'; unknown.write_bytes(b'private operator evidence'); unknown.chmod(0o600)
        with self.assertRaisesRegex(Fault, 'unexpected entries'): self.run_due()
        self.assertEqual(unknown.read_bytes(), b'private operator evidence')
        unknown.unlink()
        message = self.r.root / ident / 'messages/00000'; link = self.r.state / 'message-link'
        os.link(message, link)
        with self.assertRaisesRegex(Fault, 'unsafe owner'): self.run_due()
        self.assertEqual(message.read_bytes(), link.read_bytes())
        self.assertFalse(self.p.retention.path.exists())

    def test_changed_policy_identity_and_malformed_private_journal_refuse(self):
        self.interrupt(); original = self.p.retention.path.read_bytes()
        self.p.retention.path.chmod(0o644)
        with self.assertRaises(Fault): self.p.recover_retention(apply=True)
        self.p.retention.path.chmod(0o600)
        for key, item in (('keep', True), ('newest', 'a' * 24), ('sequence', -1), ('delete', [])):
            data = json.loads(original); data[key] = item
            self.p.retention.path.write_text(json.dumps(data))
            with self.subTest(key=key), self.assertRaises(Fault): self.p.recover_retention(apply=True)
        self.p.retention.path.write_bytes(original)
        value = self.p.load(); value['policies'][0]['mailbox_id'] = 'f' * 32; self.p.save(value)
        with self.assertRaises(Fault): self.p.recover_retention(apply=True)
        self.assertEqual(original, self.p.retention.path.read_bytes())

    def test_invalid_retention_fields_and_duplicate_lineage_never_write(self):
        original = self.p.path.read_bytes()
        for keep in (-1, 17, True, '2'):
            with self.assertRaises(Fault): self.p.configure(self.address, 'daily', 2, keep=keep, apply=True)
            self.assertEqual(original, self.p.path.read_bytes())
        for key, item in (('policy_id', '../bad'), ('sequence', True), ('keep', 17)):
            data = json.loads(original); data['policies'][0][key] = item
            self.p.path.write_text(json.dumps(data))
            with self.subTest(key=key), self.assertRaises(Fault): self.p.load()
        self.p.path.write_bytes(original)
        self.p.configure('hello@bob.example.test', 'daily', 2, apply=True)
        data = self.p.load(); data['policies'][1]['policy_id'] = data['policies'][0]['policy_id']; self.p.save(data)
        with self.assertRaisesRegex(Fault, 'Duplicate'): self.p.load()


if __name__ == '__main__':
    unittest.main()
