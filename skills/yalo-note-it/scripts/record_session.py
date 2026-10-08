"""Local Codex archive: App Server first, verified rollout fallback."""
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import uuid

from codex_format import ArchiveError, is_trigger, keep_record, timestamp, user_text
import app_server


ARCHIVE_FOLDER_NAME = 'YaloNote'


@dataclass(frozen=True)
class SourceSegment:
    path: Path
    end_byte_offset: int | None = None


@dataclass(frozen=True)
class SessionSource:
    segments: tuple[SourceSegment, ...]

    def __str__(self):
        return ' -> '.join(str(segment.path) for segment in self.segments)


def codex_home():
    return Path(os.environ.get('CODEX_HOME', Path.home() / '.codex')).resolve()


def current_id():
    ids = {os.environ[k] for k in ('CODEX_SESSION_ID', 'CODEX_THREAD_ID') if os.environ.get(k)}
    if len(ids) != 1:
        raise ArchiveError('Current Session ID missing or environment IDs disagree')
    value = ids.pop()
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError()
    except ValueError as exc:
        raise ArchiveError('Invalid current Session ID') from exc
    return value


def read_metadata(path, session_id):
    with path.open('rb') as handle:
        try:
            meta = json.loads(handle.readline().decode('utf-8'))
        except (ValueError, UnicodeError) as exc:
            raise ArchiveError('Invalid source metadata') from exc
    payload = meta.get('payload', {})
    if (meta.get('type') != 'session_meta' or payload.get('session_id') != session_id
            or payload.get('id', session_id) != session_id):
        raise ArchiveError('Source session_meta does not match current Session ID')
    timestamp(meta.get('timestamp'))
    return meta


def validate_history_boundary(path, end_ordinal, end_offset):
    if not isinstance(end_ordinal, int) or end_ordinal <= 0:
        return False
    if not isinstance(end_offset, int) or end_offset <= 0:
        return False
    size = path.stat().st_size
    if end_offset > size:
        return False
    with path.open('rb') as handle:
        prefix = handle.read(end_offset)
    if len(prefix) != end_offset or not prefix.endswith(b'\n'):
        return False
    lines = prefix.splitlines()
    if not lines:
        return False
    try:
        parsed = [json.loads(line.decode('utf-8')) for line in lines]
    except (ValueError, UnicodeError):
        return False
    first_ordinal = parsed[0].get('ordinal')
    if not isinstance(first_ordinal, int) or first_ordinal < 0:
        return False
    expected = list(range(first_ordinal, end_ordinal))
    return [row.get('ordinal') for row in parsed] == expected


def source_thread_id(path):
    identifiers = re.findall(
        r'(?<![0-9a-f])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-f])',
        path.stem,
        re.IGNORECASE,
    )
    if not identifiers:
        raise ArchiveError(f'Source filename has no thread ID: {path.name}')
    return identifiers[-1].lower()


def normalized_replayed_user_text(row):
    text = user_text(row)
    if text is None:
        return None
    return text.replace('\r\n', '\n').rstrip('\n')


def resolve_replayed_prefix(paths):
    """Resolve a stale offline-submit file only when one rollout strictly contains it."""
    retained = {}
    for path in paths:
        rows = [row for _, row in read_records(path) if keep_record(row)]
        retained[path] = rows

    supersets = []
    for candidate, candidate_rows in retained.items():
        if not candidate_rows:
            continue
        supersedes_all = True
        for other, other_rows in retained.items():
            if other == candidate:
                continue
            if not other_rows or len(candidate_rows) <= len(other_rows):
                supersedes_all = False
                break
            replayed = [normalized_replayed_user_text(row) for row in other_rows]
            if any(text is None for text in replayed):
                supersedes_all = False
                break
            candidate_prefix = [normalized_replayed_user_text(row)
                                for row in candidate_rows[:len(other_rows)]]
            if candidate_prefix != replayed:
                supersedes_all = False
                break
        if supersedes_all:
            supersets.append(candidate)
    return supersets[0] if len(supersets) == 1 else None


def locate_source(session_id, home):
    candidates = []
    for folder in ('sessions', 'archived_sessions'):
        root = home / folder
        if root.exists():
            candidates.extend(root.rglob('*' + session_id + '*.jsonl'))
    if not candidates:
        raise ArchiveError('No source for current Session')
    sources = [path.resolve() for path in candidates]
    metadata = {path: read_metadata(path, session_id) for path in sources}
    if len(sources) == 1:
        return sources[0]

    source_ids = {path: source_thread_id(path) for path in sources}

    parents = {}
    for child, meta in metadata.items():
        base = meta['payload'].get('history_base')
        if base is None:
            continue
        if not isinstance(base, dict):
            raise ArchiveError('Invalid history_base metadata')
        parent_thread_id = base.get('thread_id')
        try:
            parent_thread_id = str(uuid.UUID(parent_thread_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ArchiveError('Invalid history_base metadata') from exc
        end_ordinal = base.get('end_ordinal_exclusive')
        end_offset = base.get('end_byte_offset')
        matches = [path for path in sources
                   if path != child and source_ids[path] == parent_thread_id
                   and validate_history_boundary(path, end_ordinal, end_offset)]
        if len(matches) != 1:
            raise ArchiveError('History base does not resolve to exactly one source')
        parents[child] = (matches[0], end_offset)

    if not parents:
        replayed_source = resolve_replayed_prefix(sources)
        if replayed_source is not None:
            return replayed_source

    leaves = [path for path in sources if path not in {parent for parent, _ in parents.values()}]
    if len(leaves) != 1:
        raise ArchiveError(f'Expected one active source branch; found {len(leaves)}')

    chain = [SourceSegment(leaves[0])]
    current = leaves[0]
    seen = set()
    while current in parents:
        if current in seen:
            raise ArchiveError('Cycle in source history')
        seen.add(current)
        parent, offset = parents[current]
        chain.append(SourceSegment(parent, offset))
        current = parent
    chain.reverse()
    if {segment.path for segment in chain} != set(sources):
        raise ArchiveError('Unrelated source candidates remain after history reconstruction')
    return SessionSource(tuple(chain))


def read_records(source, stop_id=None):
    records = []
    segments = source.segments if isinstance(source, SessionSource) else (SourceSegment(source),)
    for segment in segments:
        with segment.path.open('rb') as handle:
            data = handle.read() if segment.end_byte_offset is None else handle.read(segment.end_byte_offset)
        for number, raw in enumerate(data.splitlines(keepends=True), 1):
            if not raw.endswith(b'\n'):
                # An active rollout can have an unfinished final write. Never archive it.
                break
            try:
                row = json.loads(raw.decode('utf-8'))
                if not isinstance(row, dict):
                    raise ValueError()
            except (ValueError, UnicodeError) as exc:
                raise ArchiveError(f'Invalid source JSON/UTF-8 at line {number}') from exc
            records.append((raw, row))
            if stop_id and row.get('type') == 'response_item' and row.get('payload', {}).get('id') == stop_id:
                return records
    if stop_id:
        raise ArchiveError('Requested cutoff message has not been durably written to source')
    return records


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def probe(source, message_id=None):
    rows = read_records(source, message_id)
    users = [(raw, row) for raw, row in rows if user_text(row) is not None]
    if not users:
        raise ArchiveError('No visible user message available')
    raw, row = users[-1]
    if message_id and row['payload']['id'] != message_id:
        raise ArchiveError('Cutoff is not a visible text user message')
    text = user_text(row)
    return {'message_id': row['payload']['id'], 'sha256': digest(raw),
            'timestamp': row['timestamp'], 'text': text, 'is_trigger': is_trigger(text)}


def prepare(source, message_id, expected_hash, confirmed=False):
    rows = read_records(source, message_id)
    raw, last = rows[-1]
    if digest(raw) != expected_hash:
        raise ArchiveError('Cutoff message fingerprint changed')
    text = user_text(last)
    if text is None or (not confirmed and not is_trigger(text)):
        raise ArchiveError('Cutoff is not an authorized archive trigger')
    selected = []
    for number, (raw, row) in enumerate(rows, 1):
        try:
            keep = keep_record(row)
        except ArchiveError as exc:
            raise ArchiveError(f'Line {number}: {exc}') from exc
        if keep:
            selected.append((raw, row))
    if not selected or selected[-1][1]['payload'].get('id') != message_id:
        raise ArchiveError('Cutoff was not included')
    return selected, rows[0][1]['timestamp']


def collect(session_id, home, message_id=None, expected_hash=None, confirmed=False,
            source_mode='auto'):
    """Choose one whole source; never splice or silently switch cutoff messages."""
    reason = None
    api_cutoff = bool(message_id and message_id.startswith('api:'))
    if api_cutoff:
        app_server.decode_cutoff(message_id, session_id)
    legacy_cutoff = bool(message_id and not api_cutoff)
    if source_mode != 'rollout' and not legacy_cutoff:
        try:
            thread = app_server.read_thread(session_id, home)
            selected, started, request = app_server.select(
                thread, session_id, message_id, expected_hash, confirmed)
            return selected, started, request, {
                'source': 'app-server', 'method': 'thread/read', 'fallback_reason': None}
        except app_server.APIUnavailable as exc:
            if source_mode == 'app-server':
                raise
            reason = str(exc)
    elif source_mode == 'app-server':
        raise ArchiveError('Rollout cutoff cannot be used with --source app-server; probe again')
    else:
        reason = ('Explicit --source rollout' if source_mode == 'rollout'
                  else 'Cutoff pinned to rollout by an earlier probe')
    try:
        source = locate_source(session_id, home)
        resolved_id, resolved_hash = message_id, expected_hash
        if api_cutoff:
            turn_id, _ = app_server.decode_cutoff(message_id, session_id)
            matches = []
            for raw, row in read_records(source):
                p = row.get('payload', {})
                if p.get('internal_chat_message_metadata_passthrough', {}).get('turn_id') != turn_id:
                    continue
                text = user_text(row)
                if text is not None and app_server.fingerprint(session_id, turn_id, text) == expected_hash:
                    matches.append((p['id'], digest(raw)))
            if len(matches) != 1:
                raise ArchiveError('API cutoff cannot be uniquely verified in rollout history')
            resolved_id, resolved_hash = matches[0]
        request = probe(source, resolved_id)
        if message_id:
            if resolved_hash is None and not api_cutoff:
                resolved_hash = request['sha256']
            selected, started = prepare(source, resolved_id, resolved_hash, confirmed)
        else:
            # Probe may inspect non-trigger input, but still validates the visible prefix.
            rows = read_records(source, request['message_id'])
            selected = [(raw, row) for raw, row in rows if keep_record(row)]
            started = rows[0][1]['timestamp']
        if api_cutoff:
            request = dict(request, message_id=message_id, sha256=expected_hash,
                           resolved_message_id=resolved_id)
        return selected, started, request, {
            'source': 'rollout', 'fallback_reason': reason, 'source_path': str(source)}
    except ArchiveError as exc:
        raise ArchiveError(f'Rollout unavailable ({exc}); primary source: {reason}') from exc


def config_path():
    return Path.home() / '.ai-native-brand' / 'archive-config.json'


def load_config(require_available=True):
    path = config_path()
    if not path.exists():
        return None
    try:
        cfg = json.loads(path.read_text(encoding='utf-8'))
        root = Path(cfg['archive_root'])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ArchiveError('Invalid archive configuration; no default fallback') from exc
    if not root.is_absolute():
        raise ArchiveError('Invalid archive configuration; no default fallback')
    if require_available and not root.is_dir():
        raise ArchiveError('Configured archive directory unavailable; no default fallback')
    return root.resolve()


def atomic_bytes(path, data):
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '-', suffix='.tmp', dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if temporary.read_bytes() != data:
            raise ArchiveError('Temporary write verification failed')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def check_writable(root):
    with tempfile.TemporaryFile(dir=root) as stream:
        stream.write(b'archive write check')
        stream.flush()
        os.fsync(stream.fileno())


def copy_archive_tree(source, destination):
    if source == destination or source in destination.parents or destination in source.parents:
        raise ArchiveError('Old and new archive directories must not contain each other')
    for path in source.rglob('*'):
        if path.is_symlink():
            raise ArchiveError(f'Archive migration does not follow symbolic links: {path}')
        relative = path.relative_to(source)
        target = destination / relative
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if target.exists():
            if not target.is_file() or target.read_bytes() != path.read_bytes():
                raise ArchiveError(f'Archive migration destination conflict: {target}')
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        if target.read_bytes() != path.read_bytes():
            raise ArchiveError(f'Archive migration verification failed: {target}')


def configure(base, migrate_existing=None):
    if not base.is_absolute():
        raise ArchiveError('Archive path must be absolute')
    base = base.resolve()
    root = base / ARCHIVE_FOLDER_NAME
    if root == codex_home() or codex_home() in root.parents:
        raise ArchiveError('Archive destination must be outside Codex source storage')
    existing = load_config(require_available=False)
    if existing is not None and existing != root and migrate_existing is None:
        raise ArchiveError('Archive path change requires an explicit migrate-or-keep choice')
    if existing is not None and existing != root and (existing in root.parents or root in existing.parents):
        raise ArchiveError('Old and new archive directories must not contain each other')
    root.mkdir(parents=True, exist_ok=True)
    check_writable(root)
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if existing is not None and existing != root and migrate_existing:
        copy_archive_tree(existing, root)
        atomic_bytes(path, (json.dumps({'archive_root': str(root)}, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
        try:
            shutil.rmtree(existing)
        except OSError as exc:
            raise ArchiveError(
                f'Archive migrated and new path activated, but old directory cleanup failed: {existing}'
            ) from exc
        return root
    atomic_bytes(path, (json.dumps({'archive_root': str(root)}, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    return root


def commit_archive(root, session_id, started, selected, asset_plan, metadata=None):
    check_writable(root)
    date = timestamp(started)
    base = root / 'sessions' / 'codex'
    existing = [p for p in base.glob('*/' + session_id) if p.is_dir()]
    if len(existing) > 1:
        raise ArchiveError('Multiple archive directories for this session; cannot choose one')
    # API and legacy branch metadata can expose different start dates. Reuse the
    # established archive location rather than creating a second copy on fallback.
    target = existing[0] if existing else base / f'{date.year:04}-{date.month:02}' / session_id
    target.mkdir(parents=True, exist_ok=True)
    lock = target / '.archive.lock'
    try:
        lock_fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise ArchiveError('Archive already locked; investigate an interrupted/concurrent write') from exc
    created = []
    try:
        os.close(lock_fd)
        from session_assets import copy_assets
        copy_assets(target, asset_plan, created)
        header = app_server.encode(metadata) + b'\n' if metadata is not None else b''
        data = header + b''.join(raw for raw, _ in selected)
        for line in data.splitlines():
            json.loads(line.decode('utf-8'))
        output = target / 'session.jsonl'
        atomic_bytes(output, data)
        return output
    except Exception:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise
    finally:
        assets = target / 'assets'
        if assets.is_dir() and not any(assets.iterdir()):
            assets.rmdir()
        lock.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('status')
    config = sub.add_parser('configure')
    config.add_argument('--root', type=Path, required=True)
    config.add_argument('--user-confirmed', action='store_true', required=True)
    migration = config.add_mutually_exclusive_group()
    migration.add_argument('--migrate-existing', action='store_true')
    migration.add_argument('--keep-existing', action='store_true')
    inspect = sub.add_parser('probe')
    inspect.add_argument('--message-id')
    inspect.add_argument('--sha256', help='Required when inspecting an existing API cutoff')
    inspect.add_argument('--source', choices=('auto', 'app-server', 'rollout'), default='auto')
    for verb in ('check', 'archive'):
        p = sub.add_parser(verb)
        p.add_argument('--message-id', required=True)
        p.add_argument('--sha256', required=True)
        p.add_argument('--confirmed', action='store_true', help='Only after explicit user archive confirmation')
        p.add_argument('--source', choices=('auto', 'app-server', 'rollout'), default='auto')
    args = parser.parse_args()
    try:
        if args.command == 'status':
            root = load_config()
            result = {'configured': root is not None, 'archive_root': str(root) if root else None}
        elif args.command == 'configure':
            choice = True if args.migrate_existing else False if args.keep_existing else None
            result = {'archive_root': str(configure(args.root, choice))}
        else:
            sid = current_id()
            selected, started, request, provenance = collect(
                sid, codex_home(), args.message_id, args.sha256,
                getattr(args, 'confirmed', False), args.source)
            if args.command == 'probe':
                result = {'session_id': sid, **provenance, **request}
            else:
                from session_assets import plan_assets
                assets = plan_assets(selected, codex_home())
                result = {'session_id': sid, 'records': len(selected), 'assets': len(assets),
                          'cutoff': args.message_id, **provenance}
                if args.command == 'archive':
                    root = load_config()
                    if root is None:
                        raise ArchiveError('Archive not configured; ask user to confirm destination first')
                    metadata = {'type': 'archive_meta', 'schema_version': 2, 'session_id': sid,
                                'started_at': started, 'cutoff': args.message_id,
                                'cutoff_sha256': args.sha256, **provenance}
                    result['archive'] = str(commit_archive(root, sid, started, selected, assets, metadata))
                else:
                    result['read_only'] = True
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except (ArchiveError, OSError, ValueError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
