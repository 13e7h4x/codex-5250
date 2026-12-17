# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 13e7h4x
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
import re
import select
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unicodedata

from menu_pointer import DisplayQueue, MenuPointer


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


def reply_choices(message):
    """Recognize only explicit, short lists following a question."""
    if len(message) > 1400 or '```' in message:
        return None
    lines = message.strip().splitlines()
    options = []
    while lines and lines[-1].startswith('- '):
        label = lines.pop()[2:].strip()
        if (not label or len(label) > 68 or not label.isprintable()
                or label.startswith('/') or label == '?' or len(options) >= 6):
            return None
        options.append({'label': label})
    question = '\n'.join(lines).strip()
    # Some models add "Select an answer to continue." after the question.
    trailer = question.rpartition('?')[2].strip()
    if trailer and not re.fullmatch(
            r'(?:please )?(?:select|choose|pick) (?:one|an answer|an option|a response)'
            r'(?: to (?:continue|complete the test))?[.:!]?', trailer, re.I):
        return None
    if 2 <= len(options) and '?' in question and len(question) <= 700:
        return {'question': question, 'options': options[::-1]}


@dataclass
class Menu:
    command: str
    choices: list = field(default_factory=list)
    index: int = 0
    digits: str = ''
    page_size: int = 20
    deadline: float = field(default_factory=lambda: time.monotonic() + 15)

    @property
    def first(self):
        return self.index // self.page_size * self.page_size

    def move(self, key):
        last = len(self.choices) - 1
        steps = {'UP': -1, 'DOWN': 1, 'PAGEUP': -self.page_size, 'PAGEDOWN': self.page_size}
        if key in steps or key in ('HOME', 'END'):
            self.digits = ''
            target = {'HOME': 0, 'END': last}.get(key, self.index + steps.get(key, 0))
            self.index = max(0, min(last, target))
        elif key in ('BACKSPACE', '\x08', '\x7f'):
            self.digits = self.digits[:-1]
        elif len(key) == 1 and key in '0123456789':
            self.digits = (self.digits + key)[:6]
        if self.digits and 1 <= int(self.digits) <= len(self.choices):
            self.index = int(self.digits) - 1

    def render(self, rows):
        self.page_size = max(1, rows - 2)
        if not self.choices:
            return [self.command + '  Loading choices...  Esc cancels'], ''
        title = f'{self.command}   {self.index + 1}/{len(self.choices)}'
        hint = 'Up/Down or number + Enter | PgUp/PgDn | Esc cancel'
        lines = [title, hint] if rows >= 3 else []
        for i in range(self.first, min(self.first + self.page_size, len(self.choices))):
            label = self.choices[i][1]
            lines.append((' > ' if i == self.index else '   ') + f'{i + 1}. {label}')
        prompt = 'Choice: ' + self.digits
        if self.digits and not 1 <= int(self.digits) <= len(self.choices):
            prompt += '   Out of range'
        return lines, prompt


class Client:
    def __init__(self, rpc, cwd=None):
        self.rpc = rpc
        self.cwd = str(Path(cwd or os.getcwd()).resolve())
        self.model = 'connecting'
        self.effort = None
        self.menu = None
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
        self.reply = None
        self.pending_choices = None
        self.saved_editor = None
        self.answered = {}
        self.question_index = 0
        self.targets = {}
        self.follow_option = False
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
            if method == 'model/list' and self.menu is not context:
                return  # Cancelled picker, possibly followed by another one.
            if 'error' in message:
                if method == 'model/list':
                    self.menu = None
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
            elif method == 'turn/steer':
                self.append('You: ' + context)
            elif method == 'model/list':
                self.load_choices(result)
            return
        method, p = message['method'], message.get('params', {})
        if method == '_disconnected':
            self.reply = None
            self.menu = None
            self.state = 'OFFLINE'
            self.busy = False
            self.requests.clear()
            self.append('Codex backend disconnected. /quit, then run codex to restart.')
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
            self.pending_choices = None
            if not self.requests:
                self.menu = None
                if self.reply:
                    self.dismiss_reply()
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
            self.pending_choices = None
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
                if self.blocks[old].strip():
                    text = self.blocks[old].strip()
                    # A short acknowledgement can follow a question in a
                    # separate message. Substantive new text supersedes it.
                    if not re.fullmatch(r'(?:the |your )?(?:yes/no )?(?:test )?'
                                        r'(?:prompt|question) is ready[.!]?', text, re.I):
                        if self.reply:
                            self.dismiss_reply()
                        self.pending_choices = reply_choices(text)
            elif kind == 'sleep':
                # A text-only question followed by sleep would otherwise
                # leave the user waiting for the model and vice versa.
                if (method == 'item/started' and self.busy and self.turn
                        and self.state == 'WORKING' and p.get('turnId', self.turn) == self.turn
                        and self.pending_choices and self.can_offer_choices()):
                    self.reply = self.pending_choices
                    self.pending_choices = None
                self.append('[sleep]', key)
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
                if self.pending_choices and self.can_offer_choices():
                    self.reply = self.pending_choices
            elif self.reply:
                self.dismiss_reply()
            self.pending_choices = None
            if turn.get('status') != 'completed' and turn.get('error'):
                self.append('Turn failed: ' + str(turn['error'].get('message', 'Unknown error')))
                self.state = 'ERROR'
            elif turn.get('status') == 'interrupted':
                self.append('[Interrupted]')
            for pending in list(self.requests):
                if pending.get('params', {}).get('turnId') == turn.get('id'):
                    self.resolve_request(pending['id'])
        elif method == 'error':
            self.append('Codex: ' + str(p.get('error', {}).get('message', 'Backend error')))

    def can_offer_choices(self):
        return not (self.requests or self.reply or self.editor.text or self.scroll or self.menu)

    def dismiss_reply(self):
        if self.question_number():
            self.editor.clear()
        self.reply = None
        self.follow_option = False
        self.scroll = 0

    def resolve_request(self, request_id):
        was_first = bool(self.requests) and self.requests[0]['id'] == request_id
        self.requests = deque(r for r in self.requests if r['id'] != request_id)
        if was_first:
            self.follow_option = False
            self.editor.clear()
            self.answered = {}
            self.question_index = 0
            self.scroll = 0
        if not self.requests and self.saved_editor is not None:
            self.editor = self.saved_editor
            self.saved_editor = None
            self.state = 'WORKING' if self.busy else 'IDLE'
        self.revision += 1

    def open_menu(self, command):
        if self.busy or not self.thread or self.state in ('CONNECTING', 'OFFLINE'):
            self.append('Wait until Codex is idle before opening a menu.')
            return
        self.menu = Menu(command)
        if command == '/':
            self.menu.choices = [('/model', '/model   Choose a model'),
                                 ('/effort', '/effort  Choose reasoning effort'),
                                 ('/help', '/help    Show keyboard shortcuts')]
        else:
            self.rpc.request('model/list', {'limit': 100}, self.menu)

    def load_choices(self, result):
        menu = self.menu
        models = result.get('data', [])
        if menu.command == '/model':
            current = self.model
            for m in models:
                if not m.get('hidden') and m.get('model'):
                    name = m['model']
                    label = name + (' (default)' if m.get('isDefault') else '')
                    menu.choices.append((name, label))
        else:
            model = next((m for m in models if self.model in (m.get('model'), m.get('id'))), {})
            current = self.effort or model.get('defaultReasoningEffort')
            for entry in model.get('supportedReasoningEfforts') or []:
                level = entry['reasoningEffort']
                label = level + (' (default)' if level == model.get('defaultReasoningEffort') else '')
                menu.choices.append((level, label + '  ' + (entry.get('description') or '')))
        if not menu.choices:
            self.menu = None
            self.append('No choices reported. Type ' + menu.command + ' VALUE directly.')
            return
        for i, (value, label) in enumerate(menu.choices):
            if value == current:
                menu.index = i
                menu.choices[i] = (value, label + ' (current)')
                break

    def menu_key(self, key):
        menu = self.menu
        if key in ('ESC', '\x03'):
            self.menu = None
        elif menu.choices:
            if key != 'ENTER':
                menu.move(key)
                return
            if menu.digits and not 1 <= int(menu.digits) <= len(menu.choices):
                return
            value = menu.choices[menu.index][0]
            self.menu = None
            if menu.command == '/':
                if value == '/help':
                    self.show_help()
                else:
                    self.open_menu(value)
            else:
                self.set_choice(menu.command, value)

    def set_choice(self, command, value):
        if self.busy or not value:
            self.append('Choose a nonempty value while Codex is idle.')
            return
        if command == '/model':
            if value != self.model:
                self.effort = None  # The new model can have different supported levels.
            self.model = value
            self.append('Model for next prompt: ' + value)
        else:
            self.effort = value
            self.append('Reasoning effort for next prompt: ' + value)

    def question(self):
        if not self.requests:
            return self.reply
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

    def question_options(self):
        q = self.question()
        return (q.get('options') or []) if q and not q.get('isSecret') else []

    def question_number(self):
        text = self.editor.text
        if len(text) <= 6 and text.isascii() and text.isdecimal():
            if 1 <= int(text) <= len(self.question_options()):
                return int(text)
        return 0

    def pick_answer(self, number):
        if self.editor.text and not self.question_number():
            return  # Preserve a typed free-form answer.
        self.editor.clear()
        self.editor.insert(str(number))
        self.follow_option = True

    def question_lines(self, rows, width):
        selected = self.question_number()
        lines = []
        def add(text, number=0):
            for line in text.split('\n'):
                for part in textwrap.wrap(visible(line), width) or ['']:
                    lines.append((part, number))
        add(self.question().get('question', ''))
        add('Click, Up/Down or number, then Enter. Or type a reply.')
        for number, option in enumerate(self.question_options(), 1):
            prefix = '> ' if number == selected else '  '
            desc = option.get('description') or ''
            add(prefix + str(number) + '. ' + option['label'] + (' - ' + desc if desc else ''), number)
        size = max(1, rows - 1)
        if self.follow_option and selected:
            pos = next(i for i, (_, n) in enumerate(lines) if n == selected)
            if not self.scroll <= pos < self.scroll + size:
                self.scroll = pos
        self.follow_option = False
        self.scroll = min(self.scroll, max(0, len(lines) - size))
        title = 'REPLY TO CODEX    Esc returns to chat' if self.reply else 'CODEX QUESTION'
        shown = [title] if rows > 1 else []
        for part, number in lines[self.scroll:self.scroll + size]:
            if number:
                self.targets[len(shown)] = number
            shown.append(part)
        return shown

    def click(self, position):
        row, col = divmod(position, 80)
        if row == 0 and 70 <= col < 80 and self.targets:
            if self.menu or self.question_number():
                self.submit()
            return
        number = self.targets.get(row)
        if not number:
            return
        if self.menu and number <= len(self.menu.choices):
            self.menu.index = number - 1
            self.menu.digits = str(number)
        elif number <= len(self.question_options()):
            self.pick_answer(number)

    def show_help(self):
        self.append('Enter: send | Left/Right/Home/End: edit | Up/Down: prompt history\n'
                    'F5/F6 or PageUp/PageDown: output scroll | Ctrl+C: interrupt/clear\n'
                    'F13-F24: Bash screens | Keypad Tab: toggle text selection\n'
                    'Ctrl+Shift+A/C/X: select all/copy/cut input | Shift+arrows: select\n'
                    'Ctrl+Shift+V: clipboard paste | Shift+Insert: primary paste\n'
                    'Ctrl+W/K/U/Y: kill/yank | Ctrl+_: undo | Ctrl+L or Clear: clear view\n'
                    '/ or /model or /effort: open menu | /model ID | /effort VALUE\n'
                    'Click, Up/Down or number to select. Enter confirms. Esc cancels menus.\n'
                    '/new [directory]: new private thread | /quit: close when idle\n'
                    'Bracketed multi-line paste stays in one input row. Enter sends it.\n'
                    'This compact client supports text, command/file approvals and questions.\n'
                    'Other native slash commands, rich attachments and MCP dialogs are not implemented.')

    def submit(self):
        if self.menu:
            self.menu_key('ENTER')
            return
        text = self.editor.text
        if self.requests:
            request = self.requests[0]
            q = self.question()
            if q:
                if not text.strip():
                    return  # A blank Enter must not skip a question.
                answer = text
                options = q.get('options') or []
                choice = self.question_number()
                if choice:
                    answer = options[choice - 1]['label']
                self.follow_option = False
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
        if self.reply:
            number = self.question_number()
            if number:
                text = self.reply['options'][number - 1]['label']
            if self.busy:
                if not self.turn or self.state != 'WORKING':
                    return
                # Steer only the turn showing the text question. Never
                # turn a late answer into a new turn or an approval.
                self.rpc.request('turn/steer', {'threadId': self.thread,
                    'expectedTurnId': self.turn, 'input': [{'type': 'text', 'text': text}]}, text)
                self.editor.clear()
                self.dismiss_reply()
                return
            self.dismiss_reply()
        if text in ('?', '/help'):
            self.show_help()
            self.editor.clear()
            self.scroll = 0
            return
        if text == '/quit':
            if self.busy:
                self.append('Ctrl+C interrupts the current turn before /quit.')
            else:
                self.running = False
            return
        if text in ('/', '/model', '/effort'):
            self.open_menu(text)
        elif text.startswith(('/model ', '/effort ')):
            command, value = text.split(' ', 1)
            self.set_choice(command, value.strip())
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
        if self.reply and kind == 'key' and value in ('ESC', '\x03'):
            if value == '\x03':
                self.editor.clear()
            self.dismiss_reply()
            return
        if self.menu:
            if kind == 'key':
                self.menu_key(value)
            return
        if kind == 'key' and value in ('UP', 'DOWN') and self.question_options():
            count = len(self.question_options())
            current = self.question_number()
            if current or not self.editor.text:
                step = 1 if value == 'DOWN' else -1
                index = current + step if current else (1 if step == 1 else count)
                self.pick_answer(max(1, min(count, index)))
            return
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
            if self.requests or self.reply:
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

    def transcript(self, rows, width):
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
        return shown

    def frame(self, height, width):
        height, width = max(3, height), max(4, width)
        rows = height - 2
        self.targets = {}
        if self.menu and not self.menu.choices and time.monotonic() >= self.menu.deadline:
            self.menu = None
            self.append('Choice list timed out. Retry or enter the value directly.')
        secret = bool(self.question() and self.question().get('isSecret'))
        input_row, cursor = self.editor.row(width, secret)
        state = 'INPUT NEEDED' if self.requests or self.reply else self.state
        if self.menu:
            shown, prompt = self.menu.render(rows)
            if self.menu.choices:
                header = 2 if rows >= 3 else 0
                self.targets = {i: self.menu.first + i - header + 1 for i in range(header, len(shown))}
            input_row = prompt.ljust(width)[:width]
            cursor = min(width - 1, len(prompt))
            state = 'MENU'
        elif self.question_options():
            shown = self.question_lines(rows, width)
        else:
            shown = self.transcript(rows, width)
        # Give generated titles a leading attribute cell. Keep the action
        # button at its fixed click target and leave transcript text intact.
        if shown and width == 80 and rows == 22 and (self.menu or self.question_options()):
            if len(shown[0]) < 69:
                shown[0] = ' ' + shown[0]
            if self.targets and (self.menu or self.question_number()):
                shown[0] = shown[0][:69].ljust(70) + ('[ OK ]' if self.menu else '[ Send ]')
        output = [visible(row).ljust(width)[:width] for row in shown]
        output += [' ' * width] * (rows - len(output))
        suffix = ' | ' + state + ' | ? help'
        available = max(0, width - len(suffix))
        model = visible(self.model)
        project = visible(Path(self.cwd).name)
        budget = max(0, (available - 3) // 2)
        left = model[:budget] + ' | ' + project[:max(0, available - budget - 3)]
        # Keep both attribute cells inside the status row on an 80-column CRT.
        if width >= 40:
            status = (' ' + left[:max(0, available - 2)] + suffix).ljust(width)[:width]
        else:
            status = (left + suffix).ljust(width)[:width]
        return output + [input_row, status], (height - 2, cursor)


def row_style(client, row, text, height):
    """Keep the frame and clipboard text independent of character attributes."""
    if row == height - 1:
        return curses.A_REVERSE | (curses.A_BOLD if client.busy else 0)
    if row == height - 2:
        return curses.A_BOLD
    if row in client.targets:
        selected = client.menu.index + 1 if client.menu else client.question_number()
        if client.targets[row] == selected:
            return curses.A_REVERSE | curses.A_BOLD
        return curses.A_NORMAL
    if row == 0 and (client.menu or client.requests or client.reply):
        return curses.A_BOLD
    if text.startswith(('Backend error:', 'Turn failed:', 'Exit code:', 'Codex backend disconnected.')):
        return curses.A_BOLD | curses.A_REVERSE
    if text.startswith('$ '):
        return curses.A_UNDERLINE
    if text.startswith(('You: ', '# ', '## ', '### ', 'File changes:', '5250 Codex ')):
        return curses.A_BOLD
    return curses.A_NORMAL


class DrawSchedule:
    """Coalesce intermediate frames while keeping all backend events."""
    def __init__(self):
        self.last_draw = None
        self.last_delta = None
        self.urgent = False
        self.queue = DisplayQueue()

    def received(self, event, now):
        if event.get('method') == 'item/agentMessage/delta':
            self.last_delta = now
        elif 'id' in event or event.get('method') in ('turn/completed', 'error', '_disconnected'):
            self.urgent = True

    def ready(self, now):
        if self.last_draw is None:
            return True
        elapsed = now - self.last_draw
        if self.urgent:
            return elapsed >= .012
        if self.last_delta is None:
            return elapsed >= .1
        # During a burst render at most one intermediate frame per 260 ms.
        # After a short quiet period flush the newest text as soon as possible.
        interval = .26 if now - self.last_delta < .045 else .05
        if elapsed < interval:
            return False
        # Never let a stale pressure report starve the display.
        return elapsed >= 1.45 or not self.queue.pending(now)

    def drawn(self, now):
        self.last_draw = now
        self.last_delta = None
        self.urgent = False


def screen_loop(screen, client):
    screen.keypad(False)
    screen.nodelay(True)
    screen.scrollok(False)
    curses.raw()
    try:
        curses.curs_set(1)
    except curses.error:
        pass
    # tmux consumes this mode and brackets paste before it reaches the editor.
    sys.stdout.write('\x1b[?2004h')
    sys.stdout.flush()
    keys = Keys()
    pointer = MenuPointer()
    previous = []
    previous_highlight = None
    schedule = DrawSchedule()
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
                schedule.received(event, time.monotonic())
            for _ in range(2048):
                try:
                    char = screen.get_wch()
                except curses.error:
                    break
                schedule.urgent = True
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
                schedule.urgent = True
                client.key(*event)
            now = time.monotonic()
            if schedule.ready(now):
                h, w = screen.getmaxyx()
                if h >= 3 and w >= 4:
                    frame, cursor = client.frame(h, w)
                    highlight = client.editor.highlight(w)
                    styled = [(text, row_style(client, row, text, h))
                              for row, text in enumerate(frame)]
                    for row, (text, attr) in enumerate(styled):
                        if (row >= len(previous) or previous[row] != styled[row] or
                                row == h - 2 and highlight != previous_highlight):
                            try:
                                screen.addnstr(row, 0, text, w, attr)
                            except curses.error:
                                pass  # Bottom-right cell may report ERR after being drawn.
                            if row == h - 2 and highlight:
                                screen.chgat(row, highlight[0], highlight[1], curses.A_REVERSE)
                    screen.move(*cursor)
                    screen.refresh()
                    pointer.poll(client, h, w)
                    previous = styled
                    previous_highlight = highlight
                else:
                    pointer.close()
                schedule.drawn(now)
                if client.bells:
                    sys.stdout.write('\a' * client.bells)
                    sys.stdout.flush()
                    client.bells = 0
            # Let terminal input wake the loop without increasing idle polling.
            select.select([sys.stdin], [], [], .004 if schedule.urgent else .01)
    finally:
        schedule.queue.close()
        pointer.close()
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
