import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import bridge
from test_bridge import CHAT, SNAPSHOT


class PagedAG(bridge.Antigravity):
    def __init__(self, steps):
        self.steps = steps
        self.requests = []
        self.oversize = False
        self.shifted = False
        self.no_config = False

    def page(self, chat, start, end=None):
        total = len(self.steps)
        low = max(0, total + start) if start < 0 else start
        high = total if end is None else min(total, end)
        self.requests.append((low, high))
        if self.oversize and high - low > 8:
            raise bridge.ResponseTooLarge('fixture page too big')
        indices = list(range(low, high))
        if self.shifted:
            indices = indices[1:]
        return {'conversationId': chat, 'status': 'idle', 'mainTrajectoryUpdate': {
            'stepsUpdate': {'indices': indices, 'steps': self.steps[low:high], 'totalLength': total},
            'generatorMetadatasUpdate': {'totalLength': 10000}}}

    def call(self, method, payload):
        self.requests.append((method, payload))
        if method == 'GetTrajectoryTurns':
            i = payload['stepIndices'][0]
            user = copy.deepcopy(SNAPSHOT['trajectory']['steps'][0])
            if self.no_config:
                del user['userInput']['userConfig']
            return {'turns': [{'startStepIndex': i, 'firstStep': user}]}
        if method == 'GetCascadeTrajectoryGeneratorMetadata':
            return {'generatorMetadata': SNAPSHOT['trajectory']['generatorMetadata']}
        raise AssertionError('Full-history endpoint must never be used')


def user(text):
    return {'userInput': {'items': [{'text': text}]}}


class PagingTests(unittest.TestCase):
    def test_history_larger_than_32m_uses_only_tail_and_absolute_indices(self):
        steps = [{'toolOutput': 'x' * 32768}] * 3000 + [user('latest')]
        ag = PagedAG(steps)
        s = ag.read(CHAT, last=1)
        self.assertEqual(bridge.ag_messages(s), [{'role': 'user', 'text': 'latest', 'step': 3000}])
        self.assertEqual(ag.requests[0], (2937, 3001))
        self.assertEqual(s['_readStats']['pages'], 1)
        self.assertNotIn('toolOutput', json.dumps(s))
        self.assertEqual(ag.requests[-1][1]['generatorMetadataOffset'], 9996)
        self.assertFalse(ag.requests[-1][1]['includeMessages'])

    def test_sparse_messages_continue_backwards_without_duplication(self):
        steps = [{}] * 180
        steps[2] = user('old'); steps[90] = user('middle'); steps[179] = user('latest')
        ag = PagedAG(steps)
        self.assertEqual([m['step'] for m in bridge.ag_messages(ag.read(CHAT, last=3))], [2, 90, 179])
        self.assertEqual(ag.requests[:3], [(116, 180), (52, 116), (0, 52)])

    def test_old_receipt_ignores_assistant_quote_and_keeps_absolute_index(self):
        steps = [{}] * 180
        steps[2] = user('MARK'); steps[179] = {'plannerResponse': {'response': 'MARK'}}
        s = PagedAG(steps).read(CHAT, marker='MARK')
        self.assertEqual(bridge.ag_messages(s), [{'role': 'user', 'text': 'MARK', 'step': 2}])

    def test_send_loads_only_latest_user_config_even_across_empty_pages(self):
        steps = [{}] * 180; steps[4] = user('old'); steps[90] = user('latest')
        ag = PagedAG(steps); s = ag.read(CHAT, last=1, require_config=True)
        call = [r for r in ag.requests if r[0] == 'GetTrajectoryTurns'][0]
        self.assertEqual(call[1]['stepIndices'], [90])
        self.assertEqual(s['trajectory']['steps'][-1]['userInput']['userConfig'],
                         SNAPSHOT['trajectory']['steps'][0]['userInput']['userConfig'])

    def test_missing_config_fails_closed(self):
        ag = PagedAG([user('latest')]); ag.no_config = True
        with self.assertRaisesRegex(RuntimeError, 'configuration'):
            ag.read(CHAT, last=1, require_config=True)

    def test_large_page_shrinks_without_unbounded_history_fallback(self):
        ag = PagedAG([{}] * 100 + [user('last')]); ag.oversize = True
        self.assertEqual(bridge.ag_messages(ag.read(CHAT, last=1))[0]['step'], 100)
        self.assertEqual([b - a for a, b in ag.requests[:4]], [64, 32, 16, 8])

    def test_missing_page_entries_are_not_silently_skipped(self):
        ag = PagedAG([user('one'), user('two')]); ag.shifted = True
        with self.assertRaisesRegex(RuntimeError, 'Incomplete'):
            ag.read(CHAT)

    def test_stream_closed_after_initial_snapshot_and_not_kept_alive(self):
        update = PagedAG([user('one')]).page(CHAT, -64)
        raw = json.dumps({'update': update}).encode()
        response = io.BytesIO(b'\0' + len(raw).to_bytes(4, 'big') + raw + b'unread later frame')
        ag = object.__new__(bridge.Antigravity); ag.base = 'http://127.0.0.1:1'; ag._csrf = 'private'
        with patch.object(bridge, 'local_open', return_value=response) as opened:
            self.assertEqual(ag.page(CHAT, -64), update)
        self.assertTrue(response.closed)
        req = opened.call_args.args[0]
        payload = json.loads(req.data[5:])
        self.assertEqual(payload['initialStepsPageBounds'], {'startIndex': -64})
        self.assertEqual(payload['trajectoryVerbosity'], 2)

    def test_wrong_chat_and_truncated_stream_fail_closed(self):
        ag = object.__new__(bridge.Antigravity); ag.base = 'http://127.0.0.1:1'; ag._csrf = 'private'
        for raw in [b'{"update":{"conversationId":"other"}}', b'{}']:
            size = len(raw) + (1 if raw == b'{}' else 0)
            with patch.object(bridge, 'local_open', return_value=io.BytesIO(b'\0' + size.to_bytes(4, 'big') + raw)):
                with self.assertRaises(RuntimeError):
                    ag.page(CHAT, -64)

    def test_reverse_transcript_handles_unicode_chunks_and_partial_tail(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); path = root / (CHAT + '.jsonl')

            def record(role, text, channel=None):
                return json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': role,
                    'channel': channel, 'content': [{'text': text}]}}, ensure_ascii=False).encode() + b'\n'

            path.write_bytes(record('user', '古' * 25000) + record('assistant', 'PRIVATE', 'analysis')
                             + record('user', 'receipt-marker') + record('assistant', 'final', 'final') + b'{unfinished')
            with patch.object(bridge.Path, 'home', return_value=root), patch.object(bridge.Path, 'glob', return_value=[path]):
                self.assertEqual(bridge.codex_messages(CHAT, last=2),
                    [{'role': 'user', 'text': 'receipt-marker'}, {'role': 'assistant', 'text': 'final'}])
                self.assertEqual(bridge.codex_messages(CHAT, marker='receipt-marker'),
                    [{'role': 'user', 'text': 'receipt-marker'}])
            self.assertEqual(len(list(bridge.reverse_lines(path))), 5)


if __name__ == '__main__':
    unittest.main()
