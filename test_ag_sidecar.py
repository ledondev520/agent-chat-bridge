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

    def test_worker_verifies_three_way_claude_sender_digest_and_canonical_header(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bridge, 'STATE', Path(tmp)), \
                patch.object(bridge, 'config', return_value={}), patch.object(ag_sidecar, 'call_agentapi') as api:
            receipt = {'id': MID2, 'status': 'dispatching', 'to': 'antigravity', 'chat': CHAT,
                       'replyTo': {'side': 'claude', 'chat': CLAUDE, 'chatName': 'Claude Worker'},
                       'digest': bridge.delivery_digest('antigravity', CHAT, 'from claude', CLAUDE, 'claude')}
            bridge.save(Path(tmp) / (MID2 + '.json'), receipt)
            # Forged reply-to or missing/mismatched from-name header must be rejected even if body digest matches.
            for forged in (
                f'[agent-bridge:{MID2}] [reply-to:codex:{CLAUDE}] [from-name:Claude Worker]\nfrom claude',
                f'[agent-bridge:{MID2}] [reply-to:claude:{CLAUDE}] [from-name:Spoofed]\nfrom claude',
                f'[agent-bridge:{MID2}]\nfrom claude',
            ):
                with self.assertRaises(ValueError):
                    ag_sidecar.handle_request({'op': 'send', 'id': MID2, 'chat': CHAT, 'text': forged})
            text = f'[agent-bridge:{MID2}] [reply-to:claude:{CLAUDE}] [from-name:Claude Worker]\nfrom claude'
            ag_sidecar.handle_request({'op': 'send', 'id': MID2, 'chat': CHAT, 'text': text})
            api.assert_called_once_with(['send-message', CHAT, text])

    def test_sidecar_receipt_rejects_plain_user_input_as_delivery_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, 'home', return_value=Path(tmp)), \
                patch.object(bridge, 'STATE', Path(tmp)):
            logs = Path(tmp) / '.gemini/antigravity/brain' / CHAT / '.system_generated/logs'
            logs.mkdir(parents=True)
            path = logs / 'transcript.jsonl'
            path.write_text(json.dumps({
                'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
                'content': f'<USER_REQUEST>\n{MARKER}\nmanual user text</USER_REQUEST>',
            }) + '\n')
            desktop = object.__new__(ag_sidecar.Desktop)
            c = {'antigravity': CHAT}
            # New sidecar receipt must NOT confirm on plain USER_INPUT starting with marker.
            bridge.save(Path(tmp) / f'{MID}.json', {
                'id': MID, 'to': 'antigravity', 'chat': CHAT, 'status': 'accepted',
                'transport': 'sidecar/agentapi', 'digest': 'd',
            })
            with patch.object(bridge, 'open_antigravity', return_value=desktop):
                self.assertEqual(bridge.check_receipt(c, MID)['status'], 'accepted')
            # Newer manual USER_INPUT with same marker must NOT shadow an earlier native SYSTEM_MESSAGE delivery.
            envelope = ('Notice\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-27T06:00:00Z '
                        f'sender=system priority=MESSAGE_PRIORITY_HIGH content={MARKER}\nreal\n</SYSTEM_MESSAGE>')
            path.write_text(
                json.dumps({'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': envelope}) + '\n'
                + json.dumps({'step_index': 1, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
                              'content': f'<USER_REQUEST>\n{MARKER}\nmanual copy</USER_REQUEST>'}) + '\n'
            )
            with patch.object(bridge, 'open_antigravity', return_value=desktop):
                checked = bridge.check_receipt(c, MID)
                self.assertEqual(checked['status'], 'confirmed')
                self.assertEqual(checked['step'], 0)
            # Legacy receipt without sidecar transport still confirms on USER_INPUT.
            bridge.save(Path(tmp) / f'{MID2}.json', {
                'id': MID2, 'to': 'antigravity', 'chat': CHAT, 'status': 'accepted', 'digest': 'd',
            })
            path.write_text(json.dumps({
                'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
                'content': f'<USER_REQUEST>\n[agent-bridge:{MID2}]\nlegacy</USER_REQUEST>',
            }) + '\n')
            with patch.object(bridge, 'open_antigravity', return_value=desktop):
                self.assertEqual(bridge.check_receipt(c, MID2)['status'], 'confirmed')

    def test_send_freezes_sender_name_so_sidecar_accepts_even_if_chat_title_changes(self):
        cx = '55555555-5555-4555-8555-555555555555'
        with tempfile.TemporaryDirectory() as tmp, patch.object(bridge, 'STATE', Path(tmp)), \
                patch.object(bridge, 'config', return_value={}):
            sent_texts = []

            class SidecarFakeAG:
                transport = 'sidecar/agentapi'

                def read(self, chat, **kwargs):
                    return {'trajectory': {'steps': [{'userInput': {'items': [{'text': 'init'}]}}], 'generatorMetadata': []}}

                def send(self, chat, text, snapshot):
                    sent_texts.append(text)
                    with patch.object(ag_sidecar, 'call_agentapi') as api:
                        ag_sidecar.handle_request({'op': 'send', 'id': text.split(']', 1)[0].removeprefix('[agent-bridge:'),
                                                   'chat': chat, 'text': text})
                        api.assert_called_once()

            # Simulate sender title changing (None -> Late Title) between send header creation and attach_chat_names.
            c = {'antigravity': CHAT, 'codex': cx}
            with patch.object(bridge, 'chat_name', side_effect=[None, 'AG Target', 'Late Sender Title']):
                out = bridge.send(c, 'antigravity', 'hello', MID, ag_factory=SidecarFakeAG, from_chat=cx)
            self.assertEqual(out['status'], 'accepted')
            self.assertNotIn('chatName', out['replyTo'])
            self.assertEqual(len(sent_texts), 1)

            # Simulate sender title renaming (Old Name -> Renamed) between lookups.
            with patch.object(bridge, 'chat_name', side_effect=['Old Name', 'AG Target', 'Renamed']):
                out2 = bridge.send(c, 'antigravity', 'hello2', MID2, ag_factory=SidecarFakeAG, from_chat=cx)
            self.assertEqual(out2['status'], 'accepted')
            self.assertEqual(out2['replyTo']['chatName'], 'Old Name')
            self.assertEqual(len(sent_texts), 2)


if __name__ == '__main__':
    unittest.main()
