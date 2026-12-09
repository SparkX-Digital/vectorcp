"""Bounded, non-extracting verification of existing full website archives.

Only the writer's regular/directory/PAX-path format is accepted. No tar extraction,
SQL client, application execution, network access or live website reads occur.
"""
import gzip
import hashlib
import json
import os
from pathlib import PurePosixPath
import re
import stat
import tarfile
import time
import zlib

from .core import Fault

MAX_COMPRESSED = 280 * 1024 ** 2
MAX_DECODED = 320 * 1024 ** 2
MAX_FILES = 12000
MAX_FILE = 16 * 1024 ** 2
MAX_PUBLIC = 200 * 1024 ** 2
MAX_SQL = 64 * 1024 ** 2
MAX_MANIFEST = 2 * 1024 ** 2
MAX_PATH_METADATA = 4 * 1024 ** 2
MAX_SECONDS = 120
CHUNK = 65536
SHA = re.compile(r'[0-9a-f]{64}\Z')


def fail():
    raise Fault('Backup verification failed: the archive is damaged, unsupported or does not match this website. The saved copy was preserved.', 409) from None


def unique(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            fail()
        values[key] = value
    return values


def relative(value, depth=64):
    if (not isinstance(value, str) or not value or '\0' in value or '\\' in value
            or len(value.encode('utf-8')) > 4096 or value.startswith('/')
            or len(value.split('/')) > depth
            or any(p in ('', '.', '..') for p in value.split('/'))
            or str(PurePosixPath(value)) != value):
        fail()
    return value


class Reader:
    def __init__(self, stream, maximum, deadline, digest=False):
        self.stream, self.maximum, self.deadline = stream, maximum, deadline
        self.count = 0
        self.sha = hashlib.sha256() if digest else None

    def read(self, size=CHUNK):
        if time.monotonic() > self.deadline:
            raise Fault('Backup verification exceeded its time limit. The saved copy was preserved.', 409)
        size = min(size if size >= 0 else CHUNK, self.maximum - self.count + 1)
        data = self.stream.read(size)
        self.count += len(data)
        if self.count > self.maximum:
            raise Fault('Backup verification exceeds the archive size limits. The saved copy was preserved.', 409)
        if self.sha is not None:
            self.sha.update(data)
        return data


def exact(stream, size):
    result = stream.read(size)
    if len(result) != size:
        fail()
    return result


def payload(stream, size, retain=False):
    sha, blocks = hashlib.sha256(), []
    remaining = size
    while remaining:
        block = exact(stream, min(CHUNK, remaining))
        sha.update(block)
        if retain:
            blocks.append(block)
        remaining -= len(block)
    padding = exact(stream, (-size) % 512)
    if any(padding):
        fail()
    return b''.join(blocks) if retain else sha.hexdigest()


def pax_path(data):
    # The VectorCP writer emits only a per-entry path extension. Do not ask
    # tarfile to interpret sparse maps, size overrides or global PAX state.
    prefix, separator, _ = data.partition(b' ')
    if not separator or not prefix.isdigit() or len(prefix) > 5 or int(prefix) != len(data):
        fail()
    record = data[len(prefix) + 1:]
    if not record.startswith(b'path=') or not record.endswith(b'\n'):
        fail()
    return record[5:-1].decode('utf-8')


def inspect(stream, site, files_only=False, sink=None, details=None):
    files, seen, ancestors, directories = {}, set(), set(), set()
    manifest, sql_hash, sql_bytes, public_bytes, entries = None, None, 0, 0, 0
    extended, path_bytes = None, 0
    def budget(value):
        nonlocal path_bytes
        path_bytes += len(value.encode('utf-8'))
        if path_bytes > MAX_PATH_METADATA:
            fail()
    while True:
        block = exact(stream, 512)
        if block == bytes(512):
            if extended is not None or exact(stream, 512) != bytes(512):
                fail()
            # Drain through gzip's checked CRC/length trailer, including
            # buffered bytes and any later members. No hidden second tar allowed.
            while True:
                tail = stream.read(CHUNK)
                if not tail:
                    break
                if any(tail):
                    fail()
            break
        item = tarfile.TarInfo.frombuf(block, 'utf-8', 'strict')
        if item.type == tarfile.XHDTYPE:
            if extended is not None or not 1 <= item.size <= 8192:
                fail()
            extended = pax_path(payload(stream, item.size, retain=True))
            continue
        if item.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE) or item.size < 0:
            fail()
        name, extended = extended if extended is not None else item.name, None
        if item.isdir() and name.endswith('/'):
            name = name[:-1]
        relative(name, depth=66)
        budget(name)
        if name in seen or len(seen) >= MAX_FILES + 2 or item.isdir() and item.size:
            fail()
        seen.add(name)
        if name == 'bundle/manifest.json' and item.isfile():
            if item.size > MAX_MANIFEST:
                fail()
            manifest = json.loads(payload(stream, item.size, retain=True).decode('utf-8'), object_pairs_hook=unique)
        elif name == 'bundle/database.sql' and item.isfile():
            if item.size > MAX_SQL:
                fail()
            sql_hash, sql_bytes = payload(stream, item.size), item.size
        elif name.startswith('bundle/public/'):
            path = relative(name[len('bundle/public/'):])
            budget(path)
            parts = path.split('/')
            entries += 1
            if entries > MAX_FILES or any('/'.join(parts[:n]) in files for n in range(1, len(parts))):
                fail()
            if item.isfile():
                if path in ancestors or item.size > MAX_FILE:
                    fail()
                public_bytes += item.size
                if public_bytes > MAX_PUBLIC:
                    fail()
                if sink is None:
                    files[path] = payload(stream, item.size)
                else:
                    data = payload(stream, item.size, retain=True)
                    files[path] = hashlib.sha256(data).hexdigest()
                    sink(path, data)
            else:
                directories.add(path)
            for n in range(1, len(parts)):
                parent = '/'.join(parts[:n])
                if parent not in ancestors:
                    budget(parent)
                    ancestors.add(parent)
        else:
            fail()
    required = {'format', 'domain', 'site_id', 'runtime', 'database_name', 'wordpress_version', 'files'}
    database = manifest.get('database_name') if isinstance(manifest, dict) and files_only else site['database_name']
    if files_only and database not in (None, 'site_%d' % site['id']):
        fail()
    if not isinstance(manifest, dict) or set(manifest) != required | ({'database_sha256'} if database else set()):
        fail()
    if (type(manifest['format']) is not int or manifest['format'] != 1
            or type(manifest['site_id']) is not int or manifest['site_id'] != site['id']
            or manifest['domain'] != site['domain'] or manifest['database_name'] != database
            or manifest['runtime'] not in ('static', 'php', 'wordpress')
            or manifest['wordpress_version'] is not None and (not isinstance(manifest['wordpress_version'], str) or len(manifest['wordpress_version']) > 32)
            or not isinstance(manifest['files'], dict) or len(manifest['files']) > MAX_FILES):
        fail()
    for path, sha in manifest['files'].items():
        relative(path)
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            fail()
    if files != manifest['files'] or (sql_hash != manifest.get('database_sha256')):
        fail()
    if details is not None:
        details.update(files=files, directories=directories | ancestors)
    return {'files': len(files), 'file_bytes': public_bytes, 'sql_bytes': sql_bytes}


def verify(engine, site, owner, backup_id, files_only=False, sink=None, details=None):
    """Read an owned private archive and return this attempt's historical result."""
    if not isinstance(backup_id, str) or not re.fullmatch(r'[0-9a-f]{24}', backup_id):
        fail()
    with engine.db() as db:
        row = db.execute("SELECT * FROM backups WHERE id=? AND site_id=? AND user_id=? AND kind='full'", (backup_id, site['id'], owner['id'])).fetchone()
    if not row:
        raise Fault('Full backup not found.', 404)
    path = engine.backups / (backup_id + '.tar.gz')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as raw:
            before = os.fstat(raw.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != os.geteuid()
                    or before.st_mode & 0o077 or not 1 <= before.st_size <= MAX_COMPRESSED or before.st_size != row['bytes']):
                fail()
            deadline = time.monotonic() + MAX_SECONDS
            source = Reader(raw, MAX_COMPRESSED, deadline, digest=True)
            with gzip.GzipFile(fileobj=source, mode='rb') as compressed:
                decoded = Reader(compressed, MAX_DECODED, deadline)
                result = (inspect(decoded, site, files_only, sink, details)
                          if files_only or sink is not None or details is not None else inspect(decoded, site))
            after, current = os.fstat(raw.fileno()), path.lstat()
            signature = lambda s: (s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_nlink, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
            if signature(before) != signature(after) or signature(before) != signature(current) or source.count != before.st_size:
                fail()
            return dict(result, id=backup_id, sha256=source.sha.hexdigest(), bytes=source.count)
    except Fault:
        raise
    except (OSError, EOFError, ValueError, TypeError, KeyError, UnicodeError, tarfile.TarError, zlib.error, OverflowError, RecursionError):
        fail()
