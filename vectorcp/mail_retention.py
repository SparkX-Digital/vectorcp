"""Private, journalled reclamation of verified schedule-owned mail snapshots.

The caller holds the native profile lock. This never touches a live Maildir,
adopts old snapshots, follows links or recursively removes a directory tree.
"""
import hashlib
import json

from .core import Fault
from .mail_recovery import IDENT, MAX_SNAPSHOTS, measure, present, regular, safe_directory


class MailRetention:
    def __init__(self, recovery):
        self.r = recovery
        self.path = recovery.state / 'mail-retention-pending.json'

    def manifest(self, ident):
        safe_directory(self.r.root, private=True)
        path = self.r.root / ident
        safe_directory(path, private=True)
        with regular(path / 'manifest.json', private=True, maximum=4 * 1048576) as (stream, _):
            raw = stream.read()
        return json.loads(raw), hashlib.sha256(raw).hexdigest()

    def provenance(self, snapshot, row):
        self.r.identity(snapshot, row)
        source = snapshot.get('schedule')
        if (not isinstance(source, dict) or set(source) != {'id', 'sequence'}
                or source['id'] != row['policy_id'] or type(source['sequence']) is not int
                or not 1 <= source['sequence'] <= row['sequence']):
            raise Fault('Snapshot schedule provenance changed; retention was refused.')
        return source['sequence']

    def intact(self, ident):
        value = self.r.read_snapshot(ident)
        if set(p.name for p in (self.r.root / ident).iterdir()) != {'manifest.json', 'messages'}:
            raise Fault('A snapshot contains unexpected entries; retention was refused.')
        return value

    def plan(self, row, newest):
        keep = row.get('keep', 0)
        if not keep:
            return None
        copies, sequences = [], set()
        for path in sorted(self.r.root.iterdir()):
            if not IDENT.fullmatch(path.name):
                continue  # Manual staging and other private entries are retained.
            manifest, digest = self.manifest(path.name)
            source = manifest.get('schedule') if isinstance(manifest, dict) else None
            if not isinstance(source, dict) or source.get('id') != row['policy_id']:
                continue  # Never adopt legacy, manual or another policy's copies.
            sequence = self.provenance(manifest, row)
            self.intact(path.name)
            if sequence in sequences:
                raise Fault('Duplicate schedule sequence; all snapshots were retained.')
            sequences.add(sequence)
            copies.append({'id': path.name, 'manifest_sha256': digest, 'sequence': sequence})
        copies.sort(key=lambda copy: copy['sequence'], reverse=True)
        if not copies or copies[0]['id'] != newest or copies[0]['sequence'] != row['sequence']:
            raise Fault('The new verified snapshot is not the latest schedule copy; retention was refused.')
        if len(copies) <= keep:
            return None
        return dict({key: row[key] for key in ('mailbox_id', 'site_id', 'user_id', 'address', 'policy_id', 'keep', 'sequence')},
                    version=1, newest=newest, preserve=copies[:keep], delete=copies[keep:])

    def load(self):
        safe_directory(self.r.state, private=True)
        with regular(self.path, private=True, maximum=65536) as (stream, _):
            data = json.load(stream)
        if (not isinstance(data, dict) or data.get('version') != 1
                or type(data.get('keep')) is not int or not 1 <= data['keep'] <= 16
                or not isinstance(data.get('preserve'), list) or len(data['preserve']) != data['keep']
                or not isinstance(data.get('delete'), list) or not 1 <= len(data['delete']) <= MAX_SNAPSHOTS
                or type(data.get('sequence')) is not int or not 1 <= data['sequence'] <= 2**53):
            raise Fault('The retention checkpoint is invalid; inspect it without deleting data.')
        seen, sequences = set(), set()
        for copy in data['preserve'] + data['delete']:
            if (not isinstance(copy, dict) or set(copy) != {'id', 'manifest_sha256', 'sequence'}
                    or not isinstance(copy['id'], str) or not IDENT.fullmatch(copy['id']) or copy['id'] in seen
                    or not isinstance(copy['manifest_sha256'], str) or len(copy['manifest_sha256']) != 64
                    or any(c not in '0123456789abcdef' for c in copy['manifest_sha256'])
                    or type(copy['sequence']) is not int or not 1 <= copy['sequence'] <= data['sequence']
                    or copy['sequence'] in sequences):
                raise Fault('The retention inventory is invalid; all remaining data was preserved.')
            seen.add(copy['id']); sequences.add(copy['sequence'])
        if (data.get('newest') != data['preserve'][0]['id'] or data['sequence'] != data['preserve'][0]['sequence']
                or min(c['sequence'] for c in data['preserve']) <= max(c['sequence'] for c in data['delete'])):
            raise Fault('The retention checkpoint would remove a protected copy.')
        return data

    def remaining(self, copy, row, apply=False):
        """Validate *all* remaining entries before unlinking only known files.

        The manifest is removed last. If it is already absent, only an empty
        directory is accepted. Missing files are valid after a recorded unlink.
        """
        path = self.r.root / copy['id']
        safe_directory(self.r.root, private=True)
        if not present(path):
            return
        safe_directory(path, private=True)
        names = set(p.name for p in path.iterdir())
        if not names <= {'manifest.json', 'messages'} or ('messages' in names and 'manifest.json' not in names):
            raise Fault('Unexpected entries in retention staging; no unknown data was removed.')
        if 'manifest.json' in names:
            snapshot, digest = self.manifest(copy['id'])
            if digest != copy['manifest_sha256'] or self.provenance(snapshot, row) != copy['sequence']:
                raise Fault('A retention manifest changed; remaining data was preserved.')
            if 'messages' in names:
                messages = path / 'messages'
                safe_directory(messages, private=True)
                expected = {'%05d' % i: item for i, item in enumerate(snapshot['messages'])}
                actual = set(p.name for p in messages.iterdir())
                if not actual <= set(expected):
                    raise Fault('Unexpected message in retention staging; it was preserved.')
                for name in sorted(actual):
                    item = expected[name]
                    with regular(messages / name, private=True) as (stream, _):
                        measured = measure(stream)
                    if measured != (item['sha256'], item['bytes'], item['virtual_bytes']):
                        raise Fault('A retained message changed; deletion was refused.')
                if apply:
                    for name in sorted(actual):
                        (messages / name).unlink()
                    self.r.mail.fsync(messages)
                    messages.rmdir(); self.r.mail.fsync(path)
            if apply:
                (path / 'manifest.json').unlink(); self.r.mail.fsync(path)
        if apply:
            path.rmdir(); self.r.mail.fsync(self.r.root)

    def recover(self, row, apply=False):
        data = self.load()
        self.r.identity(data, row)
        if any(data.get(key) != row.get(key) for key in ('policy_id', 'keep', 'sequence')) or data['newest'] != row['last_snapshot']:
            raise Fault('The policy changed during retention; inspect the checkpoint manually.')
        for copy in data['preserve']:
            snapshot = self.intact(copy['id'])
            _, digest = self.manifest(copy['id'])
            if digest != copy['manifest_sha256'] or self.provenance(snapshot, row) != copy['sequence']:
                raise Fault('A protected snapshot changed; no further deletion was performed.')
        for copy in data['delete']:
            self.remaining(copy, row)
        if apply:
            for copy in data['delete']:
                self.remaining(copy, row, apply=True)
            self.path.unlink(); self.r.mail.fsync(self.r.state)
        return {'check_only': not apply, 'preserved': [c['id'] for c in data['preserve']],
                'reclaimed': [c['id'] for c in data['delete']]}

    def rotate(self, row, newest):
        if present(self.path):
            raise Fault('Inspect the existing retention checkpoint before rotating snapshots.')
        plan = self.plan(row, newest)
        if not plan:
            return {'preserved': [], 'reclaimed': []}
        self.r.write(self.path, json.dumps(plan, sort_keys=True) + '\n')
        return self.recover(row, apply=True)
