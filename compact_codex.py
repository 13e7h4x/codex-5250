"""Fixed-row Codex client for small terminals. Private session state stays in RAM.

Uses the official, version-matched Codex app-server JSONL protocol over stdio.
No terminal scraping, raw I/O logging, or independent model API credentials.
"""
from collections import OrderedDict, deque
from dataclasses import dataclass, field
import argparse
import curses
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unicodedata


MAX_DRAFT = 262144
MAX_TRANSCRIPT = 2 * 1024 * 1024


def visible(text):
    """One printable ASCII cell per source character, never terminal controls."""
    replacements = {'\n': '|', '\r': '|', '\t': ' ', '\u2014': '-', '\u2013': '-',
                    '\u2018': "'", '\u2019': "'", '\u201c': '"', '\u201d': '"',
                    '\u2026': '~', '\u2192': '>'}
    result = []
    for char in text:
        if char in replacements:
            result.append(replacements[char])
        elif ' ' <= char <= '~':
            result.append(char)
        else:
            plain = unicodedata.normalize('NFKD', char).encode('ascii', 'ignore').decode()
            result.append(plain[0] if plain and ' ' <= plain[0] <= '~' else '?')
    return ''.join(result)


@dataclass
class Editor:
    text: str = ''
    cursor: int = 0
    anchor: int | None = None
    kill_ring: str = ''
    undo: deque = field(default_factory=lambda: deque(maxlen=50))
    last_kill: bool = False

    def selected(self):
        if self.anchor is None or self.anchor == self.cursor:
            return None
        return tuple(sorted((self.anchor, self.cursor)))

    def checkpoint(self):
        self.undo.append((self.text, self.cursor))

    def delete_selection(self):
        selected = self.selected()
        if selected:
            start, end = selected
            self.checkpoint()
            self.text = self.text[:start] + self.text[end:]
            self.cursor = start
        self.anchor = None

    def highlight(self, width):
        selected = self.selected()
        if not selected:
            return None
        start = max(0, self.cursor - max(1, width - 2) + 1)
        left = max(2, 2 + selected[0] - start)
        right = min(width, 2 + selected[1] - start)
        return (left, right - left) if right > left else None

    def insert(self, value):
        value = value.replace('\r\n', '\n').replace('\r', '\n')
        value = ''.join(c for c in value if c in '\n\t' or c.isprintable())
        self.checkpoint()
        selected = self.selected()
        if selected:
            start, end = selected
            self.text = self.text[:start] + self.text[end:]
            self.cursor = start
        self.anchor = None
        self.last_kill = False
        value = value[:max(0, MAX_DRAFT - len(self.text))]
        self.text = self.text[:self.cursor] + value + self.text[self.cursor:]
        self.cursor += len(value)

    def clear(self):
        self.text, self.cursor, self.anchor = '', 0, None
        self.last_kill = False
        self.undo.clear()

    def row(self, width, secret=False):
        prefix = '> '
        room = max(1, width - len(prefix))
        start = max(0, self.cursor - room + 1)
        value = '*' * len(self.text) if secret else visible(self.text)
        return (prefix + value[start:start + room]).ljust(width)[:width], min(width - 1, 2 + self.cursor - start)

    def key(self, key):
        if key == '\x1f':
            if self.undo:
                self.text, self.cursor = self.undo.pop()
                self.anchor = None
            self.last_kill = False
            return
        if key.startswith('SHIFT_'):
            if self.anchor is None:
                self.anchor = self.cursor
            if key == 'SHIFT_LEFT': self.cursor = max(0, self.cursor - 1)
            elif key == 'SHIFT_RIGHT': self.cursor = min(len(self.text), self.cursor + 1)
            elif key == 'SHIFT_HOME': self.cursor = 0
            elif key == 'SHIFT_END': self.cursor = len(self.text)
            self.last_kill = False
            return
        if key in ('\x15', '\x0b', '\x17'):
            start, end = self.cursor, self.cursor
            if key == '\x0b': end = len(self.text)
            elif key == '\x15': start = 0
            elif self.selected(): start, end = self.selected()
            else:
                while start and self.text[start - 1].isspace(): start -= 1
                while start and not self.text[start - 1].isspace(): start -= 1
            killed = self.text[start:end]
            if killed:
                self.checkpoint()
                self.kill_ring = ((self.kill_ring + killed if key == '\x0b' else killed + self.kill_ring)
                                  if self.last_kill else killed)
                self.text = self.text[:start] + self.text[end:]
                self.cursor = start
            self.anchor = None
            self.last_kill = True
            return
        if key == '\x19':
            if self.kill_ring: self.insert(self.kill_ring)
            return
        self.last_kill = False
        if key in ('BACKSPACE', '\x08', '\x7f', 'DELETE', '\x04') and self.selected():
            self.delete_selection()
            return
        if key in ('BACKSPACE', '\x08', '\x7f', 'DELETE', '\x04'):
            self.checkpoint()
        # Ordinary movement clears the visible selection.
        if len(key) != 1 or not key.isprintable():
            self.anchor = None
        if key in ('LEFT', '\x02'):
            self.cursor = max(0, self.cursor - 1)
        elif key in ('RIGHT', '\x06'):
            self.cursor = min(len(self.text), self.cursor + 1)
        elif key in ('HOME', '\x01'):
            self.cursor = 0
        elif key in ('END', '\x05'):
            self.cursor = len(self.text)
        elif key in ('BACKSPACE', '\x08', '\x7f') and self.cursor:
            self.text = self.text[:self.cursor - 1] + self.text[self.cursor:]
            self.cursor -= 1
        elif key in ('DELETE', '\x04'):
            self.text = self.text[:self.cursor] + self.text[self.cursor + 1:]
        elif len(key) == 1 and key.isprintable():
            self.insert(key)


class Keys:
    """Decode complete key sequences and bracketed paste before editing input.

    Paste is delivered as one insert event; its newlines never submit turns.
    Text remains Unicode in memory, even when the terminal can show only ASCII.
    """
    sequences = {
        '\x1b[A': 'UP', '\x1b[B': 'DOWN', '\x1b[C': 'RIGHT', '\x1b[D': 'LEFT',
        '\x1bOA': 'UP', '\x1bOB': 'DOWN', '\x1bOC': 'RIGHT', '\x1bOD': 'LEFT',
        '\x1bA': 'UP', '\x1bB': 'DOWN', '\x1bC': 'RIGHT', '\x1bD': 'LEFT',
        '\x1b[H': 'HOME', '\x1b[F': 'END', '\x1bOH': 'HOME', '\x1bOF': 'END',
        '\x1b[1~': 'HOME', '\x1b[4~': 'END', '\x1b[7~': 'HOME', '\x1b[8~': 'END',
        '\x1b[3~': 'DELETE', '\x1b[5~': 'PAGEUP', '\x1b[6~': 'PAGEDOWN',
        '\x1b[15~': 'PAGEUP', '\x1b[17~': 'PAGEDOWN',  # F5/F6 on the Enhanced preset
        '\x1b[1;2D': 'SHIFT_LEFT', '\x1b[1;2C': 'SHIFT_RIGHT',
        '\x1b[1;2H': 'SHIFT_HOME', '\x1b[1;2F': 'SHIFT_END',
        '\x1b[99;6u': 'COPY', '\x1b[120;6u': 'CUT', '\x1b[97;6u': 'SELECT_ALL',
        '\x1b[200~': 'PASTE_START',
    }

    def __init__(self):
        self.escape = ''
        self.deadline = 0
        self.paste = None
        self.paste_size = 0
        self.tail = ''

    def feed(self, char):
        if self.paste is not None:
            self.tail += char
            end = '\x1b[201~'
            if self.tail == end:
                value = ''.join(self.paste)
                self.paste = None
                self.tail = ''
                return [('paste', value)]
            while self.tail and not end.startswith(self.tail):
                if self.paste_size < MAX_DRAFT:
                    self.paste.append(self.tail[0])
                    self.paste_size += 1
                self.tail = self.tail[1:]
            return []
        if self.escape or char == '\x1b':
            self.escape += char
            self.deadline = time.monotonic() + .15
            if self.escape in self.sequences:
                key = self.sequences[self.escape]
                self.escape = ''
                if key == 'PASTE_START':
                    self.paste, self.paste_size, self.tail = [], 0, ''
                    return []
                return [('key', key)]
            if not any(s.startswith(self.escape) for s in self.sequences):
                self.escape = ''  # Unknown escapes are not printable input.
            return []
        return [('key', 'ENTER' if char in '\r\n' else char)]

    def tick(self):
        if self.escape and time.monotonic() >= self.deadline:
            self.escape = ''
            return [('key', 'ESC')]
        return []


class Rpc:
    """One local backend; bounded event queue, no backend output in logs."""
    def __init__(self, executable):
        self.events = queue.Queue(maxsize=256)
        self.pending = {}
        self.next_id = 1
        self.closed = threading.Event()
        self.process = subprocess.Popen([executable, 'app-server', '--listen', 'stdio://'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            while not self.closed.is_set():
                line = self.process.stdout.readline(8 * 1024 * 1024)
                if not line:
                    break
                if not line.endswith(b'\n'):
                    break
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeError):
                    break
                if not isinstance(message, dict):
                    break
                while not self.closed.is_set():
                    try:
                        self.events.put(message, timeout=.1)
                        break
                    except queue.Full:
                        pass
        finally:
            while not self.closed.is_set():
                try:
                    self.events.put({'method': '_disconnected'}, timeout=.1)
                    break
                except queue.Full:
                    pass

    def send(self, message):
        self.process.stdin.write((json.dumps(message, ensure_ascii=True) + '\n').encode())
        self.process.stdin.flush()

    def request(self, method, params, context=None):
        request_id = self.next_id
        self.next_id += 1
        self.pending[request_id] = (method, context)
        self.send({'id': request_id, 'method': method, 'params': params})
        return request_id

    def reply(self, request_id, result):
        self.send({'id': request_id, 'result': result})

    def unsupported(self, request_id):
        self.send({'id': request_id, 'error': {'code': -32601,
                   'message': 'This compact client does not implement this interaction.'}})

    def close(self):
        self.closed.set()
        try:
            self.process.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=2)
        self.reader.join(timeout=1)
        self.process.stdout.close()


class Client:
    def __init__(self, rpc, cwd=None):
        self.rpc = rpc
        self.cwd = str(Path(cwd or os.getcwd()).resolve())
        self.model = 'connecting'
        self.thread = None
        self.turn = None
        self.busy = False
        self.interrupt_pending = False
        self.state = 'CONNECTING'
        self.editor = Editor()
        self.blocks = OrderedDict()
        self.serial = 0
        self.revision = 0
        self.scroll = 0
        self.history = deque(maxlen=50)
        self.history_index = None
        self.saved_history_draft = ''
        self.requests = deque()
        self.saved_editor = None
        self.answered = {}
        self.question_index = 0
        self.bells = 0
        self.completed = deque(maxlen=100)
        self.running = True
        self._cache = None
        self.screen_rows, self.columns = 24, 80
        self.clipboard = ''
        self.primary = ''
        self.append('5250 Codex - fixed output / input / status. Type /help for controls.')

    def append(self, text, key=None):
        if key is None:
            self.serial += 1
            key = ('local', self.serial)
        self.blocks[key] = str(text)[-MAX_TRANSCRIPT:]
        total = sum(len(t) for t in self.blocks.values())
        while len(self.blocks) > 400 or total > MAX_TRANSCRIPT:
            _, old = self.blocks.popitem(last=False)
            total -= len(old)
        self.revision += 1

    def start(self):
        self.rpc.request('initialize', {'clientInfo': {'name': 'project_5250_compact',
                         'title': '5250 compact console', 'version': '0.1.0'}})

    def new_thread(self, cwd=None):
        if self.busy or self.requests:
            self.append('Finish or interrupt the current turn first.')
            return
        target = Path(cwd or self.cwd).expanduser().resolve()
        if not target.is_dir():
            self.append('Project directory does not exist.')
            return
        self.state = 'CONNECTING'
        instructions = (Path(__file__).resolve().parent / 'config/compact-codex-instructions.md').read_text()
        instructions = instructions.format(columns=self.columns, screen_rows=self.screen_rows,
            output_rows=self.screen_rows - 2, preferred_width=min(72, self.columns))
        self.rpc.request('thread/start', {'cwd': str(target), 'ephemeral': True,
                                        'developerInstructions': instructions}, str(target))

    def event(self, message):
        if 'method' not in message:
            method, context = self.rpc.pending.pop(message.get('id'), ('', None))
            if 'error' in message:
                self.append('Backend error: ' + str(message['error'].get('message', 'Request failed')))
                if method in ('turn/start', 'thread/start', 'initialize'):
                    self.busy = False
                    self.state = 'ERROR'
                return
            result = message.get('result', {})
            if method == 'initialize':
                self.rpc.send({'method': 'initialized', 'params': {}})
                self.new_thread()
            elif method == 'thread/start':
                self.thread = result['thread']['id']
                self.cwd = result.get('cwd', context)
                self.model = result['model']
                self.state = 'IDLE'
                self.append('Ready. /help shows controls; Enter sends your prompt.')
            elif method == 'turn/start':
                # A fast turn can complete before its request response arrives.
                turn = result.get('turn', {})
                if turn.get('id') not in self.completed:
                    self.turn = turn.get('id', self.turn)
            elif method == 'model/list':
                self.append('Available models:\n' + '\n'.join(
                    m['model'] + (' (default)' if m.get('isDefault') else '')
                    for m in result.get('data', []) if not m.get('hidden')) +
                    '\nUse /model MODEL-ID. /effort sets reasoning effort.')
            return
        method, p = message['method'], message.get('params', {})
        if method == '_disconnected':
            self.state = 'OFFLINE'
            self.busy = False
            self.requests.clear()
            self.append('Codex backend disconnected. /quit, then F14 to restart.')
            return
        if p.get('threadId') and p['threadId'] != self.thread:
            return
        if 'id' in message:
            supported = ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval',
                         'item/tool/requestUserInput')
            if method not in supported:
                self.rpc.unsupported(message['id'])
                self.append('Interaction not supported here: ' + method +
                            '. It was not approved; use the native Codex client for this feature.')
                return
            if not self.requests:
                self.saved_editor = self.editor
                self.editor = Editor()
            self.requests.append(message)
            self.state = 'INPUT NEEDED'
            self.scroll = 0
            self.revision += 1
            return
        if method == 'serverRequest/resolved':
            self.resolve_request(p.get('requestId'))
        elif method == 'turn/started':
            self.turn = p['turn']['id']
            self.busy = True
            self.state = 'WORKING'
            if self.interrupt_pending:
                self.interrupt_pending = False
                self.rpc.request('turn/interrupt', {'threadId': self.thread, 'turnId': self.turn})
                self.state = 'INTERRUPTING'
        elif method == 'item/agentMessage/delta':
            key = ('agent', p['itemId'])
            self.append(self.blocks.get(key, '') + p.get('delta', ''), key)
        elif method in ('item/started', 'item/completed'):
            item = p.get('item', {})
            kind, item_id = item.get('type'), item.get('id', '')
            key = (kind, item_id)
            if kind == 'agentMessage' and method == 'item/completed':
                # Replace, don't duplicate streamed content.
                old = ('agent', item_id)
                self.append(item.get('text', self.blocks.get(old, '')), old)
            elif kind == 'commandExecution':
                text = '$ ' + item.get('command', '')
                if method == 'item/completed':
                    text += '\n' + (item.get('aggregatedOutput') or '')[-32000:]
                    if item.get('exitCode') not in (None, 0):
                        text += '\nExit code: ' + str(item['exitCode'])
                self.append(text, key)
            elif kind == 'fileChange':
                text = 'File changes:\n' + '\n'.join(
                    change.get('path', '') + '\n' + change.get('diff', '')
                    for change in item.get('changes', []))
                self.append(text, key)
            elif kind not in ('userMessage', 'reasoning', 'agentMessage'):
                self.append('[' + str(kind or 'tool') + '] ' + str(item.get('status', '')), key)
        elif method == 'turn/completed':
            turn = p['turn']
            if turn.get('id') in self.completed:
                return
            self.completed.append(turn.get('id'))
            self.busy = False
            self.interrupt_pending = False
            self.turn = None
            self.state = 'IDLE'
            if turn.get('status') == 'completed':
                self.bells += 1
            elif turn.get('error'):
                self.append('Turn failed: ' + str(turn['error'].get('message', 'Unknown error')))
                self.state = 'ERROR'
            elif turn.get('status') == 'interrupted':
                self.append('[Interrupted]')
            for pending in list(self.requests):
                if pending.get('params', {}).get('turnId') == turn.get('id'):
                    self.resolve_request(pending['id'])
        elif method == 'error':
            self.append('Codex: ' + str(p.get('error', {}).get('message', 'Backend error')))

    def resolve_request(self, request_id):
        was_first = bool(self.requests) and self.requests[0]['id'] == request_id
        self.requests = deque(r for r in self.requests if r['id'] != request_id)
        if was_first:
            self.editor.clear()
            self.answered = {}
            self.question_index = 0
            self.scroll = 0
        if not self.requests and self.saved_editor is not None:
            self.editor = self.saved_editor
            self.saved_editor = None
            self.state = 'WORKING' if self.busy else 'IDLE'
        self.revision += 1

    def question(self):
        if self.requests and self.requests[0]['method'] == 'item/tool/requestUserInput':
            questions = self.requests[0]['params'].get('questions', [])
            if self.question_index < len(questions):
                return questions[self.question_index]
        return None

    def modal_text(self):
        request = self.requests[0]
        p = request['params']
        if request['method'] == 'item/tool/requestUserInput':
            q = self.question()
            if not q:
                return 'No questions supplied. Ctrl+C interrupts.'
            options = '\n'.join(str(i + 1) + '. ' + opt['label'] + ' - ' + opt.get('description', '')
                                for i, opt in enumerate(q.get('options') or []))
            return 'CODEX QUESTION\n\n' + q.get('question', '') + '\n\n' + options + \
                   '\n\nType an option number or your own answer, then Enter.'
        text = 'APPROVAL REQUEST\n\n' + (p.get('reason') or '') + '\n\n'
        if request['method'] == 'item/commandExecution/requestApproval':
            text += 'Action: ' + str(p.get('kind', 'command')) + '\n'
            text += 'Directory: ' + (p.get('cwd') or '(not supplied)') + '\n'
            text += 'Command: ' + (p.get('command') or '(not supplied)')
            if p.get('networkApprovalContext'):
                text += '\nNetwork: ' + json.dumps(p['networkApprovalContext'], ensure_ascii=False)
        else:
            block = self.blocks.get(('fileChange', p.get('itemId')), '')
            text += block or 'File-change details have not arrived. Use /deny if unsure.'
        return text + '\n\nPageUp/PageDown scroll the request.\nType /approve or /deny, then Enter. No persistent grants.'

    def submit(self):
        text = self.editor.text
        if self.requests:
            request = self.requests[0]
            q = self.question()
            if q:
                answer = text
                options = q.get('options') or []
                if text.isdigit() and 1 <= int(text) <= len(options):
                    answer = options[int(text) - 1]['label']
                self.answered[q['id']] = {'answers': [answer]}
                self.question_index += 1
                self.editor.clear()
                self.scroll = 0
                self.revision += 1
                if self.question_index < len(request['params']['questions']):
                    return
                self.rpc.reply(request['id'], {'answers': self.answered})
                self.resolve_request(request['id'])
            elif text.strip() in ('/approve', '/deny'):
                decision = 'accept' if text.strip() == '/approve' else 'decline'
                self.rpc.reply(request['id'], {'decision': decision})
                self.resolve_request(request['id'])
            return
        if not text.strip():
            return
        if text in ('?', '/help'):
            self.append('Enter: send | Left/Right/Home/End: edit | Up/Down: prompt history\n'
                        'F5/F6 or PageUp/PageDown: output scroll | Ctrl+C: interrupt/clear\n'
                        'F13: Bash | F14: Codex | F15: select/copy | F16: paste\n'
                        'Ctrl+Shift+A/C/X: select all/copy/cut input; Shift+arrows select\n'
                        'Ctrl+Shift+V: clipboard paste | Shift+Insert: primary paste\n'
                        'Ctrl+W/K/U/Y: kill/yank | Ctrl+_: undo | Ctrl+L or Clear: clear view\n'
                        '/model: list models | /model ID: choose | /effort VALUE\n'
                        '/new [directory]: new private thread | /quit: close when idle\n'
                        'Bracketed multi-line paste stays in one input row; Enter sends it.\n'
                        'This compact client supports text, command/file approvals and questions.\n'
                        'Other native slash commands, rich attachments and MCP dialogs are not implemented.')
            self.editor.clear()
            self.scroll = 0
            return
        if text == '/quit':
            if self.busy:
                self.append('Ctrl+C interrupts the current turn before /quit.')
            else:
                self.running = False
            return
        if text == '/model':
            self.rpc.request('model/list', {'limit': 100})
        elif text.startswith('/model '):
            if self.busy:
                self.append('Wait for the current turn before selecting a model.')
                return
            self.model = text[7:].strip()
            self.append('Model for next prompt: ' + self.model)
        elif text.startswith('/effort '):
            self.effort = text[8:].strip()
            self.append('Reasoning effort for next prompt: ' + self.effort)
        elif text == '/new' or text.startswith('/new '):
            self.new_thread(text[5:].strip() or None)
        elif text.startswith('/'):
            self.append('Unknown compact command. /help lists supported commands.')
        elif self.state == 'OFFLINE' or not self.thread:
            self.append('The backend is not ready. Your draft is preserved.')
            return
        elif self.busy:
            self.append('Codex is still working. Your next prompt stays in the input row.')
            return
        else:
            params = {'threadId': self.thread, 'input': [{'type': 'text', 'text': text}],
                      'model': self.model}
            if getattr(self, 'effort', None):
                params['effort'] = self.effort
            self.rpc.request('turn/start', params)
            self.busy = True
            self.state = 'WORKING'
            self.append('You: ' + text)
            self.history.append(text)
        self.editor.clear()
        self.history_index = None
        self.scroll = 0

    def key(self, kind, value):
        if kind == 'paste':
            self.editor.insert(value)
            return
        if value in ('COPY', 'CUT'):
            selected = self.editor.selected()
            if selected:
                text = self.editor.text[selected[0]:selected[1]]
                self.set_buffer('5250-clipboard', text)
                if value == 'CUT':
                    self.editor.delete_selection()
            return
        if value == 'SELECT_ALL':
            if self.editor.text:
                self.editor.anchor, self.editor.cursor = 0, len(self.editor.text)
                self.set_buffer('5250-primary', self.editor.text)
            else:
                self.tmux('copy-mode', ';', 'send-keys', '-X', 'history-top', ';',
                          'send-keys', '-X', 'begin-selection', ';', 'send-keys', '-X',
                          'history-bottom', ';', 'send-keys', '-X', 'end-of-line')
            return
        if value == '\x0c':
            self.blocks.clear()
            self.revision += 1
            self.scroll = 0
            return
        if value == 'ENTER':
            self.submit()
        elif value in ('PAGEUP', 'PAGEDOWN'):
            if self.requests:
                self.scroll = max(0, self.scroll + (10 if value == 'PAGEDOWN' else -10))
            else:
                self.scroll = max(0, self.scroll + (10 if value == 'PAGEUP' else -10))
        elif value == '\x03':
            if self.busy and self.turn:
                self.rpc.request('turn/interrupt', {'threadId': self.thread, 'turnId': self.turn})
                self.state = 'INTERRUPTING'
            elif self.busy:
                self.interrupt_pending = True
                self.state = 'INTERRUPTING'
            else:
                self.editor.clear()
        elif value == '\x04' and not self.editor.text and not self.busy and not self.requests:
            self.running = False
        elif value in ('UP', 'DOWN') and not self.requests and self.history:
            if self.history_index is None:
                self.saved_history_draft = self.editor.text
                self.history_index = len(self.history)
            step = -1 if value == 'UP' else 1
            self.history_index = max(0, min(len(self.history), self.history_index + step))
            self.editor.text = (self.saved_history_draft if self.history_index == len(self.history)
                                else self.history[self.history_index])
            self.editor.cursor = len(self.editor.text)
        else:
            self.editor.key(value)
            selected = self.editor.selected()
            if selected and not (self.question() and self.question().get('isSecret')):
                self.set_buffer('5250-primary', self.editor.text[selected[0]:selected[1]])

    def tmux(self, *args, data=None):
        if not os.environ.get('TMUX'):
            return
        try:
            return subprocess.run(['tmux', *args], input=data, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=2, check=False).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            self.append('Clipboard or selection command unavailable.')
            return False

    def set_buffer(self, name, text):
        if name == '5250-primary': self.primary = text
        else: self.clipboard = text
        self.tmux('load-buffer', '-b', name, '-', data=text.encode())

    def frame(self, height, width):
        height, width = max(3, height), max(4, width)
        rows = height - 2
        cache_key = (self.revision, width, bool(self.requests), self.question_index)
        if self._cache is None or self._cache[0] != cache_key:
            content = [self.modal_text()] if self.requests else list(self.blocks.values())
            lines = []
            for block in content:
                for line in block.expandtabs(4).split('\n'):
                    lines.extend(textwrap.wrap(visible(line), width, replace_whitespace=False,
                                                drop_whitespace=False) or [''])
            self._cache = cache_key, lines
        lines = self._cache[1]
        self.scroll = min(self.scroll, max(0, len(lines) - rows))
        if self.requests:
            shown = lines[self.scroll:self.scroll + rows]
        else:
            end = len(lines) - self.scroll
            shown = lines[max(0, end - rows):end]
        output = [row.ljust(width)[:width] for row in shown]
        output += [' ' * width] * (rows - len(output))
        secret = bool(self.question() and self.question().get('isSecret'))
        input_row, cursor = self.editor.row(width, secret)
        state = 'INPUT NEEDED' if self.requests else self.state
        suffix = ' | ' + state + ' | ? help'
        available = max(0, width - len(suffix))
        model = visible(self.model)
        project = visible(Path(self.cwd).name)
        budget = max(0, (available - 3) // 2)
        left = model[:budget] + ' | ' + project[:max(0, available - budget - 3)]
        status = (left + suffix).ljust(width)[:width]
        return output + [input_row, status], (height - 2, cursor)


def screen_loop(screen, client):
    screen.keypad(False)
    screen.nodelay(True)
    screen.scrollok(False)
    curses.raw()
    try:
        curses.curs_set(1)
    except curses.error:
        pass
    # tmux consumes this mode and brackets F16 paste; it never reaches Twinax.
    sys.stdout.write('\x1b[?2004h')
    sys.stdout.flush()
    keys = Keys()
    previous = []
    previous_highlight = None
    last_draw = 0
    try:
        if os.environ.get('TMUX_PANE'):
            client.tmux('set-option', '-p', '-t', os.environ['TMUX_PANE'], '@console_compact', '1')
        client.screen_rows, client.columns = screen.getmaxyx()
        client.start()
        while client.running:
            for _ in range(256):
                try:
                    event = client.rpc.events.get_nowait()
                except queue.Empty:
                    break
                client.event(event)
            for _ in range(2048):
                try:
                    char = screen.get_wch()
                except curses.error:
                    break
                if isinstance(char, int):
                    if char == curses.KEY_RESIZE:
                        previous = []
                        screen.erase()
                    continue
                if char == '\x0c' and keys.paste is None:
                    previous = []
                    screen.clearok(True)
                    client.key('key', char)
                    continue
                for event in keys.feed(char):
                    client.key(*event)
            for event in keys.tick():
                client.key(*event)
            now = time.monotonic()
            if now - last_draw >= .1:
                h, w = screen.getmaxyx()
                if h >= 3 and w >= 4:
                    frame, cursor = client.frame(h, w)
                    highlight = client.editor.highlight(w)
                    for row, text in enumerate(frame):
                        if (row >= len(previous) or previous[row] != text or
                                row == h - 2 and highlight != previous_highlight):
                            try:
                                screen.addnstr(row, 0, text, w,
                                               curses.A_REVERSE if row == h - 1 else curses.A_NORMAL)
                            except curses.error:
                                pass  # Bottom-right cell may report ERR after being drawn.
                            if row == h - 2 and highlight:
                                screen.chgat(row, highlight[0], highlight[1], curses.A_REVERSE)
                    screen.move(*cursor)
                    screen.refresh()
                    previous = frame
                    previous_highlight = highlight
                last_draw = now
                if client.bells:
                    sys.stdout.write('\a' * client.bells)
                    sys.stdout.flush()
                    client.bells = 0
            time.sleep(.01)
    finally:
        if os.environ.get('TMUX_PANE'):
            client.tmux('set-option', '-p', '-t', os.environ['TMUX_PANE'], '@console_compact', '0')
        sys.stdout.write('\x1b[?2004l')
        sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codex', required=True, help='Official Codex executable')
    args = parser.parse_args()
    rpc = None
    def terminate(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)
    try:
        rpc = Rpc(args.codex)
        curses.wrapper(screen_loop, Client(rpc))
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        # Exceptions can contain prompt contents or local paths. Never emit them.
        print('Compact console stopped unexpectedly. Use F14 to restart.')
        return 1
    finally:
        if rpc is not None:
            rpc.close()


if __name__ == '__main__':
    raise SystemExit(main())
