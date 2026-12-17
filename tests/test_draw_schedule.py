"""Synthetic pacing, priority and offline fallback tests."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from compact_codex import DrawSchedule
from menu_pointer import DisplayQueue


class Drawing(unittest.TestCase):
    def test_burst_coalesces_then_flushes_without_another_delta(self):
        d = DrawSchedule()
        d.queue.server = ''
        self.assertTrue(d.ready(0))
        d.drawn(0)
        for i in range(1, 25):
            now = i / 100
            d.received({'method': 'item/agentMessage/delta'}, now)
            self.assertFalse(d.ready(now))
        self.assertTrue(d.ready(.261))
        d.drawn(.261)
        d.received({'method': 'item/agentMessage/delta'}, .27)
        self.assertTrue(d.ready(.33))
        d.drawn(.33)
        self.assertFalse(d.ready(.41))
        self.assertTrue(d.ready(.44))

    def test_queue_cannot_starve_render_and_input_skips_queue(self):
        d = DrawSchedule()
        d.drawn(0)
        d.received({'method': 'item/agentMessage/delta'}, .02)
        with patch.object(d.queue, 'pending', return_value=True) as pending:
            self.assertFalse(d.ready(.3))
            self.assertTrue(d.ready(1.46))
            d.urgent = True
            self.assertFalse(d.ready(.01))
            self.assertTrue(d.ready(.013))
            self.assertEqual(pending.call_count, 1)
        for event in [{'method': 'turn/completed'}, {'id': 4, 'method': 'item/tool/requestUserInput'}]:
            d.drawn(1)
            d.received(event, 1.01)
            self.assertTrue(d.ready(1.02))

    def test_managed_connection_uses_only_counters_and_recovers(self):
        q = DisplayQueue()
        q.server = '/run/project-5250/tmux-test/default'
        with patch.object(q, 'connect') as connect, patch.object(q, 'command') as command:
            command.side_effect = [b'{"pending_command_entries":5,"terminal_busy":false}',
                                   b'{"pending_command_entries":0,"terminal_busy":true}',
                                   TimeoutError(), b'bad reply',
                                   b'{"pending_command_entries":0,"terminal_busy":false}']
            self.assertTrue(q.pending(0))
            self.assertTrue(q.pending(.01))
            self.assertEqual(command.call_count, 1)
            self.assertTrue(q.pending(.05))
            self.assertFalse(q.pending(.1))
            self.assertFalse(q.pending(.2))
            self.assertEqual(command.call_count, 3)
            self.assertFalse(q.pending(1.2))
            self.assertFalse(q.pending(2.3))
            self.assertTrue(all(c.args == (b'performance',) for c in command.call_args_list))
            connect.assert_called_with(.01)

    def test_standalone_client_does_not_open_control_socket(self):
        q = DisplayQueue()
        q.server = '/tmp/ordinary-tmux'
        with patch.object(q, 'connect') as connect:
            self.assertFalse(q.pending(1))
            connect.assert_not_called()
