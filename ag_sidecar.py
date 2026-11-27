"""Antigravity-managed adapter for the official agentapi. No network listener or credential storage."""
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import socket
import socketserver
import subprocess

import bridge

SOCKET = bridge.STATE / 'ag.sock'
CLI = Path.home() / '.gemini/antigravity/bin/agentapi'
MAX_PACKET = 128 * 1024
NATIVE_MESSAGE = re.compile(r'\A[^\n]*\n\n<SYSTEM_MESSAGE>\n\[Message\] timestamp=[\dT:.+Z-]+ '
                            r'sender=system priority=MESSAGE_PRIORITY_\w+ content='
                            r'(\[agent-bridge:[a-f0-9-]{36}\].*)\n</SYSTEM_MESSAGE>\s*\Z', re.S)


def call_agentapi(args):
    proc = subprocess.run([str(CLI), *args], capture_output=True, timeout=15)
    if proc.returncode:
        raise RuntimeError('agentapi rejected ' + args[0])
    if proc.stdout.strip().startswith(b'{') and json.loads(proc.stdout).get('error'):
        raise RuntimeError('agentapi reported an error for ' + args[0])


def handle_request(data):
    chat = data['chat']
    if not bridge.UUID.fullmatch(chat):
        raise ValueError('Invalid chat ID')
    if data['op'] == 'metadata':
        call_agentapi(['get-conversation-metadata', chat])
        return
    if data['op'] != 'send' or chat in bridge.config().get('blocked_antigravity_chats', []):
        raise ValueError('Unsupported operation or retired recipient')
    text = data['text']
    header, body = text.split('\n', 1)
    mid = data['id']
    if not bridge.UUID.fullmatch(mid) or not header.startswith('[agent-bridge:' + mid + ']'):
        raise ValueError('Missing bridge message ID')
    receipt = json.loads((bridge.STATE / (mid + '.json')).read_text())
    reply_to = receipt.get('replyTo') or {}
    sender = reply_to.get('chat')
    sender_side = reply_to.get('side')
    if sender and not sender_side:
        raise ValueError('Pending bridge receipt missing sender side')
    expected_header = bridge.direct_header(mid, sender, sender_side, reply_to.get('chatName'))
    if (header != expected_header or receipt['id'] != mid or receipt['status'] != 'dispatching'
            or receipt['to'] != 'antigravity' or receipt['chat'] != chat
            or receipt['digest'] != bridge.delivery_digest('antigravity', chat, body, sender, sender_side)):
        raise ValueError('Message does not match its pending bridge receipt')
    call_agentapi(['send-message', chat, text])


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(5)
        try:
            line = self.rfile.readline(MAX_PACKET + 1)
            if not line.endswith(b'\n') or len(line) > MAX_PACKET:
                raise ValueError('Invalid sidecar request size')
            handle_request(json.loads(line))
            reply = {'ok': True}
        except Exception as exc:
            reply = {'ok': False, 'error': str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__}
        self.wfile.write(json.dumps(reply).encode() + b'\n')


def request(op, chat, **fields):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(20)
        client.connect(str(SOCKET))
        client.sendall(json.dumps(dict(fields, op=op, chat=chat), ensure_ascii=False).encode() + b'\n')
        with client.makefile('rb') as stream:
            reply = json.loads(stream.readline(4096))
        if not reply.get('ok'):
            raise RuntimeError(reply.get('error', 'Antigravity sidecar failed'))


class Desktop:
    """Use the desktop app's own sender and its read-only, per-conversation transcript."""
    transport = 'sidecar/agentapi'

    def __init__(self):
        with Path('/Applications/Antigravity.app/Contents/Info.plist').open('rb') as info:
            self.version = plistlib.load(info)['CFBundleShortVersionString']

    def read(self, chat, last=4, marker=None, require_config=False, allowed_roles=None):
        if not bridge.UUID.fullmatch(chat):
            raise ValueError('Invalid chat ID')
        if require_config:
            request('metadata', chat)
        path = Path.home() / '.gemini/antigravity/brain' / chat / '.system_generated/logs/transcript.jsonl'
        steps, indices = [], []
        model = usage = None
        scanned = 0
        for pos, line in enumerate(bridge.reverse_lines(path)):
            try:
                row = json.loads(line)
            except ValueError:
                if pos == 0:
                    continue
                raise RuntimeError('Invalid Antigravity transcript record')
            scanned += 1
            kind, source = row.get('type'), row.get('source')
            content = row.get('content') or ''
            step = None
            if kind == 'USER_INPUT' and source == 'USER_EXPLICIT':
                if not allowed_roles or 'user' in allowed_roles:
                    if content.startswith('<USER_REQUEST>') and '</USER_REQUEST>' in content:
                        content = content.split('</USER_REQUEST>', 1)[0][len('<USER_REQUEST>'):].strip()
                    if not marker or content.startswith(marker):
                        step = {'userInput': {'userResponse': content}}
            elif kind == 'SYSTEM_MESSAGE' and source == 'SYSTEM':
                if not allowed_roles or 'bridge' in allowed_roles:
                    delivery = NATIVE_MESSAGE.fullmatch(content)
                    if delivery and (not marker or delivery[1].startswith(marker)):
                        step = {'sidecarMessage': delivery[1]}
            elif kind == 'PLANNER_RESPONSE' and source == 'MODEL':
                if not model and row.get('model'):
                    model = row['model']
                    usage = {key: row[name] for key, name in (('inputTokens', 'input_tokens'),
                             ('cacheReadTokens', 'cache_read_tokens')) if name in row}
                if not marker and content and not row.get('tool_calls'):
                    step = {'plannerResponse': {'response': content}}
            if step and len(steps) < last:
                indices.append(row['step_index'])
                steps.append(step)
            if (marker and steps) or (not marker and len(steps) >= last and (model or scanned >= 64)):
                break
        if require_config and not steps:
            raise RuntimeError('Existing Antigravity conversation has no readable messages')
        evidence = {'responseModel': model, 'source': 'Antigravity desktop transcript.model'}
        return {'_stepIndices': indices[::-1], '_readStats': {'recordsRead': scanned},
                'trajectory': {'steps': steps[::-1], 'generatorMetadata': [{'chatModel': {'usage': usage or {}}}]},
                '_modelEvidence': evidence}

    def send(self, chat, text, snapshot):
        mid = text.split(']', 1)[0].removeprefix('[agent-bridge:')
        request('send', chat, text=text, id=mid)


if __name__ == '__main__':
    os.umask(0o077)
    bridge.STATE.mkdir(mode=0o700, exist_ok=True)
    with (bridge.STATE / 'ag-sidecar.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        SOCKET.unlink(missing_ok=True)
        with socketserver.UnixStreamServer(str(SOCKET), Handler) as server:
            server.serve_forever()
