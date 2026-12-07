"""Decisions API (AI Studio, free then paid key), proactive gate, memory filter and slim tool layout."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from hakimi.bridge.delivery_guard import DeliveryGuard
from hakimi.bridge.turn_coordinator import TurnCoordinator
from hakimi.models import aux_config, decision_client, turn_decision
from hakimi.models.decision_client import DecisionClient, DecisionUnavailable, next_quota_reset, noul
from hakimi.models.vertex_session import VertexSession, declarations, dispatched
from hakimi.prompt.tool_selection import CORE, DISPATCH, LITE_CORE, ON_DEMAND, OPTIONAL, ROUTE_HINTS, slim_layout, tail_note
from test_drawing_qq import message, turn

CFG = {'enabled': True, 'model': 'decision-test', 'timeout_seconds': 5, 'paid_daily_request_limit': 2,
       'free_daily_request_limit': 100, 'gate_enabled': True, 'gate_modes': ['上下文积累判断'],
       'routing_enabled': True, 'memory_filter_enabled': True, 'free_tier_private_sessions': False}
Q = {'q': noul('ok?')}


def answer(probabilities, tokens=50):
    """A Decisions API response with one noul answer per key."""
    body = {'answers': {key: {'type': 'noul', 'noul': p, 'confidence': max(p, 1 - p)}
                        for key, p in probabilities.items()},
            'usage': {'total_input_tokens': tokens, 'total_output_tokens': 0, 'total_tokens': tokens}}
    return io.BytesIO(json.dumps(body).encode())


def http_error(code, body):
    return HTTPError('https://example.invalid', code, 'x', {}, io.BytesIO(json.dumps(body).encode()))


QUOTA = {'error': {'code': 429, 'message': 'Resource exhausted', 'status': 'RESOURCE_EXHAUSTED'}}


class FakeOpener:
    def __init__(self, *results):
        self.results, self.keys, self.requests = list(results), [], []

    def open(self, request, timeout):
        self.keys.append(request.get_header('X-goog-api-key'))
        self.requests.append(request)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class DecisionClientTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        (self.base / 'state').mkdir()
        self.now = 1_765_000_000.0

    def client(self, opener, **cfg):
        return DecisionClient(self.base, dict(CFG, **cfg), keys={'free': 'FREE', 'paid': 'PAID'}, opener=opener,
                              clock=lambda: self.now)

    def test_request_shape_and_free_key_first(self):
        opener = FakeOpener(answer({'q': .9}))
        answers = self.client(opener).decide('t', '群聊内容', Q)
        self.assertEqual(decision_client.probability(answers, 'q'), .9)
        self.assertEqual(opener.keys, ['FREE'])
        request = opener.requests[0]
        self.assertTrue(request.full_url.endswith('/v1beta/decisions'))
        self.assertEqual(json.loads(request.data), {'model': 'decision-test', 'input': '群聊内容', 'questions': Q})
        log = [json.loads(line) for line in (self.base / 'state/decision_calls.jsonl').read_text().splitlines()]
        self.assertEqual((log[0]['tier'], log[0]['input_tokens'], log[0]['questions']), ('free', 50, 1))
        self.assertNotIn('FREE', json.dumps(log))
        self.assertNotIn('群聊', json.dumps(log, ensure_ascii=False))

    def test_free_429_uses_paid_and_repeats_rest_free_until_pacific_midnight(self):
        opener = FakeOpener(http_error(429, QUOTA), answer({'q': .5}))
        client = self.client(opener, paid_daily_request_limit=10)
        client.decide('t', 'x', Q)
        self.assertEqual(opener.keys, ['FREE', 'PAID'])
        state = json.loads((self.base / decision_client.STATE_FILE).read_text())
        self.assertEqual(state['free_blocked_until'], self.now + 60)
        for _ in range(2):
            self.now = float(state['free_blocked_until']) + 1
            opener.results += [http_error(429, QUOTA), answer({'q': .5})]
            client.decide('t', 'x', Q)
            state = json.loads((self.base / decision_client.STATE_FILE).read_text())
        self.assertEqual(state['free_blocked_until'], next_quota_reset(self.now))

    def test_local_free_budget_and_paid_cap_and_private_chats(self):
        opener = FakeOpener(answer({'q': .5}), answer({'q': .5}), answer({'q': .5}))
        client = self.client(opener, free_daily_request_limit=1)
        client.decide('t', 'x', Q)
        client.decide('t', 'x', Q)
        client.decide('t', 'x', Q, allow_free=False)
        self.assertEqual(opener.keys, ['FREE', 'PAID', 'PAID'])
        with self.assertRaises(DecisionUnavailable):
            client.decide('t', 'x', Q)

    def test_safety_block_is_not_retried_on_paid(self):
        opener = FakeOpener(http_error(400, {'error': {'code': 'safety', 'message': 'blocked'}}))
        with self.assertRaisesRegex(DecisionUnavailable, 'safety'):
            self.client(opener).decide('t', 'x', Q)
        self.assertEqual(opener.keys, ['FREE'])

    def test_malformed_answers_and_requests(self):
        bad = io.BytesIO(json.dumps({'usage': {}}).encode())
        with self.assertRaises(DecisionUnavailable):
            self.client(FakeOpener(bad)).decide('t', 'x', Q)
        with self.assertRaises(ValueError):
            self.client(FakeOpener()).decide('t', 'x', {'bad key!': noul('x')})
        self.assertIsNone(decision_client.probability({'q': {'noul': 'high'}}, 'q'))


def models_page(*models):
    body = {'models': [{'name': 'models/' + name, 'supportedGenerationMethods': [method]} for name, method in models]}
    return io.BytesIO(json.dumps(body).encode())


class OptionalityTests(unittest.TestCase):
    """Without a key nothing changes; adding one turns the whole flow on."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        (self.base / 'state').mkdir()
        env = patch.dict('os.environ', {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in decision_client.ENV_KEYS.values():
            os.environ.pop(name, None)
        decision_client._CONFIGURED.clear()

    def test_no_key_means_previous_behaviour(self):
        self.assertIsNone(decision_client.client_for(self.base))
        self.assertEqual(aux_config.tool_layout(self.base), 'full')
        claim, context = {}, {'scoped_memory_data': ['a', 'b', 'c', 'd']}
        self.assertIsNone(turn_decision.apply({'session_key': 'group:7', 'wake_mode': '上下文积累判断'},
                                              self.base, context, claim))
        self.assertEqual(claim, {})
        self.assertEqual(len(context['scoped_memory_data']), 4)

    def test_key_file_turns_everything_on(self):
        (self.base / 'secrets').mkdir()
        (self.base / 'secrets/aistudio_free.key').write_text('FREE\n')
        self.assertIsNotNone(decision_client.client_for(self.base))
        self.assertEqual(aux_config.tool_layout(self.base), 'slim')
        self.assertEqual(decision_client.client_for(self.base).keys(), {'free': 'FREE', 'paid': ''})

    def test_environment_key_and_explicit_switches(self):
        os.environ['HAKIMI_DECISION_PAID_KEY'] = 'PAID'
        self.assertEqual(aux_config.tool_layout(self.base), 'slim')
        (self.base / 'aux_config.json').write_text(json.dumps({'decision': {'enabled': False}}))
        decision_client._CONFIGURED.clear()
        self.assertIsNone(decision_client.client_for(self.base))
        self.assertEqual(aux_config.tool_layout(self.base), 'full')
        (self.base / 'aux_config.json').write_text(json.dumps({'tool_layout': {'mode': 'full'}}))
        decision_client._CONFIGURED.clear()
        self.assertIsNotNone(decision_client.client_for(self.base))
        self.assertEqual(aux_config.tool_layout(self.base), 'full')

    def test_model_is_discovered_and_cached(self):
        opener = FakeOpener(models_page(('gemini-x-pro', 'generateContent'), ('gemini-decision-2-preview', 'createDecision'),
                                        ('gemini-decision-1', 'createDecision')),
                            answer({'q': .1}), answer({'q': .2}))
        client = DecisionClient(self.base, dict(CFG, model=''), keys={'free': 'FREE', 'paid': ''}, opener=opener)
        client.decide('t', 'x', Q)
        client.decide('t', 'x', Q)
        state = json.loads((self.base / decision_client.STATE_FILE).read_text())
        self.assertEqual(state['model'], 'gemini-decision-1')
        self.assertEqual(len(opener.keys), 3)  # One discovery, two calls.

    def test_no_decision_model_found_is_unavailable(self):
        client = DecisionClient(self.base, dict(CFG, model=''), keys={'free': 'FREE', 'paid': ''},
                                opener=FakeOpener(models_page(('gemini-x-pro', 'generateContent'))))
        with self.assertRaisesRegex(DecisionUnavailable, 'no_model'):
            client.decide('t', 'x', Q)

    def test_repeated_failures_rest_without_touching_the_network(self):
        opener = FakeOpener(*[URLError('down') for _ in range(6)])
        client = DecisionClient(self.base, CFG, keys={'free': 'FREE', 'paid': 'PAID'}, opener=opener)
        for _ in range(decision_client.BREAKER_FAILURES):
            with self.assertRaises(DecisionUnavailable):
                client.decide('t', 'x', Q)
        calls = len(opener.keys)
        with self.assertRaisesRegex(DecisionUnavailable, 'resting'):
            client.decide('t', 'x', Q)
        self.assertEqual(len(opener.keys), calls)

    def test_gate_stops_skipping_when_answers_look_broken(self):
        allowed = [turn_decision.gate_allows_skip(self.base, True) for _ in range(30)]
        self.assertTrue(all(allowed[:turn_decision.GATE_MIN_SAMPLES - 1]))
        self.assertFalse(allowed[-1])
        for _ in range(turn_decision.GATE_WINDOW):
            turn_decision.gate_allows_skip(self.base, False)
        self.assertTrue(turn_decision.gate_allows_skip(self.base, True))


class TurnDecisionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        (self.base / 'aux_config.json').write_text(json.dumps({'decision': CFG, 'tool_layout': {'mode': 'slim'}}))

    def context(self):
        notes = ['[M1] 人物·记 12-01：小王喜欢猫', '[M2] 话题·记 12-02：期末周', '[M3] 话题·记 12-03：原神新版本',
                 '[M4] 约定·记 12-04：周五一起打游戏']
        return {'recent_context_messages': [
                    {'message_id': '101', 'user_id': '12345', 'nickname': '小王', 'text': '今天好冷'},
                    {'message_id': '102', 'user_id': 'SELF', 'nickname': '哈基米', 'text': '多穿点'}],
                'reply_target': {'message_id': '101'}, 'scoped_memory_data': list(notes),
                'rolling_and_axial_memory': {'vertical_threads': {'person_and_commitments': [notes[0], notes[3]],
                                                                  'topics_and_episodes': [notes[1], notes[2]]},
                                             'horizontal_timeline': [{'id': f'M{i}'} for i in range(1, 5)]}}

    def answers(self, reply=.05, tools=None, memories=(.9, .1, .1, .6)):
        tools = tools or {}
        values = {'should_reply': reply, **{turn_decision.tool_key(name): tools.get(name, .1) for name in ROUTE_HINTS},
                  **{f'mem_{i}': p for i, p in enumerate(memories)}}
        return {key: {'type': 'noul', 'noul': p} for key, p in values.items()}

    def test_gate_routing_and_memory_filter(self):
        client = Mock()
        client.decide.return_value = self.answers(tools={'video.watch': .9, 'time.now': .8, 'members.mention': .95,
                                                         'math.send': .85, 'files.send': .7})
        claim, context = {}, self.context()
        result = turn_decision.apply({'session_key': 'group:7', 'wake_mode': '上下文积累判断'},
                                     self.base, context, claim, client=client)
        self.assertIs(result['reply'], False)
        self.assertEqual(result['tools'], ['math.send', 'members.mention', 'video.watch'])  # Top three above .75.
        self.assertEqual(len(context['scoped_memory_data']), 2)
        self.assertEqual(context['rolling_and_axial_memory']['vertical_threads']['topics_and_episodes'], [])
        purpose, text, questions = client.decide.call_args.args
        self.assertTrue(client.decide.call_args.kwargs['allow_free'])
        self.assertIn('should_reply', questions)
        self.assertIn('哈基米：多穿点', text)
        self.assertIn('→[101] 小王：今天好冷', text)
        self.assertNotIn('12345', text)

    def test_mentions_are_never_gated_and_private_chats_use_paid_only(self):
        client = Mock()
        client.decide.return_value = self.answers()
        claim = {}
        turn_decision.apply({'session_key': 'private:9', 'wake_mode': '即时唤醒(被@/私聊)'}, self.base,
                            self.context(), claim, client=client)
        self.assertNotIn('reply', claim['_decision'])
        self.assertNotIn('should_reply', client.decide.call_args.args[2])
        self.assertFalse(client.decide.call_args.kwargs['allow_free'])

    def test_likely_reply_passes_and_one_memory_always_stays(self):
        client = Mock()
        client.decide.return_value = self.answers(reply=.6, memories=(.1, .2, .05, .15))
        claim, context = {}, self.context()
        turn_decision.apply({'session_key': 'group:7', 'wake_mode': '上下文积累判断'}, self.base, context, claim,
                            client=client)
        self.assertNotIn('reply', claim['_decision'])
        self.assertEqual(context['scoped_memory_data'], ['[M2] 话题·记 12-02：期末周'])

    def test_failure_leaves_context_untouched(self):
        client = Mock()
        client.decide.side_effect = DecisionUnavailable('timeout')
        claim, context = {}, self.context()
        self.assertIsNone(turn_decision.apply({'session_key': 'group:7', 'wake_mode': '上下文积累判断'},
                                              self.base, context, claim, client=client))
        self.assertEqual(len(context['scoped_memory_data']), 4)
        self.assertEqual(claim['_decision'], {'error': 'timeout'})

    def test_partial_answers_change_nothing_they_do_not_cover(self):
        client = Mock()
        client.decide.return_value = {'mem_0': {'noul': .9}}
        claim, context = {}, self.context()
        turn_decision.apply({'session_key': 'group:7', 'wake_mode': '上下文积累判断'}, self.base, context, claim,
                            client=client)
        self.assertNotIn('reply', claim['_decision'])
        self.assertEqual(len(context['scoped_memory_data']), 4)


HYDROGEN_ROUTE = {'model': 'gemini-4-hydrogen', 'reason': 'routine_default'}
LITE = 'gemini-3.5-flash-lite'


class ReplyLaneTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        (self.base / 'aux_config.json').write_text(json.dumps({'decision': CFG, 'tool_layout': {'mode': 'full'}}))
        (self.base / 'antigravity_tasks.json').write_text(json.dumps(
            {'complex': 'gemini-4-neon-high', 'complex_daily_limit': 1}))

    def decide(self, routing, deep=None, light=None, wake='即时唤醒(被@/私聊)'):
        client = Mock()
        values = {key: p for key, p in (('deep', deep), ('light', light)) if p is not None}
        client.decide.return_value = {key: {'type': 'noul', 'noul': p} for key, p in values.items()}
        claim = {'payload': {'trigger_id': 't1'}, 'task_model_routing': dict(routing)}
        context = {'recent_context_messages': [{'message_id': '1', 'user_id': '5', 'nickname': '小王', 'text': '早'}]}
        result = turn_decision.apply({'session_key': 'group:7', 'wake_mode': wake}, self.base, context, claim,
                                     client=client)
        return claim, result, client

    def test_short_banter_goes_to_the_lite_model(self):
        claim, result, client = self.decide(HYDROGEN_ROUTE, deep=.03, light=.93)
        self.assertEqual(set(client.decide.call_args.args[2]), {'deep', 'light'})  # One request for everything.
        self.assertEqual(claim['task_model_routing'],
                         {'model': LITE, 'reason': 'decision_lite', 'lane': 'lite', 'rule_reason': 'routine_default'})
        self.assertEqual((result['lane'], result['route']), ('lite', 'decision_lite'))

    def test_ordinary_questions_stay_on_hydrogen(self):
        for deep, light in ((.4, .95), (.05, .6), (.05, None)):
            claim, result, _ = self.decide(HYDROGEN_ROUTE, deep=deep, light=light)
            self.assertEqual(claim['task_model_routing'], HYDROGEN_ROUTE)
            self.assertNotIn('route', result)

    def test_hard_question_moves_to_complex_within_quota(self):
        claim, result, _ = self.decide(HYDROGEN_ROUTE, deep=.9, light=.01)
        self.assertEqual(claim['task_model_routing']['provider'], 'antigravity')
        self.assertEqual(claim['task_model_routing']['reason'], 'decision_complex')
        (self.base / 'state').mkdir(exist_ok=True)
        from hakimi.models.antigravity_tasks import _quota_day
        (self.base / 'state/antigravity_complex_quota.json').write_text(json.dumps({'day': _quota_day(), 'triggers': ['x']}))
        claim, result, _ = self.decide(HYDROGEN_ROUTE, deep=.9, light=.01)
        self.assertEqual(claim['task_model_routing'], HYDROGEN_ROUTE)  # Quota used up: stays on Hydrogen.

    def test_rule_guess_is_overruled_only_when_the_model_is_sure(self):
        guessed = {'model': 'gemini-4-neon-high', 'reason': 'technical_reasoning', 'provider': 'antigravity'}
        with patch('hakimi.models.vertex_route.load', return_value=Mock(enabled=True, model='gemini-4-hydrogen')):
            claim, _, _ = self.decide(guessed, deep=.1, light=.95)
            self.assertEqual(claim['task_model_routing'], {'model': 'gemini-4-hydrogen', 'reason': 'decision_standard',
                                                           'rule_reason': 'technical_reasoning'})
            claim, _, _ = self.decide(guessed, deep=.5, light=.1)
            self.assertEqual(claim['task_model_routing'], guessed)

    def test_explicit_requests_and_skipped_turns_keep_the_rule(self):
        explicit = {'model': 'gemini-4-neon-high', 'reason': 'explicit_derivation', 'provider': 'antigravity'}
        claim, result, client = self.decide(explicit, deep=.01, light=.99)
        self.assertIsNone(result)  # Nothing else to ask in a full layout: no request at all.
        client.decide.assert_not_called()
        self.assertEqual(claim['task_model_routing'], explicit)

    def test_lite_lane_blocked_for_mentions_routed_tools_and_cross_group_recall_but_allows_passive_hints(self):
        cases = [
            ('mention_request', {'recent_context_messages': [{'message_id': '1', 'user_id': '5', 'nickname': '小王', 'text': '@哈基米 at一下阿明再说说看'}],
                                 'reply_target': {'message_id': '1', 'user_id': '5'}}),
            ('cross_group_person_memory', {'recent_context_messages': [{'message_id': '1', 'user_id': '5', 'nickname': '小王', 'text': '@哈基米 你认识阿明吗'}],
                                           'reply_target': {'message_id': '1', 'user_id': '5'},
                                           'scoped_memory_data': ['[M1] 人物99(阿明)·关系印象：银白发星龙\n来源：group:8']}),
        ]
        for expected_reason, ctx in cases:
            client = Mock()
            client.decide.return_value = {'deep': {'type': 'noul', 'noul': .01}, 'light': {'type': 'noul', 'noul': .98}}
            claim = {'payload': {'trigger_id': 't1'}, 'task_model_routing': dict(HYDROGEN_ROUTE)}
            result = turn_decision.apply({'session_key': 'group:7', 'wake_mode': '即时唤醒(被@/私聊)'},
                                         self.base, ctx, claim, client=client)
            self.assertEqual(result['lite_blocked'], expected_reason)
            self.assertEqual(result['lane'], 'standard')
            self.assertEqual(claim['task_model_routing'], HYDROGEN_ROUTE)

        # Quote-replies mentioning @哈基米 or passive image.read from earlier stickers must NOT block lite.
        client = Mock()
        values = {turn_decision.tool_key(name): .1 for name in ROUTE_HINTS}
        values[turn_decision.tool_key('image.read')] = .91
        values.update(deep=.01, light=.92)
        client.decide.return_value = {k: {'type': 'noul', 'noul': v} for k, v in values.items()}
        claim = {'payload': {'trigger_id': 't_quote'}, 'task_model_routing': dict(HYDROGEN_ROUTE)}
        ctx = {'recent_context_messages': [{'message_id': '1', 'user_id': '5', 'nickname': '小王',
                                            'text': '[引用消息(id=99)] @哈基米 那确实很神人了（）'}],
               'reply_target': {'message_id': '1', 'user_id': '5'}}
        (self.base / 'aux_config.json').write_text(json.dumps({'decision': CFG, 'tool_layout': {'mode': 'slim'}}))
        result = turn_decision.apply({'session_key': 'group:7', 'wake_mode': '即时唤醒(被@/私聊)'},
                                     self.base, ctx, claim, client=client)
        self.assertNotIn('lite_blocked', result)
        self.assertEqual(result['lane'], 'lite')
        self.assertEqual(claim['task_model_routing']['model'], LITE)
        (self.base / 'aux_config.json').write_text(json.dumps({'decision': CFG, 'tool_layout': {'mode': 'full'}}))

                # Passive background hints (memory.social / diary.read) must NOT block everyday banter from lite.
        client = Mock()
        client.decide.return_value = {'deep': {'type': 'noul', 'noul': .01}, 'light': {'type': 'noul', 'noul': .97}}
        claim = {'payload': {'trigger_id': 't_pass'}, 'task_model_routing': dict(HYDROGEN_ROUTE),
                 '_prompt_tool_hints': ['diary.read', 'memory.social']}
        ctx = {'recent_context_messages': [{'message_id': '1', 'user_id': '5', 'nickname': '小王', 'text': '今天好冷呀'}],
               'reply_target': {'message_id': '1', 'user_id': '5'}}
        result = turn_decision.apply({'session_key': 'group:7', 'wake_mode': '即时唤醒(被@/私聊)'},
                                     self.base, ctx, claim, client=client)
        self.assertNotIn('lite_blocked', result)
        self.assertEqual(result['lane'], 'lite')
        self.assertEqual(claim['task_model_routing']['model'], LITE)

        # Routed non-passive tool (including members.mention) in slim layout holds on Hydrogen.
        (self.base / 'aux_config.json').write_text(json.dumps({'decision': CFG, 'tool_layout': {'mode': 'slim'}}))
        client = Mock()
        values = {turn_decision.tool_key(name): .1 for name in ROUTE_HINTS}
        values[turn_decision.tool_key('members.mention')] = .92
        values.update(deep=.01, light=.97)
        client.decide.return_value = {k: {'type': 'noul', 'noul': v} for k, v in values.items()}
        claim = {'payload': {'trigger_id': 't2'}, 'task_model_routing': dict(HYDROGEN_ROUTE)}
        ctx = {'recent_context_messages': [{'message_id': '1', 'user_id': '5', 'nickname': '小王', 'text': '调戏一下阿明'}],
               'reply_target': {'message_id': '1', 'user_id': '5'}}
        result = turn_decision.apply({'session_key': 'group:7', 'wake_mode': '即时唤醒(被@/私聊)'},
                                     self.base, ctx, claim, client=client)
        self.assertEqual(result['lite_blocked'], 'routed_tool')
        self.assertIn('members.mention', result['tools'])
        self.assertEqual(claim['task_model_routing'], HYDROGEN_ROUTE)

    def test_lite_needs_a_lite_model(self):
        cfg = dict(CFG, lite_model='')
        (self.base / 'aux_config.json').write_text(json.dumps({'decision': cfg, 'tool_layout': {'mode': 'full'}}))
        claim, result, _ = self.decide(HYDROGEN_ROUTE, deep=.01, light=.99)
        self.assertEqual(claim['task_model_routing'], HYDROGEN_ROUTE)
        self.assertEqual(result['lane'], 'standard')


def call(tool, **arguments):
    return {'functionCall': {'name': tool, 'args': arguments}}


def candidate(*parts):
    return {'candidates': [{'content': {'role': 'model', 'parts': list(parts)}, 'finishReason': 'STOP'}]}


class SlimLayoutTests(unittest.TestCase):
    def test_layout_is_fixed_and_offers_only_relevant_tools(self):
        names = {row['name'] for row in declarations()}
        self.assertNotIn(DISPATCH, names)
        selected = (names - OPTIONAL - ON_DEMAND) | {'video.watch'}
        declared, offered = slim_layout({'session_key': 'group:7'}, names, selected, routed=['calculator.evaluate', 'time.now', 'bogus'])
        self.assertEqual(declared, [name for name in CORE if name in names | {DISPATCH}])
        # The wake-time clock is in every prompt; time.now is never routed.
        self.assertEqual(offered, ['calculator.evaluate', 'video.watch'])
        note = tail_note(declarations(set(offered)))
        self.assertIn('- video.watch(', note)
        self.assertIn('tools.call', note)
        rows = declarations(set(declared))
        self.assertEqual(rows[-1]['name'], DISPATCH)
        self.assertTrue(all(name in note for name in ROUTE_HINTS))
        self.assertNotIn('members.mention', declared)  # Hydrogen stays on lean 10-tool CORE.
        self.assertIn('members.mention', tail_note([]))
        lite_declared, lite_offered = slim_layout({'session_key': 'group:7'}, names, selected, routed=['members.mention'], lite=True)
        self.assertEqual(lite_declared, [name for name in LITE_CORE if name in names | {DISPATCH}])
        self.assertIn('members.mention', lite_declared)
        self.assertNotIn('members.mention', lite_offered)

    def test_dispatched_unwraps_nested_flat_and_string_args(self):
        nested = dispatched(call(DISPATCH, name='time.now', args={'zone': 'x'}))
        self.assertEqual(nested['functionCall'], {'name': 'time.now', 'args': {'zone': 'x'}})
        self.assertEqual(nested['_wire'], DISPATCH)
        flat = dispatched(call(DISPATCH, name='web.read', url='https://a'))
        self.assertEqual(flat['functionCall']['args'], {'url': 'https://a'})
        text = dispatched(call(DISPATCH, name='web.read', args='{"url": "https://b"}'))
        self.assertEqual(text['functionCall']['args'], {'url': 'https://b'})
        self.assertEqual(dispatched(call(DISPATCH, name=DISPATCH))['functionCall']['name'], '')
        self.assertEqual(dispatched(call('reply.send', text='x')), call('reply.send', text='x'))


class SlimTurnTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        (self.base / 'aux_config.json').write_text(json.dumps({'tool_layout': {'mode': 'slim'}}))
        self.coordinator = TurnCoordinator(self.base)
        self.guard = DeliveryGuard(self.base / 'state/delivery_state.json', self.coordinator.outbox_path)
        self.calls = []

    def start(self, responses, text='@哈基米 现在几点'):
        self.assertTrue(self.coordinator.publish(turn(message(text)))['accepted'])
        claim = self.coordinator.claim_primary()
        session = VertexSession([], self.base, {}, transport=Mock(side_effect=responses), image_loader=lambda _: [])

        def tool(name, arguments, claim, timeout):
            self.calls.append((name, arguments))
            if name == 'reply.send':
                return {'ok': self.coordinator.submit_reply(claim['token'], [arguments['text']], 'gemini')['accepted']}
            if name == 'reply.skip':
                return {'ok': self.coordinator.complete(claim['token'])}
            return {'ok': True, 'now': '12:00'}

        session.tool_runner = tool
        return session, claim

    def test_dispatcher_runs_inner_tool_and_keeps_declarations_fixed(self):
        session, claim = self.start([candidate(call(DISPATCH, name='calculator.evaluate', args={})),
                                     candidate(call('reply.send', text='十二点啦'))])
        claim['_routed_tools'] = ['calculator.evaluate']
        self.assertEqual(session.generate('测试', self.coordinator, claim)['status'], 'SUCCESS')
        first, second = (c.args[0] for c in session.transport.call_args_list)
        declared = [row['name'] for row in first['tools'][0]['functionDeclarations']]
        self.assertEqual(set(declared), set(CORE))
        self.assertEqual(first['tools'], second['tools'])
        self.assertIn('- calculator.evaluate(', first['contents'][0]['parts'][-1]['text'])
        self.assertEqual(first['contents'][0], second['contents'][0])
        response = second['contents'][-1]['parts'][0]['functionResponse']
        self.assertEqual(response['name'], DISPATCH)
        self.assertEqual(self.calls[0], ('calculator.evaluate', {}))
        self.assertEqual(self.guard.next_message()[1], '十二点啦')

    def test_unknown_inner_tool_is_refused(self):
        session, claim = self.start([candidate(call(DISPATCH, name='image.draw', args={'prompt': 'x'})),
                                     candidate(call('reply.send', text='好'))])
        session.generate('测试', self.coordinator, claim)
        response = session.transport.call_args_list[1].args[0]['contents'][-1]['parts'][0]['functionResponse']
        self.assertEqual(response['response']['error'], 'unknown_tool')
        self.assertNotIn('image.draw', [name for name, _ in self.calls])

    def test_lite_turn_uses_lite_model_and_falls_back_once(self):
        models = []
        def transport(payload, timeout):
            models.append(session._turn_model)
            if len(models) == 1:
                raise RuntimeError('vertex_http_400')
            return candidate(call('reply.send', text='早呀'))
        session, claim = self.start([])
        session.transport = transport
        claim['task_model_routing'] = {'model': LITE, 'reason': 'decision_lite', 'lane': 'lite'}
        self.assertEqual(session.generate('测试', self.coordinator, claim)['status'], 'SUCCESS')
        self.assertEqual(models, [LITE, None])
        self.assertEqual(self.guard.next_message()[1], '早呀')
        self.assertTrue(self.coordinator.publish(turn(message('@哈基米 再见', ident='502')))['accepted'])
        second = dict(self.coordinator.claim_primary(), task_model_routing=HYDROGEN_ROUTE)
        session.transport = Mock(return_value=candidate(call('reply.send', text='拜拜')))
        session._turn_model = LITE
        session.generate('测试', self.coordinator, second)
        self.assertIsNone(session._turn_model)  # Never carried into the next turn.

    def test_gate_skips_before_any_vertex_request(self):
        session, claim = self.start([])
        claim['_decision'] = {'reply': False}
        result = session.generate('测试', self.coordinator, claim)
        self.assertTrue(result['decision_skipped'])
        session.transport.assert_not_called()
        self.assertEqual(self.calls, [('reply.skip', {})])


if __name__ == '__main__':
    unittest.main()
