"""Verify official desktop delivery and native receipt evidence without touching live sessions."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ag_sidecar
import bridge

CHAT = '11111111-1111-4111-8111-111111111111'
MID = '22222222-2222-4222-8222-222222222222'
CLAUDE = '33333333-3333-4333-8333-333333333333'
MID2 = '44444444-4444-4444-8444-444444444444'
MARKER = f'[agent-bridge:{MID}]'


class SidecarTests(unittest.TestCase):
    def test_only_native_delivery_confirms_and_thinking_is_private(self):
        envelope = ('Antigravity notice\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-24T13:41:03Z '
                    f'sender=system priority=MESSAGE_PRIORITY_HIGH content={MARKER}\nhello\n</SYSTEM_MESSAGE>')
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, 'home', return_value=Path(tmp)):
            logs = Path(tmp) / '.gemini/antigravity/brain' / CHAT / '.system_generated/logs'
            logs.mkdir(parents=True)
            path = logs / 'transcript.jsonl'
            rows = [
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': envelope, 'thinking': 'private',
                 'model': 'actual-model', 'input_tokens': 12, 'cache_read_tokens': 30},
                {'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': 'tool mentions ' + MARKER},
                {'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': envelope.replace('sender=system', 'sender=other')},
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\nquoted ' + MARKER + '</USER_REQUEST>'},
            ]

            def write():
                path.write_text(''.join(json.dumps(dict(row, step_index=i)) + '\n' for i, row in enumerate(rows)))

            write()
            desktop = object.__new__(ag_sidecar.Desktop)
            self.assertEqual(bridge.ag_messages(desktop.read(CHAT, marker=MARKER)), [])
            rows.append({'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': envelope})
            write()
            self.assertEqual(bridge.ag_messages(desktop.read(CHAT, marker=MARKER)),
                             [{'role': 'bridge', 'text': MARKER + '\nhello', 'step': 4}])
            snapshot = desktop.read(CHAT, last=1)
            self.assertEqual(bridge.model_evidence(snapshot)['responseModel'], 'actual-model')
            self.assertEqual(bridge.context_usage(snapshot)['promptTokens'], 42)
            self.assertNotIn('private', json.dumps(snapshot))

    def test_worker_only_sends_registered_pending_body_to_existing_recipient(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bridge, 'STATE', Path(tmp)), \
                patch.object(bridge, 'config', return_value={}) as cfg, patch.object(ag_sidecar, 'call_agentapi') as api:
            receipt = {'id': MID, 'status': 'dispatching', 'to': 'antigravity', 'chat': CHAT,
                       'digest': bridge.delivery_digest('antigravity', CHAT, 'hello', None)}
            path = Path(tmp) / (MID + '.json')
            bridge.save(path, receipt)
            req = {'op': 'send', 'id': MID, 'chat': CHAT, 'text': MARKER + '\nhello'}
            ag_sidecar.handle_request(req)
            api.assert_called_once_with(['send-message', CHAT, req['text']])
            with self.assertRaises(ValueError):
                ag_sidecar.handle_request(dict(req, text=MARKER + '\nmodified'))
            cfg.return_value = {'blocked_antigravity_chats': [CHAT]}
            with self.assertRaises(ValueError):
                ag_sidecar.handle_request(req)
            cfg.return_value = {}
            bridge.save(path, dict(receipt, status='unknown'))
            with self.assertRaises(ValueError):
                ag_sidecar.handle_request(req)
            self.assertEqual(api.call_count, 1)

    def test_worker_verifies_three_way_claude_sender_digest(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bridge, 'STATE', Path(tmp)), \
                patch.object(bridge, 'config', return_value={}), patch.object(ag_sidecar, 'call_agentapi') as api:
            receipt = {'id': MID2, 'status': 'dispatching', 'to': 'antigravity', 'chat': CHAT,
                       'replyTo': {'side': 'claude', 'chat': CLAUDE},
                       'digest': bridge.delivery_digest('antigravity', CHAT, 'from claude', CLAUDE, 'claude')}
            bridge.save(Path(tmp) / (MID2 + '.json'), receipt)
            text = f'[agent-bridge:{MID2}] [reply-to:claude:{CLAUDE}]\nfrom claude'
            ag_sidecar.handle_request({'op': 'send', 'id': MID2, 'chat': CHAT, 'text': text})
            api.assert_called_once_with(['send-message', CHAT, text])


if __name__ == '__main__':
    unittest.main()
