import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/yalo-note-it/scripts'
sys.path.insert(0, str(SCRIPTS))
import app_server as api
import record_session as archive
from codex_format import ArchiveError
from session_assets import plan_assets

SID = '11111111-1111-4111-8111-111111111111'
STAMP = '2026-09-10T10:00:00Z'


def user(identifier, text):
    return {'id': identifier, 'type': 'userMessage', 'content': [{'type': 'text', 'text': text}]}


def sample():
    return {'id': SID, 'createdAt': 1788998400, 'turns': [
        {'id': 'work', 'startedAt': 1788998400, 'items': [
            user('question', 'hello'),
            {'id': 'reason', 'type': 'reasoning', 'content': ['PRIVATE REASONING']},
            {'id': 'answer', 'type': 'agentMessage', 'phase': 'final_answer', 'text': 'done'},
            {'id': 'command', 'type': 'commandExecution', 'command': 'read a file',
             'status': 'completed', 'aggregatedOutput': '长输出' * 40000, 'exitCode': 0},
        ]},
        {'id': 'request-turn', 'startedAt': 1788998500, 'items': [
            user('api-request', '亚楼记一下'),
            {'id': 'after', 'type': 'agentMessage', 'text': 'archiving now'},
            {'id': 'unknown-after', 'type': 'futureTool'},
        ]},
    ]}


def raw_message(identifier, text, turn='request-turn'):
    return {'type': 'response_item', 'timestamp': STAMP, 'payload': {
        'type': 'message', 'id': identifier, 'role': 'user',
        'content': [{'type': 'input_text', 'text': text}],
        'internal_chat_message_metadata_passthrough': {
            'turn_id': turn, 'content_item_kinds': ['user.text']}}}


def raw(row):
    return (json.dumps(row, ensure_ascii=False) + '\r\n').encode('utf-8')


class AppServerTests(unittest.TestCase):
    def test_image_generation_archive(self):
        path = self.home / 'generated_images' / 'sample.png'
        path.parent.mkdir()
        path.write_bytes(b'fixture')
        image = dict(type='imageGeneration', id='img', status='completed',
                     result='', fileId='file-1', savedPath=str(path))
        self.thread['turns'][0]['items'].append(image)
        selected, _, _ = api.select(self.thread, SID, self.request['message_id'], self.request['sha256'])
        self.assertEqual(json.loads(selected[-2][0])['payload'], image)
        self.assertEqual([a.source for a in plan_assets(selected, self.home)], [path])
        path.unlink()
        with self.assertRaises(ArchiveError):
            plan_assets(selected, self.home)
        for changes in [dict(result='YWJj'), dict(fileId='file-2'), dict(status='failed')]:
            self.assertTrue(api.visible(dict(type='imageGeneration', id='x', status='completed') | changes))
        for changes in [dict(status='inProgress'), dict(truncated=True), dict(result={}),
                        dict(result='', fileId=None, savedPath=None)]:
            with self.assertRaises(api.APIUnavailable):
                api.visible(image | changes)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.thread = sample()
        _, _, self.request = api.select(self.thread, SID)

    def test_primary_keeps_long_output_and_stops_before_archive_execution(self):
        with patch.object(api, 'read_thread', return_value=self.thread), \
                patch.object(archive, 'locate_source', side_effect=AssertionError('fallback called')):
            selected, _, request, provenance = archive.collect(
                SID, self.home, self.request['message_id'], self.request['sha256'])
        self.assertEqual(provenance['source'], 'app-server')
        self.assertEqual(request, self.request)
        self.assertEqual([r['payload']['id'] for _, r in selected],
                         ['question', 'answer', 'command', 'api-request'])
        self.assertEqual(selected[2][1]['payload']['aggregatedOutput'], '长输出' * 40000)
        self.assertNotIn(b'PRIVATE REASONING', b''.join(r for r, _ in selected))
        self.assertEqual(selected[0][1]['payload'], self.thread['turns'][0]['items'][0])

    def test_explicit_cutoff_survives_later_configuration_messages(self):
        self.thread['turns'].append({'id': 'config-turn', 'items': [user('config', 'D:/MyData')]})
        selected, _, _ = api.select(self.thread, SID, self.request['message_id'], self.request['sha256'])
        self.assertEqual(selected[-1][1]['payload']['id'], 'api-request')

    def test_identity_or_edited_cutoff_does_not_trigger_fallback(self):
        for change in ('identity', 'text'):
            thread = copy.deepcopy(self.thread)
            if change == 'identity':
                thread['id'] = 'another-thread'
            else:
                thread['turns'][1]['items'][0]['content'][0]['text'] = 'changed'
            with self.subTest(change=change), patch.object(api, 'read_thread', return_value=thread), \
                    patch.object(archive, 'locate_source', side_effect=AssertionError('unsafe fallback')):
                with self.assertRaises(ArchiveError):
                    archive.collect(SID, self.home, self.request['message_id'], self.request['sha256'])

    def test_non_trigger_requires_confirmation(self):
        thread = {'id': SID, 'createdAt': 1788998400,
                  'turns': [{'id': 'yes-turn', 'items': [user('yes', '确认归档')]}]}
        _, _, request = api.select(thread, SID)
        with self.assertRaisesRegex(ArchiveError, 'authorized'):
            api.select(thread, SID, request['message_id'], request['sha256'])
        api.select(thread, SID, request['message_id'], request['sha256'], confirmed=True)

    def write_rollout(self, texts=('亚楼记一下',)):
        folder = self.home / 'sessions'
        folder.mkdir(exist_ok=True)
        source = folder / ('rollout-' + SID + '.jsonl')
        rows = [{'type': 'session_meta', 'timestamp': STAMP,
                 'payload': {'session_id': SID, 'id': SID, 'base_instructions': 'PRIVATE'}}]
        rows += [raw_message('rollout-' + str(n), text) for n, text in enumerate(texts)]
        source.write_bytes(b''.join(map(raw, rows)))
        return source, rows

    def test_automatic_fallback_matches_turn_and_text_despite_different_ids(self):
        _, rows = self.write_rollout()
        with patch.object(api, 'read_thread', side_effect=api.APIUnavailable('offline')):
            selected, _, request, provenance = archive.collect(
                SID, self.home, self.request['message_id'], self.request['sha256'])
        self.assertEqual(provenance['source'], 'rollout')
        self.assertEqual(provenance['fallback_reason'], 'offline')
        self.assertEqual(selected[0][0], raw(rows[1]))
        self.assertEqual(request['message_id'], self.request['message_id'])
        self.assertEqual(request['resolved_message_id'], 'rollout-0')

    def test_fallback_rejects_ambiguous_or_changed_cutoff(self):
        for texts in [('changed',), ('亚楼记一下', '亚楼记一下')]:
            self.write_rollout(texts)
            with self.subTest(texts=texts), patch.object(api, 'read_thread', side_effect=api.APIUnavailable('offline')):
                with self.assertRaisesRegex(ArchiveError, 'uniquely verified'):
                    archive.collect(SID, self.home, self.request['message_id'], self.request['sha256'])

    def test_probe_fallback_is_pinned_and_forced_source_modes_work(self):
        self.write_rollout()
        with patch.object(api, 'read_thread', side_effect=api.APIUnavailable('not installed')):
            _, _, request, provenance = archive.collect(SID, self.home)
            self.assertEqual(provenance['fallback_reason'], 'not installed')
            with self.assertRaises(api.APIUnavailable):
                archive.collect(SID, self.home, source_mode='app-server')
        with patch.object(api, 'read_thread', side_effect=AssertionError('should remain pinned')):
            result = archive.collect(SID, self.home, request['message_id'], request['sha256'])
            self.assertEqual(result[3]['source'], 'rollout')
            self.assertEqual(archive.collect(SID, self.home, source_mode='rollout')[3]['source'], 'rollout')

    def test_unknown_missing_and_truncated_items_fall_back(self):
        self.write_rollout()
        cases = [
            {'id': 'new', 'type': 'unknownVisible'},
            {'id': 'cmd', 'type': 'commandExecution', 'command': 'x', 'status': 'completed'},
            {'id': 'cmd', 'type': 'commandExecution', 'command': 'x', 'status': 'completed',
             'aggregatedOutput': 'partial', 'truncated': True},
            {'id': 'mcp', 'type': 'mcpToolCall', 'status': 'completed', 'result': None, 'error': None},
        ]
        for item in cases:
            thread = sample()
            thread['turns'][0]['items'].append(item)
            with self.subTest(item=item), patch.object(api, 'read_thread', return_value=thread):
                result = archive.collect(SID, self.home, self.request['message_id'], self.request['sha256'])
                self.assertEqual(result[3]['source'], 'rollout')
                self.assertTrue(result[3]['fallback_reason'])

    def test_missing_full_history_and_duplicate_ids_fail(self):
        for thread in [dict(self.thread, turns=[]), dict(self.thread, turns=None),
                       dict(self.thread, turns=[self.thread['turns'][0]] * 2)]:
            with self.subTest(thread=thread), self.assertRaises(api.APIUnavailable):
                api.select(thread, SID)

    def test_probe_never_skips_latest_image_message_for_old_trigger(self):
        self.thread['turns'].append({'id': 'new', 'items': [
            {'type': 'userMessage', 'id': 'image-only',
             'content': [{'type': 'image', 'url': 'data:image/png;base64,YQ=='}]}]})
        with self.assertRaisesRegex(ArchiveError, 'text user message'):
            api.select(self.thread, SID)

    def test_api_images_and_tool_outputs_preserve_temporary_assets(self):
        image = self.home / 'clipboard' / 'image.png'
        image.parent.mkdir()
        image.write_bytes(b'image')
        thread = sample()
        thread['turns'][0]['items'][0]['content'].append({'type': 'localImage', 'path': str(image)})
        thread['turns'][0]['items'].append({
            'id': 'mcp', 'type': 'mcpToolCall', 'status': 'completed',
            'arguments': {'ignored_path': str(self.home / 'clipboard/missing.png')},
            'result': {'content': [{'type': 'text', 'text': f'[image](<{image}>)'},
                                   {'type': 'image', 'data': 'YWJj', 'mimeType': 'image/png'}]}})
        selected, _, _ = api.select(thread, SID, self.request['message_id'], self.request['sha256'])
        assets = plan_assets(selected, self.home)
        self.assertEqual([a.source for a in assets], [image])
        image.unlink()
        with self.assertRaisesRegex(ArchiveError, 'missing'):
            plan_assets(selected, self.home)

    def test_api_archive_header_and_repeat_write_are_atomic(self):
        selected, started, request = api.select(self.thread, SID)
        root = self.home / 'archive'
        root.mkdir()
        meta = {'type': 'archive_meta', 'schema_version': 2, 'source': 'app-server',
                'cutoff': request['message_id'], 'cutoff_sha256': request['sha256']}
        path = archive.commit_archive(root, SID, started, selected, [], meta)
        original = path.read_bytes()
        self.assertEqual(json.loads(original.splitlines()[0]), meta)
        self.assertEqual(len(original.splitlines()), len(selected) + 1)
        archive.commit_archive(root, SID, started, selected, [], meta)
        self.assertEqual(path.read_bytes(), original)
        # Different source metadata must not split one session across two months.
        self.assertEqual(archive.commit_archive(root, SID, '2026-10-01T00:00:00Z',
                                              selected, [], meta), path)
        with patch.object(archive.os, 'replace', side_effect=OSError('failure')):
            with self.assertRaises(OSError):
                archive.commit_archive(root, SID, started, selected[:1], [], meta)
        self.assertEqual(path.read_bytes(), original)

    def test_local_rpc_handshake_reads_only_and_does_not_truncate(self):
        # A real subprocess catches transport/lifecycle regressions without reading personal data.
        child = '''import sys,json
def read(): return json.loads(sys.stdin.readline())
assert read()['method']=='initialize'
print(json.dumps({'id':1,'result':{}}),flush=True)
assert read()['method']=='initialized'
r=read()
assert r['method']=='thread/read' and r['params']['includeTurns'] is True
print(json.dumps({'id':2,'result':{'thread':{'id':r['params']['threadId'],'body':'x'*108135}}}),flush=True)
'''
        result = api.read_thread(SID, self.home, command=[sys.executable, '-u', '-c', child])
        self.assertEqual(len(result['body']), 108135)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_rpc_errors_timeout_and_invalid_responses_fail_cleanly(self):
        scripts = [
            "import json;print(json.dumps({'id':1,'error':{'code':-32601,'message':'PRIVATE'}}))",
            "print('invalid json')",
            "import time;time.sleep(3)",
        ]
        for child in scripts:
            with self.subTest(child=child), self.assertRaises(api.APIUnavailable) as caught:
                api.read_thread(SID, self.home, timeout=0.5, command=[sys.executable, '-u', '-c', child])
            self.assertNotIn('PRIVATE', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
