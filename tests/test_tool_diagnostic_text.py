"""A relay that breaks the tool loop must not have its post-mortem posted to QQ."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from hakimi.bridge.delivery_guard import DeliveryGuard
from hakimi.bridge.turn_coordinator import TurnCoordinator
from hakimi.chat.reply_format import tool_diagnostic
from hakimi.models.vertex_session import VertexSession
from test_drawing_qq import message, turn

# Shape of the 12-03 incident (hashes shortened to the same form, not the originals).
POST_MORTEM = ('无法通过外部工具发送回复：尝试调用 external_tool_catalog 中的 '
               'tool_f_0123456789abcdef0123456789abcdef_0123456789ab 均返回 tool ... '
               'is not enabled for server external，因此 reply.send 等工具当前无法实际调用。\n'
               '可参考的回复草稿：\n休想 刚截我话柄还指望我帮你偷他菜')
ANSWER = '休想 刚截我话柄还指望我帮你偷他菜'


def call(name, **arguments):
    return {'functionCall': {'name': name, 'args': arguments}}


def candidate(*parts):
    return {'candidates': [{'content': {'role': 'model', 'parts': list(parts)}, 'finishReason': 'STOP'}]}


class ToolDiagnosticTextTests(unittest.TestCase):
    def test_detects_tool_loop_post_mortems_only(self):
        for text in (POST_MORTEM, 'reply.send 工具调用失败', '调用 members.mention 时报错',
                     'f_' + 'ab' * 24 + ' failed', 'inputSchema.properties 为空'):
            self.assertTrue(tool_diagnostic(text), text)
        for text in (ANSWER, '我回复你了哦', '这个工具挺好用的', 'send me the file', 'reply 一下',
                     '帮我看看 f_abc 这个变量', None):
            self.assertFalse(tool_diagnostic(text), text)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.coordinator = TurnCoordinator(self.base)
        self.guard = DeliveryGuard(self.base / 'state/delivery_state.json', self.coordinator.outbox_path)

    def start(self, responses):
        self.assertTrue(self.coordinator.publish(turn(message('@哈基米 帮我把他的菜偷了')))['accepted'])
        claim = self.coordinator.claim_primary()
        session = VertexSession([], self.base, {}, transport=Mock(side_effect=responses), image_loader=lambda _: [])

        def tool(name, arguments, claim, timeout):
            if name == 'reply.send':
                return {'ok': self.coordinator.submit_reply(claim['token'], [arguments['text']], 'gemini')['accepted']}
            return {'ok': True}

        session.tool_runner = tool
        return session, claim

    def test_plain_text_post_mortem_fails_the_turn_for_fallback(self):
        session, claim = self.start([candidate({'text': POST_MORTEM})])
        with self.assertRaisesRegex(RuntimeError, 'vertex_tool_diagnostic_text'):
            session.generate('测试', self.coordinator, claim)
        self.assertIsNone(self.guard.next_message())
        # Still owned by gemini, so the service reports the failure and fallback answers.
        self.assertTrue(self.coordinator.check_token(claim['token'], 'gemini'))

    def test_explicit_send_of_a_post_mortem_is_bounced_back_to_the_model(self):
        session, claim = self.start([candidate(call('reply.send', text=POST_MORTEM)),
                                     candidate(call('reply.send', text=ANSWER))])
        self.assertEqual(session.generate('测试', self.coordinator, claim)['status'], 'SUCCESS')
        bounced = session.transport.call_args_list[1].args[0]['contents'][-1]['parts'][0]
        self.assertEqual(bounced['functionResponse']['response']['error'], 'internal_text_not_sent')
        self.assertEqual(self.guard.next_message()[1], ANSWER)


if __name__ == '__main__':
    unittest.main()
