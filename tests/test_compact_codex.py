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
