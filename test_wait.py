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

    def test_codex_wait_unblocks_claimed_recovery_review_without_source_removed(self):
        # Case 1: add_copy crashed, source A kept reviewOwner and ran review-start (no sourceRemoved).
        bridge.save(bridge.STATE / f'{MID}.json', {
            'id': MID, 'to': 'codex', 'chat': CODEX_A, 'reviewOwner': CODEX_A,
            'reviewOffer': {'to': CODEX_B, 'sourceItem': 'i1'},
            'reviewStarted': 1.0, 'routing': 'review_pool', 'status': 'queued', 'digest': 'd',
        })
        _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{MID}]\nreview'}]}})
        _append(self.codex_path, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'CLAIMED-BY-A'}})
        out_a = bridge.wait_reply(self.c, MID, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_a['waitStatus'], 'replied')
        self.assertEqual(out_a['reply'], 'CLAIMED-BY-A')

        # Case 2: remove_original crashed after owner swap to B, B claimed review-start (cleanup unconfirmed, no sourceRemoved).
        bridge.save(bridge.STATE / f'{MID2}.json', {
            'id': MID2, 'to': 'codex', 'chat': CODEX_A, 'reviewOwner': CODEX_B,
            'reviewOffer': {'to': CODEX_B, 'sourceItem': 'i2', 'cleanup': 'unconfirmed'},
            'reviewStarted': 1.0, 'routing': 'review_pool', 'status': 'queued', 'digest': 'd',
        })
        _append(self.codex_b_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{MID2}]\nreview'}]}})
        _append(self.codex_b_path, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'CLAIMED-BY-B'}})
        out_b = bridge.wait_reply(self.c, MID2, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_b['waitStatus'], 'replied')
        self.assertEqual(out_b['reply'], 'CLAIMED-BY-B')

    def test_codex_wait_correlates_turn_across_split_segments_skips_oversize_and_caches_glob(self):
        codex_dir = self.home / '.codex'
        new_seg = self.home / f'.codex/sessions/2026/rollout-{CODEX_A}_new.jsonl'
        # Marker + task_started live in older segment; task_complete with same turn_id lives in rotated active segment!
        _append(self.codex_path, {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'turn-split'}})
        _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{MID}]\nsplit turn'}]}})
        _append(new_seg, {'type': 'turn_context', 'payload': {'turn_id': 'turn-split'}})
        _append(new_seg, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'turn-split', 'last_agent_message': 'CROSS-SEGMENT-OK'}})
        with contextlib.closing(sqlite3.connect(codex_dir / 'state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE threads(id, rollout_path, archived)')
            db.execute('INSERT INTO threads VALUES(?,?,0)', (CODEX_A, str(new_seg)))
        bridge.save(bridge.STATE / f'{MID}.json', {'id': MID, 'to': 'codex', 'chat': CODEX_A, 'status': 'queued', 'digest': 'd'})
        out = bridge.wait_reply(self.c, MID, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out['waitStatus'], 'replied')
        self.assertEqual(out['reply'], 'CROSS-SEGMENT-OK')

        # Bounded chunk reader skips lines > MAX_RESPONSE and assembles split writes; steady-state polls don't re-glob.
        bridge.save(bridge.STATE / f'{MID2}.json', {'id': MID2, 'to': 'codex', 'chat': CODEX_A, 'status': 'queued', 'digest': 'd'})
        part1 = json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{MID2}]\nhi'}]}}).encode()
        half = len(part1) // 2

        def stream_chunks():
            time.sleep(0.02)
            with new_seg.open('ab') as f:
                f.write(b'{"type":"noise","big":"' + b'x' * 3000 + b'"}\n')
                f.write(part1[:half])
            time.sleep(0.03)
            with new_seg.open('ab') as f:
                f.write(part1[half:] + b'\n')
                f.write((json.dumps({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'CHUNKED-OK'}}) + '\n').encode())

        t = threading.Thread(target=stream_chunks)
        t.start()
        with patch.object(bridge, 'MAX_RESPONSE', 1024), \
                patch.object(bridge, '_codex_transcript_paths', wraps=bridge._codex_transcript_paths) as enum_paths:
            out2 = bridge.wait_reply(self.c, MID2, timeout=2.0, poll_interval=0.01)
        t.join()
        self.assertEqual(out2['waitStatus'], 'replied')
        self.assertEqual(out2['reply'], 'CHUNKED-OK')
        self.assertEqual(enum_paths.call_count, 1)

        # Same-path file replacement (new inode, larger size than old offset) resets scan cursor cleanly.
        mid3 = '77777777-7777-4777-8777-777777777777'
        bridge.save(bridge.STATE / f'{mid3}.json', {'id': mid3, 'to': 'codex', 'chat': CODEX_B, 'status': 'queued', 'digest': 'd'})

        def replace_file():
            time.sleep(0.03)
            tmp = self.codex_b_path.with_suffix('.tmp')
            _append(tmp, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{mid3}]\nreplaced'}]}})
            _append(tmp, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'AFTER-REPLACE'}})
            os.replace(tmp, self.codex_b_path)

        t = threading.Thread(target=replace_file)
        t.start()
        out3 = bridge.wait_reply(self.c, mid3, timeout=2.0, poll_interval=0.01)
        t.join()
        self.assertEqual(out3['waitStatus'], 'replied')
        self.assertEqual(out3['reply'], 'AFTER-REPLACE')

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

        # Tracked Claude receipt missing run-state file after unlock (e.g., SIGKILL / write failure) must also report failed.
        (bridge.STATE / f'claude-run-{MID}.json').unlink()
        bridge.save(bridge.STATE / f'{MID}.json', {
            'id': MID, 'to': 'claude', 'chat': CLAUDE, 'status': 'dispatched', 'runStateTracked': True, 'digest': 'd',
        })
        with patch.object(bridge, 'claude_busy', return_value=False):
            out_killed = bridge.wait_reply(self.c, MID, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_killed['waitStatus'], 'failed')
        self.assertNotIn('reply', out_killed)

        # Zero exit code returns final reply EVEN IF a newer turn currently holds the Claude session lock!
        _append(transcript, {'type': 'assistant', 'cwd': str(project), 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'final claude answer'}]}})
        bridge.save(bridge.STATE / f'claude-run-{MID}.json', {'exitCode': 0})
        with patch.object(bridge, 'claude_busy', return_value=True):
            out_ok = bridge.wait_reply(self.c, MID, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_ok['waitStatus'], 'replied')
        self.assertEqual(out_ok['reply'], 'final claude answer')
        self.assertEqual(out_ok['status'], 'confirmed')

        # TOCTOU regression: status file appears right as lock unlocks -> re-check succeeds instead of false failed!
        (bridge.STATE / f'claude-run-{MID}.json').unlink()
        def write_status_during_unlock(_):
            bridge.save(bridge.STATE / f'claude-run-{MID}.json', {'exitCode': 0})
            return False
        with patch.object(bridge, 'claude_busy', side_effect=write_status_during_unlock):
            out_race = bridge.wait_reply(self.c, MID, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_race['waitStatus'], 'replied')
        self.assertEqual(out_race['reply'], 'final claude answer')

        # Deadline mid-scan regression: progress in chunk 1, final reply in chunk 2 -> expiring between chunks returns timeout, NOT progress!
        transcript2 = self.home / '.claude/projects/-tmp-proj' / f'{CLAUDE}.jsonl'
        transcript2.write_text('')
        _append(transcript2, {'type': 'user', 'cwd': str(project), 'message': {'role': 'user', 'content': f'[agent-bridge:{MID2}]\ncheck'}})
        _append(transcript2, {'type': 'assistant', 'cwd': str(project), 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'progress-only'}]}})
        _append(transcript2, {'type': 'tool_result', 'cwd': str(project), 'content': 'p' * 70000})
        _append(transcript2, {'type': 'assistant', 'cwd': str(project), 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'real-final-answer'}]}})
        bridge.save(bridge.STATE / f'{MID2}.json', {'id': MID2, 'to': 'claude', 'chat': CLAUDE, 'status': 'dispatched', 'runStateTracked': True, 'digest': 'd'})
        bridge.save(bridge.STATE / f'claude-run-{MID2}.json', {'exitCode': 0})
        # First chunk check passes (t=100), second chunk check expires (t=200 >= deadline=101).
        times = iter([100.0, 100.0, 200.0, 200.0, 200.0])
        with patch.object(bridge.time, 'monotonic', side_effect=lambda: next(times, 200.0)):
            out_mid = bridge.wait_reply(self.c, MID2, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_mid['waitStatus'], 'timeout')
        self.assertNotIn('reply', out_mid)
        # Resuming with same ID without hitting deadline reads the real final answer.
        out_resumed = bridge.wait_reply(self.c, MID2, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_resumed['waitStatus'], 'replied')
        self.assertEqual(out_resumed['reply'], 'real-final-answer')

    def test_antigravity_wait_marks_both_overlapping_requests_superseded_but_allows_sequential_turns(self):
        ag_log = self.home / '.gemini/antigravity/brain' / AG / '.system_generated/logs/transcript.jsonl'
        mid3 = '88888888-8888-4888-8888-888888888888'
        env_a = ('Notice\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-27T06:00:00Z '
                 f'sender=system priority=MESSAGE_PRIORITY_HIGH content=[agent-bridge:{MID}]\nping A\n</SYSTEM_MESSAGE>')
        env_b = ('Notice\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-27T06:00:01Z '
                 f'sender=system priority=MESSAGE_PRIORITY_HIGH content=[agent-bridge:{MID2}]\nping B\n</SYSTEM_MESSAGE>')
        env_c = ('Notice\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-27T06:00:05Z '
                 f'sender=system priority=MESSAGE_PRIORITY_HIGH content=[agent-bridge:{mid3}]\nping C\n</SYSTEM_MESSAGE>')
        _append(ag_log, {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': env_a})
        _append(ag_log, {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': 'working...', 'tool_calls': [{'name': 'read'}]})
        # B arrives while A is still open -> BOTH A and B have ambiguous ownership of step 3!
        _append(ag_log, {'step_index': 2, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': env_b})
        _append(ag_log, {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': 'Blended or A answer'})
        # After step 3 closes the open turn, sequential request C arrives cleanly and gets its own answer.
        _append(ag_log, {'step_index': 4, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': env_c})
        _append(ag_log, {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': 'Clean answer to C'})

        for mid_item in (MID, MID2, mid3):
            bridge.save(bridge.STATE / f'{mid_item}.json', {
                'id': mid_item, 'to': 'antigravity', 'chat': AG, 'status': 'accepted',
                'transport': 'sidecar/agentapi', 'digest': 'd',
            })
        out_a = bridge.wait_reply(self.c, MID, timeout=1.0, poll_interval=0.01)
        out_b = bridge.wait_reply(self.c, MID2, timeout=1.0, poll_interval=0.01)
        out_c = bridge.wait_reply(self.c, mid3, timeout=1.0, poll_interval=0.01)
        self.assertEqual(out_a['waitStatus'], 'superseded')
        self.assertNotIn('reply', out_a)
        self.assertEqual(out_b['waitStatus'], 'superseded')
        self.assertNotIn('reply', out_b)
        self.assertEqual(out_c['waitStatus'], 'replied')
        self.assertEqual(out_c['reply'], 'Clean answer to C')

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
