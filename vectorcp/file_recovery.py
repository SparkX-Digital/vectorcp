"""Selected website recovery. Archive data never runs as root or imports SQL.

Build a private replacement while customer PHP is stopped, then atomically exchange
directories. The old website remains private until PHP has resumed. Interrupted
operations retain a private record and require administrator inspection.
"""
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import time

from .core import Fault
from .backup_verification import verify, relative, MAX_PUBLIC, MAX_FILES
from .filetools import exchange_directories


def selection(value):
    if not isinstance(value, str) or len(value) > 512 or value != value.strip():
        raise Fault('Choose a website-relative file or folder, or leave the path empty.')
    if value:
        relative(value)
    if any(p.startswith('.vectorcp-') for p in value.split('/')):
        raise Fault('Private working paths cannot be recovered.')
    return value


def matches(path, chosen):
    return not chosen or path == chosen or path.startswith(chosen + '/')


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_tree(root):
    for folder, dirs, files in os.walk(root, topdown=False, followlinks=False):
        for name in files:
            fd = os.open(Path(folder) / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        sync_directory(folder)


def inventory(root):
    """Bounded no-follow walk; unsupported live entries fail before publication."""
    entries, total = [], 0
    def walk(fd, prefix):
        nonlocal total
        for name in sorted(os.listdir(fd)):
            path = '/'.join(p for p in (prefix, name) if p)
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if len(entries) >= MAX_FILES or len(path.split('/')) > 64:
                raise Fault('Recovery supports at most 12,000 entries and 64 path levels.', 409)
            if stat.S_ISDIR(st.st_mode):
                entries.append((path, st))
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    walk(child, path)
                finally:
                    os.close(child)
            elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                total += st.st_size
                if st.st_size > 32 * 1024 ** 2 or total > MAX_PUBLIC:
                    raise Fault('Recovery supports live trees up to 200 MB and files up to 32 MB.', 409)
                entries.append((path, st))
            else:
                raise Fault('Remove links or special entries before file recovery. The website was preserved.', 409)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        walk(fd, '')
    finally:
        os.close(fd)
    return entries, total


def copy_tree(source, target, entries, merge=False):
    """Only use inventories of quiescent live trees or root-private staging trees."""
    target.mkdir(mode=0o700, exist_ok=True)
    for path, st in entries:
        src, dest = source / path, target / path
        if stat.S_ISDIR(st.st_mode):
            if dest.exists() and not dest.is_dir():
                raise Fault('A recovered folder conflicts with a live file. Choose a new folder.', 409)
            existed = dest.exists()
            dest.mkdir(mode=0o700, exist_ok=True)
            if existed and merge:
                continue  # Preserve permissions of existing, unselected directories.
        else:
            if dest.exists() and not dest.is_file():
                raise Fault('A recovered file conflicts with a live folder. Choose a new folder.', 409)
            fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as inp, open(dest, 'wb') as out:
                current = os.fstat(inp.fileno())
                if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                        or (current.st_dev, current.st_ino, current.st_size) != (st.st_dev, st.st_ino, st.st_size)):
                    raise Fault('A website file changed during recovery. Retry after stopping its writers.', 409)
                remaining = st.st_size
                while remaining:
                    block = inp.read(min(65536, remaining))
                    if not block:
                        raise Fault('A website file changed during recovery.', 409)
                    out.write(block)
                    remaining -= len(block)
                if inp.read(1) or os.fstat(inp.fileno()).st_mtime_ns != st.st_mtime_ns:
                    raise Fault('A website file changed during recovery.', 409)
                out.flush()
                os.fsync(out.fileno())
        os.chown(dest, st.st_uid, st.st_gid, follow_symlinks=False)
        dest.chmod(stat.S_IMODE(st.st_mode) & 0o777)
        os.utime(dest, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)


def record(bundle, **values):
    path = bundle / 'operation.json'
    temporary = bundle / 'operation.tmp'
    with open(temporary, 'w', encoding='utf-8') as stream:
        os.chmod(temporary, 0o600)
        json.dump(values, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    fd = os.open(bundle, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def recover(hosting, site, owner, backup_id, path, mode):
    chosen = selection(path)
    if mode not in ('in-place', 'new-folder'):
        raise Fault('Choose in-place recovery or recovery into a new folder.')
    root = hosting.engine.site_root(site)
    if any(root.parent.glob('.vectorcp-recovery-*')) or any(root.parent.glob('.vectorcp-restore-*')):
        raise Fault('A previous recovery needs administrator inspection before another can start.', 409)
    bundle = root.parent / ('.vectorcp-recovery-' + secrets.token_hex(12))
    bundle.mkdir(mode=0o700)
    archived, stage = bundle / 'archive', bundle / 'public'
    archived.mkdir(mode=0o700)
    details = {}
    published, resumed = False, False
    destination = ''
    metadata = dict(site_id=site['id'], owner_id=owner['id'], backup_id=backup_id,
                    selection=chosen, mode=mode, phase='verifying')
    try:
        record(bundle, **metadata)
        def save(name, payload):
            if not matches(name, chosen):
                return
            if any(p.startswith('.vectorcp-') for p in name.split('/')):
                raise Fault('Private working paths cannot be recovered.', 409)
            target = archived / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open(target, 'xb') as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        verify(hosting.engine, site, owner, backup_id, files_only=True, sink=save, details=details)
        if chosen and chosen not in details['files'] and chosen not in details['directories']:
            raise Fault('That file or folder is absent from this backup. The website was preserved.', 404)
        for folder in sorted(details['directories'], key=lambda p: (p.count('/'), p)):
            if matches(folder, chosen):
                if any(p.startswith('.vectorcp-') for p in folder.split('/')):
                    raise Fault('Private working paths cannot be recovered.', 409)
                (archived / folder).mkdir(mode=0o700, parents=True, exist_ok=True)
        slot = hosting.slot(owner)
        hosting.own_tree(slot, archived)
        recovered_entries, _ = inventory(archived)
        with hosting.paused(slot):
            live_entries, live_bytes = inventory(root)
            if shutil.disk_usage(root).free < live_bytes + 16 * 1024 ** 2:
                raise Fault('Recovery needs free customer storage for a temporary second copy plus 16 MB.', 409)
            copy_tree(root, stage, live_entries)
            original = root.stat()
            os.chown(stage, original.st_uid, original.st_gid)
            stage.chmod(stat.S_IMODE(original.st_mode) & 0o777)
            if mode == 'new-folder':
                destination = 'recovered-' + time.strftime('%Y%m%d-%H%M%S', time.gmtime()) + '-' + secrets.token_hex(3)
                target = stage / destination
                target.mkdir(mode=0o750)
                os.chown(target, original.st_uid, original.st_gid)
            else:
                target = stage
            copy_tree(archived, target, recovered_entries, merge=True)
            final_entries, final_bytes = inventory(stage)
            trash = root.parent / '.vectorcp-trash'
            trash_count = len(inventory(trash)[0]) if trash.exists() else 0
            if len(final_entries) + trash_count > MAX_FILES:
                raise Fault('Recovery would exceed the file and folder entry limit including trash.', 409)
            with hosting.engine.db() as db:
                hosting.engine.filetools.quota(db, site, max(0, final_bytes - live_bytes))
            from .hosting import command
            command(['/usr/sbin/restorecon', '-R', str(stage)])
            sync_tree(stage)
            metadata.update(phase='prepared', old_inode=original.st_ino, new_inode=stage.stat().st_ino,
                            destination=destination)
            record(bundle, **metadata)
            exchange_directories(root, stage)
            published = True
            sync_directory(root.parent)
            sync_directory(bundle)
            metadata['phase'] = 'published'
            record(bundle, **metadata)
        resumed = True
        metadata['phase'] = 'finished'
        record(bundle, **metadata)
        count = sum(matches(p, chosen) for p in details['files'])
        message = ('Recovered %d %s from archive %s%s. Newer files were kept; SQL and website settings were unchanged.'
                   % (count, 'file' if count == 1 else 'files', backup_id,
                      ' into ' + destination if destination else ' in place'))
        try:
            shutil.rmtree(bundle)
        except OSError:
            message += ' Private working-copy cleanup needs administrator attention.'
        return {'message': message}
    except Exception as error:
        if published:
            state = 'Files were recovered; ' + ('private record cleanup' if resumed else 'PHP restart or recovery finalization')
            raise Fault(state + ' needs administrator attention. The previous files remain in private recovery storage.', 503) from error
        shutil.rmtree(bundle, ignore_errors=True)
        raise
