"""Schedule integration with real age and a private filesystem SFTP stand-in.

This does not establish native hardened-service or independent remote acceptance.
"""
import json
import shutil
import unittest
from unittest.mock import patch

import test_mail_offsite
from vectorcp.core import Fault
from vectorcp.mail_backup_policy import MailBackupPolicy


@unittest.skipUnless(shutil.which('age') and shutil.which('age-keygen'), 'Optional age tools required; native acceptance is separate')
class ScheduledEncryptedMailTests(unittest.TestCase):
    def setUp(self):
        self.f = test_mail_offsite.MailOffsiteTests()
        self.f.setUp(); self.addCleanup(self.f.doCleanups)
        self.r, self.o, self.address = self.f.r, self.f.o, self.f.address
        self.p = MailBackupPolicy(self.r)
        self.now = 1795914000
        factory = patch('vectorcp.mail_backup_policy.MailOffsite', return_value=self.o)
        factory.start(); self.addCleanup(factory.stop)

    def assert_clear(self):
        self.assertFalse(self.r.mail.pending.exists())
        self.assertFalse(self.r.maintenance.exists())

    def configure(self, **kw):
        return self.p.configure(self.address, 'daily', 2, now=self.now, apply=True, **kw)['policy']

    def due(self):
        value = self.p.load(); value['policies'][0]['next_run'] = self.now - 1; self.p.save(value)

    def row(self):
        return self.p.load()['policies'][0]

    def snapshots(self):
        return {p.name: self.r.read_snapshot(p.name) for p in self.r.root.iterdir()}

    def test_checks_pin_destination_without_network_policy_write_or_service_pause(self):
        database = self.r.mail.e.db_path.read_bytes(); inventory = self.f.inventory()
        with patch.object(self.o.transport, 'transfer', side_effect=AssertionError('network')), patch.object(self.r, 'service') as services:
            check = self.p.configure(self.address, 'daily', 2, now=self.now, offsite='required')
            self.assertTrue(check['check_only']); self.assertFalse(self.p.path.exists())
            self.assertNotIn('identity', check['policy']['offsite'])
            self.assertNotIn(self.f.key.read_text().splitlines()[-1], json.dumps(check))
            self.configure(offsite='required'); self.due(); policy = self.p.path.read_bytes()
            result = self.p.run(now=self.now)
            self.assertTrue(result['check_only']); self.assertFalse(result['remote_availability_checked'])
            self.assertEqual(policy, self.p.path.read_bytes()); services.assert_not_called()
        self.assertEqual(database, self.r.mail.e.db_path.read_bytes())
        self.assertEqual(inventory, self.f.inventory()); self.assertEqual(self.o.load(), [])

    def test_success_requires_verified_receipt_and_never_calls_local_rotation(self):
        self.configure(offsite='required'); self.due()
        original = self.snapshots(); inventory = self.f.inventory(); database = self.r.mail.e.db_path.read_bytes()
        send = self.o.send
        def inspect(ident, **kw):
            row = self.row()
            self.assertEqual(row['last_status'], 'running'); self.assertEqual(row['last_snapshot'], ident)
            self.assertEqual(row['last_offsite_copy'], ''); self.assert_clear()
            return send(ident, **kw)
        with patch.object(self.o, 'send', side_effect=inspect), patch.object(self.p.retention, 'rotate', side_effect=AssertionError('retention')):
            result = self.p.run(now=self.now, apply=True)
        row = self.row(); receipt = self.o.load()[0]
        self.assertEqual(row['last_status'], 'succeeded'); self.assertEqual(row['last_offsite_copy'], receipt['id'])
        self.assertEqual(receipt['snapshot'], row['last_snapshot']); self.assertTrue(result['offsite']['verified'])
        self.assertEqual(result['retention']['reclaimed'], [])
        self.assertTrue(all(self.snapshots()[k] == v for k, v in original.items()))
        self.assertEqual(inventory, self.f.inventory()); self.assertEqual(database, self.r.mail.e.db_path.read_bytes())
        self.assertIn('No mail backup', self.p.run(now=self.now, apply=True)['result'])

    def test_transfer_failure_keeps_new_and_old_snapshots_and_consumes_only_one_attempt(self):
        self.configure(offsite='required'); self.due(); before = self.snapshots()
        with patch.object(self.o.transport, 'transfer', side_effect=Fault('SFTP unavailable')):
            with self.assertRaisesRegex(Fault, 'SFTP'): self.p.run(now=self.now, apply=True)
        row = self.row(); after = self.snapshots()
        self.assertEqual(row['last_status'], 'failed'); self.assertEqual(row['last_offsite_copy'], '')
        self.assertEqual(row['sequence'], 1); self.assertGreater(row['next_run'], self.now)
        self.assertEqual(len(after), len(before) + 1); self.r.read_snapshot(row['last_snapshot'])
        self.assertTrue(all(after[k] == v for k, v in before.items())); self.assertEqual(self.o.load(), [])
        self.assertIn('No mail backup', self.p.run(now=self.now, apply=True)['result']); self.assert_clear()

    def test_failed_remote_verification_preserves_uploaded_ciphertext_and_all_local_copies(self):
        self.configure(offsite='required'); self.due(); before = self.snapshots()
        with patch.object(self.o, 'download', side_effect=Fault('verification failed')):
            with self.assertRaises(Fault): self.p.run(now=self.now, apply=True)
        self.assertEqual(self.row()['last_status'], 'failed'); self.assertEqual(self.o.load(), [])
        self.assertTrue(list(self.f.remote.iterdir()))
        self.assertEqual(len(self.snapshots()), len(before) + 1); self.assert_clear()

    def test_configuration_drift_or_missing_tools_defers_without_consuming_due(self):
        self.configure(offsite='required'); self.due(); policy = self.p.path.read_bytes(); snapshots = self.snapshots()
        self.f.d['path'] = '/changed'; self.f.save(self.f.private / 'destinations.json', [self.f.d])
        with patch.object(self.r, 'service') as services:
            with self.assertRaisesRegex(Fault, 'destination or encryption'): self.p.run(now=self.now, apply=True)
            services.assert_not_called()
        self.assertEqual(policy, self.p.path.read_bytes()); self.assertEqual(snapshots, self.snapshots())
        self.configure(offsite='required'); self.due(); policy = self.p.path.read_bytes()
        with patch.object(self.o, 'command', side_effect=OSError('private key path')):
            with self.assertRaisesRegex(Fault, 'configuration or tools') as error: self.p.run(now=self.now, apply=True)
        self.assertNotIn('private key path', str(error.exception)); self.assertEqual(policy, self.p.path.read_bytes())

    def test_binding_changed_during_snapshot_refuses_before_upload_but_preserves_snapshot(self):
        self.configure(offsite='required'); self.due(); backup = self.r.backup
        def change(*args, **kw):
            result = backup(*args, **kw)
            self.f.d['path'] = '/changed'; self.f.save(self.f.private / 'destinations.json', [self.f.d])
            return result
        with patch.object(self.r, 'backup', side_effect=change), patch.object(self.o.transport, 'transfer', side_effect=AssertionError('network')):
            with self.assertRaisesRegex(Fault, 'no encrypted copy was sent'): self.p.run(now=self.now, apply=True)
        self.assertEqual(self.row()['last_status'], 'failed'); self.r.read_snapshot(self.row()['last_snapshot'])
        self.assertEqual(self.o.load(), []); self.assert_clear()

    def test_interrupt_after_receipt_is_not_replayed_and_requires_owner_acknowledgement(self):
        self.configure(offsite='required'); self.due(); send = self.o.send
        def interrupt(*args, **kw):
            send(*args, **kw); raise KeyboardInterrupt
        with patch.object(self.o, 'send', side_effect=interrupt), self.assertRaises(KeyboardInterrupt): self.p.run(now=self.now, apply=True)
        row = self.row(); before = self.snapshots(); receipts = self.o.load()
        self.assertEqual(row['last_status'], 'running'); self.assertEqual(row['last_offsite_copy'], '')
        self.assertEqual(receipts[0]['snapshot'], row['last_snapshot'])
        with self.assertRaisesRegex(Fault, 'interrupted'): self.p.run(now=self.now + 999999, apply=True)
        self.p.acknowledge(self.address, apply=True)
        self.assertEqual(self.row()['last_status'], 'interrupted'); self.assertEqual(before, self.snapshots())
        self.assertEqual(receipts, self.o.load()); self.assert_clear()

    def test_capacity_failure_after_local_snapshot_does_not_delete_first_or_hide_copy(self):
        self.configure(offsite='required'); self.due(); before = self.snapshots()
        with patch.object(self.o, 'space', side_effect=Fault('capacity reached')):
            with self.assertRaisesRegex(Fault, 'capacity'): self.p.run(now=self.now, apply=True)
        self.assertEqual(self.row()['last_status'], 'failed'); self.assertEqual(self.o.load(), [])
        after = self.snapshots(); self.assertEqual(len(after), len(before) + 1)
        self.assertTrue(all(after[k] == v for k, v in before.items())); self.assert_clear()

    def test_pause_disable_and_removal_preserve_snapshots_and_private_receipts(self):
        self.configure(offsite='required'); self.due(); self.p.run(now=self.now, apply=True)
        snapshots, receipts = self.snapshots(), self.o.load()
        self.configure(paused=True)
        with patch.object(self.o, 'config', side_effect=AssertionError('optional config')):
            self.assertIn('No mail backup', self.p.run(now=self.now + 999999, apply=True)['result'])
            self.configure(offsite='off', paused=True, keep=1)
            self.p.remove(self.address, apply=True)
        self.assertEqual(snapshots, self.snapshots()); self.assertEqual(receipts, self.o.load())


if __name__ == '__main__':
    unittest.main()
