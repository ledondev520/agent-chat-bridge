"""Unit tests for wait_reply / --wait shell-wakeup mode across Codex, Claude Code, and Antigravity."""
import contextlib
import json
from pathlib import Path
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

    def test_codex_wait_ignores_commentary_and_large_tool_outputs_until_task_complete(self):
        # Works with codex-only config (no antigravity sidecar or --from-chat needed).
        r = bridge.send(self.c, 'codex', 'review please', MID, command=lambda *a, **k: 'queued')
        self.assertEqual(r['status'], 'queued')

        def simulate_codex():
            time.sleep(0.03)
            # First write unrelated turn noise > 64 KiB before our marker is dequeued.
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'custom_tool_call_output', 'output': 'x' * 70000}})
            time.sleep(0.03)
            # Now Codex dequeues our bridge message and emits intermediate commentary + huge tool output (> 64 KiB).
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{MID}]\nreview please'}]}})
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [{'text': 'starting checks...'}]}})
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'custom_tool_call_output', 'output': 'y' * 80000}})
            time.sleep(0.05)
            # Final assistant reply + task_complete ends the turn.
            _append(self.codex_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'channel': 'final', 'content': [{'text': 'FINAL-SECRET-VERDICT: LGTM'}]}})
            _append(self.codex_path, {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'FINAL-SECRET-VERDICT: LGTM'}})

        t = threading.Thread(target=simulate_codex)
        t.start()
        out = bridge.wait_reply(self.c, MID, timeout=3.0, poll_interval=0.01)
        t.join()

        self.assertEqual(out['waitStatus'], 'replied')
        self.assertEqual(out['status'], 'confirmed')
        self.assertEqual(out['reply'], 'FINAL-SECRET-VERDICT: LGTM')
        # Reply body must never be persisted into the sanitized receipt file on disk.
        saved_text = (bridge.STATE / f'{MID}.json').read_text()
        self.assertNotIn('FINAL-SECRET-VERDICT', saved_text)
        self.assertEqual(json.loads(saved_text)['status'], 'confirmed')

    def test_codex_wait_returns_aborted_and_follows_review_owner_transfer(self):
        bridge.save(bridge.STATE / f'{MID}.json', {
            'id': MID, 'to': 'codex', 'chat': CODEX_A, 'reviewOwner': CODEX_A,
            'routing': 'review_pool', 'status': 'queued', 'digest': 'd',
        })

        def transfer_and_abort():
            time.sleep(0.03)
            # Peer B pulls the review -> updates reviewOwner in receipt.
            r = json.loads((bridge.STATE / f'{MID}.json').read_text())
            r['reviewOwner'] = CODEX_B
            r['reviewOffer'] = {'to': CODEX_B, 'sourceItem': 'i1', 'sourceRemoved': True}
            bridge.save(bridge.STATE / f'{MID}.json', r)
            _append(self.codex_b_path, {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'text': f'[agent-bridge:{MID}]\nreview'}]}})
            _append(self.codex_b_path, {'type': 'event_msg', 'payload': {'type': 'turn_aborted'}})

        t = threading.Thread(target=transfer_and_abort)
        t.start()
        out = bridge.wait_reply(self.c, MID, timeout=2.0, poll_interval=0.01)
        t.join()

        self.assertEqual(out['waitStatus'], 'aborted')
        self.assertEqual(out['reviewOwner'], CODEX_B)
        self.assertEqual(out['confirmedChat'], CODEX_B)
        self.assertNotIn('reply', out)

    def test_codex_wait_timeout_returns_structured_status(self):
        bridge.send(self.c, 'codex', 'slow task', MID, command=lambda *a, **k: 'queued')
        out = bridge.wait_reply(self.c, MID, timeout=0.05, poll_interval=0.01)
        self.assertEqual(out['waitStatus'], 'timeout')
        self.assertEqual(out['id'], MID)
        self.assertNotIn('reply', out)

    def test_claude_wait_blocks_until_lock_releases_then_returns_final_reply(self):
        project = self.home / 'proj'
        project.mkdir()
        transcript = self.home / '.claude/projects/-tmp-proj' / f'{CLAUDE}.jsonl'
        _append(transcript, {'type': 'user', 'cwd': str(project), 'message': {'role': 'user', 'content': 'init'}})
        bridge.save(bridge.STATE / f'{MID}.json', {'id': MID, 'to': 'claude', 'chat': CLAUDE, 'status': 'dispatched', 'digest': 'd'})

        busy_flag = [True]

        def finish_claude():
            time.sleep(0.03)
            _append(transcript, {'type': 'user', 'cwd': str(project), 'message': {'role': 'user', 'content': f'[agent-bridge:{MID}]\ncheck'}})
            _append(transcript, {'type': 'assistant', 'cwd': str(project), 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'intermediate'}]}})
            time.sleep(0.03)
            _append(transcript, {'type': 'assistant', 'cwd': str(project), 'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': 'final claude answer'}]}})
            busy_flag[0] = False

        t = threading.Thread(target=finish_claude)
        t.start()
        with patch.object(bridge, 'claude_busy', side_effect=lambda _: busy_flag[0]):
            out = bridge.wait_reply(self.c, MID, timeout=2.0, poll_interval=0.01)
        t.join()

        self.assertEqual(out['waitStatus'], 'replied')
        self.assertEqual(out['reply'], 'final claude answer')
        self.assertEqual(out['status'], 'confirmed')

        # Exited without writing any reply wakes up immediately with exited_without_reply.
        bridge.save(bridge.STATE / f'{MID2}.json', {'id': MID2, 'to': 'claude', 'chat': CLAUDE, 'status': 'dispatched', 'digest': 'd'})
        with patch.object(bridge, 'claude_busy', return_value=False):
            out2 = bridge.wait_reply(self.c, MID2, timeout=2.0, poll_interval=0.01)
        self.assertEqual(out2['waitStatus'], 'exited_without_reply')

    def test_antigravity_wait_ignores_tool_calls_and_picks_first_final_reply_after_marker(self):
        ag_log = self.home / '.gemini/antigravity/brain' / AG / '.system_generated/logs/transcript.jsonl'
        envelope = ('Notice\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-11-27T06:00:00Z '
                    f'sender=system priority=MESSAGE_PRIORITY_HIGH content=[agent-bridge:{MID}]\nping\n</SYSTEM_MESSAGE>')
        _append(ag_log, {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'content': envelope})
        _append(ag_log, {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': 'working...', 'tool_calls': [{'name': 'read'}]})
        bridge.save(bridge.STATE / f'{MID}.json', {'id': MID, 'to': 'antigravity', 'chat': AG, 'status': 'accepted', 'digest': 'd'})

        def finish_ag():
            time.sleep(0.03)
            _append(ag_log, {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': 'AG final answer'})
            # Even if a later unrelated turn finishes before poll, wait_reply picks step 2 (first final reply after marker).
            _append(ag_log, {'step_index': 3, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>later</USER_REQUEST>'})
            _append(ag_log, {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'content': 'Later turn answer'})

        t = threading.Thread(target=finish_ag)
        t.start()
        out = bridge.wait_reply(self.c, MID, timeout=2.0, poll_interval=0.01)
        t.join()

        self.assertEqual(out['waitStatus'], 'replied')
        self.assertEqual(out['reply'], 'AG final answer')
        self.assertEqual(out['status'], 'confirmed')

    def test_cli_send_wait_skips_unknown_and_wait_subcommand_resumes(self):
        import io
        buf = io.StringIO()
        with patch.object(bridge, 'config', return_value=self.c), \
                patch.object(bridge, 'send', return_value={'id': MID, 'to': 'codex', 'chat': CODEX_A, 'status': 'unknown'}), \
                patch.object(bridge, 'wait_reply', side_effect=AssertionError('must not wait on unknown')), \
                patch('sys.argv', ['bridge.py', 'send', '--to', 'codex', '--message', 'hi', '--id', MID, '--wait']), \
                contextlib.redirect_stdout(buf):
            bridge.main()
        self.assertEqual(json.loads(buf.getvalue())['waitStatus'], 'skipped')

        buf2 = io.StringIO()
        with patch.object(bridge, 'config', return_value=self.c), \
                patch.object(bridge, 'wait_reply', return_value={'id': MID, 'waitStatus': 'replied', 'reply': 'ok'}) as waiter, \
                patch('sys.argv', ['bridge.py', 'wait', MID, '--timeout', '30']), \
                contextlib.redirect_stdout(buf2):
            bridge.main()
        waiter.assert_called_once_with(self.c, MID, timeout=30.0)
        self.assertEqual(json.loads(buf2.getvalue())['reply'], 'ok')


if __name__ == '__main__':
    unittest.main()
