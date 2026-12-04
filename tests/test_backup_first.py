"""One-off Vertex failures go to the backup first; the relay's Hydrogen gets its tools in the prompt."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hakimi.models import hydrogen_duty, video_hydrogen
from hakimi.models.argon_session import ArgonSession, wire_name

BACKUP = {'candidates': [{'content': {'role': 'model', 'parts': [{'text': 'backup'}]}, 'finishReason': 'STOP'}]}


class OneOffFailureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        session = ArgonSession.__new__(ArgonSession)
        session._video_profile = {'mode': 'companion_duty'}
        session._duty_root = self.root
        session._duty_epoch = 0
        session._failure_counted = False
        session._video_turn = False
        session.last_error = None

        def vertex(payload, timeout):
            session.last_error = {'http_status': 429, 'message': 'resource_exhausted'}
            raise RuntimeError('vertex_http_error')

        session._vertex_request = vertex
        session._video_request = Mock(return_value=BACKUP)
        self.session = session

    def test_first_429_is_answered_by_the_backup_and_still_counted(self):
        self.assertIs(self.session._observed_vertex_request({}, 60), BACKUP)
        self.session._video_request.assert_called_once()
        self.assertTrue(self.session._video_turn)
        duty = hydrogen_duty.snapshot(self.root)
        self.assertEqual((duty['mode'], duty['reason'], duty['count']), ('vertex', 'vertex_quota', 1))

    def test_backup_failure_still_fails_the_turn_for_the_fallback_model(self):
        self.session._video_request.side_effect = OSError('video_claude_failed')
        with self.assertRaisesRegex(OSError, 'video_claude_failed'):
            self.session._observed_vertex_request({}, 60)

    def test_unclassified_errors_and_deferring_sessions_do_not_hand_off(self):
        self.session.last_error = None
        self.session._vertex_request = Mock(side_effect=RuntimeError('vertex_turn_ownership_lost'))
        with self.assertRaises(RuntimeError):
            self.session._observed_vertex_request({}, 60)
        self.session._video_request.assert_not_called()
        self.setUp()
        self.session._defer_vertex_handoff = lambda: True
        with self.assertRaises(RuntimeError):
            self.session._observed_vertex_request({}, 60)
        self.session._video_request.assert_not_called()


class Unavailable(Exception):
    def __init__(self, code='unavailable', http_status=None):
        super().__init__(code)
        self.code = code
        if http_status is not None:
            self.http_status = http_status


SEND_SCHEMA = {'type': 'object', 'properties': {'text': {'type': 'string'}}}
TOOL_PAYLOAD = {
    'systemInstruction': {'parts': [{'text': '你是哈基米'}]},
    'contents': [{'role': 'user', 'parts': [{'text': '几点了'}]},
                 {'role': 'model', 'parts': [{'functionCall': {'id': 'c0', 'name': 'time.now', 'args': {}}}]},
                 {'role': 'user', 'parts': [{'functionResponse': {'id': 'c0', 'name': 'time.now',
                                                                  'response': {'local': '21:05'}}}]}],
    'tools': [{'functionDeclarations': [
        {'name': 'time.now', 'description': '时间', 'parametersJsonSchema': {'type': 'object', 'properties': {}}},
        {'name': 'reply.send', 'description': '发送', 'parametersJsonSchema': SEND_SCHEMA}]}]}


def answer(content):
    return {'model': 'gemini-4-hydrogen', 'choices': [{'finish_reason': 'stop',
            'message': {'role': 'assistant', 'content': content}}], 'usage': {'prompt_tokens': 9}}


def native(*calls):
    tool_calls = [{'id': ident, 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}
                  for ident, name, args in calls]
    return {'model': 'gemini-4-hydrogen', 'choices': [{'finish_reason': 'tool_calls',
            'message': {'role': 'assistant', 'content': '', 'tool_calls': tool_calls}}], 'usage': {'prompt_tokens': 9}}


class PromptedToolTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(video_hydrogen._RELAY_CALL_IDS, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_request(self, payload, *answers, responses=False):
        """answers: what the relay returns per request (an exception is raised)."""
        seen = {'primary': [], 'standby': 0}
        answers = list(answers)

        def run_text_duty(config, lane, generate, standby, *, allow_hydrogen=True):
            try:
                return generate('gemini-4-hydrogen', False)
            except Unavailable as exc:
                return standby(exc)

        def complete_primary(config, model, rows, **options):
            if options.get('tools') and not responses:
                raise Unavailable('provider_native_tools_unsupported')
            seen['primary'].append((rows, options))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        def complete(settings, rows, **options):
            seen['standby'] += 1
            call = {'id': 'c1', 'type': 'function',
                    'function': {'name': wire_name('reply.send'), 'arguments': '{"text": "sol"}'}}
            return {'model': settings['model'], 'choices': [{'finish_reason': 'tool_calls',
                    'message': {'content': None, 'tool_calls': [call]}}]}

        companion_text = types.SimpleNamespace(complete=complete, complete_primary=complete_primary,
                                               CognitionUnavailable=Unavailable, BudgetPaused=RuntimeError)
        duty = types.ModuleType('bili_companion.cognition.flash_duty')
        duty.HYDROGEN_MODELS = frozenset({'gemini-4-hydrogen'})
        duty.run_text_duty = run_text_duty
        modules = {'bili_companion': types.ModuleType('bili_companion'),
                   'bili_companion.cognition': types.ModuleType('bili_companion.cognition'),
                   'bili_companion.cognition.flash_duty': duty}
        session = types.SimpleNamespace(_owns_turn=lambda: True, _progress=None, timeout=60, last_error=None)
        settings = {'model': 'gpt-6.2-sol', 'budget': {'qq_hydrogen_profile': '/profile.json'}}
        with patch.dict(sys.modules, modules), \
                patch.object(video_hydrogen, '_companion', return_value=(companion_text, None)):
            result = video_hydrogen.request(session, payload, 60, settings, Path('/nonexistent'))
        return seen, result

    @staticmethod
    def call_of(result):
        call = result['candidates'][0]['content']['parts'][0]['functionCall']
        return call['name'], call['args']

    def test_hydrogen_gets_tools_in_the_prompt_and_its_json_becomes_tool_calls(self):
        seen, result = self.run_request(TOOL_PAYLOAD, answer(
            '```json\n{"tool_calls": [{"name": "reply.send", "arguments": {"text": "21:05 喵"}}]}\n```'))
        self.assertEqual(self.call_of(result), ('reply.send', {'text': '21:05 喵'}))
        self.assertEqual(result['_provider'], video_hydrogen.HYDROGEN_PROVIDER)
        self.assertEqual(seen['standby'], 0)
        rows, options = seen['primary'][0]
        self.assertIsNone(options['tools'])
        self.assertTrue(options['json_mode'])
        self.assertEqual([row['role'] for row in rows], ['system', 'user', 'assistant', 'user'])
        self.assertIn('"reply.send"', rows[0]['content'])
        self.assertTrue(rows[0]['content'].startswith('你是哈基米'))
        self.assertEqual(json.loads(rows[2]['content']), {'tool_calls': [{'name': 'time.now', 'arguments': {}}]})
        self.assertTrue(rows[3]['content'].startswith('TOOL_RESULT '))
        self.assertIn('21:05', rows[3]['content'])
        self.assertIn('"time.now"', rows[3]['content'])
        self.assertNotIn('f_', rows[2]['content'] + rows[3]['content'])
        self.assertFalse(any('tool_calls' in row or row['role'] == 'tool' for row in rows))

    def test_prose_or_unknown_tools_fall_back_to_the_standby_model(self):
        for content in ('无法通过外部工具发送回复：tool is not enabled for server external',
                        '{"tool_calls": [{"name": "shell.run", "arguments": {}}]}',
                        '{"tool_calls": []}'):
            with self.subTest(content=content):
                seen, result = self.run_request(TOOL_PAYLOAD, answer(content))
                self.assertEqual(seen['standby'], 1)
                self.assertEqual(self.call_of(result), ('reply.send', {'text': 'sol'}))

    def test_media_turns_skip_the_text_only_channel(self):
        payload = dict(TOOL_PAYLOAD, contents=[{'role': 'user', 'parts': [
            {'text': '看图'}, {'inlineData': {'mimeType': 'image/png', 'data': 'AAAA'}}]}])
        for responses in (False, True):
            seen, result = self.run_request(payload, answer('{}'), responses=responses)
            self.assertEqual((seen['primary'], seen['standby']), ([], 1))


FIRST_ROUND = dict(TOOL_PAYLOAD, contents=TOOL_PAYLOAD['contents'][:1])


class NativeResponsesToolTests(PromptedToolTests):
    def test_responses_profile_gets_native_tools_with_readable_names(self):
        seen, result = self.run_request(FIRST_ROUND, native(('call_r1', 'time_now', {})), responses=True)
        self.assertEqual(PromptedToolTests.call_of(result), ('time.now', {}))
        self.assertEqual(result['_provider'], video_hydrogen.HYDROGEN_PROVIDER)
        rows, options = seen['primary'][0]
        self.assertEqual([tool['function']['name'] for tool in options['tools']], ['time_now', 'reply_send'])
        self.assertNotIn('json_mode', options)
        self.assertNotIn('工具调用方式', json.dumps(rows, ensure_ascii=False))
        self.assertIn('call_r1', video_hydrogen._RELAY_CALL_IDS)

    def test_relay_issued_history_is_replayed_natively(self):
        video_hydrogen._RELAY_CALL_IDS['c0'] = None
        seen, result = self.run_request(TOOL_PAYLOAD, native(('call_r2', 'reply_send', {'text': '21:05 喵'})),
                                        responses=True)
        self.assertEqual(PromptedToolTests.call_of(result), ('reply.send', {'text': '21:05 喵'}))
        rows, options = seen['primary'][0]
        call = rows[2]['tool_calls'][0]
        self.assertEqual((call['id'], call['function']['name']), ('c0', 'time_now'))
        self.assertEqual(rows[3]['tool_call_id'], 'c0')

    def test_foreign_history_or_a_refused_replay_uses_prompted_tools(self):
        prompted = answer('{"tool_calls": [{"name": "reply.send", "arguments": {"text": "喵"}}]}')
        seen, result = self.run_request(TOOL_PAYLOAD, prompted, responses=True)
        self.assertEqual(len(seen['primary']), 1)
        self.assertIsNone(seen['primary'][0][1]['tools'])
        self.assertEqual(PromptedToolTests.call_of(result), ('reply.send', {'text': '喵'}))
        video_hydrogen._RELAY_CALL_IDS['c0'] = None
        seen, result = self.run_request(TOOL_PAYLOAD, Unavailable('provider_http_409', 409), prompted,
                                        responses=True)
        self.assertEqual([options['tools'] is None for _, options in seen['primary']], [False, True])
        self.assertEqual(PromptedToolTests.call_of(result), ('reply.send', {'text': '喵'}))

    def test_unknown_native_tool_or_other_failures_go_to_standby(self):
        for reply in (native(('call_x', 'shell_run', {})), Unavailable('provider_http_502', 502)):
            with self.subTest(reply=reply):
                seen, result = self.run_request(FIRST_ROUND, reply, responses=True)
                self.assertEqual((len(seen['primary']), seen['standby']), (1, 1))
                self.assertEqual(PromptedToolTests.call_of(result), ('reply.send', {'text': 'sol'}))


if __name__ == '__main__':
    unittest.main()
