"""Local synthetic queue and native handoff outcomes, including crash and competing claims."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

import bridge
import review_queue

A = '11111111-1111-4111-8111-111111111111'
B = '22222222-2222-4222-8222-222222222222'
AG = '33333333-3333-4333-8333-333333333333'
MID = '44444444-4444-4444-8444-444444444444'


class Reviews(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.home = Path(self.dir.name)
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        root = self.home / '.codex'; root.mkdir()
        self.enterContext(patch.object(bridge, 'STATE', self.home / 'receipts'))
        self.c = {'codex': A, 'antigravity': AG, 'codex_review_chats': [A, B], 'codex_cli': __file__}
        with closing(sqlite3.connect(root / 'queue_1.sqlite')) as db, db:
            db.execute('CREATE TABLE queued_items(id,thread_id,payload_json,queue_order)')
        with closing(sqlite3.connect(root / 'state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE threads(id,rollout_path,archived)')
            folder = root / 'sessions'; folder.mkdir()
            for chat in [A, B]:
                p = folder / ('rollout-' + chat + '_new.jsonl')
                db.execute('INSERT INTO threads VALUES(?,?,0)', (chat, str(p)))
                p.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': 'fixture'}]}}) + '\n')
                self.event(chat, 'task_complete')

    def event(self, chat, kind):
        p = next((self.home / '.codex/sessions').glob('*' + chat + '*.jsonl'))
        with p.open('a') as f:
            f.write(json.dumps({'type': 'event_msg', 'payload': {'type': kind}}) + '\n')

    def enqueue(self, chat, text, item):
        with closing(sqlite3.connect(self.home / '.codex/queue_1.sqlite')) as db, db:
            db.execute('insert into queued_items values(?,?,?,1)', (item, chat, json.dumps({'UserInput': {'content': [{'type': 'text', 'text': text}]}})))

    def submit(self, **kwargs):
        return bridge.send(self.c, 'codex', 'Please review commit ' + ('a' * 40), MID, from_chat=AG,
                           command=lambda args, **k: self.enqueue(args[3], args[5], 'original') or 'queued', **kwargs)

    def receipt(self):
        return json.loads((bridge.STATE / (MID + '.json')).read_text())

    def pull(self):
        return bridge.review_action(self.c, 'review-pull', None, B)

    def start(self, chat):
        return bridge.review_action(self.c, 'review-start', MID, chat)

    def fixture(self):
        self.assertEqual(self.submit()['chat'], A)
        self.event(A, 'task_started')

    def test_reads_load_from_current_segment_and_balances_real_work(self):
        self.event(A, 'task_started')
        self.assertEqual(bridge.next_review_chat([A, B]), B)
        self.enqueue(B, 'user question', 'normal')
        self.assertEqual(bridge.next_review_chat([A, B]), A)
        self.enqueue(A, 'another question', 'normal2')
        self.assertEqual(bridge.next_review_chat([A, B]), B)
        with patch.object(review_queue, 'read_db', side_effect=sqlite3.OperationalError):
            self.assertTrue(all(s['queued'] is None and s['active'] is None for s in review_queue.snapshot([A, B]).values()))

    def test_success_drains_one_entry_and_only_destination_can_start(self):
        self.fixture()
        with patch.object(review_queue, 'add_copy') as add, patch.object(review_queue, 'remove_original', return_value=True) as remove:
            self.assertEqual(self.pull()['action'], 'pulled')
            self.assertEqual(self.pull()['action'], 'no_work')
            add.assert_called_once(); remove.assert_called_once_with(__file__, A, 'original')
        self.assertEqual(self.start(A)['action'], 'skip')
        self.assertEqual(self.start(B)['action'], 'start')
        self.assertEqual(self.start(B)['action'], 'already_started')
        self.assertEqual(bridge.review_action(self.c, 'review-finish', MID, B)['action'], 'finished')
        self.assertEqual(bridge.review_action(self.c, 'review-finish', MID, B)['action'], 'skip')
        self.assertEqual(self.submit()['reviewOwner'], B)
        with patch.object(bridge, 'codex_messages', return_value=[{'role': 'user', 'text': '[agent-bridge:' + MID + ']'}]) as read:
            self.assertEqual(bridge.check_receipt(self.c, MID)['confirmedChat'], B)
            read.assert_called_once_with(B, marker='[agent-bridge:' + MID + ']')

    def test_real_segment_and_archive_receipt_reads(self):
        folder = self.home / '.codex/sessions'
        current = next(folder.glob('*' + A + '_*.jsonl'))
        marker = '[agent-bridge:' + MID + ']'
        old = folder / ('old-' + A + '.jsonl')
        old.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                            'content': [{'text': marker + ' old queued message'}]}}) + '\n')
        self.assertEqual(bridge.codex_messages(A, last=1)[0]['text'], 'fixture')
        self.assertIn(marker, bridge.codex_messages(A, marker=marker)[0]['text'])
        current.write_text(current.read_text() + json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                            'content': [{'text': marker + ' in current segment'}]}}) + '\n')
        self.assertIn('current segment', bridge.codex_messages(A, marker=marker)[0]['text'])

    def test_native_rpc_handshake_and_argument_contract(self):
        cli = self.home / 'test-native-cli'
        cli.write_text("""#!/usr/bin/env python3
import json,sys
def read(): return json.loads(input())
def reply(id,result): print(json.dumps({'id':id,'result':result}),flush=True)
init=read()
assert init['method']=='initialize' and init['params']['capabilities']['experimentalApi']
reply(init['id'],{})
assert read()['method']=='initialized'
r=read();p=r['params']
assert sys.argv[1:]==['app-server','--listen','stdio://']
if r['method']=='thread/queue/add':
 assert p['input'][0]['text']=='sample'
 reply(r['id'],{'queuedSubmission':{'id':'target-item','clientUserMessageId':p['clientUserMessageId']}})
elif r['method']=='thread/queue/delete':
 reply(r['id'],{'deleted':p['queuedSubmissionId']=='source-item'})
""")
        os.chmod(cli, 0o700)
        review_queue.add_copy(str(cli), B, MID, 'sample')
        self.assertTrue(review_queue.remove_original(str(cli), A, 'source-item'))

    def test_consumed_original_wins(self):
        self.fixture()
        with patch.object(review_queue, 'add_copy'), patch.object(review_queue, 'remove_original', return_value=False):
            self.assertEqual(self.pull()['action'], 'source_dequeued')
        self.assertEqual(self.start(B)['action'], 'skip')
        self.assertEqual(self.start(A)['action'], 'start')

    def test_known_start_pinned_request_and_tampering_cannot_be_moved(self):
        self.fixture()
        self.assertEqual(self.start(A)['action'], 'start')
        self.assertEqual(self.pull()['action'], 'no_work')
        p = bridge.STATE / (MID + '.json'); r = self.receipt(); del r['reviewStarted']; r['routing'] = 'direct'; bridge.save(p, r)
        self.assertEqual(self.pull()['action'], 'no_work')
        r['routing'] = 'review_pool'; r['digest'] = 'bad'; bridge.save(p, r)
        self.assertEqual(self.pull()['action'], 'no_work')

    def test_uncertain_add_keeps_source_runnable(self):
        self.fixture()
        with patch.object(review_queue, 'add_copy', side_effect=TimeoutError), patch.object(review_queue, 'remove_original') as remove:
            with self.assertRaises(TimeoutError):
                self.pull()
            remove.assert_not_called()
        self.assertEqual(self.start(B)['action'], 'skip')
        self.assertEqual(self.start(A)['action'], 'start')

    def test_interruption_after_copy_before_owner_swap_keeps_original(self):
        self.fixture()
        save = bridge.save

        def interrupt(path, r):
            if r.get('reviewOwner') == B:
                raise OSError('interrupted')
            return save(path, r)

        with patch.object(review_queue, 'add_copy'), patch.object(bridge, 'save', side_effect=interrupt), patch.object(review_queue, 'remove_original') as remove:
            with self.assertRaises(OSError):
                self.pull()
            remove.assert_not_called()
        self.assertEqual(self.start(A)['action'], 'start')
        self.assertEqual(self.start(B)['action'], 'skip')

    def test_uncertain_source_removal_has_one_durable_owner(self):
        self.fixture()
        with patch.object(review_queue, 'add_copy'), patch.object(review_queue, 'remove_original', side_effect=[TimeoutError, False]) as remove:
            with self.assertRaises(TimeoutError):
                self.pull()
            self.assertEqual(self.start(A)['action'], 'skip')
            self.assertEqual(self.start(B)['action'], 'start')
            self.assertEqual(remove.call_count, 2)

    def test_finishing_review_fetches_peer_backlog_once(self):
        self.fixture()
        other = '55555555-5555-4555-8555-555555555555'
        bridge.save(bridge.STATE / (other + '.json'), {'id': other, 'reviewOwner': B, 'reviewStarted': 1})
        with patch.object(review_queue, 'add_copy') as add, patch.object(review_queue, 'remove_original', return_value=True):
            self.assertEqual(bridge.review_action(self.c, 'review-finish', other, B)['next']['id'], MID)
            self.assertEqual(bridge.review_action(self.c, 'review-finish', other, B)['action'], 'skip')
            add.assert_called_once()

    def test_three_reviewer_pool_balances_and_pulls_from_busiest_peer(self):
        C = '66666666-6666-4666-8666-666666666666'
        mid_a = '77777777-7777-4777-8777-777777777777'
        mid_b = '88888888-8888-4888-8888-888888888888'
        p = self.home / '.codex/sessions' / ('rollout-' + C + '_new.jsonl')
        with closing(sqlite3.connect(self.home / '.codex/state_5.sqlite')) as db, db:
            db.execute('INSERT INTO threads VALUES(?,?,0)', (C, str(p)))
        p.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': 'fixture'}]}}) + '\n')
        self.event(C, 'task_complete')
        c3 = {**self.c, 'codex_review_chats': [A, B, C]}
        # Round-robin & lowest-load across 3 reviewers.
        self.assertEqual(bridge.next_review_chat([A, B, C]), A)
        bridge.save(bridge.STATE / 'last-review-chat', A)
        self.assertEqual(bridge.next_review_chat([A, B, C]), B)
        bridge.save(bridge.STATE / 'last-review-chat', B)
        self.assertEqual(bridge.next_review_chat([A, B, C]), C)
        # Put A at load 2 (active + 1 queued), B at load 3 (active + 2 queued), C idle -> C pulls from B first.
        self.event(A, 'task_started')
        self.event(B, 'task_started')
        msg_a = 'Please review commit ' + ('a' * 40)
        msg_b = 'Please review commit ' + ('b' * 40)
        bridge.send(c3, 'codex', msg_a, mid_a, from_chat=AG, review=True,
                    command=lambda args, **k: self.enqueue(args[3], args[5], 'item-a') or 'queued')
        bridge.save(bridge.STATE / (mid_a + '.json'), {
            **json.loads((bridge.STATE / (mid_a + '.json')).read_text()),
            'chat': A, 'reviewOwner': A, 'digest': bridge.delivery_digest('codex', A, msg_a, AG),
        })
        with closing(sqlite3.connect(self.home / '.codex/queue_1.sqlite')) as db, db:
            db.execute('DELETE FROM queued_items')
        self.enqueue(A, bridge.review_header(mid_a, AG) + '\n' + msg_a, 'item-a')
        self.enqueue(B, bridge.review_header(mid_b, AG) + '\n' + msg_b, 'item-b1')
        self.enqueue(B, 'extra queued item on B', 'item-b2')
        bridge.save(bridge.STATE / (mid_b + '.json'), {
            'id': mid_b, 'to': 'codex', 'chat': B, 'reviewOwner': B, 'routing': 'review_pool',
            'status': 'queued', 'replyTo': {'side': 'antigravity', 'chat': AG},
            'digest': bridge.delivery_digest('codex', B, msg_b, AG),
        })
        with patch.object(review_queue, 'add_copy') as add, patch.object(review_queue, 'remove_original', return_value=True) as remove:
            pulled = bridge.review_action(c3, 'review-pull', None, C)
            self.assertEqual(pulled['action'], 'pulled')
            self.assertEqual(pulled['from'], B)
            self.assertEqual(pulled['to'], C)
            self.assertEqual(pulled['id'], mid_b)
            add.assert_called_once()
            remove.assert_called_once_with(__file__, B, 'item-b1')

    def test_optional_review_assignment_banner_applies_to_reviewers_and_transfers_cleanly(self):
        banner = '[Review Rule] Static diff review only.'
        self.c['review_assignment'] = banner
        # Direct send to a reviewer carries the banner without becoming transferable.
        self.submit(chat=B)
        [(chat, _, direct_text)] = review_queue.pending([B])
        self.assertEqual(chat, B)
        self.assertIn(banner, direct_text.splitlines())
        self.assertNotIn('reviewOwner', self.receipt())
        # Pooled send stamps reviewHeaderVersion=2 and transfers cleanly while verifying banner digest.
        mid2 = '99999999-9999-4999-8999-999999999999'
        body = 'Please review commit ' + ('c' * 40)
        out = bridge.send(self.c, 'codex', body, mid2, from_chat=AG,
                          command=lambda args, **k: self.enqueue(args[3], args[5], 'pooled-item') or 'queued')
        self.assertEqual(out['reviewHeaderVersion'], 2)
        self.event(A, 'task_started')
        with closing(sqlite3.connect(self.home / '.codex/queue_1.sqlite')) as db, db:
            db.execute('DELETE FROM queued_items WHERE thread_id=?', (B,))
        with patch.object(review_queue, 'add_copy') as add, patch.object(review_queue, 'remove_original', return_value=True):
            pulled = self.pull()
            self.assertEqual(pulled['action'], 'pulled')
            self.assertEqual(pulled['id'], mid2)
            self.assertIn(banner, add.call_args.args[-1].splitlines())
        # Invalid multiline review_assignment fails closed in config().
        with patch.object(bridge, 'ROOT', self.home):
            (self.home / 'config.json').write_text(json.dumps({**self.c, 'review_assignment': 'line1\nline2'}))
            with self.assertRaises(ValueError):
                bridge.config()


if __name__ == '__main__':
    unittest.main()
