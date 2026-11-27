"""Core unit tests for bridge.py sidecar fail-closed transport, idempotency, routing, session names, and credential isolation."""
import contextlib
import copy
import fcntl
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch
import ag_sidecar
import bridge

MID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
CHAT = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
RETIRED_REVIEWS = ['00000000-0000-4000-8000-000000000011',
                   '00000000-0000-4000-8000-000000000012',
                   '00000000-0000-4000-8000-000000000013']
SNAPSHOT = {'trajectory': {'cascadeId': CHAT, 'steps': [
    {'userInput': {'items': [{'text': 'previous'}], 'userConfig': {'plannerConfig': {'planModel': 'KEEP_ME'}}, 'userAgentSpec': {'builtinAgent': 'keep'}}}
], 'generatorMetadata': [{'chatModel': {'responseModel': 'actual-model', 'systemPrompt': 'SECRET', 'thinking': 'PRIVATE'}}]}}


class FakeAG:
    def __init__(self):
        self.snapshot = copy.deepcopy(SNAPSHOT)
        self.calls = 0
        self.last_chat = None
        self.fail = False

    def read(self, chat, **kwargs):
        self.last_chat = chat
        return self.snapshot

    def send(self, chat, text, snapshot):
        self.calls += 1
        self.last_chat = chat
        self.snapshot['trajectory']['steps'].append({'userInput': {'items': [{'text': text}]}})
        if self.fail:
            raise TimeoutError('network reply lost')
        return {}


class SidecarTransportTests(unittest.TestCase):
    def test_missing_sidecar_socket_fails_closed_without_rpc_fallback(self):
        self.assertFalse(hasattr(bridge, 'Antigravity'))
        self.assertFalse(hasattr(bridge, 'local_open'))
        with tempfile.TemporaryDirectory() as tmp, patch.object(ag_sidecar, 'SOCKET', Path(tmp) / 'ag.sock'):
            with self.assertRaisesRegex(RuntimeError, 'Antigravity sidecar is not running'):
                bridge.open_antigravity()

    def test_sidecar_socket_opens_official_desktop_transport(self):
        fake_desktop = object()
        with patch.object(ag_sidecar, 'SOCKET') as sock, patch.object(ag_sidecar, 'Desktop', return_value=fake_desktop):
            sock.is_socket.return_value = True
            self.assertIs(bridge.open_antigravity(), fake_desktop)


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = patch.object(Path, 'home', return_value=Path(self.tmp.name))
        self.home.start()
        self.state = patch.object(bridge, 'STATE', Path(self.tmp.name))
        self.state.start()
        self.c = {'antigravity': CHAT, 'codex': '22222222-3333-4444-5555-666666666666', 'codex_cli': __file__}
        self.ag = FakeAG()

    def tearDown(self):
        self.state.stop()
        self.home.stop()
        self.tmp.cleanup()

    def send(self, message='hello', side='antigravity', command=None):
        return bridge.send(self.c, side, message, MID, ag_factory=lambda: self.ag, command=command)

    def test_missing_config_and_missing_receipt_give_clear_errors(self):
        with patch.object(bridge, 'ROOT', Path(self.tmp.name)):
            with self.assertRaisesRegex(RuntimeError, 'config.example.json'):
                bridge.config()
        with patch.object(bridge, 'STATE', Path(self.tmp.name) / 'fresh-receipts'):
            with self.assertRaisesRegex(RuntimeError, 'Receipt not found'):
                bridge.check_receipt(self.c, MID)

    def test_confirmed_by_separate_history_read(self):
        self.assertEqual(self.send()['status'], 'confirmed')
        self.assertEqual(self.ag.calls, 1)

    def test_duplicate_is_not_dispatched(self):
        self.send()
        self.send()
        self.assertEqual(self.ag.calls, 1)

    def test_same_id_different_message_rejected(self):
        self.send()
        with self.assertRaises(ValueError):
            self.send('different')

    def test_unknown_outcome_not_replayed(self):
        self.ag.fail = True
        self.assertEqual(self.send()['status'], 'unknown')
        self.ag.fail = False
        self.assertEqual(self.send()['status'], 'unknown')
        self.assertEqual(self.ag.calls, 1)

    def test_unknown_reconciles_from_user_history(self):
        self.ag.fail = True
        self.send()
        with patch.object(bridge, 'open_antigravity', return_value=self.ag):
            self.assertEqual(bridge.check_receipt(self.c, MID)['status'], 'confirmed')
        self.assertEqual(self.ag.calls, 1)

    def test_oversize_rejected_before_dispatch(self):
        with self.assertRaises(ValueError):
            self.send('中' * 6000)
        self.assertEqual(self.ag.calls, 0)

    def test_codex_queues_exact_bound_chat_without_model_override(self):
        calls = []
        result = self.send(side='codex', command=lambda args, **kw: calls.append(args) or 'queued')
        self.assertEqual(result['status'], 'queued')
        self.assertEqual(calls[0][1:4], ['queue', '--thread', self.c['codex']])
        self.assertIn('--resume', calls[0])
        self.assertNotIn('--model', calls[0])

    def test_pool_rotates_once_per_new_id_and_keeps_direct_replies_pinned(self):
        first, second = self.c['codex'], '33333333-3333-4444-5555-666666666666'
        self.c.update(codex_review_chats=[second, first], retired_codex_review_chats=RETIRED_REVIEWS)
        calls = []

        def submit(mid, chat=None, body='review'):
            return bridge.send(self.c, 'codex', body, mid, chat=chat, from_chat=CHAT,
                               command=lambda args, **kw: calls.append(args[3]) or 'queued')

        with patch.object(bridge, 'codex_messages', return_value=[{'role': 'user'}]):
            a = submit(MID)
            b = submit('00000000-0000-0000-0000-000000000002', RETIRED_REVIEWS[0])
            self.assertEqual(b['requestedChat'], RETIRED_REVIEWS[0])
            self.assertEqual(b['replyTo']['chat'], CHAT)
            self.assertEqual(submit(MID), a)
            with self.assertRaises(ValueError):
                submit(MID, first)
            with self.assertRaises(ValueError):
                submit(MID, body='changed')
            self.assertNotIn('routing', submit('00000000-0000-0000-0000-000000000003', first))
            self.assertEqual(submit('00000000-0000-0000-0000-000000000004')['chat'], second)
            self.c['codex_review_chats'] = [first]
            self.assertEqual(submit(MID), a)
        self.assertEqual(calls, [second, first, first, second])

    def test_pool_skips_unreadable_endpoint_and_never_replays_uncertain_send(self):
        first, second = self.c['codex'], '33333333-3333-4444-5555-666666666666'
        self.c['codex_review_chats'] = [first, second]

        def lost(args, **kw):
            raise TimeoutError('queue response lost')

        with patch.object(bridge, 'codex_messages', side_effect=[RuntimeError('no transcript'), [{}]]) as read:
            r = self.send(side='codex', command=lost)
            self.assertEqual((r['chat'], r['status']), (second, 'unknown'))
            self.assertEqual(self.send(side='codex', command=lambda *a, **k: self.fail('replayed')), r)
            self.assertEqual(read.call_count, 2)
        with patch.object(bridge, 'codex_messages', return_value=[]), self.assertRaises(RuntimeError):
            bridge.send(self.c, 'codex', 'next', RETIRED_REVIEWS[0])
        self.assertFalse((bridge.STATE / (RETIRED_REVIEWS[0] + '.json')).exists())

    def test_receipt_from_before_pool_install_is_not_redispatched(self):
        r = self.send(side='codex', command=lambda *a, **k: 'queued')
        self.c['codex_review_chats'] = [CHAT, self.c['codex']]
        self.assertEqual(self.send(side='codex', command=lambda *a, **k: self.fail('replayed')), r)
        self.assertFalse((bridge.STATE / 'last-review-chat').exists())

    def test_simultaneous_pool_submissions_get_distinct_destinations(self):
        self.c['codex_review_chats'] = [self.c['codex'], CHAT]
        first_queuing, release_first, second_entering = Event(), Event(), Event()

        def queue_first(*args, **kwargs):
            first_queuing.set()
            self.assertTrue(release_first.wait(2))
            return 'queued'

        def submit_second():
            second_entering.set()
            return bridge.send(self.c, 'codex', 'another review', RETIRED_REVIEWS[0], command=lambda *a, **k: 'queued')

        with patch.object(bridge, 'codex_messages', return_value=[{}]), ThreadPoolExecutor(2) as executor:
            a = executor.submit(self.send, side='codex', command=queue_first)
            self.assertTrue(first_queuing.wait(2))
            b = executor.submit(submit_second)
            self.assertTrue(second_entering.wait(2))
            release_first.set()
            self.assertEqual([a.result()['chat'], b.result()['chat']], self.c['codex_review_chats'])

    def test_pool_rejects_duplicate_retired_malformed_or_missing_default(self):
        first = self.c['codex']
        for pool in [[], [first, first], [first, RETIRED_REVIEWS[0]], [CHAT], [first, None], first]:
            with self.subTest(pool=pool), patch.object(bridge, 'ROOT', bridge.STATE):
                (bridge.ROOT / 'config.json').write_text(json.dumps({**self.c, 'codex_review_chats': pool,
                                                                    'retired_codex_review_chats': RETIRED_REVIEWS}))
                with self.assertRaises(ValueError):
                    bridge.config()

    def test_retired_review_destinations_queue_current_reviewer_once(self):
        self.c['retired_codex_review_chats'] = RETIRED_REVIEWS
        calls = []
        for index, old in enumerate(RETIRED_REVIEWS):
            with self.subTest(old=old):
                mid = f'00000000-0000-0000-0000-{index:012d}'
                kwargs = dict(chat=old, from_chat=CHAT, command=lambda args, **kw: calls.append(args) or 'queued')
                with patch.object(bridge, 'codex_messages', return_value=[{'role': 'user', 'text': 'existing'}]):
                    out = bridge.send(self.c, 'codex', 'CR handoff', mid, **kwargs)
                self.assertEqual(out['chat'], self.c['codex'])
                self.assertEqual(out['requestedChat'], old)
                self.assertEqual(out['replyTo'], {'side': 'antigravity', 'chat': CHAT})
                self.assertEqual(calls[-1][1:4], ['queue', '--thread', self.c['codex']])
                bridge.send(self.c, 'codex', 'CR handoff', mid, **kwargs)
        self.assertEqual(len(calls), len(RETIRED_REVIEWS))

    def test_retired_review_redirect_preserves_other_explicit_authors_and_source(self):
        self.c['retired_codex_review_chats'] = RETIRED_REVIEWS
        author = '11111111-2222-3333-4444-555555555555'
        calls = []
        with patch.object(bridge, 'codex_messages', return_value=[{'role': 'user', 'text': 'existing'}]):
            out = bridge.send(self.c, 'codex', 'review done', MID, chat=author,
                              from_chat=RETIRED_REVIEWS[0], command=lambda args, **kw: calls.append(args) or 'queued')
        self.assertEqual(out['chat'], author)
        self.assertEqual(out['replyTo']['chat'], RETIRED_REVIEWS[0])
        self.assertNotIn('requestedChat', out)
        self.assertEqual(calls[0][3], author)

    def test_retired_codex_review_ids_do_not_redirect_antigravity(self):
        self.c['retired_codex_review_chats'] = RETIRED_REVIEWS
        out = bridge.send(self.c, 'antigravity', 'reply', MID, chat=RETIRED_REVIEWS[0],
                          ag_factory=lambda: self.ag)
        self.assertEqual(out['chat'], RETIRED_REVIEWS[0])
        self.assertEqual(self.ag.last_chat, RETIRED_REVIEWS[0])

    def test_existing_receipt_stays_bound_to_original_chat_after_retirement(self):
        self.c['retired_codex_review_chats'] = RETIRED_REVIEWS
        old = RETIRED_REVIEWS[0]
        marker = f'[agent-bridge:{MID}]'
        bridge.save(Path(self.tmp.name) / (MID + '.json'),
                    {'id': MID, 'to': 'codex', 'chat': old, 'status': 'unknown', 'digest': 'original'})
        with patch.object(bridge, 'codex_messages', return_value=[{'role': 'user', 'text': marker}]) as read:
            out = bridge.check_receipt(self.c, MID)
        read.assert_called_once_with(old, marker=marker)
        self.assertEqual(out['chat'], old)
        self.assertEqual(out['status'], 'confirmed')
        calls = []
        with self.assertRaises(ValueError):
            bridge.send(self.c, 'codex', 'CR handoff', MID, chat=old,
                        command=lambda args, **kw: calls.append(args) or 'queued')
        self.assertEqual(calls, [])

    def test_retired_review_chat_remains_readable_without_redirection(self):
        self.c['retired_codex_review_chats'] = RETIRED_REVIEWS
        self.assertEqual(bridge.resolve_chat(self.c, 'codex', RETIRED_REVIEWS[0]), RETIRED_REVIEWS[0])

    def test_invalid_retired_review_configuration_fails_closed(self):
        for invalid in ['not-a-list', ['bad'], [None]]:
            with self.subTest(invalid=invalid), patch.object(bridge, 'ROOT', Path(self.tmp.name)):
                (Path(self.tmp.name) / 'config.json').write_text(json.dumps({**self.c, 'retired_codex_review_chats': invalid}))
                with self.assertRaises(ValueError):
                    bridge.config()

    def test_blocked_antigravity_chat_refuses_send_in_both_directions(self):
        blocked = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
        self.c['blocked_antigravity_chats'] = [blocked]
        with self.assertRaises(ValueError):
            bridge.send(self.c, 'antigravity', 'wake up', MID, ag_factory=lambda: self.ag, chat=blocked)
        calls = []
        with self.assertRaises(ValueError):
            bridge.send(self.c, 'codex', 'reply', MID, command=lambda args, **kw: calls.append(args) or 'queued', from_chat=blocked)
        self.assertEqual(self.ag.calls, 0)
        self.assertEqual(calls, [])
        self.assertFalse((Path(self.tmp.name) / (MID + '.json')).exists())
        self.assertEqual(bridge.resolve_chat(self.c, 'antigravity', blocked), blocked)

    def test_invalid_blocked_antigravity_configuration_fails_closed(self):
        for invalid in ['not-a-list', ['bad'], [None]]:
            with self.subTest(invalid=invalid), patch.object(bridge, 'ROOT', Path(self.tmp.name)):
                (Path(self.tmp.name) / 'config.json').write_text(json.dumps({**self.c, 'blocked_antigravity_chats': invalid}))
                with self.assertRaises(ValueError):
                    bridge.config()

    def test_no_transcript_false_confirm_from_assistant_quote(self):
        self.ag.send = lambda chat, text, snapshot: self.ag.snapshot['trajectory']['steps'].append({'plannerResponse': {'response': text}})
        self.assertEqual(self.send()['status'], 'accepted')

    def test_receipt_has_no_message_prompts_or_tokens(self):
        self.send('private-message')
        saved = (Path(self.tmp.name) / (MID + '.json')).read_text()
        for s in ['private-message', 'SECRET', 'PRIVATE', 'csrfToken']:
            self.assertNotIn(s, saved)

    def test_concurrent_send_rejected_before_dispatch(self):
        with open(Path(self.tmp.name) / 'send.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(RuntimeError):
                self.send()
        self.assertEqual(self.ag.calls, 0)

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

    def test_model_evidence_excludes_prompt_and_reasoning(self):
        out = bridge.model_evidence(SNAPSHOT)
        self.assertEqual(out['responseModel'], 'actual-model')
        self.assertNotIn('SECRET', json.dumps(out))
        self.assertNotIn('PRIVATE', json.dumps(out))

    def test_context_usage_and_warning_on_bloated_antigravity_chat(self):
        self.assertIsNone(bridge.context_usage(SNAPSHOT))
        small = copy.deepcopy(SNAPSHOT)
        small['trajectory']['generatorMetadata'][0]['chatModel']['usage'] = {'inputTokens': '12000', 'cacheReadTokens': '88000'}
        self.assertEqual(bridge.context_usage(small), {'promptTokens': 100000, 'threshold': bridge.CONTEXT_WARN_TOKENS, 'warning': False})
        self.ag.snapshot = small
        small_receipt = self.send('normal-ctx')
        self.assertNotIn('contextWarning', small_receipt)

        big = copy.deepcopy(SNAPSHOT)
        big['trajectory']['generatorMetadata'][0]['chatModel']['usage'] = {'inputTokens': '5000', 'cacheReadTokens': '310000', 'responseHeader': {'sessionID': 'SECRET'}}
        self.ag.snapshot = big
        big_id = '11111111-1111-4111-8111-111111111111'
        big_receipt = bridge.send(self.c, 'antigravity', 'big-ctx', big_id, ag_factory=lambda: self.ag)
        self.assertEqual(big_receipt['contextWarning']['promptTokens'], 315000)
        self.assertEqual(big_receipt['contextWarning']['threshold'], bridge.CONTEXT_WARN_TOKENS)
        self.assertNotIn('SECRET', json.dumps(big_receipt))

    def test_explicit_chat_routes_reply_to_caller_session(self):
        caller = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'
        sender = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee'
        out = bridge.send(self.c, 'antigravity', 'review done', MID, ag_factory=lambda: self.ag, chat=caller, from_chat=sender)
        self.assertEqual(out['status'], 'confirmed')
        self.assertEqual(out['chat'], caller)
        self.assertEqual(out['replyTo'], {'side': 'codex', 'chat': sender})
        self.assertEqual(self.ag.last_chat, caller)
        delivered = self.ag.snapshot['trajectory']['steps'][-1]['userInput']['items'][0]['text']
        self.assertIn(f'[agent-bridge:{MID}] [reply-to:codex:{sender}]', delivered)
        with patch.object(bridge, 'open_antigravity', return_value=self.ag):
            self.assertEqual(bridge.check_receipt(self.c, MID)['chat'], caller)

    def test_invalid_or_missing_override_chat_fails_closed(self):
        with self.assertRaises(ValueError):
            bridge.send(self.c, 'antigravity', 'hi', MID, ag_factory=lambda: self.ag, chat='not-a-uuid')
        with self.assertRaises(ValueError):
            bridge.send(self.c, 'codex', 'hi', MID, command=lambda *a, **k: 'ok', from_chat='bad')
        other_codex = '11111111-2222-3333-4444-555555555555'
        with patch.object(bridge, 'codex_messages', side_effect=RuntimeError('Expected one local Codex transcript')):
            with self.assertRaises(RuntimeError):
                bridge.send(self.c, 'codex', 'hi', MID, command=lambda *a, **k: 'ok', chat=other_codex)
        self.assertEqual(self.ag.calls, 0)

    def test_resolves_and_attaches_session_names_from_both_local_stores(self):
        home = Path(self.tmp.name)
        (home / '.codex').mkdir()
        (home / '.gemini/antigravity').mkdir(parents=True)
        cx1 = self.c['codex']
        cx2 = '33333333-3333-4333-8333-333333333333'
        with contextlib.closing(sqlite3.connect(home / '.codex/state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE threads(id TEXT, name TEXT)')
            db.execute('INSERT INTO threads VALUES(?, ?)', (cx1, 'Code Review | Reviewer One'))
        (home / '.codex/session_index.jsonl').write_text(
            json.dumps({'id': cx2, 'thread_name': 'Old Name'}, ensure_ascii=False) + '\n'
            + json.dumps({'id': cx2, 'thread_name': 'Code Review | Reviewer Two'}, ensure_ascii=False) + '\n',
            encoding='utf-8',
        )
        with contextlib.closing(sqlite3.connect(home / '.gemini/antigravity/conversation_summaries.db')) as db, db:
            db.execute('CREATE TABLE conversation_summaries(conversation_id TEXT, title TEXT)')
            db.execute('INSERT INTO conversation_summaries VALUES(?, ?)', (CHAT, 'Feature Chat [Sub]'))
        self.assertEqual(bridge.chat_name('codex', cx1), 'Code Review | Reviewer One')
        self.assertEqual(bridge.chat_name('codex', cx2), 'Code Review | Reviewer Two')
        self.assertEqual(bridge.chat_name('antigravity', CHAT), 'Feature Chat Sub')
        out = bridge.send(self.c, 'antigravity', 'review done', MID, ag_factory=lambda: self.ag, chat=CHAT, from_chat=cx1)
        self.assertEqual(out['chatName'], 'Feature Chat Sub')
        self.assertEqual(out['replyTo'], {'side': 'codex', 'chat': cx1, 'chatName': 'Code Review | Reviewer One'})
        delivered = self.ag.snapshot['trajectory']['steps'][-1]['userInput']['items'][0]['text']
        self.assertIn(f'[agent-bridge:{MID}] [reply-to:codex:{cx1}] [from-name:Code Review | Reviewer One]', delivered)
        with patch.object(bridge, 'open_antigravity', return_value=self.ag):
            checked = bridge.check_receipt(self.c, MID)
            self.assertEqual(checked['chatName'], 'Feature Chat Sub')
            self.assertEqual(checked['replyTo']['chatName'], 'Code Review | Reviewer One')


if __name__ == '__main__':
    unittest.main()
