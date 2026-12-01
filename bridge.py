#!/usr/bin/env python3
"""Local CLI bridge between existing Codex, Antigravity, and Claude Code sessions.

Provides idempotent background delivery via Antigravity's official sidecar/agentapi,
Codex desktop queue CLI, and Claude Code headless resume, with load-aware review pool
routing, single-owner backlog handoff, readable session names, sanitized receipts, and
bounded tail reads without UI automation or direct database writes.
"""
import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
import review_queue

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'receipts'
GEMINI_MCP_DIR = ROOT / 'gemini-mcp'
SIDES = ('codex', 'antigravity', 'claude', 'gemini-web')
CLAUDE_PERMISSION_MODES = ('default', 'plan', 'acceptEdits', 'dontAsk', 'auto', 'bypassPermissions')
UUID = re.compile(r'^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$')
WEB_CHANNEL_NAMESPACE = bytes.fromhex('3d7b8c109e4a4b2f8c1d5a6e7f8091a2')
MAX_MESSAGE = 16384
MAX_RESPONSE = 32 * 1024 * 1024
CONTEXT_WARN_TOKENS = 260_000
CLAUDE_RUN_TIMEOUT = 1800
DEFAULT_AUTO_UPDATE_INTERVAL = 6 * 3600


class ResponseTooLarge(RuntimeError):
    pass


def run(args, timeout=10):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=True).stdout


def run_queue(args, timeout=25):
    # The CLI reports a failed optional resume on stderr and still exits successfully.
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, timeout=timeout, check=True).stdout


def review_daemon_ready(cli, *, start=False):
    try:
        result = run([cli, 'app-server', 'daemon', 'start' if start else 'version'], timeout=5)
        return json.loads(result)['status'] in ('running', 'started', 'alreadyRunning')
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return False


def save(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        os.chmod(tmp, 0o600)
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def config():
    """Load and validate config.json bindings (any configured subset of codex/antigravity/claude)."""
    cfg_path = ROOT / 'config.json'
    if not cfg_path.is_file():
        raise RuntimeError(f'Missing {cfg_path}; copy config.example.json to config.json and fill in your chat UUIDs')
    c = json.loads(cfg_path.read_text(encoding='utf-8'))
    if not isinstance(c, dict):
        raise ValueError('config.json must be a JSON object')
    configured = []
    for side in SIDES:
        if side in c and c[side] is not None:
            if not isinstance(c[side], str) or not UUID.fullmatch(c[side]):
                raise ValueError(f'Invalid bound chat ID for {side}')
            configured.append(side)
    if not configured:
        raise ValueError('Configure at least one chat UUID (codex, antigravity, or claude) in config.json')
    retired = c.get('retired_codex_review_chats', [])
    if not isinstance(retired, list) or any(not isinstance(chat, str) or not UUID.fullmatch(chat) for chat in retired):
        raise ValueError('Retired Codex review chats must be a list of UUIDs')
    if 'codex_review_chats' in c or 'codex' in configured:
        if 'codex' not in configured:
            raise ValueError('codex_review_chats requires a default codex chat UUID')
        reviewers = c.get('codex_review_chats', [c['codex']])
        if (not isinstance(reviewers, list) or c['codex'] not in reviewers
                or any(not isinstance(chat, str) or not UUID.fullmatch(chat) for chat in reviewers)
                or len(set(reviewers)) != len(reviewers) or set(reviewers).intersection(retired)):
            raise ValueError('Codex review chats must be distinct active UUIDs and include the default Codex chat')
    successors = c.get('codex_review_successors', {})
    if not isinstance(successors, dict) or any(
            previous not in retired or current not in c.get('codex_review_chats', [])
            for previous, current in successors.items()):
        raise ValueError('Review successors must map retired chats to active reviewers')
    blocked_ag = c.get('blocked_antigravity_chats', [])
    if not isinstance(blocked_ag, list) or any(not isinstance(chat, str) or not UUID.fullmatch(chat) for chat in blocked_ag):
        raise ValueError('Blocked Antigravity chats must be a list of UUIDs')
    perm = c.get('claude_permission_mode')
    if perm is not None and perm not in CLAUDE_PERMISSION_MODES:
        raise ValueError(f'Invalid claude_permission_mode; expected one of {", ".join(CLAUDE_PERMISSION_MODES)}')
    claude_cli = c.get('claude_cli')
    if claude_cli is not None and (not isinstance(claude_cli, str) or not claude_cli.strip()):
        raise ValueError('claude_cli must be a non-empty path string')
    assignment = c.get('review_assignment')
    if assignment is not None and (not isinstance(assignment, str) or not assignment.strip() or '\n' in assignment):
        raise ValueError('review_assignment must be a non-empty single-line string')
    auto_update = c.get('auto_update')
    if auto_update is not None and not isinstance(auto_update, bool):
        raise ValueError('auto_update must be a boolean')
    return c


def resolve_chat(c, side, chat=None):
    """Resolve target chat UUID, preferring explicit --chat over config.json default."""
    target = chat if chat is not None else c.get(side)
    if target is None:
        raise ValueError(f'No default {side} chat configured; pass --chat or set "{side}" in config.json')
    if not UUID.fullmatch(str(target)):
        raise ValueError('Target chat ID must be a UUID')
    return target


def resolve_sender_side(c, to, from_chat, from_side=None):
    """Determine reply-to side for from_chat; require explicit --from-side when >2 sides are active."""
    if from_chat is None:
        return None
    if from_side is not None:
        if from_side not in SIDES:
            raise ValueError('Invalid sender side')
        return from_side
    configured = [side for side in SIDES if isinstance(c.get(side), str) and UUID.fullmatch(c[side])]
    if len(configured) == 2 and to in configured:
        return configured[1] if configured[0] == to else configured[0]
    if to in ('codex', 'antigravity') and 'claude' not in configured and 'gemini-web' not in configured:
        return 'codex' if to == 'antigravity' else 'antigravity'
    if to == 'gemini-web':
        codex_ids = set(c.get('codex_review_chats', [])) | set(c.get('retired_codex_review_chats', []))
        if c.get('codex'):
            codex_ids.add(c['codex'])
        if os.environ.get('CODEX_THREAD_ID'):
            codex_ids.add(os.environ['CODEX_THREAD_ID'])
        if from_chat in codex_ids:
            return 'codex'
        if from_chat == c.get('antigravity'):
            return 'antigravity'
        if from_chat == c.get('claude'):
            return 'claude'
    raise ValueError('Specify --from-side when more than two sides are configured')


def _clean_chat_name(value):
    if not isinstance(value, str):
        return None
    cleaned = ' '.join(value.replace('[', ' ').replace(']', ' ').split()).strip()
    return cleaned[:120] if cleaned else None


def chat_name(side, chat):
    """Read-only lookup of a local Codex or Antigravity session title; returns None on failure."""
    if not chat or not UUID.fullmatch(str(chat)):
        return None
    home = Path.home()
    if side == 'codex':
        db_path = home / '.codex/state_5.sqlite'
        if db_path.is_file():
            try:
                with contextlib.closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=0.2)) as db:
                    row = db.execute('SELECT name FROM threads WHERE id=?', (chat,)).fetchone()
                name = _clean_chat_name(row[0] if row else None)
                if name:
                    return name
            except sqlite3.Error:
                pass
        index_path = home / '.codex/session_index.jsonl'
        if index_path.is_file():
            try:
                for raw in reverse_lines(index_path):
                    try:
                        item = json.loads(raw)
                    except (ValueError, UnicodeError):
                        continue
                    if item.get('id') == chat:
                        name = _clean_chat_name(item.get('thread_name'))
                        if name:
                            return name
            except (OSError, ResponseTooLarge):
                pass
        return None
    if side == 'antigravity':
        db_path = home / '.gemini/antigravity/conversation_summaries.db'
        if db_path.is_file():
            try:
                with contextlib.closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=0.2)) as db:
                    row = db.execute('SELECT title FROM conversation_summaries WHERE conversation_id=?', (chat,)).fetchone()
                return _clean_chat_name(row[0] if row else None)
            except sqlite3.Error:
                pass
    if side == 'gemini-web':
        channels_path = STATE / 'web-inbox' / 'channels.json'
        if channels_path.is_file():
            try:
                data = json.loads(channels_path.read_text(encoding='utf-8'))
                if isinstance(data, dict):
                    name = _clean_chat_name(data.get(chat))
                    if name:
                        return name
            except (OSError, ValueError):
                pass
        return 'Gemini Web'
    return None


def attach_chat_names(receipt, resolve_reply=True):
    """Enrich a receipt copy with readable session titles when available."""
    out = dict(receipt)
    target_name = chat_name(out.get('to'), out.get('chat')) or out.get('chatName')
    if target_name:
        out['chatName'] = target_name
    if out.get('reviewOwner'):
        owner_name = chat_name('codex', out['reviewOwner']) or out.get('reviewOwnerName')
        if owner_name:
            out['reviewOwnerName'] = owner_name
    if isinstance(out.get('replyTo'), dict):
        reply_to = dict(out['replyTo'])
        if resolve_reply:
            sender_name = reply_to.get('chatName') or chat_name(reply_to.get('side'), reply_to.get('chat'))
            if sender_name:
                reply_to['chatName'] = sender_name
        out['replyTo'] = reply_to
    return out


def direct_header(message_id, from_chat=None, sender_side=None, sender_name=None):
    return ('[agent-bridge:' + message_id + ']'
            + (f' [reply-to:{sender_side}:{from_chat}]' if from_chat else '')
            + (f' [from-name:{sender_name}]' if from_chat and sender_name else ''))


def open_antigravity():
    """Connect to the Antigravity-managed sidecar socket; fail closed if not running."""
    import ag_sidecar
    if not ag_sidecar.SOCKET.is_socket():
        raise RuntimeError('Antigravity sidecar is not running; configure and enable the sidecar in ~/.gemini/config/config.json and restart Antigravity')
    return ag_sidecar.Desktop()


def ag_messages(snapshot):
    out = []
    for local_index, step in enumerate(snapshot['trajectory'].get('steps', [])):
        index = snapshot.get('_stepIndices', range(len(snapshot['trajectory'].get('steps', []))))[local_index]
        if 'userInput' in step:
            v = step['userInput']
            text = v.get('userResponse') or '\n'.join(x.get('text', '') for x in v.get('items', []))
            out.append({'role': 'user', 'text': text, 'step': index})
        elif 'sidecarMessage' in step:
            out.append({'role': 'bridge', 'text': step['sidecarMessage'], 'step': index})
        elif 'plannerResponse' in step:
            text = step['plannerResponse'].get('response')
            if text:
                out.append({'role': 'assistant', 'text': text, 'step': index})
    return out


def model_evidence(snapshot):
    if '_modelEvidence' in snapshot:
        return snapshot['_modelEvidence']
    rows = snapshot['trajectory'].get('generatorMetadata', [])
    for row in reversed(rows):
        m = row.get('chatModel', {})
        if m.get('responseModel'):
            return {'modelEnum': m.get('model'), 'responseModel': m['responseModel'],
                    'displayName': m.get('modelDisplayName'), 'executionId': row.get('executionId'),
                    'source': 'GetCascadeTrajectoryGeneratorMetadata.generatorMetadata.chatModel'}
    return {'source': 'GetCascadeTrajectoryGeneratorMetadata', 'responseModel': None}


def context_usage(snapshot):
    """Extract allowlisted prompt token count from latest generatorMetadata usage."""
    rows = snapshot['trajectory'].get('generatorMetadata', [])
    for row in reversed(rows):
        usage = row.get('chatModel', {}).get('usage') or {}
        raw_in = usage.get('inputTokens')
        raw_cache = usage.get('cacheReadTokens')
        if raw_in is None and raw_cache is None:
            continue
        try:
            prompt_tokens = max(0, int(raw_in or 0)) + max(0, int(raw_cache or 0))
        except (TypeError, ValueError):
            continue
        return {
            'promptTokens': prompt_tokens,
            'threshold': CONTEXT_WARN_TOKENS,
            'warning': prompt_tokens >= CONTEXT_WARN_TOKENS,
        }
    return None


def reverse_lines(path):
    # Read only the necessary tail, without copying or caching the transcript.
    with path.open('rb') as f:
        f.seek(0, os.SEEK_END); position = f.tell(); pending = b''
        while position:
            size = min(65536, position); position -= size; f.seek(position)
            parts = (f.read(size) + pending).split(b'\n')
            pending = parts[0]
            for line in reversed(parts[1:]):
                if line:
                    if len(line) > MAX_RESPONSE:
                        raise ResponseTooLarge('One transcript record exceeds safety limit')
                    yield line
            if len(pending) > MAX_RESPONSE:
                raise ResponseTooLarge('One transcript record exceeds safety limit')
        if pending:
            yield pending


def _codex_transcript_paths(chat, include_older=False):
    root = Path.home() / '.codex/sessions'
    active = review_queue.current_transcript(chat)
    paths = [active] if active else list(root.glob('**/*-' + chat + '.jsonl'))
    if not paths or (not active and len(paths) != 1):
        return []
    if include_older:
        older = list(root.glob('**/*-' + chat + '_*.jsonl')) + list(root.glob('**/*-' + chat + '.jsonl'))
        paths.extend(p for p in older if p not in paths)
    return [p for p in paths if p and p.is_file()]


def codex_messages(chat, last=4, marker=None):
    paths = _codex_transcript_paths(chat, include_older=bool(marker))
    if not paths and marker and UUID.fullmatch(chat):
        paths = list((Path.home() / '.codex/archived_sessions').glob('*-' + chat + '.jsonl'))
    if not paths:
        raise RuntimeError('Expected a local Codex transcript')
    for path in paths:
        result = transcript_messages(path, last, marker)
        if result or not marker:
            return result
    return []


def transcript_messages(path, last, marker):
    out = []
    for index, line in enumerate(reverse_lines(path)):
        try:
            d = json.loads(line)
        except (ValueError, UnicodeError):
            if index == 0:  # An active writer may not have finished the final record yet.
                continue
            raise RuntimeError('Invalid transcript record')
        p = d.get('payload', {})
        if d.get('type') != 'response_item' or p.get('type') != 'message':
            continue
        role = p.get('role')
        if role not in ['user', 'assistant'] or (role == 'assistant' and p.get('channel') not in [None, 'final']):
            continue
        text = '\n'.join(x.get('text', '') for x in p.get('content', []))
        if marker:
            if role == 'user' and text.startswith(marker):
                return [{'role': role, 'text': text}]
        else:
            out.append({'role': role, 'text': text})
            if len(out) >= last:
                break
    return list(reversed(out))


def resolve_claude_cli(c):
    cli = c.get('claude_cli') or shutil.which('claude')
    if not cli or not Path(cli).is_file():
        raise RuntimeError('Claude Code CLI not found; install claude or set "claude_cli" in config.json')
    return cli


def claude_transcript(chat):
    root = Path.home() / '.claude/projects'
    paths = [p for p in root.glob(f'*/{chat}.jsonl') if p.is_file()]
    if len(paths) != 1:
        raise RuntimeError('Expected a single local Claude Code transcript')
    return paths[0]


def _claude_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(b.get('text', '') for b in content if isinstance(b, dict) and b.get('type') == 'text' and b.get('text'))
    return ''


def claude_messages(chat, last=4, marker=None):
    path = claude_transcript(chat)
    out = []
    for index, line in enumerate(reverse_lines(path)):
        try:
            d = json.loads(line)
        except (ValueError, UnicodeError):
            if index == 0:
                continue
            raise RuntimeError('Invalid Claude transcript record')
        if d.get('isMeta') or d.get('type') not in ('user', 'assistant'):
            continue
        m = d.get('message')
        if not isinstance(m, dict):
            continue
        role = m.get('role')
        if role != d.get('type'):
            continue
        text = _claude_text(m.get('content'))
        if not text:
            continue
        if marker:
            if role == 'user' and text.startswith(marker):
                return [{'role': role, 'text': text}]
        else:
            out.append({'role': role, 'text': text})
            if len(out) >= last:
                break
    return list(reversed(out))


def claude_session_info(chat):
    """Read project cwd and latest assistant model from a Claude Code transcript."""
    path = claude_transcript(chat)
    cwd = None
    model = None
    for index, line in enumerate(reverse_lines(path)):
        try:
            d = json.loads(line)
        except (ValueError, UnicodeError):
            if index == 0:
                continue
            raise RuntimeError('Invalid Claude transcript record')
        if cwd is None and isinstance(d.get('cwd'), str) and d['cwd'].strip():
            cwd = d['cwd']
        if model is None and d.get('type') == 'assistant':
            m = d.get('message')
            if isinstance(m, dict) and isinstance(m.get('model'), str):
                model = m['model']
        if cwd and model:
            break
    if not cwd or not Path(cwd).is_dir():
        raise RuntimeError('Cannot determine existing project cwd for Claude session')
    return {'cwd': cwd, 'model': model}


def claude_running_in_ps(chat):
    try:
        out = run(['ps', '-axo', 'pid=,comm=,args='])
    except (OSError, subprocess.SubprocessError):
        return False
    own = {str(os.getpid()), str(os.getppid())}
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or parts[0] in own:
            continue
        comm, args = Path(parts[1]).name, parts[2]
        if comm in ('claude', 'node') and 'claude' in args and chat in args and '_claude-run' not in args and 'bridge.py' not in args:
            return True
    return False


def claude_busy(chat):
    lock_path = STATE / f'claude-{chat}.lock'
    if lock_path.exists():
        fd = os.open(lock_path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
    return claude_running_in_ps(chat)


def dispatch_claude(cli, chat, cwd, text, permission_mode=None, lock_fd=None):
    # Pass prompt via an unlinked 0600 file so message text never appears in ps argv or on disk.
    mid = text.split(']', 1)[0].removeprefix('[agent-bridge:')
    status_path = str(STATE / f'claude-run-{mid}.json')
    cmd = [cli, '--resume', chat, '-p', '--output-format', 'json']
    if permission_mode:
        cmd.extend(['--permission-mode', permission_mode])
    with tempfile.TemporaryFile() as stdin_file:
        stdin_file.write(text.encode('utf-8'))
        stdin_file.flush()
        stdin_file.seek(0)
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), '_claude-run', str(lock_fd), status_path, cwd, *cmd],
            stdin=stdin_file, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, pass_fds=(lock_fd,),
        )
    return proc.pid


def _claude_run(argv):
    """Hold per-session flock without leaking it into claude or its tool subprocesses, and persist sanitized exit state."""
    lock_fd = int(argv[0])
    status_path = Path(argv[1])
    cwd = argv[2]
    cmd = argv[3:]
    os.set_inheritable(lock_fd, False)
    outcome = {'error': 'unknown'}
    try:
        proc = subprocess.run(cmd, cwd=cwd, stdin=sys.stdin.buffer,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=CLAUDE_RUN_TIMEOUT, check=False)
        outcome = {'exitCode': proc.returncode}
    except subprocess.TimeoutExpired:
        outcome = {'error': 'timeout'}
    except OSError as exc:
        outcome = {'error': type(exc).__name__}
    finally:
        try:
            save(status_path, outcome)
        except OSError:
            pass
        os.close(lock_fd)


def next_review_chat(reviewers, loads=None):
    """Pick the least-loaded active reviewer under send_lock, round-robin on ties."""
    cursor = STATE / 'last-review-chat'
    previous = json.loads(cursor.read_text()) if cursor.exists() else None
    start = reviewers.index(previous) + 1 if previous in reviewers else 0
    if loads is None:
        loads = review_queue.snapshot(reviewers)
    candidates = []
    for candidate in reviewers[start:] + reviewers[:start]:
        try:
            if not loads[candidate]['archived'] and codex_messages(candidate, last=1):
                candidates.append(candidate)
        except (RuntimeError, OSError):
            continue
    if not candidates:
        raise RuntimeError('No configured Codex reviewer has a readable local transcript')
    keys = [key for key in ('queued', 'active') if all(loads[c][key] is not None for c in candidates)]
    return min(candidates, key=lambda c: sum(loads[c][key] for key in keys))


def is_connectivity_probe(message):
    # An explicit leading probe label differs from a CR about connectivity checks.
    heading = message.lstrip().lstrip('【[').partition('\n')[0]
    return bool(re.match(r'(?:(?:双向桥|后台桥|链路)?连通性(?:实测|验收)?(?:测试|探活|探针)|'
                         r'connectivity (?:test|probe)|smoke ping)(?=$|[】\]｜|，,:：。；;!！]|\s+[-|:])',
                         heading, re.I))


def is_pool_review(message, requested_review):
    if is_connectivity_probe(message):
        return False
    if requested_review:
        return True
    # Thread and receipt UUIDs carry hex segments as long as abbreviated Git hashes.
    body = re.sub(r'(?<![a-z0-9])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![a-z0-9])', '', message, flags=re.I)
    if not re.search(r'(?<![a-zA-Z0-9])[0-9a-f]{7,40}(?![a-zA-Z0-9])', body):
        return False
    heading = body.strip().partition('\n')[0]
    # Headings such as “独立 CR 申请” and “独立 CR 结论” refer to opposite directions.
    review_name = r'(?:独立\s*(?:首审|(?:代码)?审查|CR)|首审|代码审查|code review|\bCR\b)'
    if re.search(review_name + r'\s*(?:请求|申请|request)', heading, re.I):
        return True
    if re.match(r'^[【\[]?(?:独立首审|独立代码审查|独立\s*CR(?:\s*首审)?)\s*[｜|】\]]', heading, re.I):
        return True
    request = r'(?:请(?!勿|不要)|申请|请求|please).{0,180}?(?:审查|首审|复审|续审|终审|\bCR\b|\breview\b(?!-))'
    return bool(re.search(request, body[:600], re.I))


def requires_original_reviewer(message):
    # Match an instruction to revisit a review, not a test or a feature described in the diff.
    heading = message.strip().partition('\n')[0].partition('】')[0]
    if re.search(r'(?:续审|复审|终审)\s*[`#]?[0-9a-f]{7,40}(?![0-9a-f])', heading, re.I):
        return True
    return bool(re.search(r'原主审|定向(?:第?[一二三四五六七八九十0-9]+轮)?(?:复[审验核查]|续审|终审)|'
                          r'请[^。！？\n]{0,100}(?:复审|终审|续审)|上轮(?:复审|审查)?报告|'
                          r'original reviewer|follow[- ]?up review|please re[- ]?review', message, re.I))


def review_header(message_id, author, author_side='antigravity'):
    return (f'[agent-bridge:{message_id}] [reply-to:{author_side}:{author}]\n'
            f'[review-bridge] Before starting, run `agent-chat-bridge review-start {message_id}` (proceed only if it returns `start`). '
            f'After replying, run `agent-chat-bridge review-finish {message_id}` to pull any queued review.')


def delivery_digest(side, chat, message, sender, sender_side=None):
    items = [side, chat, message] + ([sender] if sender else [])
    legacy_sender = 'codex' if side == 'antigravity' else 'antigravity'
    if sender and sender_side and sender_side != legacy_sender:
        items.append(sender_side)
    return hashlib.sha256(json.dumps(items, ensure_ascii=False).encode()).hexdigest()


@contextmanager
def send_lock(timeout, error):
    STATE.mkdir(mode=0o700, exist_ok=True)
    with open(STATE / 'send.lock', 'a') as lock:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError(error)
                time.sleep(0.05)
        yield


def web_channel_uuid(raw_channel):
    """Deterministic RFC 4122 UUIDv5 matching gemini-mcp/src/bridge-inbox.ts channelNameToUuid."""
    trimmed = (raw_channel or '').strip() or 'default'
    lower = trimmed.lower()
    if UUID.fullmatch(lower):
        return lower, lower, None
    clean = re.sub(r'\s+', ' ', re.sub(r'[\r\n\t\[\]]', ' ', trimmed)).strip()[:64] or 'default'
    digest = bytearray(hashlib.sha1(WEB_CHANNEL_NAMESPACE + f'gemini-web:{clean.lower()}'.encode('utf-8')).digest()[:16])
    digest[6] = (digest[6] & 0x0f) | 0x50
    digest[8] = (digest[8] & 0x3f) | 0x80
    return clean, str(uuid.UUID(bytes=bytes(digest))), f'Gemini Web ({clean})'


def default_web_channel_name(cwd=None):
    override = os.environ.get('AGENT_CHAT_BRIDGE_DEFAULT_CHANNEL', '').strip()
    if override:
        return override
    try:
        cur = Path(cwd or os.getcwd()).resolve()
    except OSError:
        return 'default'
    home = Path.home().resolve()
    for candidate in (cur, *cur.parents):
        if candidate == home or candidate == candidate.parent:
            break
        if (candidate / '.git').exists():
            return candidate.name or 'default'
    if cur != home and cur != cur.parent and cur.name:
        return cur.name
    return 'default'


def register_web_channel(channel_uuid, label):
    if not label or not UUID.fullmatch(str(channel_uuid)):
        return
    channels_path = STATE / 'web-inbox' / 'channels.json'
    try:
        current = {}
        if channels_path.is_file():
            loaded = json.loads(channels_path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                current = {str(k): str(v) for k, v in loaded.items() if isinstance(v, str)}
        if current.get(channel_uuid) == label:
            return
        current[channel_uuid] = label
        save(channels_path, current)
    except (OSError, ValueError):
        pass


def web_inbox_path(chat):
    if not UUID.fullmatch(str(chat)):
        raise ValueError('Target chat ID must be a UUID')
    return STATE / 'web-inbox' / (chat + '.jsonl')


def web_messages(chat, last=4, marker=None):
    path = web_inbox_path(chat)
    if not path.is_file():
        return []
    out = []
    for raw in reverse_lines(path):
        try:
            row = json.loads(raw)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(row, dict) or not isinstance(row.get('text'), str):
            continue
        text = row['text']
        item = {'role': row.get('role') or 'user', 'text': text}
        for key in ('id', 'ts', 'fromSide', 'fromChat', 'fromName'):
            if key in row and row[key] is not None:
                item[key] = row[key]
        out.append(item)
        if marker and item['role'] == 'user' and text.startswith(marker):
            break
        if not marker and len(out) >= last:
            break
    out.reverse()
    return out


def append_web_inbox(chat, record):
    path = web_inbox_path(chat)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    line = (json.dumps(record, ensure_ascii=False) + '\n').encode('utf-8')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.chmod(path, 0o600)
        view = memoryview(line)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    finally:
        os.close(fd)


def send(c, to, message, message_id, ag_factory=None, command=run_queue, chat=None, from_chat=None, review=False,
         from_side=None, claude_dispatch=dispatch_claude, reload_config=False):
    """Idempotently deliver a message to an existing session and record a sanitized receipt."""
    if to not in SIDES:
        raise ValueError('Target side must be codex, antigravity, claude, or gemini-web')
    if not UUID.fullmatch(message_id):
        raise ValueError('Message ID must be a UUID')
    # The CLI may have read a previous shift before acquiring the routing lock.
    may_pool = to == 'codex' and len(c.get('codex_review_chats', [])) > 1 and (
        chat is None or chat in c.get('retired_codex_review_chats', []))
    with send_lock(3 if may_pool else 0, f'Another bridge send is in progress; retry with the SAME ID {message_id}'):
        if reload_config:
            c = config()
        target_chat = resolve_chat(c, to, chat)
        successor = c.get('codex_review_successors', {}).get(target_chat) if to == 'codex' else None
        retired_target = to == 'codex' and target_chat in c.get('retired_codex_review_chats', [])
        if retired_target:
            target_chat = successor or resolve_chat(c, 'codex')
        if from_chat is not None and not UUID.fullmatch(str(from_chat)):
            raise ValueError('Sender chat ID must be a UUID')
        sender_side = resolve_sender_side(c, to, from_chat, from_side)
        blocked_ag = set(c.get('blocked_antigravity_chats', []))
        if to == 'antigravity' and target_chat in blocked_ag:
            raise ValueError(f'Target Antigravity chat {target_chat} is blocked; refusing to communicate')
        if sender_side == 'antigravity' and from_chat in blocked_ag:
            raise ValueError(f'Sender Antigravity chat {from_chat} is blocked; refusing to communicate')
        if not message.strip() or len(message.encode()) > MAX_MESSAGE:
            raise ValueError('Message must contain 1..16384 UTF-8 bytes; hand off large reports by path')
        path = STATE / (message_id + '.json')
        marker = '[agent-bridge:' + message_id + ']'
        reviewers = c.get('codex_review_chats', [c['codex']] if 'codex' in c else [])
        pooled = to == 'codex' and len(reviewers) > 1 and (chat is None or (retired_target and not successor))
        sender_name = chat_name(sender_side, from_chat) if from_chat else None
        header = direct_header(message_id, from_chat, sender_side, sender_name)
        prior = json.loads(path.read_text()) if path.exists() else None
        if prior and prior.get('routing') in ('review_pool', 'message_pool', 'review_successor') and to == 'codex' and chat == prior.get('requestedChat'):
            target_chat = prior['chat']
        elif not prior and pooled:
            if chat is not None and not is_connectivity_probe(message) and requires_original_reviewer(message):
                raise ValueError('No same-seat successor for this retired reviewer; address the original reviewer by its current chat ID')
            loads = review_queue.snapshot(reviewers)
            target_chat = next_review_chat(reviewers, loads)
        digest = delivery_digest(to, target_chat, message, from_chat, sender_side)
        if prior:
            if prior['digest'] != digest:
                raise ValueError('Message ID already belongs to different content or destination')
            return attach_chat_names(prior)  # Unknown outcomes never trigger automatic resends.
        business_review = pooled and chat is None and is_pool_review(message, review)
        transferable = business_review and from_chat is not None
        assignment = c.get('review_assignment')
        if transferable:
            header = review_header(message_id, from_chat, sender_side)
        if to == 'codex' and target_chat in reviewers and assignment:
            header += '\n' + assignment
        text = header + '\n' + message
        # 1. Preflight before marking this ID as dispatched: refuse nonexistent/empty/busy chats.
        ag = (ag_factory or open_antigravity)() if to == 'antigravity' else None
        ag_transport = getattr(ag, 'transport', None) if ag else None
        ag_roles = ('bridge',) if ag_transport == 'sidecar/agentapi' else ('user', 'bridge')
        snapshot = ag.read(target_chat, require_config=True) if ag else None
        if ag and any(m['role'] in ag_roles and m['text'].startswith(marker) for m in ag_messages(snapshot)):
            raise RuntimeError('Marker already exists remotely; use receipt instead of resending')
        claude_cli = None
        claude_info = None
        claude_lock_fd = None
        try:
            if to == 'codex':
                if not c.get('codex_cli') or not Path(c['codex_cli']).is_file():
                    raise RuntimeError('Desktop Codex runtime CLI not found')
                if not pooled and chat is not None and target_chat != c.get('codex') and not codex_messages(target_chat, last=1):
                    raise RuntimeError('Target Codex chat has no existing local transcript; refusing to invent a chat')
            elif to == 'claude':
                claude_cli = resolve_claude_cli(c)
                claude_info = claude_session_info(target_chat)
                if claude_running_in_ps(target_chat):
                    raise RuntimeError(f'Claude session {target_chat} appears active in another process; refusing concurrent --resume')
                claude_lock_fd = os.open(STATE / f'claude-{target_chat}.lock', os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(claude_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError(f'Claude session {target_chat} is already running a bridge turn; retry with the SAME ID {message_id}')
            receipt = {'id': message_id, 'to': to, 'chat': target_chat, 'digest': digest,
                       'status': 'dispatching', 'createdAt': time.time()}
            if ag_transport:
                receipt['transport'] = ag_transport
            if to == 'claude' and claude_dispatch is dispatch_claude:
                receipt['runStateTracked'] = True
            if chat is not None and chat != target_chat:
                receipt['requestedChat'] = chat
                if successor:
                    receipt['routing'] = 'review_successor'
            if from_chat:
                reply_to = {'side': sender_side, 'chat': from_chat}
                if sender_name:
                    reply_to['chatName'] = sender_name
                receipt['replyTo'] = reply_to
            if pooled:
                receipt['routing'] = 'review_pool' if business_review else 'message_pool'
                if business_review:
                    receipt['reviewLoadAtDispatch'] = loads
                    save(STATE / 'last-review-chat', target_chat)
            if transferable:
                receipt['reviewOwner'] = target_chat
                if assignment:
                    receipt['reviewHeaderVersion'] = 2
            if to == 'codex' and target_chat in c.get('codex_review_chats', []):
                receipt['backgroundServerReady'] = review_daemon_ready(c['codex_cli'], start=True)
            receipt = attach_chat_names(receipt, resolve_reply=False)
            save(path, receipt)
            try:
                if ag:
                    ag.send(target_chat, text, snapshot)
                    receipt['status'] = 'accepted'
                    # 2. Confirm independently in the native transcript history.
                    after = ag.read(target_chat)
                    matches = [m for m in ag_messages(after) if m['role'] in ag_roles and m['text'].startswith(marker)]
                    if matches:
                        receipt.update(status='confirmed', step=matches[-1]['step'])
                    receipt['modelEvidence'] = model_evidence(after)
                    ctx = context_usage(after)
                    if ctx and ctx['warning']:
                        receipt['contextWarning'] = {
                            'promptTokens': ctx['promptTokens'],
                            'threshold': ctx['threshold'],
                            'hint': 'Target Antigravity chat context is large; consider /compact or rotating to a fresh session to avoid costly cache misses.',
                        }
                elif to == 'codex':
                    output = command([c['codex_cli'], 'queue', '--thread', target_chat, '--message', text, '--resume'], timeout=25)
                    receipt.update(status='queued', resumeWarning='warning' in output.lower())
                elif to == 'claude':
                    pid = claude_dispatch(claude_cli, target_chat, claude_info['cwd'], text,
                                          permission_mode=c.get('claude_permission_mode'), lock_fd=claude_lock_fd)
                    receipt.update(status='dispatched', pid=pid)
                else:
                    record = {
                        'id': message_id,
                        'ts': receipt['createdAt'],
                        'role': 'user',
                        'text': text,
                    }
                    if sender_side:
                        record['fromSide'] = sender_side
                    if from_chat:
                        record['fromChat'] = from_chat
                    if sender_name:
                        record['fromName'] = sender_name
                    append_web_inbox(target_chat, record)
                    receipt.update(status='confirmed', transport='web-inbox')
            except Exception as error:
                receipt['status'] = 'unknown'
                receipt['errorType'] = type(error).__name__
                # Never persist upstream bodies, prompts, config or credentials.
            save(path, receipt)
            return receipt
        finally:
            if claude_lock_fd is not None:
                os.close(claude_lock_fd)


def check_receipt(c, message_id):
    if not UUID.fullmatch(message_id):
        raise ValueError('Message ID must be a UUID')
    STATE.mkdir(mode=0o700, exist_ok=True)
    with open(STATE / 'send.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Bridge receipt update in progress; retry later')
        path = STATE / (message_id + '.json')
        if not path.is_file():
            raise RuntimeError(f'Receipt not found for {message_id}')
        r = json.loads(path.read_text())
        marker = '[agent-bridge:' + message_id + ']'
        recipient = r.get('reviewOwner', r['chat'])
        if r['to'] == 'antigravity':
            allowed_roles = ('bridge',) if r.get('transport') == 'sidecar/agentapi' else ('user', 'bridge')
            ag = open_antigravity()
            read_kwargs = {'marker': marker}
            if r.get('transport') == 'sidecar/agentapi':
                read_kwargs['allowed_roles'] = allowed_roles
            msgs = ag_messages(ag.read(r['chat'], **read_kwargs))
        elif r['to'] == 'claude':
            msgs = claude_messages(r['chat'], marker=marker)
            allowed_roles = ('user',)
        elif r['to'] == 'gemini-web':
            msgs = web_messages(r['chat'], marker=marker)
            allowed_roles = ('user',)
        else:
            msgs = codex_messages(recipient, marker=marker)
            allowed_roles = ('user',)
        found = [m for m in msgs if m['role'] in allowed_roles and m['text'].startswith(marker)]
        if found:
            r['status'] = 'confirmed'
            if r['to'] == 'antigravity':
                r['step'] = found[-1]['step']
            if r.get('reviewOffer'):
                r['confirmedChat'] = recipient
            save(path, r)
        return attach_chat_names(r)


def _validate_timeout(timeout):
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Wait timeout must be a finite positive number')


def _transfer_inflight(receipt):
    offer = receipt.get('reviewOffer') or {}
    return bool(offer and 'sourceRemoved' not in offer and not receipt.get('reviewStarted')
                and not receipt.get('reviewFinished') and receipt.get('reviewOwner') == offer.get('to'))


def _iter_new_lines(path, scan_state, deadline, chunk_size=65536):
    """Stream complete newly appended lines in bounded memory, resetting on file replacement or truncation."""
    try:
        st = path.stat()
    except OSError:
        return None, False
    files = scan_state.setdefault('files', {})
    entry = files.get(path)
    same_file = bool(entry and entry['dev'] == st.st_dev and entry['ino'] == st.st_ino and st.st_size >= entry['offset'])
    if same_file and st.st_size == entry['size'] and st.st_mtime_ns == entry['mtime']:
        return (), False
    reset = bool(entry and not same_file)
    if not same_file:
        entry = {'dev': st.st_dev, 'ino': st.st_ino, 'offset': 0, 'size': 0, 'mtime': 0,
                 'buf': bytearray(), 'oversize': False, 'eof': False}
        files[path] = entry
    entry['eof'] = False

    def reader():
        reached_eof = False
        try:
            with path.open('rb') as f:
                f.seek(entry['offset'])
                while True:
                    if deadline is not None and time.monotonic() >= deadline:
                        return
                    chunk = f.read(chunk_size)
                    if not chunk:
                        reached_eof = True
                        return
                    start = 0
                    while True:
                        nl = chunk.find(b'\n', start)
                        if nl == -1:
                            tail = chunk[start:]
                            entry['offset'] += len(tail)
                            if not entry['oversize']:
                                if len(entry['buf']) + len(tail) > MAX_RESPONSE:
                                    entry['buf'].clear()
                                    entry['oversize'] = True
                                else:
                                    entry['buf'].extend(tail)
                            break
                        part = chunk[start:nl + 1]
                        start = nl + 1
                        entry['offset'] += len(part)
                        if entry['oversize']:
                            entry['oversize'] = False
                        elif len(entry['buf']) + len(part) <= MAX_RESPONSE:
                            if entry['buf']:
                                entry['buf'].extend(part)
                                line = bytes(entry['buf'])
                                entry['buf'].clear()
                            else:
                                line = part
                            yield line
                        else:
                            entry['buf'].clear()
        except OSError:
            return
        finally:
            entry['eof'] = reached_eof
            if reached_eof:
                entry['size'] = st.st_size
                entry['mtime'] = st.st_mtime_ns

    return reader(), reset


def _ordered_codex_paths(chat, cstate):
    """Cache segment paths per chat; enumerate history only on initial poll, rotation, or missing active DB."""
    active = review_queue.current_transcript(chat)
    if not cstate['initialized']:
        cstate['initialized'] = True
        cstate['active'] = active
        all_paths = _codex_transcript_paths(chat, include_older=True)
        older = [p for p in all_paths if p != active]
        older.sort(key=lambda p: p.stat().st_mtime_ns if p.is_file() else 0)
        cstate['paths'] = older + ([active] if active and active.is_file() else [])
        return cstate['paths']
    if active and active != cstate['active']:
        prev = cstate['active']
        cstate['active'] = active
        if active.is_file() and active not in cstate['paths']:
            cstate['paths'].append(active)
        out = [p for p in (prev, active) if p and p.is_file()]
        return out
    if active and active.is_file():
        return [active]
    if not cstate['paths']:
        cstate['paths'] = _codex_transcript_paths(chat, include_older=True)
    return cstate['paths']


def _codex_turn_reply(chat, marker, scan_state, deadline=None):
    chats = scan_state.setdefault('codex', {})
    cstate = chats.setdefault(chat, {
        'initialized': False, 'active': None, 'paths': [],
        'found': False, 'current_turn_id': None, 'target_turn_id': None, 'last_final': None, 'result': None,
    })
    if cstate['result'] is not None:
        return cstate['result']
    marker_bytes = marker.encode('utf-8')
    for path in _ordered_codex_paths(chat, cstate):
        lines, reset = _iter_new_lines(path, scan_state, deadline)
        if lines is None:
            continue
        if reset and len(cstate['paths']) <= 1:
            cstate.update(found=False, current_turn_id=None, target_turn_id=None, last_final=None)
        for raw in lines:
            if not cstate['found']:
                if marker_bytes not in raw and b'"task_started"' not in raw and b'"turn_context"' not in raw:
                    continue
            else:
                if (b'"task_complete"' not in raw and b'"turn_aborted"' not in raw and b'"task_aborted"' not in raw
                        and b'"task_started"' not in raw and b'"turn_context"' not in raw
                        and not (b'"response_item"' in raw and b'"assistant"' in raw)):
                    continue
            try:
                d = json.loads(raw)
            except (ValueError, UnicodeError):
                continue
            kind = d.get('type')
            p = d.get('payload') or {}
            if kind == 'turn_context':
                if p.get('turn_id'):
                    cstate['current_turn_id'] = p['turn_id']
                continue
            if kind == 'event_msg':
                ev = p.get('type')
                if ev == 'task_started':
                    if p.get('turn_id'):
                        cstate['current_turn_id'] = p['turn_id']
                    continue
                if cstate['found'] and ev in ('task_complete', 'turn_aborted', 'task_aborted'):
                    ev_tid = p.get('turn_id')
                    target_tid = cstate['target_turn_id']
                    cur_tid = cstate['current_turn_id']
                    if target_tid and ((ev_tid and ev_tid != target_tid) or (not ev_tid and cur_tid and cur_tid != target_tid)):
                        continue
                    if ev == 'task_complete':
                        last_msg = p.get('last_agent_message')
                        reply = last_msg if isinstance(last_msg, str) and last_msg else cstate['last_final']
                        cstate['result'] = ('replied', reply) if reply else ('completed', None)
                    else:
                        cstate['result'] = ('aborted', cstate['last_final'])
                    return cstate['result']
                continue
            if kind == 'response_item' and p.get('type') == 'message':
                role = p.get('role')
                if not cstate['found']:
                    if role == 'user':
                        text = '\n'.join(x.get('text', '') for x in p.get('content', []))
                        if text.startswith(marker):
                            cstate['found'] = True
                            cstate['target_turn_id'] = cstate['current_turn_id']
                            cstate['last_final'] = None
                elif role == 'assistant':
                    if cstate['target_turn_id'] and cstate['current_turn_id'] and cstate['current_turn_id'] != cstate['target_turn_id']:
                        continue
                    if p.get('channel') in (None, 'final') and p.get('phase') != 'commentary':
                        text = '\n'.join(x.get('text', '') for x in p.get('content', []))
                        if text:
                            cstate['last_final'] = text
    return None


def _read_claude_run_status(status_path):
    if not status_path.is_file():
        return None
    rs = json.loads(status_path.read_text())
    return 'failed' if (rs.get('error') or rs.get('exitCode') != 0) else 'ok'


def _claude_turn_reply(chat, marker, message_id, require_run_state=False, deadline=None):
    status_path = STATE / f'claude-run-{message_id}.json'
    run_status = _read_claude_run_status(status_path)
    if run_status is None:
        if claude_busy(chat):
            return None
        # Re-read after observing unlock to avoid TOCTOU with _claude_run saving status before os.close(lock_fd).
        run_status = _read_claude_run_status(status_path)
        if run_status is None and require_run_state:
            return ('failed', None)
    if run_status == 'failed':
        return ('failed', None)
    path = claude_transcript(chat)
    marker_bytes = marker.encode('utf-8')
    found = False
    saw_turn_end = False
    last_assistant = None
    local_state = {}
    lines, _ = _iter_new_lines(path, local_state, deadline)
    if lines is None:
        return None
    for raw in lines:
        if not found and marker_bytes not in raw:
            continue
        if found and b'"assistant"' not in raw and b'"user"' not in raw:
            continue
        try:
            d = json.loads(raw)
        except (ValueError, UnicodeError):
            continue
        if d.get('isMeta') or d.get('type') not in ('user', 'assistant'):
            continue
        m = d.get('message')
        if not isinstance(m, dict) or m.get('role') != d.get('type'):
            continue
        text = _claude_text(m.get('content'))
        if not text:
            continue
        if d['type'] == 'user':
            if not found:
                if text.startswith(marker):
                    found = True
                    last_assistant = None
            else:
                saw_turn_end = True
                break
        elif found:
            last_assistant = text
    reached_eof = bool(local_state.get('files', {}).get(path, {}).get('eof'))
    if not saw_turn_end and not reached_eof:
        return None
    if not found or last_assistant is None:
        return ('exited_without_reply', None)
    return ('replied', last_assistant)


def _ag_turn_reply(chat, marker, scan_state, strict_bridge=False, deadline=None):
    path = Path.home() / '.gemini/antigravity/brain' / chat / '.system_generated/logs/transcript.jsonl'
    chats = scan_state.setdefault('ag', {})
    astate = chats.setdefault(chat, {'found': False, 'open_turn': False, 'result': None})
    if astate['result'] is not None:
        return astate['result']
    lines, reset = _iter_new_lines(path, scan_state, deadline)
    if lines is None:
        return None
    if reset:
        astate.update(found=False, open_turn=False)
    import ag_sidecar
    for raw in lines:
        if b'"PLANNER_RESPONSE"' not in raw and b'"USER_INPUT"' not in raw and b'"SYSTEM_MESSAGE"' not in raw:
            continue
        try:
            row = json.loads(raw)
        except (ValueError, UnicodeError):
            continue
        kind, source = row.get('type'), row.get('source')
        content = row.get('content') or ''
        if not astate['found']:
            if kind == 'SYSTEM_MESSAGE' and source == 'SYSTEM':
                delivery = ag_sidecar.NATIVE_MESSAGE.fullmatch(content)
                if delivery:
                    if delivery[1].startswith(marker):
                        if astate['open_turn']:
                            astate['result'] = ('superseded', None)
                            return astate['result']
                        astate['found'] = True
                    astate['open_turn'] = True
            elif kind == 'USER_INPUT' and source == 'USER_EXPLICIT':
                unwrapped = content
                if unwrapped.startswith('<USER_REQUEST>') and '</USER_REQUEST>' in unwrapped:
                    unwrapped = unwrapped.split('</USER_REQUEST>', 1)[0][len('<USER_REQUEST>'):].strip()
                if not strict_bridge and unwrapped.startswith(marker):
                    if astate['open_turn']:
                        astate['result'] = ('superseded', None)
                        return astate['result']
                    astate['found'] = True
                astate['open_turn'] = True
            elif kind == 'PLANNER_RESPONSE' and source == 'MODEL':
                if content.strip() and not row.get('tool_calls'):
                    astate['open_turn'] = False
            continue
        if kind == 'PLANNER_RESPONSE' and source == 'MODEL':
            if content.strip() and not row.get('tool_calls'):
                astate['result'] = ('replied', content)
                return astate['result']
        elif kind == 'USER_INPUT' and source == 'USER_EXPLICIT':
            astate['result'] = ('superseded', None)
            return astate['result']
        elif kind == 'SYSTEM_MESSAGE' and source == 'SYSTEM':
            delivery = ag_sidecar.NATIVE_MESSAGE.fullmatch(content)
            if delivery and not delivery[1].startswith(marker):
                astate['result'] = ('superseded', None)
                return astate['result']
    return None


def wait_reply(c, message_id, timeout=CLAUDE_RUN_TIMEOUT, poll_interval=1.0):
    """Wait until the target session finishes its turn for message_id and return receipt + reply."""
    if not UUID.fullmatch(message_id):
        raise ValueError('Message ID must be a UUID')
    _validate_timeout(timeout)
    path = STATE / (message_id + '.json')
    if not path.is_file():
        raise RuntimeError(f'Receipt not found for {message_id}')
    marker = '[agent-bridge:' + message_id + ']'
    started = time.monotonic()
    deadline = started + timeout
    scan_state = {}
    while True:
        r = json.loads(path.read_text())
        side = r['to']
        if side == 'gemini-web':
            raise ValueError('wait is not supported for gemini-web targets; Gemini Web replies arrive via inbound bridge send')
        recipient = r.get('reviewOwner', r['chat'])
        outcome = None
        if not _transfer_inflight(r):
            if side == 'codex':
                outcome = _codex_turn_reply(recipient, marker, scan_state, deadline=deadline)
            elif side == 'claude':
                outcome = _claude_turn_reply(recipient, marker, message_id,
                                             require_run_state=bool(r.get('runStateTracked')),
                                             deadline=deadline)
            else:
                outcome = _ag_turn_reply(recipient, marker, scan_state,
                                         strict_bridge=(r.get('transport') == 'sidecar/agentapi'),
                                         deadline=deadline)
        if outcome is not None:
            wait_status, reply = outcome
            try:
                with send_lock(2, 'Receipt lock busy'):
                    latest = json.loads(path.read_text())
                    latest_owner = latest.get('reviewOwner', latest['chat'])
                    if latest_owner != recipient or _transfer_inflight(latest):
                        outcome = None
                    else:
                        if wait_status in ('replied', 'completed', 'aborted') and latest.get('status') != 'confirmed':
                            latest['status'] = 'confirmed'
                            if latest.get('reviewOffer'):
                                latest['confirmedChat'] = recipient
                            save(path, latest)
                        r = latest
            except RuntimeError:
                outcome = None
            if outcome is not None:
                out = attach_chat_names(r)
                out['waitStatus'] = wait_status
                out['waitedSeconds'] = round(time.monotonic() - started, 2)
                if reply is not None:
                    out['reply'] = reply
                return out
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            out = attach_chat_names(r)
            out['waitStatus'] = 'timeout'
            out['waitedSeconds'] = round(time.monotonic() - started, 2)
            return out
        time.sleep(min(poll_interval, remaining))


def pull_review(c, dest):
    """Called under the send lock by an available reviewer. The native destination is durable before source removal."""
    pool = c['codex_review_chats']
    loads = review_queue.snapshot(pool)
    if loads[dest]['archived'] or loads[dest]['queued'] != 0:
        return {'action': 'local_queue_or_unknown'}
    peers = sorted(
        (chat for chat in pool if chat != dest and not loads[chat]['archived']
         and loads[chat]['queued'] and loads[chat]['queued'] + (loads[chat]['active'] or 0) > 1),
        key=lambda chat: (loads[chat]['queued'] + (loads[chat]['active'] or 0), loads[chat]['queued']),
        reverse=True,
    )
    for source, item, text in review_queue.pending(peers) if peers else ():
        match = re.match(r'^\[agent-bridge:([a-f0-9-]{36})\]', text)
        if not match or not UUID.fullmatch(match[1]):
            continue
        mid = match[1]
        path = STATE / (mid + '.json')
        if not path.exists():
            continue
        r = json.loads(path.read_text())
        reply_to = r.get('replyTo', {})
        author = reply_to.get('chat')
        author_side = reply_to.get('side', 'antigravity')
        offer = r.get('reviewOffer', {})
        if (r.get('to') != 'codex' or r.get('routing') != 'review_pool' or not author
                or (author_side == 'antigravity' and author in c.get('blocked_antigravity_chats', []))
                or r.get('id') != mid or r.get('chat') != source or r.get('reviewOwner') != source
                or r.get('reviewStarted') or (offer and (offer['to'] != dest or 'sourceRemoved' in offer))
                or r.get('status') not in ('queued', 'confirmed')):
            continue
        prefix = review_header(mid, author, author_side) + '\n'
        if r.get('reviewHeaderVersion') == 2:
            assignment = c.get('review_assignment')
            if not assignment:
                continue
            prefix += assignment + '\n'
        if not text.startswith(prefix) or delivery_digest('codex', source, text[len(prefix):], author, author_side) != r['digest']:
            continue
        # Indeterminate add/crash keeps the original as owner; copied messages must pass review-start.
        r['reviewOffer'] = {'to': dest, 'sourceItem': item}
        save(path, r)
        review_queue.add_copy(c['codex_cli'], dest, mid, text)
        previous_status = r['status']
        r['reviewOwner'] = dest
        r['status'] = 'queued'
        save(path, r)
        deleted = review_queue.remove_original(c['codex_cli'], source, item)
        if not deleted:
            # Source was already dequeued. The target copy will skip at review-start.
            r['reviewOwner'] = source
            r['status'] = previous_status
        r['reviewOffer']['sourceRemoved'] = deleted
        r = attach_chat_names(r)
        save(path, r)
        out = {'action': 'pulled' if deleted else 'source_dequeued', 'id': mid, 'from': source, 'to': dest}
        from_name = chat_name('codex', source)
        to_name = chat_name('codex', dest)
        if from_name:
            out['fromName'] = from_name
        if to_name:
            out['toName'] = to_name
        if isinstance(r.get('replyTo'), dict):
            out['replyTo'] = r['replyTo']
        return out
    return {'action': 'no_work'}


def review_action(c, action, message_id, chat, reload_config=False):
    with send_lock(5, 'Bridge busy; retry the same review operation'):
        if reload_config:
            c = config()
        if chat not in c.get('codex_review_chats', []):
            raise ValueError('Run this command inside a configured Codex reviewer chat')
        if action == 'review-pull':
            return pull_review(c, chat)
        if not UUID.fullmatch(message_id):
            raise ValueError('Invalid review message ID')
        path = STATE / (message_id + '.json')
        r = attach_chat_names(json.loads(path.read_text()))

        def review_result(kind, owner):
            res = {'action': kind, 'owner': owner}
            owner_name = chat_name('codex', owner) if owner else None
            if owner_name:
                res['ownerName'] = owner_name
            if isinstance(r.get('replyTo'), dict):
                res['replyTo'] = r['replyTo']
            return res

        if r.get('reviewOwner') != chat or r.get('reviewFinished'):
            return review_result('skip', r.get('reviewOwner'))
        if action == 'review-start':
            if r.get('reviewStarted'):
                return review_result('already_started', chat)
            offer = r.get('reviewOffer', {})
            if offer.get('to') == chat and 'sourceRemoved' not in offer:
                # The destination queue and owner were committed before a crash or lost delete response.
                # The source also checks this owner, so a repeated/missing deletion cannot start two reviews.
                try:
                    offer['sourceRemoved'] = review_queue.remove_original(c['codex_cli'], r['chat'], offer['sourceItem'])
                except (TimeoutError, OSError, RuntimeError, ValueError, KeyError):
                    offer['cleanup'] = 'unconfirmed'
            r['reviewStarted'] = time.time()
            save(path, r)
            return review_result('start', chat)
        if not r.get('reviewStarted'):
            raise ValueError('This review has not started')
        r['reviewFinished'] = time.time()
        save(path, r)
        return {'action': 'finished', 'next': pull_review(c, chat)}


def _parse_node_version(raw):
    m = re.match(r'^v?(\d+)\.(\d+)\.(\d+)', (raw or '').strip())
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def _find_node():
    """Find a Node.js binary matching gemini-mcp engines (>=22.19 <27), checking PATH then nvm."""
    candidates = []
    from_path = shutil.which('node')
    if from_path:
        candidates.append(Path(from_path))
    nvm_dir = Path.home() / '.nvm/versions/node'
    if nvm_dir.is_dir():
        nvm_nodes = sorted(
            nvm_dir.glob('v*/bin/node'),
            key=lambda p: _parse_node_version(p.parent.parent.name) or (0, 0, 0),
            reverse=True,
        )
        candidates.extend(nvm_nodes)
    seen, found_versions = set(), []
    for cand in candidates:
        key = str(cand)
        if key in seen or not cand.is_file():
            continue
        seen.add(key)
        try:
            ver_str = run([key, '-v'], timeout=5).strip()
        except (OSError, subprocess.SubprocessError):
            continue
        ver = _parse_node_version(ver_str)
        if ver:
            found_versions.append(ver_str)
            if (22, 19, 0) <= ver < (27, 0, 0):
                return key
    detail = f' (found: {", ".join(found_versions)})' if found_versions else ''
    raise RuntimeError(f'Gemini Web MCP requires Node.js >= 22.19 (< 27){detail}')


def _load_optional_config():
    cfg_path = ROOT / 'config.json'
    try:
        loaded = json.loads(cfg_path.read_text(encoding='utf-8'))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def auto_update_enabled(c=None):
    if os.environ.get('AGENT_CHAT_BRIDGE_NO_AUTO_UPDATE', '').strip().lower() in ('1', 'true', 'yes', 'on'):
        return False
    if isinstance(c, dict) and c.get('auto_update') is False:
        return False
    return True


def auto_update_interval():
    raw = os.environ.get('AGENT_CHAT_BRIDGE_UPDATE_INTERVAL', '').strip()
    if raw:
        try:
            val = float(raw)
            if val >= 10:
                return val
        except ValueError:
            pass
    return float(DEFAULT_AUTO_UPDATE_INTERVAL)


def read_update_state():
    path = STATE / 'update-state.json'
    try:
        loaded = json.loads(path.read_text(encoding='utf-8'))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_update_state(state):
    try:
        save(STATE / 'update-state.json', state)
    except OSError:
        pass


def _update_lock_busy():
    lock_path = STATE / 'update.lock'
    if not lock_path.exists():
        return False
    try:
        with open(lock_path, 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lock, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


GIT_ENV_STRIP = (
    'GIT_DIR',
    'GIT_WORK_TREE',
    'GIT_INDEX_FILE',
    'GIT_OBJECT_DIRECTORY',
    'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'GIT_COMMON_DIR',
    'GIT_PREFIX',
)


def _rebuild_gemini_mcp(install_deps=False):
    node_bin = _find_node()
    node_dir = str(Path(node_bin).parent)
    env = os.environ.copy()
    env['PATH'] = node_dir + os.pathsep + env.get('PATH', '')
    if install_deps:
        pm = (shutil.which('pnpm', path=env['PATH']) if (GEMINI_MCP_DIR / 'pnpm-lock.yaml').is_file() else None) or shutil.which('npm', path=env['PATH'])
        if not pm:
            raise RuntimeError('npm or pnpm is required to install gemini-mcp dependencies')
        proc = subprocess.run([pm, 'install'], cwd=GEMINI_MCP_DIR, env=env, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or 'gemini-mcp install failed').strip()[-300:])
    tsc_js = GEMINI_MCP_DIR / 'node_modules/typescript/bin/tsc'
    tsc_bin = GEMINI_MCP_DIR / 'node_modules/.bin/tsc'
    if tsc_js.is_file():
        tsc_cmd = [node_bin, str(tsc_js)]
    elif tsc_bin.is_file():
        tsc_cmd = [str(tsc_bin)]
    else:
        raise RuntimeError('typescript compiler not found in gemini-mcp/node_modules')
    # Compile into a sibling staging dir first so a failed build never deletes or touches live dist/.
    staging = GEMINI_MCP_DIR / f'.dist-staging-{os.getpid()}'
    backup = GEMINI_MCP_DIR / f'.dist-backup-{os.getpid()}'
    dist_dir = GEMINI_MCP_DIR / 'dist'
    shutil.rmtree(staging, ignore_errors=True)
    shutil.rmtree(backup, ignore_errors=True)
    try:
        proc = subprocess.run(
            [*tsc_cmd, '-p', 'tsconfig.build.json', '--outDir', str(staging)],
            cwd=GEMINI_MCP_DIR, env=env, capture_output=True, text=True, timeout=120,
        )
        if proc.returncode != 0 or not (staging / 'cli.js').is_file():
            raise RuntimeError((proc.stderr or proc.stdout or 'gemini-mcp build failed').strip()[-300:])
        moved_old = False
        if dist_dir.exists():
            os.replace(dist_dir, backup)
            moved_old = True
        try:
            os.replace(staging, dist_dir)
        except OSError:
            if moved_old and backup.exists() and not dist_dir.exists():
                os.replace(backup, dist_dir)
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(backup, ignore_errors=True)


def _run_git(args, timeout=20):
    env = os.environ.copy()
    for key in GIT_ENV_STRIP:
        env.pop(key, None)
    env['GIT_TERMINAL_PROMPT'] = '0'
    return subprocess.run(['git', *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout, check=True).stdout


def update_repo(c=None, check_only=False, git_runner=None, rebuild_fn=None):
    """Safely check or fast-forward update a git-cloned installation without clobbering local work."""
    if not (ROOT / '.git').exists():
        return {'status': 'skipped', 'reason': 'not_git_repo'}
    STATE.mkdir(mode=0o700, exist_ok=True)
    git_cmd = git_runner or _run_git
    now = time.time()
    prev = read_update_state()

    with open(STATE / 'update.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'busy', 'message': 'Another bridge update is already in progress'}
        try:
            toplevel = Path(git_cmd(['rev-parse', '--show-toplevel'], timeout=5).strip()).resolve()
            if toplevel != ROOT.resolve():
                return {'status': 'skipped', 'reason': 'worktree_mismatch'}
            dirty = git_cmd(['status', '--porcelain', '--untracked-files=no'], timeout=10).strip()
            if dirty:
                state = {**prev, 'status': 'dirty', 'lastCheckAt': now,
                         'message': 'Local tracked changes present; skipping auto-update'}
                _save_update_state(state)
                return state
            git_cmd(['fetch', '--quiet'], timeout=20)
            head = git_cmd(['rev-parse', 'HEAD'], timeout=5).strip()
            try:
                upstream = git_cmd(['rev-parse', '@{u}'], timeout=5).strip()
            except (OSError, subprocess.SubprocessError):
                state = {**prev, 'status': 'skipped', 'reason': 'no_upstream',
                         'commit': head[:12], 'lastCheckAt': now}
                _save_update_state(state)
                return state

            pending_rebuild = bool(prev.get('pendingMcpRebuild'))
            pending_install = bool(prev.get('pendingMcpInstall'))
            prev_restarts = [r for r in prev.get('restartRequired', []) if isinstance(r, str)]
            mcp_installed = (GEMINI_MCP_DIR / 'node_modules').is_dir() or (GEMINI_MCP_DIR / 'dist/cli.js').is_file()
            if head == upstream:
                if pending_rebuild:
                    if check_only:
                        state = {**prev, 'status': 'repair_needed', 'commit': head[:12], 'lastCheckAt': now}
                        _save_update_state(state)
                        return state
                    install_needed = pending_install or not (GEMINI_MCP_DIR / 'node_modules').is_dir()
                    try:
                        (rebuild_fn or _rebuild_gemini_mcp)(install_deps=install_needed)
                    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                        state = {
                            **prev,
                            'status': 'partial',
                            'commit': head[:12],
                            'geminiMcpRebuilt': False,
                            'pendingMcpRebuild': True,
                            'pendingMcpInstall': install_needed,
                            'geminiMcpBuildError': str(e)[:300],
                            'lastCheckAt': now,
                        }
                        _save_update_state(state)
                        return state
                    restarts = []
                    if (GEMINI_MCP_DIR / 'dist/cli.js').is_file():
                        restarts.append('gemini-web')
                    for r in prev_restarts:
                        if r not in restarts:
                            restarts.append(r)
                    state = {
                        'status': 'updated',
                        'from': prev.get('from', head[:12]),
                        'commit': head[:12],
                        'changedCount': prev.get('changedCount', 0),
                        'geminiMcpRebuilt': True,
                        'restartRequired': restarts,
                        'lastCheckAt': now,
                        'lastUpdateAt': now,
                    }
                    _save_update_state(state)
                    return state
                state = {**prev, 'status': 'up_to_date', 'commit': head[:12], 'lastCheckAt': now}
                for stale in ('error', 'message', 'geminiMcpBuildError', 'pendingMcpRebuild', 'pendingMcpInstall'):
                    state.pop(stale, None)
                _save_update_state(state)
                return state

            counts = git_cmd(['rev-list', '--left-right', '--count', f'{head}...{upstream}'], timeout=5).strip().split()
            ahead, behind = (int(counts[0]), int(counts[1])) if len(counts) == 2 else (0, 0)
            if ahead > 0:
                state = {**prev, 'status': 'diverged', 'commit': head[:12], 'upstream': upstream[:12],
                         'ahead': ahead, 'behind': behind, 'lastCheckAt': now}
                _save_update_state(state)
                return state
            if check_only:
                state = {**prev, 'status': 'update_available', 'commit': head[:12], 'upstream': upstream[:12],
                         'behind': behind, 'lastCheckAt': now}
                _save_update_state(state)
                return state

            changed = [line.strip() for line in git_cmd(['diff', '--name-only', head, upstream], timeout=10).splitlines() if line.strip()]
            mcp_changed = any(f.startswith('gemini-mcp/') for f in changed)
            need_mcp_rebuild = (mcp_changed and mcp_installed) or pending_rebuild
            sidecar_changed = 'ag_sidecar.py' in changed
            deps_changed = (
                pending_install
                or (need_mcp_rebuild and not (GEMINI_MCP_DIR / 'node_modules').is_dir())
                or any(
                    f in ('gemini-mcp/package.json', 'gemini-mcp/package-lock.json', 'gemini-mcp/pnpm-lock.yaml')
                    for f in changed
                )
            )
            restarts = [r for r in prev_restarts if pending_rebuild and r == 'antigravity-sidecar']
            if sidecar_changed and 'antigravity-sidecar' not in restarts:
                restarts.append('antigravity-sidecar')
            if need_mcp_rebuild:
                # Durably persist pendingMcpRebuild BEFORE fast-forwarding so unwritable state fails closed without advancing HEAD.
                save(STATE / 'update-state.json', {
                    'status': 'partial',
                    'from': head[:12],
                    'commit': upstream[:12],
                    'changedCount': len(changed),
                    'geminiMcpRebuilt': False,
                    'pendingMcpRebuild': True,
                    'pendingMcpInstall': deps_changed,
                    'restartRequired': restarts,
                    'lastCheckAt': now,
                    'lastUpdateAt': now,
                })
            git_cmd(['merge', '--ff-only', '--quiet', upstream], timeout=20)
            rebuilt = False
            build_error = None
            if need_mcp_rebuild:
                try:
                    (rebuild_fn or _rebuild_gemini_mcp)(install_deps=deps_changed)
                    rebuilt = True
                except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                    build_error = str(e)[:300]
            if rebuilt and (GEMINI_MCP_DIR / 'dist/cli.js').is_file() and 'gemini-web' not in restarts:
                restarts.insert(0, 'gemini-web')
            state = {
                'status': 'partial' if build_error else 'updated',
                'from': head[:12],
                'commit': upstream[:12],
                'changedCount': len(changed),
                'geminiMcpRebuilt': rebuilt,
                'restartRequired': restarts,
                'lastCheckAt': now,
                'lastUpdateAt': now,
            }
            if build_error:
                state['geminiMcpBuildError'] = build_error
                state['pendingMcpRebuild'] = True
                state['pendingMcpInstall'] = deps_changed
            _save_update_state(state)
            return state
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            detail = getattr(e, 'stderr', None) or str(e)
            state = {**prev, 'status': 'error', 'lastCheckAt': now, 'error': str(detail).strip()[:240]}
            _save_update_state(state)
            return state


def maybe_spawn_auto_update(c=None, spawner=None):
    """Non-blocking periodic background update trigger (at most once per interval)."""
    if not (ROOT / '.git').exists() or not auto_update_enabled(c):
        return False
    now = time.time()
    interval = auto_update_interval()
    prev_check = float(read_update_state().get('lastCheckAt') or 0)
    stamp = STATE / 'update.stamp'
    try:
        prev_check = max(prev_check, stamp.stat().st_mtime)
    except OSError:
        pass
    if now - prev_check < interval:
        return False
    try:
        STATE.mkdir(mode=0o700, exist_ok=True)
        stamp.touch(mode=0o600, exist_ok=True)
        os.utime(stamp, (now, now))
    except OSError:
        return False
    env = os.environ.copy()
    cmd = [sys.executable, str(Path(__file__).resolve()), '_auto-update']
    if spawner is not None:
        spawner(cmd, env=env)
        return True
    if STATE != ROOT / 'receipts':
        return False
    if hasattr(os, 'posix_spawn'):
        os.posix_spawn(
            sys.executable,
            cmd,
            env,
            file_actions=[
                (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
                (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
                (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0),
            ],
        )
        return True
    subprocess.Popen(
        cmd,
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    return True


def _read_runtime_target(runtime_file, expected_pid):
    try:
        data = json.loads(runtime_file.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('pid') != expected_pid:
            return None
        host = str(data.get('host') or '127.0.0.1').strip()
        port = data.get('port')
        if not isinstance(port, int) or not (1 <= port <= 65535):
            return None
        if host in ('0.0.0.0', '::'):
            host = '127.0.0.1'
        return host, port
    except (OSError, ValueError):
        return None


def _is_healthz_idle(host, port, expected_pid=None):
    """Fail-closed reload gate: returns True only when this exact instance confirms idleForReload."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    host_part = f'[{host}]' if ':' in host and not host.startswith('[') else host
    url = f'http://{host_part}:{port}/healthz'
    try:
        with opener.open(url, timeout=2) as resp:
            if getattr(resp, 'status', 200) != 200:
                return False
            data = json.loads(resp.read().decode('utf-8'))
        if not isinstance(data, dict) or data.get('ok') is not True:
            return False
        if expected_pid is not None and data.get('pid') != expected_pid:
            return False
        return data.get('idleForReload') is True
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
        return False


def _file_mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _serve_gemini_web_supervised(node_bin, cmd, env, extra_args):
    """Run gemini-mcp serve with background auto-updates and fail-closed idle hot-reload."""
    dist_cli = GEMINI_MCP_DIR / 'dist/cli.js'
    bridge_file = Path(__file__).resolve()
    runtime_file = Path(tempfile.gettempdir()) / f'agent-chat-bridge-serve-{os.getpid()}.json'
    stop = False
    current_child = None

    def handle_stop(signum, _frame):
        nonlocal stop
        stop = True
        if current_child is not None and current_child.poll() is None:
            try:
                current_child.send_signal(signum)
            except OSError:
                pass

    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)

    try:
        while not stop:
            runtime_file.unlink(missing_ok=True)
            child_env = {**env, 'DEVSPACE_RUNTIME_FILE': str(runtime_file)}
            launch_dist_mtime = _file_mtime(dist_cli)
            launch_bridge_mtime = _file_mtime(bridge_file)
            current_child = subprocess.Popen(cmd, cwd=GEMINI_MCP_DIR, env=child_env)
            pending_reload = None

            while not stop:
                rc = current_child.poll()
                if rc is not None:
                    return rc
                try:
                    maybe_spawn_auto_update(_load_optional_config())
                except OSError:
                    pass
                now = time.time()
                cur_bridge_mtime = _file_mtime(bridge_file)
                cur_dist_mtime = _file_mtime(dist_cli)
                if not _update_lock_busy() and not read_update_state().get('pendingMcpRebuild') and dist_cli.is_file():
                    if cur_bridge_mtime > launch_bridge_mtime and now - cur_bridge_mtime >= 1.0:
                        pending_reload = 'bridge'
                    elif pending_reload != 'bridge' and cur_dist_mtime > launch_dist_mtime and now - cur_dist_mtime >= 1.0:
                        pending_reload = 'mcp'
                if pending_reload and not _update_lock_busy() and not read_update_state().get('pendingMcpRebuild'):
                    target = _read_runtime_target(runtime_file, current_child.pid)
                    if target is not None and _is_healthz_idle(target[0], target[1], current_child.pid):
                        break
                time.sleep(2.0)

            if stop:
                break

            if current_child.poll() is None:
                try:
                    current_child.terminate()
                    current_child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    current_child.kill()
                    current_child.wait(timeout=5)
                except OSError:
                    pass

            if stop:
                break

            if pending_reload == 'bridge':
                runtime_file.unlink(missing_ok=True)
                os.execvpe(sys.executable, [sys.executable, str(bridge_file), 'gemini-web', 'serve', *extra_args], os.environ)

        if current_child is not None and current_child.poll() is None:
            try:
                current_child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                current_child.kill()
                current_child.wait(timeout=5)
        return 0
    finally:
        runtime_file.unlink(missing_ok=True)


def run_gemini_web(action, extra_args=()):
    """Manage the bundled gemini-mcp server with AGENT_CHAT_BRIDGE_BIN bound to this bridge.py."""
    if not (GEMINI_MCP_DIR / 'package.json').is_file():
        raise RuntimeError(f'Bundled gemini-mcp directory not found at {GEMINI_MCP_DIR}')
    extra_list = list(extra_args)
    no_auto = False
    if action == 'serve' and '--no-auto-update' in extra_list:
        extra_list = [a for a in extra_list if a != '--no-auto-update']
        no_auto = True
    node_bin = _find_node()
    node_dir = str(Path(node_bin).parent)
    env = os.environ.copy()
    env['PATH'] = node_dir + os.pathsep + env.get('PATH', '')
    if (ROOT / 'config.json').is_file() or not (Path.home() / '.local/bin/agent-chat-bridge').exists():
        env.setdefault('AGENT_CHAT_BRIDGE_BIN', str(Path(__file__).resolve()))
    dist_cli = GEMINI_MCP_DIR / 'dist/cli.js'

    silence_import = str(GEMINI_MCP_DIR / 'bin/silence-sqlite-warning.js')

    if action == 'setup':
        if not (GEMINI_MCP_DIR / 'node_modules').is_dir():
            pm = shutil.which('pnpm', path=env['PATH']) or shutil.which('npm', path=env['PATH'])
            if not pm:
                raise RuntimeError('npm or pnpm is required to install gemini-mcp dependencies')
            install_proc = subprocess.run([pm, 'install'], cwd=GEMINI_MCP_DIR, env=env)
            if install_proc.returncode != 0:
                return install_proc.returncode
        npm_bin = shutil.which('npm', path=env['PATH'])
        if not npm_bin:
            raise RuntimeError('npm is required to build gemini-mcp')
        build_proc = subprocess.run([npm_bin, 'run', 'build'], cwd=GEMINI_MCP_DIR, env=env)
        if build_proc.returncode != 0:
            return build_proc.returncode
        proc = subprocess.run(
            [node_bin, '--import', silence_import, str(dist_cli), 'init', *extra_list],
            cwd=GEMINI_MCP_DIR, env=env,
        )
        return proc.returncode

    if not dist_cli.is_file():
        raise RuntimeError('Gemini Web MCP is not built yet; run: agent-chat-bridge gemini-web setup --public-url https://<your-tunnel-host>')

    cmd = [node_bin, '--import', silence_import, str(dist_cli), action, *extra_list]
    if action == 'serve':
        if no_auto or not auto_update_enabled(_load_optional_config()):
            env['AGENT_CHAT_BRIDGE_NO_AUTO_UPDATE'] = '1'
            os.chdir(GEMINI_MCP_DIR)
            os.execvpe(node_bin, cmd, env)
        return _serve_gemini_web_supervised(node_bin, cmd, env, extra_list)
    proc = subprocess.run(cmd, cwd=GEMINI_MCP_DIR, env=env)
    return proc.returncode


def main():
    """Parse CLI subcommands and print JSON results."""
    if len(sys.argv) >= 6 and sys.argv[1] == '_claude-run':
        _claude_run(sys.argv[2:])
        return
    if len(sys.argv) >= 2 and sys.argv[1] == '_auto-update':
        with contextlib.suppress(OSError):
            os.setsid()
        with contextlib.suppress(OSError):
            os.chdir(ROOT)
        c = _load_optional_config()
        if auto_update_enabled(c):
            update_repo(c)
        return
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    doc = sub.add_parser('doctor')
    doc.add_argument('--ag-chat', default=None)
    doc.add_argument('--codex-chat', default=None)
    doc.add_argument('--claude-chat', default=None)
    mdl = sub.add_parser('model'); mdl.add_argument('--chat', default=None)
    rd = sub.add_parser('read'); rd.add_argument('--side', choices=SIDES, required=True)
    rd.add_argument('--chat', default=None); rd.add_argument('--last', type=int, default=4)
    sd = sub.add_parser('send'); sd.add_argument('--to', choices=SIDES, required=True)
    sd.add_argument('--chat', default=None); sd.add_argument('--from-chat', default=None)
    sd.add_argument('--from-side', choices=SIDES, default=None)
    sd.add_argument('--review', action='store_true', help='Mark a pooled handoff as a transferable code review')
    sd.add_argument('--wait', action='store_true', help='Wait for the target session to finish its turn and print the reply (enables shell-completion wakeup without a return sidecar)')
    sd.add_argument('--wait-timeout', type=float, default=CLAUDE_RUN_TIMEOUT)
    body = sd.add_mutually_exclusive_group(required=True); body.add_argument('--message'); body.add_argument('--file', type=Path)
    sd.add_argument('--id', default=None)
    rc = sub.add_parser('receipt'); rc.add_argument('id')
    wt = sub.add_parser('wait'); wt.add_argument('id'); wt.add_argument('--timeout', type=float, default=CLAUDE_RUN_TIMEOUT)
    for name in ('review-start', 'review-finish', 'review-pull'):
        cmd = sub.add_parser(name)
        if name != 'review-pull':
            cmd.add_argument('id')
    gw = sub.add_parser('gemini-web', help='Manage the bundled Gemini Web Custom MCP server (setup/serve/doctor/config)')
    gw.add_argument('gw_action', choices=('setup', 'serve', 'doctor', 'config'))
    gw.add_argument('gw_args', nargs=argparse.REMAINDER)
    upd = sub.add_parser('update', help='Check or fast-forward update agent-chat-bridge from git upstream')
    upd.add_argument('--check', action='store_true', help='Check for upstream updates without modifying local files')
    args = parser.parse_args()
    if args.action == 'gemini-web':
        code = run_gemini_web(args.gw_action, args.gw_args)
        if code:
            sys.exit(code)
        return
    if args.action == 'update':
        result = update_repo(_load_optional_config(), check_only=args.check)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result.get('status') in ('error', 'partial'):
            sys.exit(1)
        return
    c = config()
    if args.action == 'doctor':
        result = {'uiAutomation': False}
        if args.ag_chat is not None or 'antigravity' in c:
            ag_chat = resolve_chat(c, 'antigravity', args.ag_chat)
            ag = open_antigravity(); s = ag.read(ag_chat, last=1, require_config=True)
            ag_info = {'version': ag.version, 'chat': ag_chat, 'status': s.get('status'),
                       'contextUsage': context_usage(s),
                       'transport': getattr(ag, 'transport', 'sidecar/agentapi')}
            ag_name = chat_name('antigravity', ag_chat)
            if ag_name:
                ag_info['chatName'] = ag_name
            result['antigravity'] = ag_info
            result['modelEvidence'] = model_evidence(s)
            result['readStats'] = s.get('_readStats')
        if args.codex_chat is not None or 'codex' in c:
            if not c.get('codex_cli') or not Path(c['codex_cli']).is_file():
                raise RuntimeError('Desktop Codex runtime CLI not found')
            cx_chat = resolve_chat(c, 'codex', args.codex_chat)
            help_text = run([c['codex_cli'], 'queue', '--help'])
            if args.codex_chat is not None and cx_chat != c.get('codex'):
                codex_messages(cx_chat, last=1)
            reviewers = c.get('codex_review_chats', [c['codex']] if 'codex' in c else [cx_chat])
            review_load = review_queue.snapshot(reviewers)
            for reviewer_id, info in review_load.items():
                reviewer_name = chat_name('codex', reviewer_id)
                if reviewer_name:
                    info['name'] = reviewer_name
            cx_info = {'chat': cx_chat, 'queueSupported': '--thread' in help_text,
                       'reviewChats': reviewers, 'reviewLoad': review_load}
            if c.get('codex_review_chats'):
                cx_info['backgroundServerReady'] = review_daemon_ready(c['codex_cli'])
            cx_name = chat_name('codex', cx_chat)
            if cx_name:
                cx_info['chatName'] = cx_name
            result['codex'] = cx_info
        if args.claude_chat is not None or 'claude' in c:
            cl_chat = resolve_chat(c, 'claude', args.claude_chat)
            cli = resolve_claude_cli(c)
            info = claude_session_info(cl_chat)
            result['claude'] = {'chat': cl_chat, 'cli': cli, 'cwd': info['cwd'],
                                'model': info['model'], 'busy': claude_busy(cl_chat)}
        if 'gemini-web' in c:
            web_chat = resolve_chat(c, 'gemini-web')
            result['geminiWeb'] = {'chat': web_chat, 'transport': 'web-inbox',
                                   'chatName': chat_name('gemini-web', web_chat)}
        upd_state = read_update_state()
        if (ROOT / '.git').exists() or upd_state:
            result['update'] = {'autoUpdate': auto_update_enabled(c), **upd_state}
    elif args.action == 'model':
        result = model_evidence(open_antigravity().read(resolve_chat(c, 'antigravity', args.chat), last=1))
    elif args.action == 'read':
        if not 1 <= args.last <= 20:
            raise ValueError('last must be 1..20')
        target_chat = resolve_chat(c, args.side, args.chat)
        if args.side == 'antigravity':
            msgs = ag_messages(open_antigravity().read(target_chat, last=args.last))
        elif args.side == 'claude':
            msgs = claude_messages(target_chat, last=args.last)
        elif args.side == 'gemini-web':
            msgs = web_messages(target_chat, last=args.last)
        else:
            msgs = codex_messages(target_chat, last=args.last)
        result = msgs[-args.last:]
    elif args.action == 'receipt':
        result = check_receipt(c, args.id)
    elif args.action == 'wait':
        result = wait_reply(c, args.id, timeout=args.timeout)
    elif args.action.startswith('review-'):
        result = review_action(c, args.action, getattr(args, 'id', None), os.environ.get('CODEX_THREAD_ID'), reload_config=True)
    else:
        if args.wait:
            if args.to == 'gemini-web':
                raise ValueError('wait is not supported for gemini-web targets; Gemini Web replies arrive via inbound bridge send')
            _validate_timeout(args.wait_timeout)
        text = args.file.read_text() if args.file else args.message
        from_chat, from_side = args.from_chat, args.from_side
        auto_web_channel = None
        if (args.to != 'gemini-web' and from_chat is None and from_side in (None, 'gemini-web')
                and os.environ.get('AGENT_CHAT_BRIDGE_DEFAULT_FROM_SIDE', '').strip() == 'gemini-web'):
            ch_name, ch_uuid, ch_label = web_channel_uuid(default_web_channel_name())
            if ch_label:
                register_web_channel(ch_uuid, ch_label)
            from_chat, from_side, auto_web_channel = ch_uuid, 'gemini-web', ch_name
        result = send(c, args.to, text, args.id or str(uuid.uuid4()), chat=args.chat,
                      from_chat=from_chat, review=args.review, from_side=from_side, reload_config=True)
        if auto_web_channel:
            result = dict(result, autoReplyChannel=auto_web_channel,
                          hint=f'Auto-attached gemini-web return channel "{auto_web_channel}"; prefer MCP bridge_send/bridge_wait for automatic reply waiting.')
        if args.wait:
            if result.get('status') == 'unknown':
                result = dict(result, waitStatus='skipped')
            else:
                print(json.dumps({'waiting': result['id'], 'to': result['to'], 'chat': result['chat']}, ensure_ascii=False),
                      file=sys.stderr, flush=True)
                result = wait_reply(c, result['id'], timeout=args.wait_timeout)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    try:
        maybe_spawn_auto_update(c)
    except OSError:
        pass


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print(json.dumps({'error': type(e).__name__, 'message': str(e) if isinstance(e, (ValueError, RuntimeError)) else 'Operation failed; no automatic resend'}, ensure_ascii=False))
        sys.exit(1)
