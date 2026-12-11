"""Exercise DSH drawing completion through the real QQ outbox."""

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hakimi.bridge.turn_coordinator import TurnCoordinator
from hakimi.models import fallback_supervisor
from hakimi.models.fallback_runner import FallbackError
from hakimi.models.provider_health import ProviderHealth
from hakimi.tools.drawing_delivery import drawing_in
from hakimi.tools.drawing_intent import TOOL
from hakimi.tools.drawing_turn import DRAWING_REPAIR_NOTE, DRAWING_UNCONFIRMED_REPLY


CLAIM = {'action': 'reply', 'text': '已经画好发给你啦'}
TOOL_CLAIM = {'action': 'tool', 'tool': 'reply.send', 'input': {'text': CLAIM['text']}, 'text': ''}
DRAW = {'action': 'tool', 'tool': TOOL, 'input': {'brief': '旧校园的蓝色夜景，窗旁一串猫爪形灯饰。'}, 'text': ''}
REQUEST = '帮我画张校园夜景'
PICTURE = SimpleNamespace(data=b'synthetic image', mime_type='image/png', models_tried=('fixture',))


class DrawingFallbackDelivery(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, replies, *, user_text=REQUEST, budget=20, cooling=False):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            base = Path(directory).resolve()
            coordinator = TurnCoordinator(base)
            ProviderHealth(base).set_mode('dsh')
            session = 'group:123'
            row = {'text': user_text, 'user_id': '5', 'message_id': '11',
                   'session_key': session, 'received_at': time.time()}
            self.assertTrue(coordinator.publish({'session_key': session, 'reply_target_message_id': '11',
                                                 'recent_context_messages': [row]})['accepted'])
            runner = Mock(side_effect=replies)
            state_path = base / 'state/fallback_status.json'
            with (
                patch('hakimi.web.search_routing.prepare', return_value={}),
                patch.object(fallback_supervisor.bilibili_video, 'prepare', return_value=None),
                patch.object(fallback_supervisor, 'worker_healthy', return_value=False),
                patch('hakimi.tools.drawing.public_settings', return_value={'enabled': True, 'has_api_key': True}),
                patch('hakimi.tools.drawing_accounting.cooling_down', return_value=cooling),
                patch('hakimi.tools.drawing.generate', return_value=PICTURE) as painter,
            ):
                cfg = {'fallback': {'enabled': True, 'max_calls_per_hour': budget}}
                task = asyncio.create_task(fallback_supervisor.fallback_loop(lambda: cfg, base, runner))
                try:
                    async with asyncio.timeout(10):
                        while True:
                            try:
                                state = json.loads(state_path.read_text(encoding='utf-8'))
                            except FileNotFoundError:
                                state = {}
                            if state.get('state') in {'completed', 'failed'}:
                                break
                            await asyncio.sleep(.01)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                self.assertEqual(state['state'], 'completed')
            outbox = coordinator.outbox_path.read_text(encoding='utf-8') if coordinator.outbox_path.exists() else ''
            self.assertEqual(runner.call_count, len(state['calls']))
            return runner, painter, [json.loads(line)['segments'] for line in outbox.splitlines()]

    async def test_false_success_repairs_once_and_only_the_image_is_queued(self):
        for result in (CLAIM, TOOL_CLAIM):
            with self.subTest(action=result['action']):
                runner, painter, segments = await self.exercise([result, DRAW])
                self.assertEqual(runner.call_count, 2)
                self.assertIn(DRAWING_REPAIR_NOTE, runner.call_args.args[0])
                painter.assert_called_once()
                self.assertEqual(len(segments), 1)
                self.assertIsNotNone(drawing_in(segments[0]))

    async def test_capability_question_queues_only_a_text_answer(self):
        reply = '可以画，你想画什么？'
        runner, painter, segments = await self.exercise(
            [{'action': 'reply', 'text': reply}], user_text='你有生图工具吗？')
        runner.assert_called_once()
        self.assertIn('已配置生图工具', runner.call_args.args[0])
        self.assertNotIn(TOOL, runner.call_args.args[0])
        painter.assert_not_called()
        self.assertEqual(segments, [[reply]])

    async def test_successful_tool_queues_once_without_repair(self):
        runner, painter, segments = await self.exercise([DRAW])
        runner.assert_called_once()
        painter.assert_called_once()
        self.assertEqual(len(segments), 1)
        self.assertIsNotNone(drawing_in(segments[0]))

    async def test_no_repair_after_budget_or_cooldown_blocks_drawing(self):
        for condition in ({'budget': 1}, {'cooling': True}):
            with self.subTest(condition=condition):
                runner, painter, segments = await self.exercise([TOOL_CLAIM], **condition)
                runner.assert_called_once()
                painter.assert_not_called()
                self.assertEqual(segments, [[DRAWING_UNCONFIRMED_REPLY]])

    async def test_repair_does_not_bypass_protocol_or_semantic_retry_limit(self):
        invalid = FallbackError('FALLBACK_RESPONSE_INVALID', 'text must be a string')
        for replies in ([CLAIM, CLAIM], [CLAIM, invalid], [invalid, CLAIM]):
            with self.subTest(replies=replies):
                runner, painter, segments = await self.exercise(replies)
                self.assertEqual(runner.call_count, 2)
                painter.assert_not_called()
                self.assertEqual(segments, [[DRAWING_UNCONFIRMED_REPLY]])

    async def test_ordinary_clarifying_refusing_and_cancelled_turns_do_not_repair(self):
        for user_text, text in (('早上好', '早呀'), (REQUEST, '想要水彩还是铅笔画？'),
                                (REQUEST, '这张我画不了'), ('算了不用画了', '好，那我收笔啦')):
            with self.subTest(user_text=user_text, text=text):
                runner, painter, segments = await self.exercise([{'action': 'reply', 'text': text}], user_text=user_text)
                runner.assert_called_once()
                painter.assert_not_called()
                self.assertEqual(segments, [[text]])
