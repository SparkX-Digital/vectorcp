import contextlib
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_boundaries import BoundaryTests as Fixture
from test_backup_verification import BackupVerificationTests as ArchiveFixture
from vectorcp import file_recovery as recovery
from vectorcp.core import Fault
from vectorcp.filetools import exchange_directories


class FileRecoveryTests(unittest.TestCase):
    setUp = Fixture.setUp
    tearDown = Fixture.tearDown
    call = Fixture.call
    refused = Fixture.refused
    archive = ArchiveFixture.archive
    wait = ArchiveFixture.wait

    def prepare(self, **archive):
        self.live = self.root / 'sites' / str(self.a_site) / 'public'
        self.bid = self.archive(**archive)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(self.engine, 'site_root', side_effect=lambda s: self.root / 'sites' / str(s['id']) / 'public'))
        self.pause = self.stack.enter_context(patch.object(self.engine.hosting, 'paused', side_effect=lambda slot: contextlib.nullcontext()))
        self.stack.enter_context(patch.object(self.engine.hosting, 'identity', return_value=SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())))
        self.command = self.stack.enter_context(patch('vectorcp.hosting.command'))
        self.sql = self.stack.enter_context(patch.object(self.engine.hosting, 'replace_database'))
        self.config = self.stack.enter_context(patch.object(self.engine, 'publish_config'))
        return self.bid

    def recover(self, path='', mode='in-place'):
        return recovery.recover(self.engine.hosting, self.site, self.owner, self.bid, path, mode)

    def remnants(self):
        return list(self.live.parent.glob('.vectorcp-recovery-*'))

    def test_in_place_merge_restores_selected_folder_and_keeps_newer_files_and_modes(self):
        self.prepare(files={'photos/old.jpg': b'ARCHIVE\0\xff', 'other.txt': b'old other'}, directories=('photos/empty',))
        (self.live / 'photos').mkdir()
        (self.live / 'photos/old.jpg').write_bytes(b'live changed')
        (self.live / 'photos/new.jpg').write_bytes(b'new upload')
        (self.live / 'other.txt').write_bytes(b'current other')
        (self.live / 'other.txt').chmod(0o600)
        result = self.recover('photos')
        self.assertEqual((self.live / 'photos/old.jpg').read_bytes(), b'ARCHIVE\0\xff')
        self.assertEqual((self.live / 'photos/new.jpg').read_bytes(), b'new upload')
        self.assertEqual((self.live / 'other.txt').read_bytes(), b'current other')
        self.assertEqual((self.live / 'other.txt').stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.live / 'photos/empty').is_dir())
        self.assertIn('Recovered 1 file', result['message'])
        self.sql.assert_not_called(); self.config.assert_not_called()
        self.assertEqual(self.remnants(), [])

    def test_new_folder_preserves_live_files_and_path_and_contains_only_selected_content(self):
        self.prepare(files={'photos/a': b'archive', 'photos-extra/b': b'unselected'}, directories=('photos/empty',))
        before = (self.live / 'index.html').read_bytes()
        self.recover('photos', 'new-folder')
        target, = self.live.glob('recovered-*')
        self.assertEqual((target / 'photos/a').read_bytes(), b'archive')
        self.assertTrue((target / 'photos/empty').is_dir())
        self.assertFalse((target / 'photos-extra').exists())
        self.assertEqual((self.live / 'index.html').read_bytes(), before)

    def test_single_hidden_unicode_binary_file_and_implicit_parents(self):
        name = 'nested/' + 'ü' * 80 + '.txt'
        self.prepare(files={name: b'\0\xff', '.env': b'ARCHIVED_VALUE'}, directories=())
        self.recover(name)
        self.assertEqual((self.live / name).read_bytes(), b'\0\xff')
        self.assertFalse((self.live / '.env').exists())
        self.recover('.env')
        self.assertEqual((self.live / '.env').read_bytes(), b'ARCHIVED_VALUE')

    def test_files_can_recover_after_database_allocation_changes_without_executing_sql(self):
        self.prepare(files={'index.html': b'archived'}, sql=b'DROP DATABASE unrelated;', directories=())
        self.site['database_name'] = None
        self.recover()
        self.assertEqual((self.live / 'index.html').read_bytes(), b'archived')
        self.sql.assert_not_called(); self.config.assert_not_called()

    def test_empty_directory_and_empty_website_archives_are_supported(self):
        self.prepare(files={}, directories=('empty',))
        self.recover('empty')
        self.assertTrue((self.live / 'empty').is_dir())
        self.bid = self.archive(files={}, directories=())
        self.recover('', 'new-folder')
        self.assertEqual(len(list(self.live.glob('recovered-*'))), 1)

    def test_missing_selection_and_invalid_paths_do_not_pause_php_or_publish(self):
        self.prepare(files={'file': b'archive'})
        for path in ('../escape', '/etc/passwd', 'a//b', 'a\\b', 'a/./b', '.vectorcp-private', ' leading'):
            with self.subTest(path=path), self.assertRaises(Fault):
                self.recover(path)
        with self.assertRaisesRegex(Fault, 'absent'):
            self.recover('missing')
        self.pause.assert_not_called()
        self.assertEqual(self.remnants(), [])

    def test_corrupt_unselected_file_still_refuses_the_entire_archive_before_pause(self):
        self.prepare(files={'chosen': b'good', 'other': b'bad'}, manifest_changes={'files': {'chosen': '0' * 64}})
        with self.assertRaises(Fault):
            self.recover('chosen')
        self.pause.assert_not_called(); self.assertFalse((self.live / 'chosen').exists())

    def test_current_symlink_hardlink_and_fifo_are_refused_without_reading_targets(self):
        self.prepare(files={'file': b'archive'})
        outside = self.root / 'private'; outside.write_bytes(b'secret')
        for kind in ('symlink', 'hardlink', 'fifo'):
            entry = self.live / 'unsafe'
            if kind == 'symlink': entry.symlink_to(outside)
            elif kind == 'hardlink': os.link(outside, entry)
            else: os.mkfifo(entry)
            with self.subTest(kind=kind), self.assertRaises(Fault): self.recover()
            entry.unlink()
        self.assertEqual(outside.read_bytes(), b'secret')
        self.assertFalse((self.live / 'file').exists())

    def test_type_conflicts_are_refused_and_new_folder_is_an_alternative(self):
        self.prepare(files={'folder/child': b'archive'}, directories=())
        (self.live / 'folder').write_bytes(b'live file')
        with self.assertRaisesRegex(Fault, 'conflicts'):
            self.recover('folder')
        self.assertEqual((self.live / 'folder').read_bytes(), b'live file')
        self.recover('folder', 'new-folder')
        self.assertTrue(any(self.live.glob('recovered-*/folder/child')))

    def test_storage_and_entry_limits_preserve_the_website(self):
        self.prepare(files={'index.html': b'archive', 'new': b'added'})
        before = (self.live / 'index.html').read_bytes()
        with patch('vectorcp.file_recovery.shutil.disk_usage', return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(Fault, 'temporary second copy'): self.recover()
        with patch.object(self.engine.filetools, 'quota', side_effect=Fault('storage full', 409)):
            with self.assertRaisesRegex(Fault, 'storage full'): self.recover()
        with patch.object(recovery, 'MAX_FILES', 1):
            with self.assertRaises(Fault): self.recover()
        self.assertEqual((self.live / 'index.html').read_bytes(), before)
        self.assertEqual(self.remnants(), [])

    def test_atomic_exchange_failure_never_removes_the_live_root(self):
        self.prepare(files={'index.html': b'archive'})
        before = (self.live / 'index.html').read_bytes()
        with patch('vectorcp.file_recovery.exchange_directories', side_effect=OSError('injected exchange failure')):
            with self.assertRaises(OSError): self.recover()
        self.assertEqual((self.live / 'index.html').read_bytes(), before)
        self.assertEqual(self.remnants(), [])

    def test_php_resume_failure_keeps_new_website_and_private_previous_copy(self):
        self.prepare(files={'index.html': b'archive'})
        before = (self.live / 'index.html').read_bytes()
        @contextlib.contextmanager
        def resume_failure(slot):
            yield
            raise Fault('PHP failed to start', 503)
        self.pause.side_effect = resume_failure
        with self.assertRaisesRegex(Fault, 'Files were recovered'):
            self.recover()
        self.assertEqual((self.live / 'index.html').read_bytes(), b'archive')
        private, = self.remnants()
        self.assertEqual(private.stat().st_mode & 0o777, 0o700)
        self.assertEqual((private / 'public/index.html').read_bytes(), before)
        with self.assertRaisesRegex(Fault, 'previous recovery'):
            self.recover()

    def test_partial_cleanup_failure_never_rolls_back_to_partly_deleted_old_files(self):
        self.prepare(files={'index.html': b'archive'})
        def partial(path, **kwargs):
            (Path(path) / 'public/index.html').unlink(missing_ok=True)
            if not kwargs.get('ignore_errors'): raise OSError('cleanup failure')
        with patch('vectorcp.file_recovery.shutil.rmtree', side_effect=partial):
            result = self.recover()
        self.assertEqual((self.live / 'index.html').read_bytes(), b'archive')
        self.assertIn('cleanup needs administrator', result['message'])

    def test_scoped_api_strict_schema_csrf_and_background_result(self):
        self.prepare(files={'index.html': b'archive'})
        data = {'id': self.bid, 'path': 'index.html', 'mode': 'in-place'}
        self.refused(404, lambda: self.call(self.bob, 'backups.files.restore', data))
        self.refused(403, lambda: self.call(self.alice, 'backups.files.restore', data, csrf='wrong'))
        self.refused(400, lambda: self.call(self.alice, 'backups.files.restore', dict(data, site_id=self.b_site)))
        row = self.wait(self.call(self.alice, 'backups.files.restore', data))
        self.assertEqual(row['status'], 'complete', row['message'])
        self.assertIn('SQL and website settings were unchanged', row['message'])
        self.assertEqual(self.call(self.bob, 'jobs.list')['jobs'], [])

    def test_full_restore_failed_publication_preserves_live_tree_and_sql_rollback(self):
        self.prepare(files={'index.html': b'archive'}, sql=b'old SQL')
        before = (self.live / 'index.html').read_bytes()
        self.config.side_effect = Fault('configuration refused', 503)
        with patch.object(self.engine.hosting, 'dump_database', return_value=b'current SQL'):
            with self.assertRaises(Fault): self.engine.hosting.restore(self.site, self.owner, self.bid)
        self.assertEqual((self.live / 'index.html').read_bytes(), before)
        self.assertEqual([c.args[2] for c in self.sql.call_args_list], [b'old SQL', b'current SQL'])

    def test_full_restore_atomic_failure_has_no_missing_root_window(self):
        self.prepare(files={'index.html': b'archive'})
        before = (self.live / 'index.html').read_bytes()
        with patch('vectorcp.filetools.exchange_directories', side_effect=OSError('exchange refused')):
            with self.assertRaises(OSError): self.engine.hosting.restore(self.site, self.owner, self.bid)
        self.assertEqual((self.live / 'index.html').read_bytes(), before)

    def test_full_restore_refuses_sql_replacement_if_snapshot_directory_sync_fails(self):
        self.prepare(files={'index.html': b'archive'}, sql=b'old SQL')
        before = (self.live / 'index.html').read_bytes()
        with patch.object(self.engine.hosting, 'dump_database', return_value=b'current SQL'), \
                patch('vectorcp.file_recovery.sync_directory', side_effect=OSError('snapshot directory sync failed')):
            with self.assertRaises(OSError):
                self.engine.hosting.restore(self.site, self.owner, self.bid)
        self.sql.assert_not_called()
        self.assertEqual((self.live / 'index.html').read_bytes(), before)

    def test_full_restore_partial_cleanup_preserves_the_complete_live_tree(self):
        self.prepare(files={'index.html': b'archive'})
        def partial(path, **kwargs):
            (Path(path) / 'public/index.html').unlink(missing_ok=True)
            if not kwargs.get('ignore_errors'): raise OSError('cleanup failure')
        with patch('vectorcp.hosting.shutil.rmtree', side_effect=partial):
            self.engine.hosting.restore(self.site, self.owner, self.bid)
        self.assertEqual((self.live / 'index.html').read_bytes(), b'archive')

    def test_full_restore_php_restart_failure_retains_both_complete_trees(self):
        self.prepare(files={'index.html': b'archive'})
        before = (self.live / 'index.html').read_bytes()
        @contextlib.contextmanager
        def resume_failure(slot):
            yield
            raise Fault('PHP failed to start', 503)
        self.pause.side_effect = resume_failure
        with self.assertRaises(Fault):
            self.engine.hosting.restore(self.site, self.owner, self.bid)
        self.assertEqual((self.live / 'index.html').read_bytes(), b'archive')
        private, = self.live.parent.glob('.vectorcp-restore-*')
        self.assertEqual(private.stat().st_mode & 0o777, 0o700)
        self.assertEqual((private / 'public/index.html').read_bytes(), before)

    def test_unknown_php_state_fails_closed_and_inactive_php_is_not_started(self):
        with patch('vectorcp.hosting.subprocess.run') as probe, patch('vectorcp.hosting.command') as command:
            probe.return_value.returncode = 1
            with self.assertRaisesRegex(Fault, 'Cannot determine'):
                with self.engine.hosting.paused('01'):
                    self.fail('Unknown service state must not enter the operation')
            command.assert_not_called()
            probe.return_value.returncode = 3
            with self.engine.hosting.paused('01'):
                pass
            command.assert_not_called()

    def test_full_restore_failed_sql_rollback_keeps_php_stopped_and_private_copies(self):
        self.prepare(files={'index.html': b'archive'}, sql=b'archived SQL')
        before = (self.live / 'index.html').read_bytes()
        # Use the actual maintenance context so a failed rollback cannot resume
        # the application against a database whose state is still uncertain.
        self.pause.side_effect = lambda slot: type(self.engine.hosting).paused(self.engine.hosting, slot)
        self.config.side_effect = Fault('configuration refused', 503)
        self.sql.side_effect = [None, Fault('database rollback failed', 503)]
        with patch('vectorcp.hosting.subprocess.run') as probe, \
                patch.object(self.engine.hosting, 'start_php') as start, \
                patch.object(self.engine.hosting, 'dump_database', return_value=b'current SQL'):
            probe.return_value.returncode = 0
            with self.assertRaisesRegex(Fault, 'PHP was left stopped'):
                self.engine.hosting.restore(self.site, self.owner, self.bid)
            start.assert_not_called()
        self.assertEqual((self.live / 'index.html').read_bytes(), before)
        private, = self.live.parent.glob('.vectorcp-restore-*')
        self.assertEqual((private / 'database-before.sql').read_bytes(), b'current SQL')
        self.assertEqual((private / 'public/index.html').read_bytes(), b'archive')


class DirectoryExchangeTests(unittest.TestCase):
    def test_real_directory_exchange_and_missing_or_link_refusal(self):
        import tempfile
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); left = root / 'left'; right = root / 'right'
            left.mkdir(); right.mkdir()
            (left / 'old').write_bytes(b'old'); (right / 'new').write_bytes(b'new')
            exchange_directories(left, right)
            self.assertEqual((left / 'new').read_bytes(), b'new')
            self.assertEqual((right / 'old').read_bytes(), b'old')
            link = root / 'link'; link.symlink_to(right, target_is_directory=True)
            with self.assertRaises(Fault): exchange_directories(left, link)


del Fixture, ArchiveFixture
