# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 13e7h4x
"""Use the 3486 coordinate queue only for a visible compact picker."""
import os
import socket
import subprocess


class MenuPointer:
    def __init__(self):
        self.pane = os.environ.get('TMUX_PANE')
        self.server = os.environ.get('TMUX', '').split(',')[0]
        self.sock = None
        self.view = None

    def active(self):
        state = '#{window_active}|#{pane_active}|#{pane_in_mode}|#{@console_ready}|#{@console_compact}|#{session_attached}'
        return subprocess.check_output(
            ['tmux', '-S', self.server, 'display-message', '-p', '-t', self.pane, state],
            stderr=subprocess.DEVNULL, timeout=.2).strip() == b'1|1|0|1|1|1'

    def command(self, cmd=None):
        if cmd:
            self.sock.sendall(cmd + b'\n')
        data = b''
        while not data.rstrip().endswith(b'5250>'):
            chunk = self.sock.recv(512)
            if not chunk or len(data) > 1024:
                raise ConnectionError
            data += chunk
        return data.rstrip()[:-5].strip()

    def close(self):
        if self.sock:
            try:
                # The bridge releases only the disconnecting owner's overlay.
                self.sock.sendall(b'exit\n')
            except OSError:
                pass
            self.sock.close()
            self.sock = None
            self.view = None

    def poll(self, client, height, width):
        if not (client.targets and (height, width) == (24, 80) and self.pane
                and self.server.startswith('/run/project-5250/')):
            self.close()
            return
        try:
            if not self.active():
                self.close()
                return
            view = (id(client.menu or client.question()), tuple(client.targets.items()))
            if view != self.view:
                self.close()
                self.sock = socket.socket(socket.AF_UNIX)
                self.sock.settimeout(.15)
                self.sock.connect('/tmp/5250_cmd_sock')
                self.command()
                self.command(b'selection on')
                self.view = view
                return
            event = self.command(b'selection next')
            if event.isdigit() and len(event) <= 4 and int(event) < 22 * 80 and self.active():
                client.click(int(event))
        except (OSError, subprocess.SubprocessError):
            self.close()  # Keyboard input stays usable if the bridge is offline.
