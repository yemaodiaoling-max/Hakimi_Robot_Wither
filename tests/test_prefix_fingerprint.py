"""Each Vertex request logs short hashes of its first bytes, to find where cache prefixes break."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hakimi.bridge.turn_coordinator import TurnCoordinator
from hakimi.models import vertex_session
from hakimi.models.vertex_session import VertexSession, prefix_fingerprint

TOOLS = [{'functionDeclarations': [{'name': 'reply.send'}, {'name': 'tools.list'}]}]


def payload(text, tools=TOOLS, extra=()):
    return {'contents': [{'role': 'user', 'parts': [{'text': text}]}, *extra], 'tools': tools}


class PrefixFingerprintTests(unittest.TestCase):
    def test_hashes_split_where_the_text_starts_to_differ(self):
        head = '人设' * 1000  # 6000 UTF-8 bytes
        a = prefix_fingerprint(payload(head + 'A' * 5000))
        b = prefix_fingerprint(payload(head + 'B' * 5000))
        self.assertEqual(a['tools'], b['tools'])
        for cut in ('256', '1024', '2048', '4096'):
            self.assertEqual(a['text'][cut], b['text'][cut])
        self.assertNotEqual(a['text']['8192'], b['text']['8192'])
        self.assertEqual((a['text_bytes'], a['contents']), (11000, 1))
        self.assertNotIn('16384', a['text'])

    def test_tool_set_changes_show_up_separately(self):
        other = [{'functionDeclarations': [{'name': 'image.draw'}, {'name': 'reply.send'}]}]
        a, b = prefix_fingerprint(payload('x' * 300)), prefix_fingerprint(payload('x' * 300, tools=other))
        self.assertNotEqual(a['tools'], b['tools'])
        self.assertEqual(a['text'], b['text'])
        self.assertEqual(len(a['tools']), 10)

    def test_odd_payloads_do_not_break_the_request(self):
        self.assertEqual(prefix_fingerprint({})['text'], {})
        self.assertEqual(prefix_fingerprint({'contents': ['bad']})['text_bytes'], 0)


class FakeStream:
    headers = {'X-Gateway-Request-Id': 'req-1'}

    def __init__(self):
        event = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': 'hi'}]}}],
                 'usageMetadata': {'promptTokenCount': 9}}
        self.lines = [('data: ' + json.dumps(event) + '\n').encode(), b'\n']

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self.lines)


class RequestWiringTests(unittest.TestCase):
    def test_vertex_request_returns_the_fingerprint_of_what_it_sent(self):
        sent = {}
        opener = Mock()
        opener.open.side_effect = lambda req, timeout: (sent.setdefault('body', json.loads(req.data)), FakeStream())[1]
        session = VertexSession.__new__(VertexSession)
        session.env = {'AGY_LLM_GATEWAY_URL': 'https://gateway.example.invalid', 'AGY_LLM_GATEWAY_MODELS': 'gemini-4-hydrogen',
                       'AGY_LLM_GATEWAY_CA_CERT': '', 'AGY_LLM_GATEWAY_API_KEY': 'synthetic'}
        session._progress = None
        session.state_path = None
        with patch.object(vertex_session, 'build_opener', return_value=opener), \
                patch.object(vertex_session.ssl, 'create_default_context'):
            result = session._request(payload('提示词' * 200), 30)
        self.assertEqual(result['_prefix_fingerprint'], prefix_fingerprint(sent['body']))

    def test_fingerprints_reach_the_routing_audit(self):
        def transport(body, timeout):
            text = body['contents'][-1]['parts'][0]
            reply = [{'functionCall': {'name': 'tools.list', 'args': {}}}] if len(body['contents']) == 1 else [{'text': 'hi'}]
            return {'candidates': [{'finishReason': 'STOP', 'content': {'role': 'model', 'parts': reply}}],
                    'usageMetadata': {'promptTokenCount': 100}, '_prefix_fingerprint': prefix_fingerprint(body)}
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            coordinator = TurnCoordinator(base)
            coordinator.publish({'session_key': 'group:123', 'trigger_id': 'fp',
                                 'recent_context_messages': [{'user_id': '1', 'message_id': '1', 'text': 'hi'}]})
            claim = coordinator.claim_primary()
            claim['task_model_routing'] = {'model': 'gemini-4-hydrogen', 'reason': 'test'}
            session = VertexSession([], base, {}, transport=transport, image_loader=lambda _: [])
            session.tool_runner = Mock(side_effect=lambda name, args, claim, timeout:
                                       session._tool(name, args, claim, timeout) if name == 'tools.list'
                                       else coordinator.submit_reply(claim['token'], [args['text']], 'gemini'))
            with patch('hakimi.models.task_routing.audit') as audit:
                session.generate('hi', coordinator, claim)
        requests = audit.call_args.args[4]
        self.assertEqual(len(requests), 2)
        first, second = (r['prefix'] for r in requests)
        self.assertEqual(first['tools'], second['tools'])
        self.assertEqual(first['text'], second['text'])  # the tool loop only appends contents
        self.assertGreater(second['contents'], first['contents'])


if __name__ == '__main__':
    unittest.main()
