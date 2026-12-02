import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_mail
from vectorcp.core import Fault
from vectorcp.mail_backup_policy import MailBackupPolicy


class MailBackupStatusTests(unittest.TestCase):
    def setUp(self):
        self.f = test_mail.MailTests()
        self.f.setUp(); self.addCleanup(self.f.tearDown)
        self.e = self.f.e
        self.p = MailBackupPolicy(SimpleNamespace(state=self.e.state))
        self.row = dict(address='hello@alice.example.test', mailbox_id='a' * 32,
                        site_id=self.f.site, user_id=self.f.uid, enabled=True,
                        frequency='daily', hour=2, weekday=0, monthday=1,
                        next_run=1796180400, last_started=1796090400,
                        last_status='failed', last_snapshot='b' * 24,
                        last_error='Private failure with /root/private-path and credential-placeholder',
                        policy_id='c' * 24, sequence=1, keep=0)

    def write(self, row=None, version=1):
        value={'version': version, 'policies': [row or self.row]}
        self.p.path.write_text(json.dumps(value)); self.p.path.chmod(0o600)

    def status(self, who=None, data=None, **extra):
        return self.f.call(who or self.f.owner, 'mail.backups.status', data, **extra)

    def test_empty_owner_status_needs_no_profile_uid_tools_or_recovery_constructor(self):
        with patch('vectorcp.mail_recovery.Recovery.__init__', side_effect=AssertionError('optional UID')), \
                patch('vectorcp.core.Engine.__init__', side_effect=AssertionError('new Engine')), \
                patch('subprocess.run', side_effect=AssertionError('native command')):
            self.assertFalse(self.e.mail.profile)
            result = self.status(csrf='')
        self.assertTrue(result['read_only']); self.assertEqual(result['policies'], [])
        self.assertEqual(result['policy_limit'], 8); self.assertFalse(self.p.path.exists())
        self.assertFalse(self.e.mail.base.exists())

    def test_exact_allowlist_redacts_private_errors_pins_and_arbitrary_extra_fields(self):
        row=dict(self.row, offsite=dict(mode='required', destination='private-store', binding='d' * 64,
                                      recipient='age1' + 'q' * 58), last_offsite_copy='e' * 24,
                 credential='unreturned-extra-value')
        self.write(row, 2); before = self.p.path.read_bytes()
        result=self.status(); public=result['policies'][0]
        self.assertEqual(set(public), {'address','enabled','frequency','hour','weekday','monthday',
                                     'next_run','last_started','last_status','last_snapshot','keep',
                                     'encrypted_copy_required','receipt_recorded'})
        self.assertTrue(public['encrypted_copy_required']); self.assertTrue(public['receipt_recorded'])
        for secret in ('private-path','credential-placeholder','private-store','unreturned-extra-value',
                       'age1','"binding"','"mailbox_id"','"policy_id"','"last_error"','"last_offsite_copy"'):
            self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(before, self.p.path.read_bytes())

    def test_customers_resellers_and_forged_roles_are_denied_before_private_reads(self):
        plan=self.f.call(self.f.owner,'plans.create',dict(name='Monitor reseller',kind='reseller',
                         storage_mb=1024,site_limit=2,customer_limit=2))['id']
        self.f.call(self.f.owner,'accounts.create',dict(username='reviewer',name='Reviewer',
                    role='reseller',plan_id=plan,password=self.f.secret))
        reseller=self.e.login({'username':'reviewer','password':self.f.secret})
        with patch.object(MailBackupPolicy,'public_status',side_effect=AssertionError('private read')):
            for who in (self.f.alice,self.f.bob,reseller):
                with self.subTest(who=who['user']['username']), self.assertRaises(Fault) as error:
                    self.status(who, role='admin', user_id=self.f.owner['user']['id'])
                self.assertEqual(error.exception.status,403)

    def test_authentication_and_no_input_contract_cannot_trigger_mutations(self):
        with self.assertRaises(Fault) as error:
            self.e.dispatch({'method':'mail.backups.status','data':{}})
        self.assertEqual(error.exception.status,401)
        with patch.object(MailBackupPolicy,'public_status',side_effect=AssertionError('private read')):
            for data in ({'apply':True},{'path':'/root/private'},{'action':'run'}):
                with self.assertRaises(Fault) as error: self.status(data=data)
                self.assertEqual(error.exception.status,400)
        for method in ('mail.backups.run','mail.backups.configure','mail.backups.acknowledge'):
            with self.assertRaises(Fault) as error: self.f.call(self.f.owner,method,{'apply':True})
            self.assertEqual(error.exception.status,404)

    def test_unsafe_or_malformed_policy_is_generic_unavailable_and_preserved(self):
        self.write(); original=self.p.path.read_bytes()
        link=self.p.path.with_name('test-policy-link')
        def refused():
            before=self.p.path.lstat()
            with self.assertRaises(Fault) as error: self.status()
            self.assertEqual(error.exception.status,503)
            self.assertNotIn(str(self.e.state),str(error.exception)); self.assertNotIn('private-path',str(error.exception))
            self.assertEqual(before.st_ino,self.p.path.lstat().st_ino)
        self.p.path.chmod(0o644); refused(); self.p.path.chmod(0o600)
        os.link(self.p.path,link); refused(); link.unlink()
        self.p.path.rename(link); self.p.path.symlink_to(link); refused(); self.p.path.unlink(); link.rename(self.p.path)
        for value in ('{"private-path":', 'x' * 65537, json.dumps({'version':9,'policies':[]})):
            self.p.path.write_text(value); refused(); self.assertEqual(value,self.p.path.read_text())
        self.p.path.write_bytes(original)

    def test_pending_retention_and_running_jobs_are_reported_without_recovery_or_write(self):
        self.write(dict(self.row,last_status='running'))
        self.p.retention.path.write_text('private unreadable retention checkpoint'); self.p.retention.path.chmod(0o600)
        with self.e.db() as db:
            db.execute("INSERT INTO jobs VALUES('monitor-job',?,NULL,'fixture','running','retained',1,1)",(self.f.uid,))
        before=self.p.path.read_bytes(); checkpoint=self.p.retention.path.read_bytes()
        with patch('vectorcp.core.Engine.__init__',side_effect=AssertionError('auto recovery')), \
                patch.object(self.e.mail,'stop',side_effect=AssertionError('mail pause')), \
                patch('subprocess.run',side_effect=AssertionError('native command')):
            result=self.status()
        self.assertTrue(result['retention_pending']); self.assertEqual(result['policies'][0]['last_status'],'running')
        self.assertEqual(before,self.p.path.read_bytes()); self.assertEqual(checkpoint,self.p.retention.path.read_bytes())
        with self.e.db() as db:
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id='monitor-job'").fetchone()[0],'running')

    def test_legacy_rows_keep_local_only_defaults_without_migration(self):
        row=dict(self.row)
        for key in ('policy_id','sequence','keep'): row.pop(key)
        self.write(row); before=self.p.path.read_bytes(); result=self.status()['policies'][0]
        self.assertFalse(result['encrypted_copy_required']); self.assertFalse(result['receipt_recorded'])
        self.assertEqual(result['keep'],0); self.assertEqual(before,self.p.path.read_bytes())


if __name__=='__main__':
    unittest.main()
