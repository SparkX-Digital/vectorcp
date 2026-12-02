import contextlib
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import tarfile
import time
import unittest
from unittest.mock import patch

from test_boundaries import BoundaryTests as Fixture
from vectorcp import backup_verification as verification
from vectorcp.core import Engine, Fault


class BackupVerificationTests(unittest.TestCase):
    setUp = Fixture.setUp
    tearDown = Fixture.tearDown
    call = Fixture.call
    refused = Fixture.refused

    def archive(self, files=None, sql=None, manifest_changes=None, extra=(), raw_manifest=None, directories=('empty',)):
        self.engine.hosting.enabled = True
        files = {'index.html': b'original website', '.env': b'PRIVATE_APPLICATION_VALUE', 'nested/' + 'ü' * 80 + '.txt': b'\0binary\xff'} if files is None else files
        with self.engine.db() as db:
            db.execute('UPDATE users SET hosting_slot=1 WHERE id=?', (self.alice['user']['id'],))
            db.execute('UPDATE sites SET database_name=? WHERE id=?', ('site_%d' % self.a_site if sql is not None else None, self.a_site))
            self.site = dict(db.execute('SELECT * FROM sites WHERE id=?', (self.a_site,)).fetchone())
            self.owner = dict(db.execute('SELECT * FROM users WHERE id=?', (self.site['user_id'],)).fetchone())
        manifest = {k: self.site[k] for k in ('domain', 'runtime', 'database_name', 'wordpress_version')}
        manifest.update(format=1, site_id=self.a_site, files={p: hashlib.sha256(b).hexdigest() for p, b in files.items()})
        if sql is not None:
            manifest['database_sha256'] = hashlib.sha256(sql).hexdigest()
        manifest.update(manifest_changes or {})
        entries = []
        for name in directories:
            info = tarfile.TarInfo('bundle/public/' + name); info.type = tarfile.DIRTYPE
            entries.append((info, b''))
        entries += [(tarfile.TarInfo('bundle/public/' + name), data) for name, data in files.items()]
        if sql is not None:
            entries.append((tarfile.TarInfo('bundle/database.sql'), sql))
        entries.append((tarfile.TarInfo('bundle/manifest.json'), raw_manifest if raw_manifest is not None else json.dumps(manifest).encode()))
        entries += list(extra)
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode='w', format=tarfile.PAX_FORMAT) as archive:
            for item, data in entries:
                item.size = len(data) if item.isfile() or item.type == tarfile.XHDTYPE else item.size
                archive.addfile(item, io.BytesIO(data))
        self.bid = secrets.token_hex(12)
        self.path = self.engine.backups / (self.bid + '.tar.gz')
        self.path.write_bytes(gzip.compress(output.getvalue())); self.path.chmod(0o600)
        self.tar = output.getvalue()
        with self.engine.db() as db:
            db.execute("INSERT INTO backups VALUES(?,?,?,?,?,?,'full')", (self.bid, self.owner['id'], self.a_site, self.site['domain'], self.path.stat().st_size, 1))
        return self.bid

    def rewrite(self, data):
        self.path.write_bytes(data)
        with self.engine.db() as db:
            db.execute('UPDATE backups SET bytes=? WHERE id=?', (len(data), self.bid))

    def verify(self):
        return verification.verify(self.engine, self.site, self.owner, self.bid)

    def wait(self, job):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            row = next(j for j in self.call(self.alice, 'jobs.list')['jobs'] if j['id'] == job['job_id'])
            if row['status'] not in ('queued', 'running'):
                return row
            time.sleep(.01)
        self.fail('Verification job did not finish')

    def test_real_archive_binary_sql_unicode_hidden_files_and_empty_directories(self):
        self.archive(sql=b'opaque SQL bytes\0\xff DROP DATABASE unrelated;')
        before = self.path.read_bytes()
        live = self.root / 'sites' / str(self.a_site) / 'public/index.html'
        live_before = live.read_bytes()
        with contextlib.ExitStack() as stack:
            spies = [stack.enter_context(patch.object(self.engine.hosting, name)) for name in ('paused', 'start_db', 'sql', 'replace_database', 'restore')]
            result = self.verify()
            for spy in spies:
                spy.assert_not_called()
        self.assertEqual(result['files'], 3)
        self.assertEqual(result['sql_bytes'], 43)
        self.assertEqual(result['sha256'], hashlib.sha256(before).hexdigest())
        self.assertEqual(result['bytes'], len(before))
        self.assertEqual(before, self.path.read_bytes()); self.assertEqual(live_before, live.read_bytes())

    def test_missing_files_wrong_hashes_and_allocation_or_manifest_shape_fail(self):
        for change in ({'files': {}}, {'files': {'index.html': '0' * 64}}, {'site_id': self.a_site + 1},
                       {'site_id': True}, {'domain': 'another.example'}, {'format': True}, {'runtime': 'arbitrary'},
                       {'database_name': 'other'}, {'unknown': 'value'}, {'files': []}, {'wordpress_version': []}):
            with self.subTest(change=change):
                self.archive(manifest_changes=change)
                self.refused(409, self.verify)
        self.archive(raw_manifest=b'{"format":1,"format":1}')
        self.refused(409, self.verify)

    def test_existing_full_backup_writer_produces_a_verifiable_archive(self):
        self.archive(sql=b'SELECT 1;')
        root = self.root / 'sites' / str(self.a_site) / 'public'
        (root / '.private').write_bytes(b'hidden'); (root / 'empty').mkdir()
        (root / ('é' * 90)).write_bytes(b'unicode')
        previous = os.umask(0o077)
        try:
            with patch.object(self.engine, 'site_root', return_value=root), patch.object(self.engine.hosting, 'paused', return_value=contextlib.nullcontext()), patch.object(self.engine.hosting, 'dump_database', return_value=b'SELECT 1;'):
                produced = self.engine.hosting.full_backup(self.site, self.owner)
        finally:
            os.umask(previous)
        result = verification.verify(self.engine, self.site, self.owner, produced['id'])
        self.assertEqual(result['files'], 3); self.assertEqual(result['sql_bytes'], 9)

    def test_sql_digest_presence_and_content_are_checked(self):
        self.archive(sql=b'SELECT 1;', manifest_changes={'database_sha256': '0' * 64})
        self.refused(409, self.verify)
        self.archive(extra=[(tarfile.TarInfo('bundle/database.sql'), b'unexpected SQL')])
        self.refused(409, self.verify)

    def test_unsafe_duplicate_unknown_link_and_special_entries_are_refused(self):
        for name, kind in (('/etc/shadow', tarfile.REGTYPE), ('bundle/public/../escape', tarfile.REGTYPE),
                           ('bundle/public/a//b', tarfile.REGTYPE), ('bundle/public/a\\b', tarfile.REGTYPE),
                           ('bundle/public/index.html', tarfile.REGTYPE), ('bundle/unlisted', tarfile.REGTYPE),
                           ('bundle/public/link', tarfile.SYMTYPE), ('bundle/public/hard', tarfile.LNKTYPE),
                           ('bundle/public/fifo', tarfile.FIFOTYPE), ('bundle/public/device', tarfile.CHRTYPE),
                           ('bundle/public/sparse', tarfile.GNUTYPE_SPARSE)):
            item = tarfile.TarInfo(name); item.type = kind; item.linkname = '/private/secret'
            with self.subTest(name=name, kind=kind):
                self.archive(extra=[(item, b'')]); self.refused(409, self.verify)

    def test_file_directory_collisions_and_noncanonical_manifest_paths_are_refused(self):
        for files, directories in (({'parent': b'a', 'parent/child': b'b'}, ()), ({'parent': b'a'}, ('parent/child',))):
            self.archive(files=files, directories=directories); self.refused(409, self.verify)
        for path in ('../outside', '/absolute', 'x//y', 'x/./y', 'bad\0path'):
            self.archive(manifest_changes={'files': {path: '0' * 64}}); self.refused(409, self.verify)

    def test_full_gzip_crc_tar_termination_and_hidden_trailing_data_are_checked(self):
        self.archive(); good = self.path.read_bytes()
        bad_crc = good[:-8] + bytes([good[-8] ^ 1]) + good[-7:]
        for data in (good[:-5], bad_crc, gzip.compress(self.tar + b'not zero'), gzip.compress(self.tar[:1024]), good + gzip.compress(b'concealed archive')):
            with self.subTest(size=len(data)):
                self.rewrite(data); self.refused(409, self.verify)

    def test_stream_file_sql_manifest_count_and_time_bounds_preserve_the_copy(self):
        self.archive(sql=b'123456789'); before = self.path.read_bytes()
        for name, value in (('MAX_COMPRESSED', 10), ('MAX_DECODED', 100), ('MAX_FILE', 2), ('MAX_PUBLIC', 3),
                            ('MAX_SQL', 2), ('MAX_MANIFEST', 2), ('MAX_FILES', 1), ('MAX_PATH_METADATA', 20), ('MAX_SECONDS', -1)):
            with self.subTest(limit=name), patch.object(verification, name, value):
                self.refused(409, self.verify)
            self.assertEqual(self.path.read_bytes(), before)

    def test_pax_size_global_or_sparse_attributes_cannot_reach_tarfile_extension_parsers(self):
        self.archive()
        for kind, size, data in ((tarfile.XHDTYPE, 8193, b''), (tarfile.XGLTYPE, 0, b''),
                                 (tarfile.XHDTYPE, 25, b'25 GNU.sparse.size=99999\n')):
            item = tarfile.TarInfo('././@PaxHeader'); item.type = kind; item.size = size
            self.rewrite(gzip.compress(item.tobuf() + data + bytes(10240)))
            self.refused(409, self.verify)

    def test_private_archive_identity_modes_links_and_changed_source_are_refused(self):
        self.archive(); original = self.path.read_bytes()
        self.path.chmod(0o644); self.refused(409, self.verify); self.path.chmod(0o600)
        link = self.engine.backups / 'hard'; os.link(self.path, link)
        self.refused(409, self.verify); link.unlink()
        saved = self.path.with_suffix('.saved'); self.path.rename(saved); self.path.symlink_to(saved)
        self.refused(409, self.verify); self.path.unlink(); saved.rename(self.path)
        inspect = verification.inspect
        def changed(*args):
            result = inspect(*args); self.path.write_bytes(original + b'changed'); return result
        with patch.object(verification, 'inspect', side_effect=changed):
            self.refused(409, self.verify)

    def test_excessive_path_depth_fifo_sources_and_parser_diagnostics_are_refused(self):
        self.archive(files={'/'.join(['a'] * 65): b'x'}, directories=())
        self.refused(409, self.verify)
        self.path.unlink(); os.mkfifo(self.path, 0o600)
        self.refused(409, self.verify); self.path.unlink()
        self.path.write_bytes(b'PRIVATE_HEADER_DATA'); self.path.chmod(0o600)
        with self.engine.db() as db:
            db.execute('UPDATE backups SET bytes=? WHERE id=?', (self.path.stat().st_size, self.bid))
        with self.assertRaises(Fault) as caught:
            self.verify()
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertNotIn('PRIVATE_HEADER_DATA', str(caught.exception))

    def test_background_job_success_and_failure_are_scoped_and_do_not_expose_contents(self):
        self.archive(sql=b'SELECT 1;')
        job = self.call(self.alice, 'backups.verify', {'id': self.bid})
        result = self.wait(job)
        self.assertEqual(result['status'], 'complete'); self.assertIn(self.bid, result['message'])
        self.assertIn('Application recovery was not tested.', result['message'])
        self.assertNotIn('PRIVATE_APPLICATION_VALUE', result['message'])
        self.assertEqual(self.call(self.bob, 'jobs.list')['jobs'], [])
        self.rewrite(b'damaged')
        failed = self.wait(self.call(self.alice, 'backups.verify', {'id': self.bid}))
        self.assertEqual(failed['status'], 'failed'); self.assertIn('saved copy was preserved', failed['message'])
        self.assertIn(self.bid, failed['message'])
        self.assertEqual(self.path.read_bytes(), b'damaged')
        second = Engine(self.engine.state, self.engine.sites, development=True)
        with second.db() as db:
            self.assertEqual(db.execute('SELECT status FROM jobs WHERE id=?', (job['job_id'],)).fetchone()[0], 'complete')

    def test_cross_account_csrf_extra_inputs_and_concurrent_jobs_fail_before_read(self):
        self.archive()
        with patch('vectorcp.backup_verification.verify') as read:
            self.refused(404, lambda: self.call(self.bob, 'backups.verify', {'id': self.bid}, role='admin'))
            self.refused(403, lambda: self.call(self.alice, 'backups.verify', {'id': self.bid}, csrf='forged'))
            self.refused(400, lambda: self.call(self.alice, 'backups.verify', {'id': self.bid, 'path': '/etc/shadow'}))
            with self.engine.db() as db:
                db.execute("INSERT INTO jobs VALUES('busyverify',?,?,'backups.full','running','Busy',1,1)", (self.owner['id'], self.a_site))
            self.refused(409, lambda: self.call(self.alice, 'backups.verify', {'id': self.bid}))
            read.assert_not_called()

    def test_restart_fails_an_interrupted_check_without_replaying_it(self):
        self.archive()
        with patch('vectorcp.core.threading.Thread.start'), patch('vectorcp.backup_verification.verify') as read:
            job = self.call(self.alice, 'backups.verify', {'id': self.bid})
            second = Engine(self.engine.state, self.engine.sites, development=True)
            with second.db() as db:
                self.assertEqual(db.execute('SELECT status FROM jobs WHERE id=?', (job['job_id'],)).fetchone()[0], 'failed')
            read.assert_not_called()


del Fixture
