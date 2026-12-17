"""All prompt/response fixtures are synthetic and remain in temporary storage."""
import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('compact_codex', ROOT / 'compact_codex.py')
compact = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = compact
spec.loader.exec_module(compact)


class FakeRpc:
    def __init__(self):
        self.pending = {}
        self.messages = []
    def send(self, value): self.messages.append(value)
    def request(self, method, params, context=None):
        request_id = len(self.messages) + 1
        self.pending[request_id] = method, context
        self.send({'id': request_id, 'method': method, 'params': params})
        return request_id
    def reply(self, request_id, result): self.send({'id': request_id, 'result': result})
    def unsupported(self, request_id): self.send({'id': request_id, 'error': {'code': -32601}})


class CompactCodex(unittest.TestCase):
    def test_monochrome_text_and_focus_leave_frame_text_untouched(self):
        c, _ = self.client()
        c.blocks.clear()
        c.append('You: example\n## Title\n$ command\nordinary\nExit code: 1')
        c.editor.insert('abc')
        frame, cursor = c.frame(24, 80)
        def attr(row):
            return compact.row_style(c, row, frame[row], 24)
        bold = compact.curses.A_BOLD
        rev = compact.curses.A_REVERSE
        self.assertEqual([attr(i) for i in range(5)],
                         [bold, bold, compact.curses.A_UNDERLINE, 0, bold | rev])
        self.assertEqual((attr(22), attr(23)), (bold, rev))
        self.assertTrue(frame[23].startswith(' ') and frame[23].endswith(' '))
        self.assertEqual(c.frame(24, 80), (frame, cursor))
        c.menu = compact.Menu('/model', [('a', 'first'), ('b', 'second')])
        frame, _ = c.frame(24, 80)
        self.assertEqual((attr(2), attr(3)), (bold | rev, 0))
        c.menu.move('DOWN')
        frame, _ = c.frame(24, 80)
        self.assertEqual((attr(2), attr(3)), (0, bold | rev))
        self.assertEqual(c.editor.text, 'abc')

    def test_thread_gets_actual_geometry_and_small_terminal_instructions(self):
        client, rpc = self.client()
        client.screen_rows, client.columns = 24, 80
        client.new_thread()
        params = rpc.messages[-1]['params']
        self.assertTrue(params['ephemeral'])
        text = params['developerInstructions']
        self.assertIn('22 rows by 80', text.replace('\n', ' '))
        self.assertIn('VT52', text)
        self.assertIn('very end of the final', text)
        self.assertIn('Do not place further explanation', text)

    def test_output_paging_never_moves_or_changes_input_and_status(self):
        client, _ = self.client()
        client.append('\n'.join('synthetic row ' + str(n) for n in range(100)))
        client.editor.insert('draft stays here')
        before, cursor = client.frame(24,80)
        client.key('key', 'PAGEUP')
        above, above_cursor = client.frame(24,80)
        self.assertNotEqual(before[:22], above[:22])
        self.assertEqual(before[22:], above[22:])
        self.assertEqual(cursor, above_cursor)
        client.key('key', 'PAGEDOWN')
        self.assertEqual(client.frame(24,80), (before,cursor))

    def test_editable_selection_copy_cut_primary_and_readline_style_edits(self):
        client, _ = self.client()
        client.editor.insert('alpha beta')
        client.key('key', 'SELECT_ALL')
        self.assertEqual(client.primary, 'alpha beta')
        client.key('key', 'COPY')
        self.assertEqual(client.clipboard, 'alpha beta')
        client.key('key', 'CUT')
        self.assertEqual(client.editor.text, '')
        client.key('key', '\x1f')
        self.assertEqual(client.editor.text, 'alpha beta')
        client.key('key', '\x17')
        self.assertEqual(client.editor.text, 'alpha ')
        client.key('key', '\x19')
        self.assertEqual(client.editor.text, 'alpha beta')
        self.assertEqual(client.clipboard, 'alpha beta')
        client.key('key', '\x01')
        self.assertEqual(client.editor.cursor, 0)
        client.key('key', '\x0b')
        self.assertEqual(client.editor.text, '')
        client.key('key', '\x19')
        self.assertEqual(client.editor.text, 'alpha beta')
        client.key('key', '\x05')
        client.key('key', '\x15')
        self.assertEqual(client.editor.text, '')
        client.key('key', '\x19')
        self.assertEqual(client.editor.text, 'alpha beta')
        client.key('key', 'SHIFT_LEFT')
        client.key('key', 'SHIFT_LEFT')
        self.assertEqual(client.editor.text[slice(*client.editor.selected())], 'ta')
        client.key('key', '\x0c')
        self.assertTrue(all(not row.strip() for row in client.frame(24,80)[0][:22]))
        self.assertEqual(client.editor.text, 'alpha beta')

    def client(self):
        rpc = FakeRpc()
        client = compact.Client(rpc, ROOT)
        client.thread, client.model, client.state = 'synthetic-thread', 'test-model', 'IDLE'
        return client, rpc

    def test_menus_own_arrows_numbers_and_pointer_until_closed(self):
        c, rpc = self.client()
        c.history.append('older prompt')
        c.editor.insert('/model')
        c.submit()
        c.key('key', 'UP')
        self.assertEqual(c.editor.text, '')
        data = [{'model': 'hidden', 'hidden': True}] + [
            {'model': 'm' + str(i), 'supportedReasoningEfforts':
                [{'reasoningEffort': 'low'}, {'reasoningEffort': 'high'}]} for i in range(1, 30)]
        c.event({'id': 1, 'result': {'data': data}})
        frame, _ = c.frame(24, 80)
        self.assertIn('> 1. m1', frame[2])
        self.assertNotIn('hidden', ''.join(frame))
        for key in ('DOWN', 'PAGEDOWN'):
            c.key('key', key)
        self.assertIn('> 22. m22', c.frame(24, 80)[0][3])
        c.click(2 * 80 + 6)
        self.assertIn('> 21. m21', c.frame(24, 80)[0][2])
        self.assertEqual(c.model, 'test-model')
        c.click(72)
        self.assertEqual(c.model, 'm21')
        c.editor.insert('/effort')
        c.submit()
        c.event({'id': 2, 'result': {'data': data}})
        for key in ('9', 'ENTER'):
            c.key('key', key)
        self.assertIsNone(c.effort)
        for key in ('BACKSPACE', '2', 'ENTER'):
            c.key('key', key)
        self.assertEqual(c.effort, 'high')
        c.key('key', 'UP')
        self.assertEqual(c.editor.text, 'older prompt')
        c.key('key', 'DOWN')
        c.editor.insert('synthetic')
        c.submit()
        self.assertEqual(rpc.messages[-1]['params']['effort'], 'high')
        self.assertEqual(rpc.messages[-1]['params']['model'], 'm21')

    def test_cancel_late_response_and_direct_entry(self):
        c, rpc = self.client()
        c.editor.insert('/')
        c.submit()
        c.key('key', 'ENTER')
        c.key('key', 'ESC')
        c.event({'id': 1, 'result': {'data': [{'model': 'late'}]}})
        self.assertIsNone(c.menu)
        c.editor.insert('/model direct-name')
        c.submit()
        self.assertEqual(c.model, 'direct-name')
        self.assertEqual(len(rpc.messages), 1)

    def test_question_pointer_keyboard_and_approval_isolation(self):
        c, rpc = self.client()
        c.editor.insert('saved draft')
        questions = [{'id': 'q1', 'question': 'Synthetic?', 'options': [
            {'label': 'Yes', 'description': 'detail ' * 40}, {'label': 'No'}]},
            {'id': 'q2', 'question': 'Second?', 'options': [{'label': 'One'}, {'label': 'Two'}]}]
        c.event({'id': 70, 'method': 'item/tool/requestUserInput',
                 'params': {'threadId': c.thread, 'questions': questions}})
        frame, _ = c.frame(24, 80)
        self.assertNotIn('[ Send ]', frame[0])
        c.click(4 * 80 + 4)
        self.assertEqual(c.editor.text, '1')
        c.key('key', 'DOWN')
        self.assertIn('> 2. No', ''.join(c.frame(24, 80)[0]))
        self.assertFalse(rpc.messages)
        c.click(72)
        c.frame(24, 80)
        c.click(3 * 80 + 5)
        c.key('key', 'ENTER')
        self.assertEqual(rpc.messages[-1]['result']['answers'],
                         {'q1': {'answers': ['No']}, 'q2': {'answers': ['One']}})
        self.assertEqual(c.editor.text, 'saved draft')
        c.event({'id': 71, 'method': 'item/commandExecution/requestApproval',
                 'params': {'threadId': c.thread}})
        c.frame(24, 80)
        self.assertFalse(c.targets)
        c.click(72)
        self.assertEqual(len(rpc.messages), 1)

    def test_plain_reply_needs_confirmation_and_never_runs_commands(self):
        c, rpc = self.client()
        def finish(n):
            c.event({'method': 'item/completed', 'params': {'item': {
                'type': 'agentMessage', 'id': n, 'text': 'Choose the sample?\n- Yes\n- No'}}})
            c.event({'method': 'turn/completed', 'params': {'turn': {'id': n, 'status': 'completed'}}})
        finish('a')
        frame, _ = c.frame(24, 80)
        self.assertIn('REPLY TO CODEX', frame[0])
        c.click(4 * 80 + 5)
        self.assertEqual(c.editor.text, '2')
        self.assertFalse(rpc.messages)
        c.key('key', 'ESC')
        self.assertIsNone(c.reply)
        self.assertFalse(c.editor.text)
        c.editor.insert('pending draft')
        finish('b')
        self.assertIsNone(c.reply)
        c.editor.clear()
        finish('c')
        c.key('key', '2')
        c.frame(24, 80)
        c.click(72)
        self.assertEqual(rpc.messages[-1]['method'], 'turn/start')
        self.assertEqual(rpc.messages[-1]['params']['input'][0]['text'], 'No')
        for message in ('Files:\n- Yes\n- No', 'Run?\n- /approve\n- No',
                        'Run?\n- Yes\n- No\nmore text'):
            self.assertIsNone(compact.reply_choices(message))

    def test_explicit_question_then_sleep_steers_only_the_active_turn(self):
        c, rpc = self.client()
        c.event({'method': 'turn/started', 'params': {'turn': {'id': 'active'}}})
        c.event({'method': 'item/completed', 'params': {'item': {
            'type': 'agentMessage', 'id': 'q',
            'text': 'Is the sample correct? Select an answer to complete the test.\n- Yes\n- No'}}})
        self.assertFalse(c.reply)
        c.event({'method': 'item/started', 'params': {'turnId': 'active',
                 'item': {'type': 'sleep', 'id': 'wait', 'durationMs': 10000}}})
        frame, _ = c.frame(24, 80)
        self.assertIn('REPLY TO CODEX', frame[0])
        self.assertIn('INPUT NEEDED', frame[-1])
        c.key('key', 'ENTER')
        c.click(next(row * 80 + 3 for row, n in c.targets.items() if n == 1))
        self.assertFalse(rpc.messages)
        self.assertIn('[ Send ]', c.frame(24, 80)[0][0])
        c.click(72)
        self.assertEqual(len(rpc.messages), 1)
        self.assertEqual(rpc.messages[0]['method'], 'turn/steer')
        self.assertEqual(rpc.messages[0]['params'], {'threadId': c.thread,
            'expectedTurnId': 'active', 'input': [{'type': 'text', 'text': 'Yes'}]})
        self.assertFalse(c.reply)
        c.event({'id': rpc.messages[0]['id'], 'result': {'turnId': 'active'}})
        self.assertIn('You: Yes', c.blocks.values())
        c.event({'method': 'turn/completed', 'params': {'turn': {
            'id': 'active', 'status': 'completed'}}})
        self.assertFalse(c.reply)
        self.assertEqual(len(rpc.messages), 1)

    def test_short_ready_message_keeps_question_but_new_text_replaces_it(self):
        for last, expected in [('The Yes/No test prompt is ready.', True),
                               ('I already finished the work.', False)]:
            c, rpc = self.client()
            for i, text in enumerate(['Continue?\n- Yes\n- No', last]):
                c.event({'method': 'item/completed', 'params': {'item': {
                    'type': 'agentMessage', 'id': str(i), 'text': text}}})
            c.event({'method': 'turn/completed', 'params': {'turn': {
                'id': 'example', 'status': 'completed'}}})
            self.assertEqual(bool(c.reply), expected)
            self.assertFalse(rpc.messages)

    def test_native_question_takes_priority_and_needs_nonblank_confirmation(self):
        c, rpc = self.client()
        c.reply = compact.reply_choices('Continue?\n- Yes\n- No')
        c.key('key', '2')
        c.event({'id': 86, 'method': 'item/tool/requestUserInput', 'params': {
            'threadId': c.thread, 'questions': [{'id': 'choice', 'question': 'Pick?',
                'options': [{'label': 'Alpha'}, {'label': 'Beta'}]}]}})
        self.assertFalse(c.reply)
        c.key('key', 'ENTER')
        self.assertFalse(rpc.messages)
        self.assertIn('CODEX QUESTION', c.frame(24, 80)[0][0])
        c.key('key', 'DOWN')
        c.key('key', 'ENTER')
        self.assertEqual(rpc.messages[0]['result']['answers'], {'choice': {'answers': ['Alpha']}})
        self.assertEqual(c.editor.text, '')

    def test_sleep_picker_never_displaces_draft_or_fires_after_interrupt(self):
        for draft in ('', 'my draft'):
            c, rpc = self.client()
            c.event({'method': 'turn/started', 'params': {'turn': {'id': 'a'}}})
            c.editor.insert(draft)
            c.event({'method': 'item/completed', 'params': {'item': {
                'type': 'agentMessage', 'id': 'q', 'text': 'Continue?\n- Yes\n- No'}}})
            c.event({'method': 'item/started', 'params': {'turnId': 'a',
                     'item': {'id': 's', 'type': 'sleep'}}})
            self.assertEqual(bool(c.reply), not draft)
            c.event({'method': 'turn/completed', 'params': {'turn': {
                'id': 'a', 'status': 'interrupted'}}})
            self.assertFalse(c.reply)
            self.assertEqual(c.editor.text, draft)
            self.assertFalse(rpc.messages)

    def test_timeout_and_recovery_after_turn_error(self):
        c, rpc = self.client()
        c.state = 'ERROR'
        c.open_menu('/model')
        c.menu.deadline = 0
        self.assertIn('timed out', ''.join(c.frame(24, 80)[0]))
        self.assertIsNone(c.menu)
        c.event({'id': 1, 'result': {'data': [{'model': 'late'}]}})
        self.assertIsNone(c.menu)

    def test_fixed_rows_and_unchanged_input_when_output_streams(self):
        client, _ = self.client()
        client.editor.insert('synthetic draft')
        for length in (0, 10, 100, 10000):
            before, cursor = client.frame(24, 80)
            client.append('output ' * length)
            after, next_cursor = client.frame(24, 80)
            self.assertEqual(len(after), 24)
            self.assertTrue(all(len(row) == 80 for row in after))
            self.assertEqual(before[22:], after[22:])
            self.assertEqual(cursor, next_cursor)
            self.assertEqual(cursor[0], 22)
        self.assertEqual(len(client.frame(12, 40)[0]), 12)

    def test_long_unicode_input_scrolls_without_altering_submitted_text(self):
        client, rpc = self.client()
        text = 'synthetic-' * 30 + '\u00e9\nnext line'
        client.editor.insert(text)
        frame, cursor = client.frame(24, 80)
        self.assertEqual(len(frame[22]), 80)
        self.assertLess(cursor[1], 80)
        self.assertIn('|next line', frame[22])
        client.submit()
        self.assertEqual(rpc.messages[-1]['params']['input'][0]['text'], text)
        self.assertTrue(client.busy)

    def test_split_paste_never_submits_and_keys_edit_distinctly(self):
        client, rpc = self.client()
        keys = compact.Keys()
        for char in '\x1b[200~alpha\nbeta\r\ngamma\x1b[201~':
            for event in keys.feed(char): client.key(*event)
        self.assertEqual(client.editor.text, 'alpha\nbeta\ngamma')
        self.assertEqual(rpc.messages, [])
        client.editor = compact.Editor('abcd', 2)
        for char in '\x1b[3~\x7f':
            for event in keys.feed(char): client.key(*event)
        self.assertEqual(client.editor.text, 'ad')
        self.assertEqual(client.editor.cursor, 1)
        for char in '\x1b[H\x1b[C\x1b[D\x1b[F':
            for event in keys.feed(char): client.key(*event)
        self.assertEqual(client.editor.cursor, 2)

    def test_approval_requires_explicit_command_and_preserves_draft(self):
        client, rpc = self.client()
        client.busy, client.turn = True, 'synthetic-turn'
        client.editor.insert('unfinished synthetic prompt')
        request = {'id': 'server-1', 'method': 'item/commandExecution/requestApproval',
                   'params': {'threadId': client.thread, 'turnId': client.turn,
                              'command': 'printf synthetic', 'cwd': '/synthetic'}}
        client.event(request)
        self.assertIn('printf synthetic', '\n'.join(client.frame(24, 80)[0][:22]))
        client.editor.insert('yes')
        client.submit()
        self.assertEqual(rpc.messages, [])
        client.editor.clear()
        client.editor.insert('/approve')
        client.submit()
        self.assertEqual(rpc.messages[-1], {'id': 'server-1', 'result': {'decision': 'accept'}})
        self.assertEqual(client.editor.text, 'unfinished synthetic prompt')
        self.assertEqual(client.state, 'WORKING')

    def test_question_secret_and_multiple_answers_do_not_enter_history(self):
        client, rpc = self.client()
        questions = [{'id': 'q1', 'question': 'Synthetic choice?', 'options': [{'label': 'Choice A'}]},
                     {'id': 'q2', 'question': 'Synthetic secret?', 'isSecret': True}]
        client.event({'id': 70, 'method': 'item/tool/requestUserInput',
                      'params': {'threadId': client.thread, 'questions': questions}})
        client.editor.insert('1')
        client.submit()
        client.editor.insert('SYNTHETIC_SECRET')
        self.assertNotIn('SYNTHETIC_SECRET', '\n'.join(client.frame(24, 80)[0]))
        client.submit()
        self.assertEqual(rpc.messages[-1]['result']['answers'],
                         {'q1': {'answers': ['Choice A']}, 'q2': {'answers': ['SYNTHETIC_SECRET']}})
        self.assertEqual(list(client.history), [])

    def test_unknown_interactions_are_not_approved(self):
        client, rpc = self.client()
        client.event({'id': 80, 'method': 'item/permissions/requestApproval',
                      'params': {'threadId': client.thread}})
        self.assertIn('error', rpc.messages[-1])
        self.assertNotIn('result', rpc.messages[-1])

    def test_one_bell_per_success_no_bell_on_failure_or_interrupt(self):
        client, _ = self.client()
        for turn, status in (('one', 'completed'), ('one', 'completed'),
                             ('two', 'interrupted'), ('three', 'failed')):
            client.event({'method': 'turn/completed', 'params': {
                'threadId': client.thread, 'turn': {'id': turn, 'status': status}}})
        self.assertEqual(client.bells, 1)

    def test_streamed_final_text_replaces_deltas_without_duplication(self):
        client, _ = self.client()
        for delta in ('syn', 'thetic'):
            client.event({'method': 'item/agentMessage/delta', 'params': {
                'threadId': client.thread, 'itemId': 'answer-1', 'delta': delta}})
        client.event({'method': 'item/completed', 'params': {'threadId': client.thread,
                     'item': {'id': 'answer-1', 'type': 'agentMessage', 'text': 'synthetic'}}})
        self.assertEqual(list(client.blocks.values()).count('synthetic'), 1)
        self.assertTrue(all(' ' <= c <= '~' for c in compact.visible('\x1b[2J\u00e9\n\u4e2d')))


if __name__ == '__main__':
    unittest.main()
