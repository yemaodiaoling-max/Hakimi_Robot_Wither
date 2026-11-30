import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hakimi.bridge.delivery_guard import DeliveryGuard
from hakimi.bridge.turn_coordinator import TurnCoordinator
from hakimi.models import antigravity_acp
from hakimi.models.antigravity_tasks import AntigravitySession
from hakimi.models.vertex_session import VertexSession
from hakimi.tools.drawing import DrawingError
from hakimi.tools.drawing_intent import TOOL
from hakimi.tools.drawing_turn import (DRAWING_REPAIR_NOTE, DRAWING_UNCONFIRMED_REPLY,
                                       claims_completed_drawing)
from test_drawing_qq import BRIEF, CONFIG, PICTURE, message, turn


ASK = '帮我画一张猫在月球散步的图'
FALSE_SENT = '已经画好发给你啦'
CLARIFY = '你想要水彩还是线稿？'


def call(name, **arguments):
    return {'functionCall': {'name': name, 'args': arguments}}


def candidate(*parts):
    return {'candidates': [{'content': {'role': 'model', 'parts': list(parts)}, 'finishReason': 'STOP'}]}


class DrawingTurnDeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.coordinator = TurnCoordinator(self.base)
        self.guard = DeliveryGuard(self.base / 'state/delivery_state.json', self.coordinator.outbox_path)
        self.tools_executed = []

    def run_turn(self, responses, *, text=ASK, available=True, antigravity=False, error=None, uncertain=False):
        self.assertTrue(self.coordinator.publish(turn(message(text)))['accepted'])
        claim = self.coordinator.claim_primary()
        if antigravity:
            session = AntigravitySession('test-medium', self.base, {}, image_loader=lambda _: [])
        else:
            session = VertexSession([], self.base, {}, transport=Mock(side_effect=responses), image_loader=lambda _: [])
        original_tool = session._tool

        def tool(name, arguments, claim, timeout):
            self.tools_executed.append(name)
            if name == 'reply.send':
                reply = self.coordinator.submit_reply(claim['token'], [arguments['text']], 'gemini')
                return {'ok': reply['accepted']}
            if name == 'reply.skip':
                return {'ok': self.coordinator.complete(claim['token'])}
            if name == 'time.now':
                return {'ok': True}
            if name == TOOL and uncertain:
                return {'error': 'drawing_submission_unconfirmed'}
            return original_tool(name, arguments, claim, timeout)

        session.tool_runner = tool
        acp_responses = [(json.dumps(item), 'test-request', {}) for item in responses] if antigravity else []
        with patch('hakimi.tools.drawing.public_settings', return_value=CONFIG if available else {'enabled': False}), \
                patch('hakimi.tools.drawing.generate', return_value=PICTURE, side_effect=error) as drawing, \
                patch.object(antigravity_acp, 'complete', side_effect=acp_responses) as acp:
            answer = session.generate('合成绘图测试', self.coordinator, claim)
        self.assertEqual(answer['status'], 'SUCCESS')
        return (acp if antigravity else session.transport), drawing, self.guard.next_message()

    def test_native_text_reply_cannot_preempt_drawing(self):
        transport, drawing, message = self.run_turn([
            candidate(call('reply.send', text='我先说两句'), call('time.now'), call(TOOL, **BRIEF)),
        ])
        transport.assert_called_once()
        drawing.assert_called_once()
        self.assertEqual(self.tools_executed, ['time.now', TOOL])
        self.assertTrue(message[1].startswith('[CQ:file,name=_drawing_'))

    def test_deferring_text_does_not_move_drawing_ahead_of_skip(self):
        transport, drawing, message = self.run_turn([
            candidate(call('reply.send', text='我先说两句'), call('reply.skip'), call(TOOL, **BRIEF)),
        ])
        transport.assert_called_once()
        drawing.assert_not_called()
        self.assertEqual(self.tools_executed, ['reply.skip'])
        self.assertIsNone(message)

    def test_failed_drawing_leaves_tool_response_order_intact(self):
        transport, drawing, message = self.run_turn([
            candidate(call('reply.send', text=FALSE_SENT), call('time.now'), call(TOOL, brief='')),
            candidate({'text': CLARIFY}),
        ])
        drawing.assert_not_called()
        self.assertEqual(self.tools_executed, ['time.now', TOOL, 'reply.send'])
        tool_parts = transport.call_args.args[0]['contents'][-1]['parts']
        self.assertEqual([part['functionResponse']['name'] for part in tool_parts[:-1]],
                         ['reply.send', 'time.now', TOOL])
        self.assertEqual(tool_parts[-1]['text'], DRAWING_REPAIR_NOTE)
        self.assertEqual(message, ('group:123', CLARIFY))

    def test_antigravity_text_only_fabrication_can_be_repaired_to_a_real_attachment(self):
        transport, drawing, message = self.run_turn([
            {'calls': [], 'text': FALSE_SENT},
            {'calls': [{'name': TOOL, 'args': BRIEF}], 'text': ''},
        ], antigravity=True)
        drawing.assert_called_once()
        self.assertEqual(transport.call_count, 2)
        self.assertIn(TOOL, transport.call_args_list[0].args[1][0]['text'])
        self.assertIn(DRAWING_REPAIR_NOTE, [block['text'] for block in transport.call_args.args[1]])
        self.assertTrue(message[1].startswith('[CQ:file,name=_drawing_'))

    def test_repeated_false_reply_tool_result_uses_honest_fallback(self):
        transport, drawing, message = self.run_turn([
            candidate(call('reply.send', text=FALSE_SENT)),
            candidate(call('reply.send', text='图已经发出啦')),
        ])
        drawing.assert_not_called()
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(transport.call_args.args[0]['contents'][-1]['parts'][0]['functionResponse']['response'],
                         {'error': 'drawing_unconfirmed'})
        self.assertEqual(message, ('group:123', DRAWING_UNCONFIRMED_REPLY))

    def test_clarification_does_not_trigger_repair(self):
        transport, drawing, message = self.run_turn([candidate({'text': CLARIFY})])
        transport.assert_called_once()
        drawing.assert_not_called()
        self.assertEqual(message, ('group:123', CLARIFY))

    def test_ordinary_chat_does_not_trigger_repair(self):
        transport, drawing, message = self.run_turn([candidate({'text': FALSE_SENT})], text='那今天还有别的事吗')
        transport.assert_called_once()
        drawing.assert_not_called()
        self.assertEqual(message, ('group:123', FALSE_SENT))

    def test_disabled_provider_prevents_repair_and_false_success(self):
        transport, drawing, message = self.run_turn([candidate({'text': FALSE_SENT})], available=False)
        transport.assert_called_once()
        drawing.assert_not_called()
        self.assertEqual(message, ('group:123', DRAWING_UNCONFIRMED_REPLY))

    def test_claiming_other_material_was_sent_does_not_trigger_drawing(self):
        reply = '提示词已经发给你了，想要留白还是满幅？'
        transport, drawing, message = self.run_turn([candidate(call('reply.send', text=reply))])
        transport.assert_called_once()
        drawing.assert_not_called()
        self.assertEqual(message, ('group:123', reply))

    def test_cooldown_blocks_a_second_attempt_and_allows_honest_feedback(self):
        transport, drawing, message = self.run_turn([
            candidate(call(TOOL, **BRIEF)),
            candidate({'text': '这张还没画好，晚点再试。'}),
        ], error=DrawingError('drawing_window_images', '绘图正在冷却。'))
        drawing.assert_called_once()
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(message, ('group:123', '这张还没画好，晚点再试。'))

    def test_uncertain_submission_does_not_trigger_another_send(self):
        transport, _, message = self.run_turn([
            candidate(call(TOOL, **BRIEF)),
            candidate({'text': FALSE_SENT}),
        ], uncertain=True)
        self.assertEqual(transport.call_count, 2)
        self.assertIsNone(message)

    def test_claim_detection_separates_completion_from_negation_and_conditions(self):
        for text in (FALSE_SENT, '图已发啦！', '我把图片传给你了', '我发了图片', '已完成插画。\n[图片]',
                     'I have generated the image.'):
            with self.subTest(text=text):
                self.assertTrue(claims_completed_drawing(text))
        for text in (CLARIFY, '没画好。', '画好了我发给你。', '等我画好了再发。',
                     '画好了？', '上次已经画好。', '账单已经发给你了', '提示词发给你了',
                     "I haven't generated the image."):
            with self.subTest(text=text):
                self.assertFalse(claims_completed_drawing(text))
