"""Read stored Codex threads over local stdio; never start/resume a model turn."""
import base64
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time

from codex_format import ArchiveError, is_trigger


class APIUnavailable(ArchiveError):
    """The rollout reader may be used, provided the same cutoff is verified."""


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def fingerprint(thread_id, turn_id, text):
    return hashlib.sha256(encode([thread_id, turn_id, text])).hexdigest()


def cutoff_id(thread_id, turn_id, item_id):
    return 'api:' + base64.urlsafe_b64encode(encode([thread_id, turn_id, item_id])).decode('ascii')


def decode_cutoff(value, thread_id):
    try:
        parts = json.loads(base64.b64decode(value[4:], altchars=b'-_', validate=True))
        if (not isinstance(parts, list) or len(parts) != 3
                or not all(isinstance(p, str) and p for p in parts)
                or parts[0] != thread_id):
            raise ValueError()
        return parts[1], parts[2]
    except (ValueError, UnicodeError) as exc:
        raise ArchiveError('Invalid API cutoff or thread identity mismatch') from exc


def find_codex():
    explicit = os.environ.get('YALO_CODEX_BIN')
    if explicit:
        path = Path(explicit)
        if not path.is_absolute() or not path.is_file():
            raise APIUnavailable('YALO_CODEX_BIN must name an existing absolute executable path')
        return str(path)
    found = shutil.which('codex.exe' if os.name == 'nt' else 'codex')
    if found:
        return found
    # Desktop can bundle Codex without adding it to PATH. Never guess by recency.
    if os.name == 'nt' and os.environ.get('LOCALAPPDATA'):
        candidates = list((Path(os.environ['LOCALAPPDATA']) / 'OpenAI/Codex/bin').glob('*/codex.exe'))
        if len(candidates) == 1:
            return str(candidates[0])
    raise APIUnavailable('Codex executable not found uniquely; set YALO_CODEX_BIN')


def read_thread(thread_id, home, timeout=30, command=None):
    """One short-lived child process, two requests, bounded wait, no shell/listener."""
    argv = command or [find_codex(), 'app-server', '--stdio']
    env = dict(os.environ, CODEX_HOME=str(home))
    try:
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, text=True, encoding='utf-8',
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
    except OSError as exc:
        raise APIUnavailable('Could not launch local Codex app-server: ' + str(exc)) from exc
    replies = queue.Queue()

    def receive():
        try:
            for line in process.stdout:
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError('Non-object JSON-RPC response')
                # Never enqueue unsolicited notifications (including live content).
                if value.get('id') in (1, 2):
                    replies.put(value)
        except (OSError, ValueError) as exc:
            replies.put(APIUnavailable('Invalid app-server response: ' + str(exc)))
        finally:
            replies.put(APIUnavailable('App-server closed before replying'))

    worker = threading.Thread(target=receive, daemon=True)
    worker.start()
    deadline = time.monotonic() + timeout

    def send(value):
        process.stdin.write(json.dumps(value) + '\n')
        process.stdin.flush()

    def response(identifier):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise APIUnavailable('App-server read timed out')
            try:
                value = replies.get(timeout=remaining)
            except queue.Empty as exc:
                raise APIUnavailable('App-server read timed out') from exc
            if isinstance(value, Exception):
                raise value
            if value.get('id') != identifier:
                raise APIUnavailable('Unexpected app-server response ID')
            if 'error' in value:
                # Error messages can contain private request data; report the code only.
                error = value['error']
                code = error.get('code') if isinstance(error, dict) else 'unknown'
                raise APIUnavailable(f'App-server rejected request {identifier} (code {code})')
            if 'result' not in value:
                raise APIUnavailable('App-server response has no result')
            return value['result']

    try:
        send({'id': 1, 'method': 'initialize', 'params': {
            'clientInfo': {'name': 'yalo_note_it', 'version': '0.2.0'}}})
        response(1)
        send({'method': 'initialized', 'params': {}})
        send({'id': 2, 'method': 'thread/read', 'params': {
            'threadId': thread_id, 'includeTurns': True}})
        result = response(2)
        if not isinstance(result, dict) or not isinstance(result.get('thread'), dict):
            raise APIUnavailable('thread/read returned no thread')
        return result['thread']
    except (OSError, UnicodeError) as exc:
        raise APIUnavailable('App-server transport failed: ' + str(exc)) from exc
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        worker.join(timeout=3)
        for stream in (process.stdin, process.stdout):
            try:
                stream.close()
            except OSError:
                pass


def text_of_user(item):
    if item.get('type') != 'userMessage':
        return None
    content = item.get('content')
    if not isinstance(content, list) or not content:
        raise APIUnavailable('User message content missing')
    if any(not isinstance(c, dict) or c.get('type') != 'text' for c in content):
        return None
    if not all(isinstance(c.get('text'), str) for c in content):
        raise APIUnavailable('Invalid user text')
    return ''.join(c['text'] for c in content)


def visible(item):
    """Closed list: unknown visible data must fall back, never silently disappear."""
    kind = item.get('type')
    if kind in {'reasoning', 'contextCompaction'}:
        return False
    if not isinstance(item.get('id'), str) or not item['id']:
        raise APIUnavailable('Thread item ID missing')
    if kind == 'userMessage':
        content = item.get('content')
        if not isinstance(content, list) or not content:
            raise APIUnavailable('User content missing')
        for block in content:
            if not isinstance(block, dict):
                raise APIUnavailable('Unsupported user content')
            fields = {'text': 'text', 'image': 'url', 'localImage': 'path'}
            field = fields.get(block.get('type'))
            if not field or not isinstance(block.get(field), str):
                raise APIUnavailable('Unsupported user content type')
    elif kind == 'agentMessage':
        if item.get('phase') in {'analysis', 'reasoning'}:
            return False
        if item.get('phase') not in {None, 'commentary', 'final', 'final_answer'}:
            raise APIUnavailable('Unknown agent message visibility')
        if not isinstance(item.get('text'), str):
            raise APIUnavailable('Agent text missing')
    elif kind == 'commandExecution':
        if not isinstance(item.get('command'), str):
            raise APIUnavailable('Command text missing')
        if item.get('status') == 'inProgress':
            raise APIUnavailable('Unfinished command before cutoff')
        if not isinstance(item.get('aggregatedOutput'), str):
            raise APIUnavailable('Command output missing from API history')
    elif kind == 'fileChange':
        if item.get('status') == 'inProgress' or not isinstance(item.get('changes'), list):
            raise APIUnavailable('File changes missing or incomplete')
        if any(not isinstance(c, dict) or not isinstance(c.get('diff'), str)
               for c in item['changes']):
            raise APIUnavailable('File diff missing from API history')
    elif kind == 'mcpToolCall':
        if item.get('status') == 'inProgress':
            raise APIUnavailable('Unfinished MCP call before cutoff')
        if item.get('result') is None and item.get('error') is None:
            raise APIUnavailable('MCP result missing from API history')
        result = item.get('result')
        if result is not None:
            if not isinstance(result, dict) or not isinstance(result.get('content'), list):
                raise APIUnavailable('Unsupported MCP result structure')
            for block in result['content']:
                if not isinstance(block, dict) or block.get('truncated') is True:
                    raise APIUnavailable('Incomplete MCP result content')
                if block.get('type') == 'text' and isinstance(block.get('text'), str):
                    continue
                if block.get('type') == 'image' and isinstance(block.get('data'), str):
                    continue
                raise APIUnavailable('Unsupported MCP attachment encoding')
    elif kind == 'imageGeneration':
        status = item.get('status')
        if status not in ('completed', 'failed', 'cancelled', 'canceled'):
            raise APIUnavailable('Unfinished or unknown image generation status')
        for field in ('result', 'fileId', 'savedPath'):
            if item.get(field) is not None and not isinstance(item[field], str):
                raise APIUnavailable('Invalid image generation ' + field)
        if status == 'completed' and not any(
                (item.get(key) or '').strip() for key in ('result', 'fileId', 'savedPath')):
            raise APIUnavailable('Generated image result missing')
    elif kind == 'webSearch':
        if not isinstance(item.get('action'), dict) or not isinstance(item.get('results'), list):
            raise APIUnavailable('Web search action/results missing from API history')
    elif kind == 'plan':
        if not isinstance(item.get('text'), str):
            raise APIUnavailable('Plan text missing')
    else:
        raise APIUnavailable('Unsupported API item type: ' + str(kind))
    if item.get('truncated') is True:
        raise APIUnavailable('API item explicitly truncated')
    return True


def select(thread, thread_id, message_id=None, expected_hash=None, confirmed=False):
    """Return a source snapshot ending exactly at the verified user item."""
    if thread.get('id') != thread_id:
        raise ArchiveError('App-server thread identity mismatch')
    if thread.get('ephemeral') is True:
        raise APIUnavailable('Thread has no persisted history')
    turns = thread.get('turns')
    if not isinstance(turns, list) or not turns:
        raise APIUnavailable('Full turn history missing')
    created = thread.get('createdAt')
    if not isinstance(created, (int, float)) or isinstance(created, bool):
        raise APIUnavailable('Thread creation time missing')
    try:
        started = dt.datetime.fromtimestamp(created, dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    except (ValueError, OverflowError, OSError) as exc:
        raise APIUnavailable('Invalid thread creation time') from exc
    flattened = []
    seen = set()
    turn_ids = set()
    for turn in turns:
        if (not isinstance(turn, dict) or not isinstance(turn.get('id'), str)
                or not isinstance(turn.get('items'), list)):
            raise APIUnavailable('Turn history is not fully loaded')
        if turn['id'] in turn_ids:
            raise APIUnavailable('Duplicate turn identity in thread history')
        turn_ids.add(turn['id'])
        for item in turn['items']:
            if not isinstance(item, dict):
                raise APIUnavailable('Invalid thread item')
            if item.get('type') in {'reasoning', 'contextCompaction'}:
                continue
            if not isinstance(item.get('id'), str) or not item['id']:
                raise APIUnavailable('Thread item ID missing')
            key = (turn['id'], item.get('id'))
            if key in seen:
                raise APIUnavailable('Duplicate item identity in thread history')
            seen.add(key)
            flattened.append((turn, item))
    if message_id:
        turn_id, item_id = decode_cutoff(message_id, thread_id)
        positions = [n for n, (t, i) in enumerate(flattened)
                     if t['id'] == turn_id and i.get('id') == item_id]
        if len(positions) != 1:
            raise APIUnavailable('API cutoff item missing from current history')
        stop = positions[0]
    else:
        positions = [n for n, (_, i) in enumerate(flattened) if i.get('type') == 'userMessage']
        if not positions:
            raise APIUnavailable('No text user message in API history')
        stop = positions[-1]
    turn, item = flattened[stop]
    text = text_of_user(item)
    if text is None:
        raise ArchiveError('Cutoff is not a text user message')
    sha = fingerprint(thread_id, turn['id'], text)
    if message_id and sha != expected_hash:
        raise ArchiveError('Cutoff message fingerprint changed')
    if message_id and not confirmed and not is_trigger(text):
        raise ArchiveError('Cutoff is not an authorized archive trigger')
    selected = []
    for t, i in flattened[:stop + 1]:
        if not visible(i):
            continue
        row = {'type': 'app_server_item', 'thread_id': thread_id, 'turn_id': t['id'],
               'turn_started_at': t.get('startedAt'), 'payload': i}
        selected.append((encode(row) + b'\n', row))
    return selected, started, {
        'message_id': cutoff_id(thread_id, turn['id'], item['id']), 'sha256': sha,
        'text': text, 'is_trigger': is_trigger(text), 'turn_id': turn['id'],
        'timestamp': None, 'turn_started_at': turn.get('startedAt'),
    }
