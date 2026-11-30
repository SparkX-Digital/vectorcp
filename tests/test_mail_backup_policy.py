from contextlib import closing
import json
import os
import sqlite3
import unittest
from unittest.mock import patch

import test_mail_recovery
from vectorcp.core import Fault
from vectorcp.mail_backup_policy import MailBackupPolicy


class MailBackupPolicyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_mail_recovery.MailRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.r = self.fixture.r
        self.p = MailBackupPolicy(self.r)
        self.address = self.fixture.address
        self.now = 1795914000  # 29 November 2026, 01:00 UTC.

    def configure(self, address=None, **kw):
        return self.p.configure(address or self.address, 'daily', 2, now=self.now, apply=True, **kw)['policy']

    def due(self, address=None):
        value = self.p.load()
        row = next(r for r in value['policies'] if r['address'] == (address or self.address))
        row['next_run'] = self.now - 86400
        self.p.save(value)

    def test_checks_and_status_never_write_or_pause_services(self):
        db = self.r.mail.e.db_path.read_bytes()
        with patch.object(self.r, 'service') as services:
            self.assertTrue(self.p.configure(self.address, 'daily', 2, now=self.now)['check_only'])
            self.assertFalse(self.p.path.exists())
            self.configure(); self.due()
            saved = self.p.path.read_bytes()
            self.assertTrue(self.p.run(now=self.now)['check_only'])
            self.assertEqual(saved, self.p.path.read_bytes())
            self.assertEqual(db, self.r.mail.e.db_path.read_bytes())
            services.assert_not_called()
        self.assertFalse(self.r.root.exists())

    def test_monthly_policy_clamps_february_without_losing_requested_day(self):
        result = self.p.configure(self.address, 'monthly', 2, monthday=31, now=1798761600, apply=True)
        self.assertEqual(result['policy']['monthday'], 31)
        from datetime import datetime, timezone
        self.assertEqual(datetime.fromtimestamp(result['policy']['next_run'], timezone.utc).day, 31)
        self.p.run(now=int(datetime(2027, 1, 31, 3, tzinfo=timezone.utc).timestamp()), apply=True)
        after = self.p.load()['policies'][0]
        self.assertEqual(datetime.fromtimestamp(after['next_run'], timezone.utc).day, 28)
        self.assertEqual(after['monthday'], 31)

    def test_due_run_persists_verified_snapshot_and_coalesces_downtime(self):
        self.configure(); self.due()
        before = self.fixture.inventory()
        result = self.p.run(now=self.now, apply=True)
        row = self.p.load()['policies'][0]
        self.assertEqual(row['last_status'], 'succeeded')
        self.assertEqual(row['last_snapshot'], result['snapshot']['id'])
        self.assertGreater(row['next_run'], self.now)
        self.assertEqual(row['last_started'], self.now)
        self.assertEqual(self.r.read_snapshot(row['last_snapshot'])['address'], self.address)
        self.assertEqual(before, self.fixture.inventory())
        self.assertIn('No mail backup', self.p.run(now=self.now, apply=True)['result'])
        self.assertEqual(len(list(self.r.root.iterdir())), 1)
        self.fixture.assert_clear()

    def test_one_mailbox_per_tick_pause_and_remove_preserve_all_copies(self):
        self.configure(); self.due()
        other = 'hello@bob.example.test'
        self.configure(other); self.due(other)
        first = self.p.run(now=self.now, apply=True)
        rows = self.p.load()['policies']
        self.assertEqual(sum(r['last_status'] == 'succeeded' for r in rows), 1)
        self.p.run(now=self.now, apply=True)
        saved = {p.name: self.r.read_snapshot(p.name) for p in self.r.root.iterdir()}
        self.configure(paused=True)
        self.configure(other, paused=True)
        self.assertIn('No mail backup', self.p.run(now=self.now + 100000, apply=True)['result'])
        before = self.p.path.read_bytes()
        self.assertTrue(self.p.remove(self.address)['check_only'])
        self.assertEqual(before, self.p.path.read_bytes())
        self.p.remove(self.address, apply=True)
        self.assertEqual(saved, {p.name: self.r.read_snapshot(p.name) for p in self.r.root.iterdir()})
        self.assertEqual([r['address'] for r in self.p.load()['policies']], [other])
        self.assertEqual(first['snapshot']['address'], self.address)

    def test_busy_jobs_defer_without_consuming_due_or_recovering_job(self):
        self.configure(); self.due(); before = self.p.path.read_bytes()
        with closing(sqlite3.connect(self.r.mail.e.db_path)) as db, db:
            db.execute("INSERT INTO jobs VALUES('scheduled-test',?,NULL,'fixture','running','running',1,1)", (self.fixture.fixture.uid,))
        with self.assertRaisesRegex(Fault, 'hosting jobs'):
            self.p.run(now=self.now, apply=True)
        self.assertEqual(before, self.p.path.read_bytes())
        with self.r.db() as db:
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id='scheduled-test'").fetchone()[0], 'running')
        self.fixture.assert_clear()

    def test_identity_change_is_recorded_failed_without_snapshot_or_service_pause(self):
        self.configure(); self.due()
        with closing(sqlite3.connect(self.r.mail.e.db_path)) as db, db:
            db.execute('UPDATE mailboxes SET id=? WHERE id=?', ('f' * 32, self.fixture.ident))
        with patch.object(self.r, 'healthy'), patch.object(self.r, 'service') as services:
            with self.assertRaisesRegex(Fault, 'different mailbox'):
                self.p.run(now=self.now, apply=True)
            services.assert_not_called()
        row = self.p.load()['policies'][0]
        self.assertEqual(row['last_status'], 'failed')
        self.assertGreater(row['next_run'], self.now)
        self.assertFalse(self.r.root.exists())

    def test_locked_customer_fails_without_mail_mutation(self):
        self.configure(); self.due()
        f = self.fixture.fixture
        f.call(f.owner, 'accounts.active', {'id': f.uid, 'active': False})
        with self.assertRaisesRegex(Fault, 'locked'):
            self.p.run(now=self.now, apply=True)
        self.assertEqual(self.p.load()['policies'][0]['last_status'], 'failed')
        self.assertFalse(self.r.root.exists())
        self.fixture.assert_clear()

    def test_known_failure_keeps_old_recovery_points_and_advances_once(self):
        ident = self.fixture.backup()
        original = self.r.read_snapshot(ident)
        self.configure(); self.due()
        with patch.object(self.r, 'snapshot_room', side_effect=Fault('capacity reached')):
            with self.assertRaisesRegex(Fault, 'capacity'):
                self.p.run(now=self.now, apply=True)
        row = self.p.load()['policies'][0]
        self.assertEqual(row['last_status'], 'failed')
        self.assertEqual(row['last_error'], 'capacity reached')
        self.assertEqual(original, self.r.read_snapshot(ident))
        self.assertIn('No mail backup', self.p.run(now=self.now, apply=True)['result'])
        self.fixture.assert_clear()

    def test_killed_attempt_is_not_replayed_and_acknowledgement_is_check_first(self):
        self.configure(); self.due()
        with patch.object(self.r, 'backup', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.p.run(now=self.now, apply=True)
        saved = self.p.path.read_bytes()
        for operation in (lambda: self.p.run(now=self.now + 999999, apply=True),
                          lambda: self.configure(), lambda: self.p.remove(self.address, apply=True)):
            with self.assertRaisesRegex(Fault, 'interrupted'):
                operation()
        self.assertEqual(saved, self.p.path.read_bytes())
        self.assertTrue(self.p.acknowledge(self.address)['check_only'])
        self.assertEqual(saved, self.p.path.read_bytes())
        self.p.acknowledge(self.address, apply=True)
        self.assertEqual(self.p.load()['policies'][0]['last_status'], 'interrupted')
        self.assertIn('No mail backup', self.p.run(now=self.now, apply=True)['result'])

    def test_acknowledgement_cannot_clear_message_recovery_checkpoint(self):
        self.configure(); self.due()
        with patch.object(self.r, 'finish', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.p.run(now=self.now, apply=True)
        before = self.r.mail.pending.read_bytes()
        with self.assertRaises(Fault):
            self.p.acknowledge(self.address, apply=True)
        self.assertEqual(before, self.r.mail.pending.read_bytes())
        self.r.recover(apply=True)
        snapshots = {p.name: self.r.read_snapshot(p.name) for p in self.r.root.iterdir()}
        self.p.acknowledge(self.address, apply=True)
        self.assertEqual(snapshots, {p.name: self.r.read_snapshot(p.name) for p in self.r.root.iterdir()})
        self.fixture.assert_clear()

    def test_private_policy_rejects_links_unsafe_modes_and_malformed_fields(self):
        self.configure(); original = self.p.path.read_bytes()
        self.p.path.chmod(0o644)
        with self.assertRaises(Fault): self.p.load()
        self.p.path.chmod(0o600)
        link = self.p.path.with_name('policy-link')
        os.link(self.p.path, link)
        with self.assertRaises(Fault): self.p.load()
        link.unlink()
        self.p.path.unlink(); self.p.path.symlink_to(link)
        with self.assertRaises(OSError): self.p.load()
        self.p.path.unlink(); self.p.path.write_bytes(original); self.p.path.chmod(0o600)
        for key, value in (('hour', True), ('next_run', -1), ('last_status', 'unknown'), ('mailbox_id', 'bad'), ('enabled', 1)):
            data = json.loads(original)
            data['policies'][0][key] = value
            self.p.path.write_text(json.dumps(data))
            with self.subTest(key=key), self.assertRaises(Fault): self.p.run(apply=True, now=self.now)
        self.assertFalse(self.r.root.exists())

    def test_policy_count_and_invalid_configuration_do_not_write(self):
        self.configure(); before = self.p.path.read_bytes()
        for frequency, hour, weekday, day in (('hourly', 2, 0, 1), ('daily', True, 0, 1), ('weekly', 2, 7, 1), ('monthly', 2, 0, 32)):
            with self.assertRaises(Fault):
                self.p.configure(self.address, frequency, hour, weekday, day, apply=True)
        self.assertEqual(before, self.p.path.read_bytes())
        with patch('vectorcp.mail_backup_policy.MAX_POLICIES', 1), self.assertRaisesRegex(Fault, 'eight-policy'):
            self.configure('hello@bob.example.test')
        self.assertEqual(before, self.p.path.read_bytes())

    def test_legacy_local_policy_never_requires_encryption_tools(self):
        self.configure()
        value = self.p.load()
        for key in ('policy_id', 'sequence', 'keep'):
            value['policies'][0].pop(key)
        self.p.save(value); self.due()
        with patch('vectorcp.mail_backup_policy.MailOffsite', side_effect=AssertionError('optional tools')):
            self.assertTrue(self.p.run(now=self.now)['check_only'])
            self.p.run(now=self.now, apply=True)
            self.configure(paused=True)
        self.assertEqual(self.p.load()['policies'][0]['last_status'], 'succeeded')
        self.assertNotIn('offsite', self.p.load()['policies'][0])
        self.assertEqual(self.p.load()['version'], 1)

    def test_required_mode_needs_explicit_keep_all_and_preserves_pin_on_edits(self):
        binding = dict(destination='archive', binding='a' * 64, recipient='age1' + 'q' * 58)
        self.configure(keep=3); before = self.p.path.read_bytes()
        with patch.object(self.p, 'offsite_binding', return_value=binding) as config:
            with self.assertRaisesRegex(Fault, '--keep 0'):
                self.configure(offsite='required')
            self.assertEqual(before, self.p.path.read_bytes()); config.assert_not_called()
            row = self.configure(offsite='required', keep=0)
        self.assertEqual(row['offsite'], dict(mode='required', **binding))
        self.assertEqual(self.p.load()['version'], 2)
        with patch.object(self.p, 'offsite_binding', side_effect=AssertionError('rebind')):
            self.assertEqual(self.configure(paused=True)['offsite'], row['offsite'])
            before = self.p.path.read_bytes()
            with self.assertRaises(Fault): self.configure(keep=1)
            self.assertEqual(before, self.p.path.read_bytes())
            self.assertNotIn('offsite', self.configure(offsite='off', keep=2))

    def test_malformed_encrypted_policy_cannot_consume_attempt_or_enable_retention(self):
        binding = dict(destination='archive', binding='a' * 64, recipient='age1' + 'q' * 58)
        with patch.object(self.p, 'offsite_binding', return_value=binding):
            self.configure(offsite='required')
        self.due(); original = self.p.path.read_bytes()
        changes = [lambda r: r.update(keep=1), lambda r: r.update(offsite=None),
                   lambda r: r['offsite'].update(mode='optional'),
                   lambda r: r['offsite'].pop('binding'),
                   lambda r: r['offsite'].update(binding='invalid'),
                   lambda r: r['offsite'].update(recipient='invalid'),
                   lambda r: r['offsite'].update(destination='../path'),
                   lambda r: r['offsite'].update(identity='/private-key'),
                   lambda r: r.update(last_offsite_copy='../path')]
        for change in changes:
            data = json.loads(original); change(data['policies'][0]); self.p.save(data)
            before = self.p.path.read_bytes()
            with self.subTest(change=change), self.assertRaises(Fault): self.p.run(apply=True, now=self.now)
            self.assertEqual(before, self.p.path.read_bytes())
        self.assertFalse(self.r.root.exists())

    def test_encrypted_metadata_with_legacy_version_is_refused_read_only(self):
        binding = dict(destination='archive', binding='a' * 64, recipient='age1' + 'q' * 58)
        with patch.object(self.p, 'offsite_binding', return_value=binding): self.configure(offsite='required')
        value = self.p.load(); value['version'] = 1
        self.p.path.write_text(json.dumps(value)); before = self.p.path.read_bytes()
        with self.assertRaisesRegex(Fault, 'version 2'): self.p.run(now=self.now, apply=True)
        self.assertEqual(before, self.p.path.read_bytes()); self.assertFalse(self.r.root.exists())


if __name__ == '__main__':
    unittest.main()
