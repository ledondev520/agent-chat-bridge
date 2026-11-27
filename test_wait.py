"""Unit tests for wait_reply / --wait shell-wakeup mode across Codex, Claude Code, and Antigravity."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import bridge

CODEX_A = '11111111-1111-4111-8111-111111111111'
CODEX_B = '22222222-2222-4222-8222-222222222222'
AG = '33333333-3333-4333-8333-333333333333'
CLAUDE = '44444444-4444-4444-8444-444444444444'
MID = '55555555-5555-4555-8555-555555555555'
MID2 = '66666666-6666-4666-8666-666666666666'


def _append(path, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')


class WaitReplyTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.home = Path(self.dir.name)
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.object(bridge, 'STATE', self.home / 'receipts'))
        self.codex_path = self.home / f'.codex/sessions/2026/rollout-{CODEX_A}.jsonl'
        self.codex_b_path = self.home / f'.codex/sessions/2026/rollout-{CODEX_B}.jsonl'
        _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': 'init'}]}})
        _append(self.codex_b_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': 'init'}]}})
        self.c = {'codex': CODEX_A, 'codex_cli': __file__}

    def test_codex_wait_uses_turn_id_ignores_commentary_followup_user_and_quoted_marker(self):
        # Works with codex-only config (no antigravity sidecar or --from-chat needed).
        r = bridge.send(self.c, 'codex', 'review please', MID, command=lambda *a, **k: 'queued')
        self.assertEqual(r['status'], 'queued')

        def simulate_codex():
            time.sleep(0.02)
            # Quoted old marker mid-sentence in a normal prompt + unrelated malformed/giant line must not anchor or fail.
            _append(self.codex_path, {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'turn-old'}})
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'FYI see [agent-bridge:{MID}]'}]}})
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer', 'content': [{'text': 'WRONG-QUOTED-REPLY'}]}})
            _append(self.codex_path, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'turn-old', 'last_agent_message': 'WRONG-QUOTED-REPLY'}})
            with self.codex_path.open('ab') as f:
                f.write(b'{corrupt unrelated history line\n')
            time.sleep(0.02)
            # Real turn starts with turn-1, emits commentary + mid-turn user follow-up + unrelated turn_id complete.
            _append(self.codex_path, {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'turn-1'}})
            _append(self.codex_path, {'type': 'turn_context', 'payload': {'turn_id': 'turn-1'}})
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{MID}]\nreview please'}]}})
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'commentary', 'content': [{'text': 'progress commentary...'}]}})
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': 'mid-turn follow-up detail'}]}})
            _append(self.codex_path, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'turn-other', 'last_agent_message': 'OTHER-TURN'}})
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'custom_tool_call_output', 'output': 'y' * 80000}})
            time.sleep(0.04)
            # Real turn-1 finishes; task_complete.last_agent_message is preferred and never persisted to receipt.
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer', 'content': [{'text': 'FINAL-SECRET-VERDICT: LGTM'}]}})
            _append(self.codex_path, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'turn-1', 'last_agent_message': 'FINAL-SECRET-VERDICT: LGTM'}})

        t = threading.Thread(target=simulate_codex)
        t.start()
        out = bridge.wait_reply(self.c, MID, timeout=3.0, poll_interval=0.01)
        t.join()

        self.assertEqual(out['waitStatus'], 'replied')
        self.assertEqual(out['status'], 'confirmed')
        self.assertEqual(out['reply'], 'FINAL-SECRET-VERDICT: LGTM')
        saved_text = (bridge.STATE / f'{MID}.json').read_text()
        self.assertNotIn('FINAL-SECRET-VERDICT', saved_text)
        self.assertEqual(json.loads(saved_text)['status'], 'confirmed')

    def test_codex_wait_skips_inflight_transfer_and_discards_reverted_peer_skip_reply(self):
        # Peer B receives a copy during an in-flight offer, skips it, and ownership reverts to A.
        bridge.save(bridge.STATE / f'{MID}.json', {
            'id': MID, 'to': 'codex', 'chat': CODEX_A, 'reviewOwner': CODEX_B,
            'reviewOffer': {'to': CODEX_B, 'sourceItem': 'i1'},
            'routing': 'review_pool', 'status': 'queued', 'digest': 'd',
        })
        _append(self.codex_b_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{MID}]\nreview'}]}})
        _append(self.codex_b_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer', 'content': [{'text': 'SKIPPED-DUPLICATE'}]}})
        _append(self.codex_b_path, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'SKIPPED-DUPLICATE'}})

        def revert_to_source_and_reply():
            time.sleep(0.04)
            r = json.loads((bridge.STATE / f'{MID}.json').read_text())
            r['reviewOwner'] = CODEX_A
            r['reviewOffer']['sourceRemoved'] = False
            bridge.save(bridge.STATE / f'{MID}.json', r)
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{MID}]\nreview'}]}})
            _append(self.codex_path, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'REAL-SOURCE-REVIEW'}})

        t = threading.Thread(target=revert_to_source_and_reply)
        t.start()
        out = bridge.wait_reply(self.c, MID, timeout=2.0, poll_interval=0.01)
        t.join()

        self.assertEqual(out['waitStatus'], 'replied')
        self.assertEqual(out['reviewOwner'], CODEX_A)
        self.assertEqual(out['confirmedChat'], CODEX_A)
        self.assertEqual(out['reply'], 'REAL-SOURCE-REVIEW')

    def test_codex_wait_finds_split_historical_segment_and_handles_file_replacement(self):
        # 1. Split rollout: current active segment is _new.jsonl, completed turn lives in older segment.
        codex_dir = self.home / '.codex'
        new_seg = self.home / f'.codex/sessions/2026/rollout-{CODEX_A}_new.jsonl'
        _append(new_seg, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': 'new segment'}]}})
        with contextlib.closing(sqlite3.connect(codex_dir / 'state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE threads(id, rollout_path, archived)')
            db.execute('INSERT INTO threads VALUES(?,?,0)', (CODEX_A, str(new_seg)))
        _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{MID}]\nold seg'}]}})
        _append(self.codex_path, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'FROM-OLD-SEGMENT'}})
        bridge.save(bridge.STATE / f'{MID}.json', {'id': MID, 'to': 'codex', 'chat': CODEX_A, 'status': 'queued', 'digest': 'd'})
        out = bridge.wait_reply(self.c, MID, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out['waitStatus'], 'replied')
        self.assertEqual(out['reply'], 'FROM-OLD-SEGMENT')

        # 2. Same-path file replacement (new inode, larger size than old offset) resets scan cursor cleanly.
        bridge.save(bridge.STATE / f'{MID2}.json', {'id': MID2, 'to': 'codex', 'chat': CODEX_B, 'status': 'queued', 'digest': 'd'})

        def replace_file():
            time.sleep(0.03)
            tmp = self.codex_b_path.with_suffix('.tmp')
            _append(tmp, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{MID2}]\nreplaced'}]}})
            _append(tmp, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'AFTER-REPLACE'}})
            os.replace(tmp, self.codex_b_path)

        t = threading.Thread(target=replace_file)
        t.start()
        out2 = bridge.wait_reply(self.c, MID2, timeout=2.0, poll_interval=0.01)
        t.join()
        self.assertEqual(out2['waitStatus'], 'replied')
        self.assertEqual(out2['reply'], 'AFTER-REPLACE')

    def test_codex_wait_timeout_returns_structured_status(self):
        bridge.send(self.c, 'codex', 'slow task', MID, command=lambda *a, **k: 'queued')
        out = bridge.wait_reply(self.c, MID, timeout=0.05, poll_interval=0.01)
        self.assertEqual(out['waitStatus'], 'timeout')
        self.assertEqual(out['id'], MID)
        self.assertNotIn('reply', out)

    def test_claude_wait_checks_persisted_exit_code_and_does_not_block_finished_id_when_session_busy(self):
        project = self.home / 'proj'
        project.mkdir()
        transcript = self.home / '.claude/projects/-tmp-proj' / f'{CLAUDE}.jsonl'
        _append(transcript, {'type': 'user', 'cwd': str(project), 'message': {'role': 'user', 'content': f'[agent-bridge:{MID}]\ncheck'}})
        _append(transcript, {'type': 'assistant', 'cwd': str(project), 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'starting work...'}]}})
        bridge.save(bridge.STATE / f'{MID}.json', {'id': MID, 'to': 'claude', 'chat': CLAUDE, 'status': 'dispatched', 'digest': 'd'})

        # Non-zero exit code must report failed, NOT treat pre-crash text as replied.
        bridge.save(bridge.STATE / f'claude-run-{MID}.json', {'exitCode': 1})
        out_fail = bridge.wait_reply(self.c, MID, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_fail['waitStatus'], 'failed')
        self.assertNotIn('reply', out_fail)

        # Zero exit code returns final reply EVEN IF a newer turn currently holds the Claude session lock!
        _append(transcript, {'type': 'assistant', 'cwd': str(project), 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'final claude answer'}]}})
        bridge.save(bridge.STATE / f'claude-run-{MID}.json', {'exitCode': 0})
        with patch.object(bridge, 'claude_busy', return_value=True):
            out_ok = bridge.wait_reply(self.c, MID, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_ok['waitStatus'], 'replied')
        self.assertEqual(out_ok['reply'], 'final claude answer')
        self.assertEqual(out_ok['status'], 'confirmed')

    def test_antigravity_wait_returns_superseded_when_another_input_arrives_before_reply(self):
        ag_log = self.home / '.gemini/antigravity/brain' / AG / '.system_generated/logs/transcript.jsonl'
        env_a = ('Notice\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-27T06:00:00Z '
                 f'sender=system priority=MESSAGE_PRIORITY_HIGH content=[agent-bridge:{MID}]\nping A\n</SYSTEM_MESSAGE>')
        env_b = ('Notice\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-27T06:00:01Z '
                 f'sender=system priority=MESSAGE_PRIORITY_HIGH content=[agent-bridge:{MID2}]\nping B\n</SYSTEM_MESSAGE>')
        _append(ag_log, {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': env_a})
        _append(ag_log, {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': 'working...', 'tool_calls': [{'name': 'read'}]})
        # B arrives before A emits a final reply -> attribution is ambiguous; must NOT return B's answer to A!
        _append(ag_log, {'step_index': 2, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': env_b})
        _append(ag_log, {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': 'Answer to B'})
        bridge.save(bridge.STATE / f'{MID}.json', {
            'id': MID, 'to': 'antigravity', 'chat': AG, 'status': 'accepted',
            'transport': 'sidecar/agentapi', 'digest': 'd',
        })
        out_a = bridge.wait_reply(self.c, MID, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_a['waitStatus'], 'superseded')
        self.assertNotIn('reply', out_a)

        # Meanwhile B itself had no intervening input before step 3, so B receives its own reply cleanly.
        bridge.save(bridge.STATE / f'{MID2}.json', {
            'id': MID2, 'to': 'antigravity', 'chat': AG, 'status': 'accepted',
            'transport': 'sidecar/agentapi', 'digest': 'd',
        })
        out_b = bridge.wait_reply(self.c, MID2, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_b['waitStatus'], 'replied')
        self.assertEqual(out_b['reply'], 'Answer to B')

    def test_cli_validates_timeout_before_send_and_emits_waiting_id_on_stderr(self):
        for bad in ('0', '-5', 'nan', 'inf'):
            with self.subTest(bad=bad), \
                    patch.object(bridge, 'config', return_value=self.c), \
                    patch.object(bridge, 'send', side_effect=AssertionError('must validate before send')), \
                    patch('sys.argv', ['bridge.py', 'send', '--to', 'codex', '--message', 'hi', '--wait', '--wait-timeout', bad]):
                with self.assertRaises(ValueError):
                    bridge.main()

        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        with patch.object(bridge, 'config', return_value=self.c), \
                patch.object(bridge, 'send', return_value={'id': MID, 'to': 'codex', 'chat': CODEX_A, 'status': 'queued'}), \
                patch.object(bridge, 'wait_reply', return_value={'id': MID, 'waitStatus': 'replied', 'reply': 'ok'}) as waiter, \
                patch('sys.argv', ['bridge.py', 'send', '--to', 'codex', '--message', 'hi', '--id', MID, '--wait', '--wait-timeout', '30']), \
                contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            bridge.main()
        waiter.assert_called_once_with(self.c, MID, timeout=30.0)
        self.assertEqual(json.loads(stderr_buf.getvalue())['waiting'], MID)
        self.assertEqual(json.loads(stdout_buf.getvalue())['reply'], 'ok')


if __name__ == '__main__':
    unittest.main()
