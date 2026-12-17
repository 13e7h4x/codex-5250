"""Real tmux, curses, key decoding and JSONL backend; synthetic data only."""
import fcntl
import os
from pathlib import Path
import pty
import select
import shlex
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import textwrap
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
BRIDGE = Path(os.environ.get('CONVERTER_ROOT', ROOT.parent / '5250_usb_converter')).resolve()
if (BRIDGE / 'selection.py').is_file():
    sys.path.insert(0, str(BRIDGE))
    from selection import handle_click


@unittest.skipUnless((BRIDGE / 'selection.py').is_file(), 'Set CONVERTER_ROOT for tmux integration')
class CompactTerminal(unittest.TestCase):
    def test_real_terminal_paste_and_fixed_rows_during_streaming(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            fake = base / 'backend'
            fake.write_text('#!' + sys.executable + '\n' + textwrap.dedent('''
                import json,os,sys
                from pathlib import Path
                def send(m): print(json.dumps(m),flush=True)
                count=0
                for line in sys.stdin:
                    m=json.loads(line); method=m.get('method')
                    if method=='initialize': send({'id':m['id'],'result':{}})
                    elif method=='thread/start':
                        assert m['params']['ephemeral'] is True
                        assert '22 rows by 80' in m['params']['developerInstructions'].replace('\\n',' ')
                        send({'id':m['id'],'result':{'thread':{'id':'test-thread'},'model':'test-model','cwd':'/synthetic/project'}})
                    elif method=='model/list':
                        send({'id':m['id'],'result':{'data':[{'model':'test-model'},{'model':'other-model'}]}})
                    elif method=='turn/start':
                        count+=1
                        text=m['params']['input'][0]['text']
                        good=text=='synthetic\\nmultiline' if count==1 else 'SYNTHETIC_OUTPUT' in text
                        marker='paste-ok' if count==1 else 'cross-window-ok'
                        Path(os.environ['TEST_STATE_DIR']+'/'+marker).write_text(str(good))
                        turn='test-turn-'+str(count)
                        send({'id':m['id'],'result':{'turn':{'id':turn}}})
                        send({'method':'turn/started','params':{'threadId':'test-thread','turn':{'id':turn}}})
                        send({'method':'item/agentMessage/delta','params':{'threadId':'test-thread','itemId':'a'+str(count),'delta':'synthetic response\\n'*100}})
                        send({'method':'turn/completed','params':{'threadId':'test-thread','turn':{'id':turn,'status':'completed'}}})
                '''))
            fake.chmod(0o700)
            socket = str(base / 'socket')
            info = str(base / 'terminfo')
            subprocess.run(['tic', '-o', info, str(BRIDGE / '5250enhanced.terminfo')], check=True)
            env = {**os.environ, 'TEST_STATE_DIR': directory, 'TERMINFO': info}
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 80, 0, 0))
            stop = threading.Event()
            def drain():
                while not stop.is_set():
                    if select.select([master], [], [], .1)[0]:
                        try: os.read(master, 65536)
                        except OSError: return
            display = threading.Thread(target=drain, daemon=True)
            display.start()
            client = None
            pane_pid = None
            def tmux(*args):
                return subprocess.check_output(['tmux', '-S', socket, *args], env=env,
                                               stderr=subprocess.DEVNULL).decode()
            def screen():
                return tmux('capture-pane', '-p', '-t', 'verify:0').splitlines()
            def wait_for(predicate):
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    try:
                        if predicate(): return
                    except subprocess.CalledProcessError:
                        pass  # Named buffers do not exist until the copy job finishes.
                    time.sleep(.05)
                self.fail('Synthetic compact terminal condition timed out')
            try:
                command = shlex.join([sys.executable, str(ROOT / 'compact_codex.py'), '--codex', str(fake)])
                tmux('-f', str(BRIDGE / 'config/tmux.conf'), 'new-session', '-d', '-s', 'verify', 'exec ' + command)
                tmux('set-option', '-g', '@console_ready', '1')
                pane_pid = int(tmux('display-message', '-p', '-t', 'verify:0', '#{pane_pid}'))
                client = subprocess.Popen(['tmux', '-S', socket, 'attach', '-t', 'verify'],
                    stdin=slave, stdout=slave, stderr=slave, env={**env, 'TERM': '5250enhanced'})
                wait_for(lambda: len(screen()) == 24 and 'IDLE' in screen()[23])
                before = screen()
                self.assertTrue(before[22].startswith('>'))
                tmux('set-buffer', 'synthetic\nmultiline')
                # Ctrl+Shift+V brackets paste after the client enables it.
                os.write(master, b'\x1b[118;6u')
                wait_for(lambda: 'synthetic|multiline' in screen()[22])
                self.assertFalse((base / 'paste-ok').exists())
                os.write(master, b'\r')
                wait_for(lambda: (base / 'paste-ok').exists() and 'IDLE' in screen()[23]
                         and 'synthetic response' in '\n'.join(screen()[:22]))
                self.assertEqual((base / 'paste-ok').read_text(), 'True')
                after = screen()
                self.assertTrue(after[22].startswith('>'))
                self.assertIn('synthetic response', '\n'.join(after[:22]))
                self.assertEqual(before[23], after[23])
                os.write(master, b'/model\r')
                wait_for(lambda: '> 1. test-model' in screen()[2])
                os.write(master, b'\x1b[B')
                wait_for(lambda: '> 2. other-model' in screen()[3])
                self.assertNotIn('synthetic', screen()[22])
                os.write(master, b'\r')
                wait_for(lambda: 'other-model' in screen()[23])
                os.write(master, b'/model\r')
                wait_for(lambda: 'MENU' in screen()[23])
                os.write(master, b'1\r')
                wait_for(lambda: 'test-model' in screen()[23] and 'IDLE' in screen()[23])
                after = screen()
                # Main-window paging must leave both reserved rows intact.
                os.write(master, b'\x1b[5~')
                time.sleep(.15)
                self.assertEqual(screen()[22:], after[22:])
                os.write(master, b'\x1b[6~')
                os.write(master, b'draft')
                wait_for(lambda: 'draft' in screen()[22])
                os.write(master, b'\x1b[1;2D\x1b[1;2D\x1b[99;6u')
                wait_for(lambda: tmux('show-buffer', '-b', '5250-clipboard') == 'ft')
                os.write(master, b'\x1b[97;6u\x1b[99;6u')
                wait_for(lambda: tmux('show-buffer', '-b', '5250-clipboard') == 'draft')
                os.write(master, b'\x1b[120;6u')
                wait_for(lambda: screen()[22].strip() == '>')
                tmux('set-buffer', '-b', '5250-primary', 'primary-only')
                tmux('set-buffer', '-b', '5250-clipboard', 'clipboard-only')
                os.write(master, b'\x1b[2;2~')
                wait_for(lambda: 'primary-only' in screen()[22])
                os.write(master, b'\x15\x1b[118;6u')
                wait_for(lambda: 'clipboard-only' in screen()[22])
                # Clear removes the view, retaining draft and backend thread.
                os.write(master, b'\x0c')
                wait_for(lambda: all(not row.strip() for row in screen()[:22]))
                self.assertIn('clipboard-only', screen()[22])
                # Keypad Tab toggles selection. Reproduce a three-line selection
                # starting immediately below the top-right tmux counter.
                verse = 'first line\nsecond line\nlast line'
                sample = "printf 'title\\r\\nfirst line\\r\\nsecond line\\r\\nlast line\\r\\n'; exec sleep 60"
                pane = tmux('new-window', '-P', '-F', '#{pane_id}', '-t', 'verify:2', sample).strip()
                wait_for(lambda: 'last line' in tmux('capture-pane', '-pt', pane))
                def toggle(enabled):
                    os.write(master, b'\x1b[526~')
                    wait_for(lambda: tmux('display', '-pt', pane, '#{pane_in_mode}').strip()
                             == str(int(enabled)))
                toggle(True)
                phase = handle_click(tmux, pane, 0, '80')
                handle_click(tmux, pane, phase, '245')
                toggle(False)
                for name in ('5250-clipboard', '5250-primary'):
                    wait_for(lambda: tmux('show-buffer', '-b', name) == verse)
                toggle(True)
                toggle(False)
                toggle(True)
                handle_click(tmux, pane, 0, '80')
                os.write(master, b'\x1b')
                wait_for(lambda: tmux('display', '-pt', pane, '#{pane_in_mode}').strip() == '0')
                for name in ('5250-clipboard', '5250-primary'):
                    self.assertEqual(tmux('show-buffer', '-b', name), verse)
                tmux('kill-window', '-t', 'verify:2')
                tmux('set-buffer', '-b', '5250-clipboard', 'clipboard-only')
                # Real terminal select-all/copy on a read-only output window.
                shell = shlex.join(['env', 'PS1=SYNTHETIC> ', 'HISTFILE=/dev/null',
                                   'INPUTRC=' + str(BRIDGE / 'config/readline.inputrc'),
                                   'bash', '--noprofile', '--norc', '-i'])
                tmux('new-window', '-d', '-t', 'verify:1', shell)
                tmux('select-window', '-t', 'verify:1')
                def bash_screen():
                    return tmux('capture-pane', '-p', '-t', 'verify:1')
                wait_for(lambda: 'SYNTHETIC>' in bash_screen())
                os.write(master, b"printf 'SYNTHETIC_OUTPUT\\n'\r")
                wait_for(lambda: bash_screen().count('SYNTHETIC_OUTPUT') >= 2)
                os.write(master, b'synthetic_draft\x0c')
                wait_for(lambda: 'SYNTHETIC_OUTPUT' not in bash_screen() and 'synthetic_draft' in bash_screen())
                os.write(master, b"\x15printf 'SYNTHETIC_OUTPUT\\n'\r")
                wait_for(lambda: bash_screen().count('SYNTHETIC_OUTPUT') >= 2)
                os.write(master, b'\x1b[97;6u')
                wait_for(lambda: tmux('display-message', '-p', '-t', 'verify:1', '#{pane_in_mode}').strip() == '1')
                os.write(master, b'\x1b[120;6u')
                time.sleep(.1)
                self.assertEqual(tmux('show-buffer', '-b', '5250-clipboard'), 'clipboard-only')
                os.write(master, b'\x1b[99;6u')
                wait_for(lambda: 'SYNTHETIC_OUTPUT' in tmux('show-buffer', '-b', '5250-clipboard'))
                wait_for(lambda: 'SYNTHETIC_OUTPUT' in tmux('show-buffer', '-b', '5250-primary'))
                copied = tmux('show-buffer', '-b', '5250-clipboard')
                tmux('set-buffer', '-b', '5250-clipboard', 'SYNTHETIC_PENDING_ONE\nSYNTHETIC_PENDING_TWO')
                os.write(master, b'\x1b[118;6u')
                wait_for(lambda: 'SYNTHETIC_PENDING_TWO' in bash_screen())
                self.assertNotIn('command not found', bash_screen())
                os.write(master, b'\x03')
                tmux('set-buffer', '-b', '5250-clipboard', copied)
                tmux('kill-window', '-t', 'verify:1')
                tmux('select-window', '-t', 'verify:0')
                os.write(master, b'\x15')
                os.write(master, b'\x1b[118;6u')
                time.sleep(.2)
                os.write(master, b'\r')
                wait_for(lambda: (base / 'cross-window-ok').exists() and 'IDLE' in screen()[23])
                self.assertEqual((base / 'cross-window-ok').read_text(), 'True')
                os.write(master, b'/quit\r')
                client.wait(timeout=5)
                pane_pid = None
            finally:
                if pane_pid:
                    try: os.kill(pane_pid, signal.SIGTERM)
                    except ProcessLookupError: pass
                subprocess.run(['tmux', '-S', socket, 'kill-server'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if client is not None and client.poll() is None: client.wait(timeout=5)
                stop.set()
                display.join(timeout=1)
                os.close(master)
                os.close(slave)
