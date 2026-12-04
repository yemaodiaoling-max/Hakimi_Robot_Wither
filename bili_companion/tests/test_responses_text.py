"""Relay Gemini text over the OpenAI Responses protocol, tools included."""
import json
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from bili_companion.cognition import companion_text, openai_responses
from bili_companion.cognition.gateway import CognitionUnavailable

TOOLS = [{'type': 'function', 'function': {'name': 'reply_send', 'description': '发送',
                                           'parameters': {'type': 'object', 'properties': {'text': {'type': 'string'}}}}}]
HISTORY = [
    {'role': 'system', 'content': '你是哈基米'},
    {'role': 'user', 'content': [{'type': 'text', 'text': '几点了'}]},
    {'role': 'assistant', 'content': None,
     'tool_calls': [{'id': 'call_a', 'type': 'function', 'function': {'name': 'time_now', 'arguments': ''}}]},
    {'role': 'tool', 'tool_call_id': 'call_a', 'content': '{"local": "21:05"}'},
    {'role': 'assistant', 'content': '我看看'},
]


def completed(output, status='completed'):
    return {'type': 'response.' + status, 'response': {
        'id': 'resp_1', 'model': 'gemini-4-hydrogen', 'status': status, 'output': output,
        'usage': {'input_tokens': 30, 'output_tokens': 7, 'total_tokens': 37,
                  'output_tokens_details': {'reasoning_tokens': 2}}}}


CALL = {'type': 'function_call', 'id': 'item_1', 'call_id': 'call_b', 'name': 'reply_send', 'arguments': '{"text":"喵"}'}


class RequestBodyTests(unittest.TestCase):
    def test_history_tools_and_limits_become_responses_items(self):
        body = openai_responses.request_body({
            'model': 'gemini-4-hydrogen', 'messages': HISTORY, 'max_output_tokens': 512, 'store': False,
            'tools': TOOLS, 'reasoning_effort': 'low', 'response_format': {'type': 'json_object'}})
        self.assertEqual(body['input'], [
            {'role': 'system', 'content': [{'type': 'input_text', 'text': '你是哈基米'}]},
            {'role': 'user', 'content': [{'type': 'input_text', 'text': '几点了'}]},
            {'type': 'function_call', 'call_id': 'call_a', 'name': 'time_now', 'arguments': '{}'},
            {'type': 'function_call_output', 'call_id': 'call_a', 'output': '{"local": "21:05"}'},
            {'role': 'assistant', 'content': [{'type': 'output_text', 'text': '我看看'}]}])
        self.assertEqual(body['tools'], [{'type': 'function', 'name': 'reply_send', 'description': '发送',
                                          'parameters': TOOLS[0]['function']['parameters']}])
        self.assertEqual((body['max_output_tokens'], body['store'], body['stream']), (512, False, True))
        self.assertEqual((body['reasoning'], body['text']), ({'effort': 'low'}, {'format': {'type': 'json_object'}}))

    def test_interleaved_media_parts(self):
        body = openai_responses.request_body({'model': 'm', 'max_tokens': 64, 'messages': [{'role': 'user', 'content': [
            {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,AA', 'detail': 'low'}},
            {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,BB'}},
            {'type': 'input_audio', 'input_audio': {'data': 'CC', 'format': 'wav'}}]}]})
        self.assertEqual(body['input'][0]['content'], [
            {'type': 'input_image', 'image_url': 'data:image/jpeg;base64,AA', 'detail': 'low'},
            {'type': 'input_image', 'image_url': 'data:image/jpeg;base64,BB'},
            {'type': 'input_audio', 'input_audio': {'data': 'CC', 'format': 'wav'}}])
        self.assertNotIn('store', body)
        with self.assertRaises(CognitionUnavailable):
            openai_responses.request_body({'model': 'm', 'max_tokens': 64, 'messages': [
                {'role': 'tool', 'tool_call_id': 'x', 'content': [{'type': 'image_url', 'image_url': {'url': 'u'}}]}]})


class ChatResponseTests(unittest.TestCase):
    def parse(self, event):
        return openai_responses.chat_response(b'data: ' + json.dumps(event, ensure_ascii=False).encode() + b'\n')

    def test_function_calls_become_chat_tool_calls(self):
        value = self.parse(completed([{'type': 'reasoning', 'id': 'r'}, CALL]))
        choice = value['choices'][0]
        self.assertEqual(choice['finish_reason'], 'tool_calls')
        self.assertEqual(choice['message']['tool_calls'], [
            {'id': 'call_b', 'type': 'function', 'function': {'name': 'reply_send', 'arguments': '{"text":"喵"}'}}])
        self.assertEqual(value['usage']['completion_tokens_details'], {'reasoning_tokens': 2})

    def test_text_and_truncation(self):
        message = {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': '喵'}]}
        self.assertEqual(self.parse(completed([message]))['choices'][0], {
            'message': {'content': '喵', 'tool_calls': []}, 'finish_reason': 'stop'})
        self.assertEqual(self.parse(completed([message], 'incomplete'))['choices'][0]['finish_reason'], 'length')

    def test_relay_errors_reported_as_text_are_failures(self):
        text = '\n⚠ INVALID_ARGUMENT (code 400): Unable to process input image.\n'
        with self.assertRaisesRegex(CognitionUnavailable, 'provider_responses_error'):
            self.parse(completed([{'type': 'message', 'content': [{'type': 'output_text', 'text': text}]}]))


class _Socket:
    def settimeout(self, value):
        pass


class _Response:
    def __init__(self, events):
        self.data = b''.join(b'data: ' + json.dumps(e, ensure_ascii=False).encode() + b'\n\n' for e in events)
        self.headers = SimpleNamespace(get_content_type=lambda: 'text/event-stream')
        self.fp = SimpleNamespace(raw=SimpleNamespace(_sock=_Socket()))

    def read1(self, size):
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Ledger:
    def __init__(self):
        self.settled = []

    def reserve(self, *args):
        return True

    def settle(self, request_id, cost):
        self.settled.append(cost)

    def ambiguous(self, request_id):
        self.settled.append(None)


class CompleteTests(unittest.TestCase):
    def run_complete(self, events, **options):
        sent = []
        ledger = _Ledger()

        class Opener:
            def open(self, request, timeout):
                sent.append((request.full_url, json.loads(request.data), dict(request.header_items())))
                return _Response(events)

        with TemporaryDirectory() as temp:
            key = Path(temp) / 'key'
            key.write_text('sk-test')
            settings = dict(model='gemini-4-hydrogen', api_key_file=str(key), base_url='https://relay.example/v1',
                            budget={}, rates=(Decimal('1'), Decimal('2')), reasoning_effort='low',
                            output_limit_parameter='max_output_tokens', send_json_mode=True,
                            wire_protocol='responses', original_relay=True)
            with patch.object(companion_text, 'build_opener', return_value=Opener()), \
                    patch.object(companion_text, 'video_budget', return_value=ledger), \
                    patch.object(companion_text.OpenAICompatibleClient, 'usage_snapshot', return_value=None):
                value = companion_text.complete(settings, HISTORY, max_tokens=256, tools=TOOLS, timeout=30, **options)
        return value, sent, ledger

    def test_tool_turn_round_trip(self):
        ticks = []
        value, sent, ledger = self.run_complete(
            [{'type': 'response.created'}, {'type': 'response.function_call_arguments.delta', 'delta': '{'},
             completed([CALL])], progress=lambda: ticks.append(1) or True)
        url, body, headers = sent[0]
        self.assertEqual(url, 'https://relay.example/v1/responses')
        self.assertEqual(headers['Accept'], 'text/event-stream')
        self.assertEqual((body['store'], body['max_output_tokens'], body['reasoning']), (False, 256, {'effort': 'low'}))
        self.assertEqual(body['tools'][0]['name'], 'reply_send')
        self.assertNotIn('messages', body)
        self.assertNotIn('stream_options', body)
        self.assertEqual(value['choices'][0]['message']['tool_calls'][0]['id'], 'call_b')
        self.assertEqual(value['_requested_reasoning_effort'], 'low')
        self.assertTrue(ticks)
        self.assertEqual(ledger.settled, [None])

    def test_stream_without_terminal_event_or_lost_ownership_fails(self):
        with self.assertRaisesRegex(CognitionUnavailable, 'text_stream_incomplete'):
            self.run_complete([{'type': 'response.created'}])
        with self.assertRaisesRegex(CognitionUnavailable, 'turn_ownership_lost'):
            self.run_complete([{'type': 'response.output_text.delta', 'delta': '喵'}, completed([])],
                              progress=iter([True, True, True, False]).__next__)


class NativeToolGuardTests(unittest.TestCase):
    def test_hydrogen_tools_need_the_responses_protocol(self):
        profile = SimpleNamespace(observer_model='gemini-4-hydrogen', raw={'wire_protocol': 'openai'})
        with patch.object(companion_text, 'complete') as complete:
            with self.assertRaisesRegex(CognitionUnavailable, 'provider_native_tools_unsupported'):
                companion_text._complete_original({}, profile, HISTORY, max_tokens=64, tools=TOOLS)
            complete.assert_not_called()


if __name__ == '__main__':
    unittest.main()
