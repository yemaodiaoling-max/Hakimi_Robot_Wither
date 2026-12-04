"""Live chunks: Sol, then Hydrogen on the same relay, and Vertex only after both failed."""
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from bili_companion.cognition.gateway import HYDROGEN
from bili_companion.cognition.live import CognitionEngine
from bili_companion.cognition.video_duty import VideoDuty
from bili_companion.cognition.routing import (
    HydrogenRouteEngine, LIVE_RELAY_MAX_SHARE, PRIMARY, live_relay_profile)
from bili_companion.memory import MemoryStore
from bili_companion.policy.budget import BudgetLedger
from bili_companion.runtime.storage import Database
from test_cognition_live import Client, response as synthetic_response

SOL = 'gpt-6.2-sol'
CHUNK = {'contents': [{'role': 'user', 'parts': [
    {'inlineData': {'mimeType': 'video/mp4', 'data': 'AAAA'}}, {'text': 'live chunk'}]}]}


def answer(model):
    value = synthetic_response({})
    value['_provider_response_metadata'] = {'reported_model': model}
    return value


class LiveRelayRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / 'calls.sqlite3')
        self.ledger = BudgetLedger(self.db, monthly='1', daily='1')
        self.memory = MemoryStore(self.db)
        self.common = dict(clock=lambda: 1793600000, max_output_tokens=128,
                           price_resolver=lambda model, now: (Decimal('1'), Decimal('2')), request_usd_limit='.04')

    def engine(self, client, model):
        return CognitionEngine(client, self.ledger, self.memory, observer_model=model, decider_model=model, **self.common)

    def route(self, sol, relay, vertex, *, draw=0.9, share=0.3, with_relay=True):
        self.sol, self.relay, self.vertex = sol, relay, vertex
        return HydrogenRouteEngine(Client([]), self.ledger, self.memory, observer_model=PRIMARY, decider_model=PRIMARY,
            fallback=self.engine(vertex, HYDROGEN), claude_video_engine=self.engine(sol, SOL),
            live_relay_engine=self.engine(relay, HYDROGEN) if with_relay else None,
            live_relay_share=share, live_relay_random=lambda: draw, **self.common)

    def models(self):
        return ([m for m, _ in self.sol.requests], [m for m, _ in self.relay.requests], [m for m, _ in self.vertex.requests])

    def test_sol_is_the_usual_live_observer(self):
        engine = self.route(Client([answer(SOL)]), Client([]), Client([]), draw=0.9)
        result, _, _ = engine._call(PRIMARY, CHUNK, purpose='live-observe')
        self.assertEqual(result['_accepted_observation_model'], SOL)
        self.assertEqual(self.models(), ([SOL], [], []))

    def test_some_draws_go_to_relay_hydrogen_first(self):
        engine = self.route(Client([]), Client([answer(HYDROGEN)]), Client([]), draw=0.1)
        result, _, _ = engine._call(PRIMARY, CHUNK, purpose='live-observe')
        self.assertEqual(result['_accepted_observation_model'], HYDROGEN)
        self.assertEqual(self.models(), ([], [HYDROGEN], []))

    def test_failed_sol_falls_to_relay_hydrogen_not_vertex(self):
        engine = self.route(Client([TimeoutError()]), Client([answer(HYDROGEN)]), Client([]))
        _, identity, _ = engine._call(PRIMARY, CHUNK, purpose='live-observe')
        self.assertEqual(self.models(), ([SOL], [HYDROGEN], []))
        events = engine.role_events_for([identity])
        self.assertEqual([e['model'] for e in events], [SOL, HYDROGEN])
        self.assertEqual([e['state'] for e in events], ['unknown', 'settled'])

    def test_vertex_only_after_both_relay_models_failed(self):
        engine = self.route(Client([TimeoutError()]), Client([TimeoutError()]), Client([answer(HYDROGEN)]))
        _, identity, _ = engine._call(PRIMARY, CHUNK, purpose='live-observe')
        self.assertEqual(self.models(), ([SOL], [HYDROGEN], [HYDROGEN]))
        self.assertEqual(len(engine.role_events_for([identity])), 3)

    def test_relay_hydrogen_failing_first_still_tries_sol_before_vertex(self):
        engine = self.route(Client([answer(SOL)]), Client([TimeoutError()]), Client([]), draw=0.1)
        result, _, _ = engine._call(PRIMARY, CHUNK, purpose='live-observe')
        self.assertEqual(result['_accepted_observation_model'], SOL)
        self.assertEqual(self.models(), ([SOL], [HYDROGEN], []))

    def test_hydrogen_share_stays_below_sol(self):
        engine = self.route(Client([]), Client([]), Client([]), share=0.9)
        self.assertEqual(engine.live_relay_share, LIVE_RELAY_MAX_SHARE)
        self.assertLess(engine.live_relay_share, 0.5)

    def test_recorded_videos_and_unconfigured_relay_keep_the_old_route(self):
        engine = self.route(Client([TimeoutError()]), Client([]), Client([answer(HYDROGEN)]))
        engine._call(PRIMARY, CHUNK, purpose='video-observe')
        self.assertEqual(self.models(), ([SOL], [], [HYDROGEN]))
        engine = self.route(Client([TimeoutError()]), Client([]), Client([answer(HYDROGEN)]), with_relay=False)
        engine._call(PRIMARY, CHUNK, purpose='live-observe')
        self.assertEqual(self.models(), ([SOL], [], [HYDROGEN]))


class RecordedVideoShareTests(unittest.TestCase):
    """Recorded videos: a small share starts on relay Hydrogen, the rest on Sol, and each
    falls to the other before Vertex."""
    setUp = LiveRelayRouteTests.setUp
    engine = LiveRelayRouteTests.engine
    models = LiveRelayRouteTests.models

    def video_route(self, sol, relay, vertex, *, draw, share=0.08, **extra):
        self.sol, self.relay, self.vertex = sol, relay, vertex
        relay_engine = self.engine(relay, HYDROGEN)
        routes = {'video-observe': (relay_engine, VideoDuty(self.db, 'video-observe', 'relay.json'))}
        return HydrogenRouteEngine(Client([]), self.ledger, self.memory, observer_model=PRIMARY, decider_model=PRIMARY,
            fallback=self.engine(vertex, HYDROGEN), claude_video_engine=self.engine(sol, SOL), video_routes=routes,
            live_relay_random=lambda: draw, **extra, **self.common)

    def test_most_recorded_videos_start_on_sol(self):
        engine = self.video_route(Client([answer(SOL)]), Client([]), Client([]), draw=0.5, video_hydrogen_share=0.08)
        result, _, _ = engine._call(PRIMARY, CHUNK, purpose='video-observe')
        self.assertEqual(result['_accepted_observation_model'], SOL)
        self.assertEqual(self.models(), ([SOL], [], []))

    def test_the_hydrogen_share_starts_on_relay_hydrogen(self):
        engine = self.video_route(Client([]), Client([answer(HYDROGEN)]), Client([]), draw=0.05, video_hydrogen_share=0.08)
        result, _, _ = engine._call(PRIMARY, CHUNK, purpose='video-observe')
        self.assertEqual(result['_accepted_observation_model'], HYDROGEN)
        self.assertEqual(self.models(), ([], [HYDROGEN], []))

    def test_failed_sol_falls_to_relay_hydrogen(self):
        engine = self.video_route(Client([TimeoutError()]), Client([answer(HYDROGEN)]), Client([]),
                                  draw=0.5, video_hydrogen_share=0.08)
        _, identity, _ = engine._call(PRIMARY, CHUNK, purpose='video-observe')
        self.assertEqual(self.models(), ([SOL], [HYDROGEN], []))
        self.assertEqual([e['model'] for e in engine.role_events_for([identity])], [SOL, HYDROGEN])

    def test_sol_is_not_asked_twice_before_vertex(self):
        engine = self.video_route(Client([TimeoutError()]), Client([TimeoutError()]), Client([answer(HYDROGEN)]),
                                  draw=0.5, video_hydrogen_share=0.08)
        _, identity, _ = engine._call(PRIMARY, CHUNK, purpose='video-observe')
        self.assertEqual(self.models(), ([SOL], [HYDROGEN], [HYDROGEN]))
        self.assertEqual(len(engine.role_events_for([identity])), 3)

    def test_without_a_share_relay_hydrogen_stays_first(self):
        engine = self.video_route(Client([]), Client([answer(HYDROGEN)]), Client([]), draw=0.99)
        engine._call(PRIMARY, CHUNK, purpose='video-observe')
        self.assertEqual(self.models(), ([], [HYDROGEN], []))
        self.assertEqual(engine.video_hydrogen_share, 1.0)


class LiveRelayProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.key = Path(self.temp.name) / 'relay.key'
        self.key.write_text('synthetic-key')
        self.other = Path(self.temp.name) / 'other.key'
        self.other.write_text('another-key')

    def profile(self, model=HYDROGEN, url='https://relay.example.invalid/v1', key=None, mode='mp4_image_url'):
        return SimpleNamespace(observer_model=model, base_url=url, api_key_file=str(key or self.key),
                               raw=dict(single_pass=True, media_mode=mode))

    def test_only_mp4_hydrogen_on_the_same_relay_api_is_used(self):
        sol = self.profile(model=SOL, mode='frames_transcript')
        config = {'live_relay_hydrogen_profile': 'relay.json'}
        cases = [(self.profile(), True), (self.profile(key=self.other), True),
                 (self.profile(url='https://relay.example.invalid/v1/'), True),
                 (self.profile(url='https://elsewhere.example.invalid/v1'), False),
                 (self.profile(mode='frames_transcript'), False), (self.profile(model=SOL), False)]
        for candidate, accepted in cases:
            with patch('bili_companion.cognition.routing.load_profile', return_value=candidate):
                self.assertEqual(live_relay_profile(config, sol) is candidate, accepted)
        self.assertIsNone(live_relay_profile({}, sol))


if __name__ == '__main__':
    unittest.main()
