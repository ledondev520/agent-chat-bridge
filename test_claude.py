"""Unit tests for Claude Code headless resume integration and 3-way routing."""
import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
import warnings
from unittest.mock import patch

import bridge

CODEX = '11111111-1111-4111-8111-111111111111'
AG = '22222222-2222-4222-8222-222222222222'
CLAUDE = '33333333-3333-4333-8333-333333333333'
MID = '44444444-4444-4444-8444-444444444444'
MID2 = '55555555-5555-4555-8555-555555555555'


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.home = Path(self.dir.name)
        self.project = self.home / 'my-project'
        self.project.mkdir()
        self.cli = self.home / 'fake-claude'
        self.cli.write_text('#!/bin/sh\nexit 0\n')
        os.chmod(self.cli, 0o700)
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.enterContext(patch.object(bridge, 'STATE', self.home / 'receipts'))
        self.enterContext(patch.object(bridge, 'claude_running_in_ps', return_value=False))
        self.transcript = self.home / '.claude/projects/-tmp-my-project' / f'{CLAUDE}.jsonl'
        self.transcript.parent.mkdir(parents=True)
        self._append({'type': 'user', 'cwd': str(self.project), 'message': {'role': 'user', 'content': 'initial prompt'}})
        self._append({'type': 'assistant', 'cwd': str(self.project), 'message': {
            'role': 'assistant', 'model': 'claude-sonnet-4-6',
            'content': [{'type': 'thinking', 'thinking': 'PRIVATE'}, {'type': 'text', 'text': 'ready'}]}})
        self.c = {'codex': CODEX, 'antigravity': AG, 'claude': CLAUDE, 'codex_cli': __file__, 'claude_cli': str(self.cli)}

    def _append(self, row):
        with self.transcript.open('a', encoding='utf-8') as f:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')

    def test_claude_messages_filters_thinking_tool_results_and_handles_partial_tail(self):
        self._append({'type': 'user', 'cwd': str(self.project), 'message': {
            'role': 'user', 'content': [{'type': 'tool_result', 'content': 'ignored'}]}})
        self._append({'type': 'user', 'isMeta': True, 'cwd': str(self.project), 'message': {
            'role': 'user', 'content': 'meta ignored'}})
        self._append({'type': 'user', 'cwd': str(self.project), 'message': {
            'role': 'user', 'content': [{'type': 'text', 'text': 'second prompt'}]}})
        with self.transcript.open('ab') as f:
            f.write(b'{"type":"assistant","unfinished')
        msgs = bridge.claude_messages(CLAUDE, last=4)
        self.assertEqual(msgs, [
            {'role': 'user', 'text': 'initial prompt'},
            {'role': 'assistant', 'text': 'ready'},
            {'role': 'user', 'text': 'second prompt'},
        ])
        self.assertNotIn('PRIVATE', json.dumps(msgs))
        self.assertEqual(bridge.claude_session_info(CLAUDE), {'cwd': str(self.project), 'model': 'claude-sonnet-4-6'})

    def test_send_to_claude_dispatches_idempotently_and_reconciles_receipt(self):
        dispatched = []

        def fake_dispatch(cli, chat, cwd, text, permission_mode=None, lock_fd=None):
            dispatched.append((cli, chat, cwd, text, permission_mode, lock_fd))
            return 43210

        out = bridge.send(self.c, 'claude', 'check diff', MID, from_chat=CODEX, from_side='codex',
                          claude_dispatch=fake_dispatch)
        self.assertEqual(out['status'], 'dispatched')
        self.assertEqual(out['pid'], 43210)
        self.assertEqual(out['replyTo'], {'side': 'codex', 'chat': CODEX})
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][:3], (str(self.cli), CLAUDE, str(self.project)))
        self.assertIn(f'[agent-bridge:{MID}] [reply-to:codex:{CODEX}]', dispatched[0][3])
        # Sanitized receipt never stores message body.
        self.assertNotIn('check diff', (bridge.STATE / f'{MID}.json').read_text())
        # Retry with same ID returns stored receipt without re-dispatching.
        self.assertEqual(bridge.send(self.c, 'claude', 'check diff', MID, from_chat=CODEX, from_side='codex',
                                     claude_dispatch=lambda *a, **k: self.fail('replayed')), out)
        # Assistant quote does not confirm receipt; user record does.
        self._append({'type': 'assistant', 'cwd': str(self.project), 'message': {'role': 'assistant', 'content': f'[agent-bridge:{MID}]'}})
        self.assertEqual(bridge.check_receipt(self.c, MID)['status'], 'dispatched')
        self._append({'type': 'user', 'cwd': str(self.project), 'message': {'role': 'user', 'content': f'[agent-bridge:{MID}]\ncheck diff'}})
        self.assertEqual(bridge.check_receipt(self.c, MID)['status'], 'confirmed')

    def test_claude_session_lock_blocks_concurrent_send_before_receipt(self):
        bridge.STATE.mkdir(mode=0o700, exist_ok=True)
        with open(bridge.STATE / f'claude-{CLAUDE}.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(bridge.claude_busy(CLAUDE))
            with self.assertRaisesRegex(RuntimeError, 'already running'):
                bridge.send(self.c, 'claude', 'hi', MID, from_chat=CODEX, from_side='codex',
                            claude_dispatch=lambda *a, **k: self.fail('should not dispatch'))
        self.assertFalse((bridge.STATE / f'{MID}.json').exists())

    def test_claude_runner_holds_lock_passes_stdin_and_hides_lock_fd_from_child(self):
        out_file = self.home / 'captured.json'
        lock_file = bridge.STATE / f'claude-{CLAUDE}.lock'
        fake_cli = self.home / 'inspect-claude'
        fake_cli.write_text(f"""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
# Hold briefly so parent can verify lock is still held while child runs.
time.sleep(0.2)
lock_ino = os.stat({str(lock_file)!r}).st_ino
leaked = False
for entry in os.listdir('/dev/fd'):
    try:
        if os.fstat(int(entry)).st_ino == lock_ino:
            leaked = True
    except OSError:
        pass
Path({str(out_file)!r}).write_text(json.dumps({{
    'argv': sys.argv[1:],
    'cwd': os.getcwd(),
    'stdin': sys.stdin.read(),
    'lockLeaked': leaked,
}}))
""")
        os.chmod(fake_cli, 0o700)
        self.c['claude_cli'] = str(fake_cli)
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', ResourceWarning)
            out = bridge.send(self.c, 'claude', 'secret payload', MID, from_chat=AG, from_side='antigravity')
        self.assertEqual(out['status'], 'dispatched')
        self.assertTrue(bridge.claude_busy(CLAUDE))
        os.waitpid(out['pid'], 0)
        self.assertFalse(bridge.claude_busy(CLAUDE))
        captured = json.loads(out_file.read_text())
        self.assertEqual(captured['argv'], ['--resume', CLAUDE, '-p', '--output-format', 'json'])
        self.assertEqual(Path(captured['cwd']).resolve(), self.project.resolve())
        self.assertIn('secret payload', captured['stdin'])
        self.assertNotIn('secret payload', ' '.join(captured['argv']))
        self.assertFalse(captured['lockLeaked'])

    def test_three_way_sender_side_and_partial_config_support(self):
        # 3 sides configured -> omitting --from-side fails closed to prevent wrong reply-to header.
        with self.assertRaisesRegex(ValueError, '--from-side'):
            bridge.send(self.c, 'claude', 'hi', MID, from_chat=CODEX, claude_dispatch=lambda *a, **k: 1)
        # 2-side config (codex + claude only, no antigravity) works and infers --from-side cleanly.
        two_side = {'codex': CODEX, 'claude': CLAUDE, 'codex_cli': __file__, 'claude_cli': str(self.cli)}
        with patch.object(bridge, 'ROOT', self.home):
            (self.home / 'config.json').write_text(json.dumps(two_side))
            self.assertEqual(bridge.config()['claude'], CLAUDE)
        calls = []
        out = bridge.send(two_side, 'codex', 'from claude', MID2, from_chat=CLAUDE,
                          command=lambda args, **kw: calls.append(args) or 'queued')
        self.assertEqual(out['replyTo'], {'side': 'claude', 'chat': CLAUDE})
        self.assertIn(f'[reply-to:claude:{CLAUDE}]', calls[0][5])

    def test_invalid_claude_permission_mode_and_empty_config_fail_closed(self):
        with patch.object(bridge, 'ROOT', self.home):
            (self.home / 'config.json').write_text(json.dumps({}))
            with self.assertRaises(ValueError):
                bridge.config()
            (self.home / 'config.json').write_text(json.dumps({'claude': CLAUDE, 'claude_permission_mode': 'invalid'}))
            with self.assertRaises(ValueError):
                bridge.config()


if __name__ == '__main__':
    unittest.main()
